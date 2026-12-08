"""
CageMetrics Events & Fights Scraper
Pulls every UFC event, every fight on every event, and per-round stats.
Pushes to Supabase events, fights, fight_rounds tables.

Run order:
1. Scrape all event list pages (completed + upcoming)
2. For each event, scrape the fight list
3. For each fight, scrape the fight detail page (per-round stats)

Rate-limited 1.5s between requests. ~3-4 hours for first full run.
Subsequent runs only update upcoming events + add new completed.
"""

import os
import re
import time
import requests
from datetime import datetime
from bs4 import BeautifulSoup
from supabase import create_client, Client
from challenge import make_session, get as challenge_get, is_challenge
from promotion import tables_for, non_ufc_promotion, is_missing_table_error, UFC_TABLES, NON_UFC_TABLES
from card_sync import retire_dropped_bouts
from ufcstats_links import canonical_url, fetch_url, row_link

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY")
RATE_LIMIT_SECONDS = 1.5
HEADERS = {"User-Agent": "CageMetrics/1.0 (Personal UFC stats project)"}

# Shared session that transparently solves UFCStats' proof-of-work
# interstitial (see challenge.py). One session per run reuses the cookie.
SESSION = make_session()

# Scrape modes
INCREMENTAL = os.environ.get("INCREMENTAL", "false").lower() == "true"  # if true, only upcoming + recent

if not SUPABASE_URL or not SUPABASE_SECRET_KEY:
    raise SystemExit("Missing SUPABASE_URL or SUPABASE_SECRET_KEY environment variables")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)

# ---------- Helpers ----------
def get_soup(url):
    time.sleep(RATE_LIMIT_SECONDS)
    try:
        r = challenge_get(SESSION, fetch_url(url), timeout=30)
        r.raise_for_status()
        if is_challenge(r.text):
            print(f"  ! Still challenged after solve attempts: {url}")
            return None
        return BeautifulSoup(r.text, "html.parser")
    except Exception as e:
        print(f"  ! Error fetching {url}: {e}")
        return None

def extract_id_from_url(url):
    """Extract the trailing UUID-like id from a ufcstats URL.
    Matches event-details/<id>, fight-details/<id>, fighter-details/<id>."""
    if not url:
        return None
    m = re.search(r"-details/([a-f0-9]+)", url)
    return m.group(1) if m else None

def parse_int(s):
    if s is None:
        return None
    s = s.strip()
    if not s or s == "--":
        return None
    try:
        return int(s)
    except ValueError:
        return None

def parse_x_of_y(s):
    """Parse '12 of 25' -> (12, 25)."""
    if not s:
        return (None, None)
    m = re.match(r"\s*(\d+)\s*of\s*(\d+)", s.strip())
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (None, None)

def parse_ctrl_time(s):
    """Parse '2:34' -> 154 seconds."""
    if not s or s.strip() == "--":
        return None
    m = re.match(r"(\d+):(\d+)", s.strip())
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None

def parse_event_date(s):
    """Parse 'May 03, 2025' -> '2025-05-03'."""
    if not s:
        return None
    try:
        return datetime.strptime(s.strip(), "%B %d, %Y").date().isoformat()
    except Exception:
        return None

# ---------- Fighter lookup cache ----------
_fighter_by_url = None
_fighter_by_name = None

def _url_variants(url):
    """All scheme/host variants of a UFCStats fighter URL we want to match against."""
    if not url:
        return []
    variants = {url}
    # http/https
    variants.add(url.replace("http://", "https://"))
    variants.add(url.replace("https://", "http://"))
    # with/without www.
    for v in list(variants):
        if "://www." in v:
            variants.add(v.replace("://www.", "://"))
        else:
            variants.add(v.replace("://", "://www.", 1))
    return list(variants)

def _load_fighter_cache():
    """Load every fighter into URL and name lookup dicts."""
    global _fighter_by_url, _fighter_by_name
    _fighter_by_url = {}
    _fighter_by_name = {}
    from_idx = 0
    while True:
        res = supabase.table("fighters").select("id, name, ufc_url").range(from_idx, from_idx + 999).execute()
        if not res.data:
            break
        for row in res.data:
            if row.get("ufc_url"):
                for v in _url_variants(row["ufc_url"]):
                    _fighter_by_url[v] = row["id"]
            if row.get("name"):
                key = row["name"].strip().lower()
                # First-seen wins on name collisions; URL match should resolve those anyway.
                if key not in _fighter_by_name:
                    _fighter_by_name[key] = row["id"]
        if len(res.data) < 1000:
            break
        from_idx += 1000
    print(f"  Loaded fighter cache: {len(_fighter_by_name)} unique names, "
          f"{len(_fighter_by_url)} URL variants.")

def get_fighter_id(ufc_url, name=None):
    """Look up fighter id by URL first, then by name as fallback."""
    if _fighter_by_url is None:
        _load_fighter_cache()
    if ufc_url:
        # Try the URL as-is, then all variants.
        if ufc_url in _fighter_by_url:
            return _fighter_by_url[ufc_url]
        for v in _url_variants(ufc_url):
            if v in _fighter_by_url:
                return _fighter_by_url[v]
    if name:
        key = name.strip().lower()
        if key in _fighter_by_name:
            return _fighter_by_name[key]
    return None

# ---------- Event list ----------
def get_event_urls(upcoming=False):
    """Fetch all event detail URLs from the events list pages."""
    if upcoming:
        url = "http://www.ufcstats.com/statistics/events/upcoming"
    else:
        url = "http://www.ufcstats.com/statistics/events/completed?page=all"
    print(f"  Fetching event list: {url}")
    soup = get_soup(url)
    if not soup:
        return []
    urls = []
    for row in soup.select("tr.b-statistics__table-row"):
        a = row.find("a", class_="b-link")
        if a and a.get("href") and "event-details" in a["href"]:
            urls.append(canonical_url(a["href"]))
    return urls

# ---------- Event detail ----------
def parse_event(url, is_upcoming=False):
    soup = get_soup(url)
    if not soup:
        return None, []

    name_el = soup.select_one("span.b-content__title-highlight")
    name = name_el.get_text(strip=True) if name_el else None
    # The rebuilt site answers an unknown event id with HTTP 200 and a page
    # titled "Untitled event". That is a failed read, not a card.
    if name == "Untitled event":
        print(f"  ! Source has no such event (placeholder page): {url}")
        return None, []

    # Date + location from info list
    info = {}
    for li in soup.select("li.b-list__box-list-item"):
        text = li.get_text(separator="|", strip=True)
        # format like "Date:|May 03, 2025"
        parts = text.split("|", 1)
        if len(parts) == 2:
            key = parts[0].rstrip(":").lower().strip()
            value = parts[1].strip()
            info[key] = value

    event = {
        "ufc_event_id": extract_id_from_url(url),
        "name": name,
        "event_date": parse_event_date(info.get("date")),
        "location": info.get("location"),
        "is_upcoming": is_upcoming,
        "ufc_url": url,
    }

    # Fights on this event
    # data-link before the December 2026 site rebuild, data-href since.
    fight_urls = []
    for row in soup.select("tr.b-fight-details__table-row"):
        link = row_link(row)
        if link and "fight-details" in link and link not in fight_urls:
            fight_urls.append(link)

    return event, fight_urls

# ---------- Fight detail ----------
def parse_fight(url):
    """Parse a single fight detail page."""
    soup = get_soup(url)
    if not soup:
        return None, []

    fight = {
        "ufc_fight_id": extract_id_from_url(url),
        "ufc_url": url,
    }

    # Persons section: 2 fighters, win/loss markers
    persons = soup.select("div.b-fight-details__person")
    if len(persons) < 2:
        return None, []

    fighter_data = []
    for p in persons:
        a = p.select_one("a.b-fight-details__person-link")
        name = a.get_text(strip=True) if a else None
        fighter_url = canonical_url(a.get("href")) if a else None
        status_el = p.select_one("i.b-fight-details__person-status")
        status = status_el.get_text(strip=True) if status_el else None
        fighter_data.append({"name": name, "url": fighter_url, "status": status})

    fight["fighter_a_name"] = fighter_data[0]["name"]
    fight["fighter_b_name"] = fighter_data[1]["name"]
    fight["fighter_a_id"] = get_fighter_id(fighter_data[0]["url"], fighter_data[0]["name"])
    fight["fighter_b_id"] = get_fighter_id(fighter_data[1]["url"], fighter_data[1]["name"])

    # Determine winner from status W/L
    if fighter_data[0]["status"] == "W":
        fight["winner_id"] = fight["fighter_a_id"]
    elif fighter_data[1]["status"] == "W":
        fight["winner_id"] = fight["fighter_b_id"]
    else:
        fight["winner_id"] = None  # Draw, NC, or upcoming

    # Fight info: weight class, title fight, main event, method
    fight_head = soup.select_one("div.b-fight-details__fight")
    if fight_head:
        # Weight class / title fight
        title_el = fight_head.select_one("i.b-fight-details__fight-title")
        if title_el:
            title_text = title_el.get_text(separator=" ", strip=True)
            fight["is_title_fight"] = "Title" in title_text or "Championship" in title_text
            # Strip trailing "Title Bout" / "Title Bout" markers
            wc = re.sub(r"(UFC )?(Interim )?(Women's )?(.*?)(Title Bout|Bout)?$", r"\4", title_text).strip()
            fight["weight_class"] = wc or title_text

        # Method, round, time, format
        for item in fight_head.select("i.b-fight-details__text-item, i.b-fight-details__text-item_first"):
            label_el = item.select_one("i.b-fight-details__label")
            if not label_el:
                continue
            label = label_el.get_text(strip=True).rstrip(":").lower()
            label_el.extract()
            value = item.get_text(strip=True)
            if label == "method":
                fight["method"] = value
            elif label == "round":
                fight["end_round"] = parse_int(value)
            elif label == "time":
                fight["end_time"] = value
            elif label == "time format":
                # "3 Rnd (5-5-5)" -> 3
                m = re.match(r"(\d+)", value)
                if m:
                    fight["scheduled_rounds"] = int(m.group(1))

        # Method detail (the small text under method)
        detail_el = fight_head.select_one("p.b-fight-details__text:nth-of-type(2)")
        if detail_el:
            fight["method_detail"] = detail_el.get_text(strip=True)

    # Per-round stats tables
    rounds_data = parse_round_stats(soup, fight["fighter_a_id"], fight["fighter_b_id"])

    # Sum totals from rounds for the fight aggregate
    if rounds_data:
        agg = {}
        for r in rounds_data:
            for k, v in r.items():
                if k.startswith(("a_", "b_")) and isinstance(v, (int, float)) and v is not None:
                    agg[k] = agg.get(k, 0) + v
        for k, v in agg.items():
            fight[k] = v

    return fight, rounds_data

def parse_round_stats(soup, fighter_a_id, fighter_b_id):
    """Parse the per-round stats tables on a fight page.

    The page has two per-round tables, both with class `js-fight-table`:
      - totals    : KD, Sig.str, Sig.str%, Total str, Td, Td%, Sub.att, Rev., Ctrl
      - sig_strikes: Sig.str, Sig.str%, Head, Body, Leg, Distance, Clinch, Ground

    Each table has alternating <thead "...row_type_head"> "Round N" rows
    and <tr "...table-row"> data rows containing two <p> tags per <td>
    (one for fighter A, one for fighter B).
    """
    rounds = {}  # round_number -> dict

    per_round_tables = soup.select("table.js-fight-table")

    for table in per_round_tables:
        # Determine table type from its column headers.
        thead = table.select_one("thead.b-fight-details__table-head_rnd")
        if not thead:
            continue
        headers_text = " ".join(th.get_text(strip=True).lower() for th in thead.select("th"))
        if "kd" in headers_text and "ctrl" in headers_text:
            section_type = "totals"
        elif "head" in headers_text and "body" in headers_text and "leg" in headers_text:
            section_type = "sig_strikes"
        else:
            continue

        # Walk the table body. Round headers are <thead "...row_type_head"> with a "Round N" label;
        # data rows are <tr class="b-fight-details__table-row">. Note that the page uses <thead>
        # tags inline as round-section dividers, which is non-standard markup but parseable.
        round_num = 0
        # A "Round N" heading was a <thead> inside the one <tbody>; since the
        # rebuild it is a <tbody> of its own. Walking the table reads both.
        for el in table.find_all(["thead", "tbody", "tr"], recursive=True):
            classes = el.get("class") or []
            # Round-header row
            if "b-fight-details__table-row_type_head" in classes:
                m = re.search(r"Round\s*(\d+)", el.get_text(strip=True))
                if m:
                    round_num = int(m.group(1))
                continue
            if el.name != "tr":
                continue
            if "b-fight-details__table-row" not in classes:
                continue
            if round_num == 0:
                continue

            cols = el.select("td.b-fight-details__table-col")
            if not cols:
                continue

            def col_pair(col):
                ps = col.select("p.b-fight-details__table-text")
                if len(ps) >= 2:
                    return ps[0].get_text(strip=True), ps[1].get_text(strip=True)
                return (None, None)

            r = rounds.get(round_num, {
                "round_number": round_num,
                "fighter_a_id": fighter_a_id,
                "fighter_b_id": fighter_b_id,
            })

            if section_type == "totals" and len(cols) >= 10:
                # Cols: 0=Fighter, 1=KD, 2=Sig.str, 3=Sig.str%, 4=Total str, 5=Td, 6=Td%, 7=Sub.att, 8=Rev, 9=Ctrl
                a, b = col_pair(cols[1]); r["a_kd"], r["b_kd"] = parse_int(a), parse_int(b)
                a, b = col_pair(cols[2])
                al, at = parse_x_of_y(a); bl, bt = parse_x_of_y(b)
                r["a_sig_str_landed"], r["a_sig_str_attempted"] = al, at
                r["b_sig_str_landed"], r["b_sig_str_attempted"] = bl, bt
                a, b = col_pair(cols[4])
                al, at = parse_x_of_y(a); bl, bt = parse_x_of_y(b)
                r["a_total_str_landed"], r["a_total_str_attempted"] = al, at
                r["b_total_str_landed"], r["b_total_str_attempted"] = bl, bt
                a, b = col_pair(cols[5])
                al, at = parse_x_of_y(a); bl, bt = parse_x_of_y(b)
                r["a_td_landed"], r["a_td_attempted"] = al, at
                r["b_td_landed"], r["b_td_attempted"] = bl, bt
                a, b = col_pair(cols[7]); r["a_sub_attempts"], r["b_sub_attempts"] = parse_int(a), parse_int(b)
                a, b = col_pair(cols[8]); r["a_rev"], r["b_rev"] = parse_int(a), parse_int(b)
                a, b = col_pair(cols[9]); r["a_ctrl_seconds"], r["b_ctrl_seconds"] = parse_ctrl_time(a), parse_ctrl_time(b)

            elif section_type == "sig_strikes" and len(cols) >= 9:
                # Cols: 0=Fighter, 1=Sig.str, 2=Sig.str%, 3=Head, 4=Body, 5=Leg, 6=Distance, 7=Clinch, 8=Ground
                a, b = col_pair(cols[3])
                r["a_head_landed"], _ = parse_x_of_y(a); r["b_head_landed"], _ = parse_x_of_y(b)
                a, b = col_pair(cols[4])
                r["a_body_landed"], _ = parse_x_of_y(a); r["b_body_landed"], _ = parse_x_of_y(b)
                a, b = col_pair(cols[5])
                r["a_leg_landed"], _ = parse_x_of_y(a); r["b_leg_landed"], _ = parse_x_of_y(b)
                a, b = col_pair(cols[6])
                r["a_distance_landed"], _ = parse_x_of_y(a); r["b_distance_landed"], _ = parse_x_of_y(b)
                a, b = col_pair(cols[7])
                r["a_clinch_landed"], _ = parse_x_of_y(a); r["b_clinch_landed"], _ = parse_x_of_y(b)
                a, b = col_pair(cols[8])
                r["a_ground_landed"], _ = parse_x_of_y(a); r["b_ground_landed"], _ = parse_x_of_y(b)

            rounds[round_num] = r

    return list(rounds.values())

# ---------- Upserts ----------
def upsert_event(event):
    """Write the card to the UFC tables or, if it is not a UFC event, to the
    *_non_ufc tables (T-086). Returns (event_id, tables) or (None, None).
    A non-UFC card is NEVER written to `events`: if its tables are missing,
    it is skipped."""
    if not event.get("name"):
        print(f"  ! Event has no name, cannot classify it, skipping: {event.get('ufc_url')}")
        return None, None
    tables = tables_for(event)
    row = dict(event)
    if tables is NON_UFC_TABLES:
        row["promotion"] = non_ufc_promotion(event["name"])
        print(f"  Not a UFC event ({row['promotion']}): {event['name']} -> {tables['events']}")
    try:
        res = supabase.table(tables["events"]).upsert(row, on_conflict="ufc_event_id").execute()
        if res.data:
            return res.data[0]["id"], tables
        # Look up if upsert didn't return id
        existing = supabase.table(tables["events"]).select("id").eq("ufc_event_id", row["ufc_event_id"]).execute()
        if existing.data:
            return existing.data[0]["id"], tables
        return None, None
    except Exception as e:
        if tables is NON_UFC_TABLES and is_missing_table_error(e):
            print(f"  ! {tables['events']} does not exist yet (T-086 not applied); "
                  f"skipping non-UFC card {event['name']}")
            return None, None
        print(f"  ! Event upsert error: {e}")
        return None, None

def upsert_fight(fight, tables=UFC_TABLES):
    try:
        res = supabase.table(tables["fights"]).upsert(fight, on_conflict="ufc_fight_id").execute()
        if res.data:
            return res.data[0]["id"]
        existing = supabase.table(tables["fights"]).select("id").eq("ufc_fight_id", fight["ufc_fight_id"]).execute()
        if existing.data:
            return existing.data[0]["id"]
        return None
    except Exception as e:
        print(f"  ! Fight upsert error for {fight.get('ufc_fight_id')}: {e}")
        return None

def upsert_rounds(fight_id, rounds, tables=UFC_TABLES):
    if not rounds or not fight_id:
        return
    # Upsert first, prune second: a failed write must not leave the fight with
    # no rounds (see weekly_refresh.upsert_rounds).
    try:
        rows = [{**r, "fight_id": fight_id} for r in rounds]
        supabase.table(tables["rounds"]).upsert(rows, on_conflict="fight_id,round_number").execute()
        max_round = max(r["round_number"] for r in rows)
        supabase.table(tables["rounds"]).delete().eq("fight_id", fight_id).gt("round_number", max_round).execute()
    except Exception as e:
        print(f"  ! Rounds upsert error for fight {fight_id}: {e}")

# ---------- Main ----------
def main():
    print("=== CageMetrics Events & Fights Scraper ===")
    print(f"Mode: {'INCREMENTAL' if INCREMENTAL else 'FULL'}")

    # Get event URLs
    print("\nStep 1: Collecting event URLs...")
    upcoming_urls = get_event_urls(upcoming=True)
    print(f"  Upcoming events: {len(upcoming_urls)}")

    if INCREMENTAL:
        # Only do upcoming + most recent 3 completed (in case results just landed)
        completed_urls = get_event_urls(upcoming=False)[:3]
    else:
        completed_urls = get_event_urls(upcoming=False)
    print(f"  Completed events to process: {len(completed_urls)}")

    all_events = [(u, True) for u in upcoming_urls] + [(u, False) for u in completed_urls]

    # For each event
    fight_count = 0
    for ev_idx, (event_url, is_upcoming) in enumerate(all_events, 1):
        print(f"\n[Event {ev_idx}/{len(all_events)}] {event_url}")
        event, fight_urls = parse_event(event_url, is_upcoming=is_upcoming)
        if not event:
            continue
        event_db_id, tables = upsert_event(event)
        if not event_db_id:
            print(f"  ! Could not save event, skipping fights")
            continue
        print(f"  Event: {event.get('name')} ({event.get('event_date')}) - {len(fight_urls)} fights")

        for f_idx, fight_url in enumerate(fight_urls, 1):
            fight, rounds = parse_fight(fight_url)
            if not fight:
                continue
            fight["event_id"] = event_db_id
            # First fight on the card by convention is the main event (top of card on ufcstats)
            fight["is_main_event"] = (f_idx == 1)
            if is_upcoming:
                fight["is_active"] = True  # listed on the card now; re-activates a returning bout
            fight_id = upsert_fight(fight, tables)
            if fight_id and rounds:
                upsert_rounds(fight_id, rounds, tables)
            fight_count += 1
            if fight_count % 25 == 0:
                print(f"  ... {fight_count} fights processed total")

        # A cancelled bout just stops being listed on the event page. Retire it
        # rather than leave it on the site as a live fight (card_sync.py).
        retire_dropped_bouts(supabase, tables["fights"], event_db_id, fight_urls)

    print(f"\n=== Done. {fight_count} fights saved. ===")
    # The UFC always has cards announced. A run that listed none, or saved no
    # bout, read nothing: say so instead of finishing green.
    if not upcoming_urls or fight_count == 0:
        raise SystemExit(f"Scrape is broken: {len(upcoming_urls)} upcoming events listed, "
                         f"{fight_count} fights saved")

if __name__ == "__main__":
    main()
