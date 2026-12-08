"""
weekly_refresh.py
=================
CFL unified weekly refresh. Runs on a schedule: Railway cron today, GitHub
Actions (Cage-Metrics/.github/workflows/weekly-refresh.yml) once that is
switched on. Never both at once: see Cage-Metrics
research/ops/WEEKLY_SCRAPER_GITHUB_TRANSITION.md.

Replaces the previous separate fighter scraper + events scraper. Does
EVERYTHING needed to keep the database current, but bounded so each run
takes ~15-30 minutes instead of hours.

PHASES (in order):
  1. Refresh upcoming events list — catches new cards, lineup changes
  2. Refresh recently completed events — captures results from last weekend
  3. Lazy-fetch any fighters missing from the database (debutants,
     short-notice replacements). This fixes the Marwan/Schmid pattern.
  4. Re-scrape fighters who fought in the last 14 days — their stats
     just changed (new record, new last_fight_date, new career averages).
  5. Resolve any NULL fighter_a_id / fighter_b_id rows in fights table
     using the now-fresh fighter cache.
  6. (phase_5_repair_missing_rounds) Re-scrape completed fights that hold no
     round records, and classify each: repaired / absent at source / failed.

What this DOES NOT do:
  - Re-scrape the full 4,488-fighter roster (use scraper.py for that)
  - Re-scrape events older than 30 days (those are stable; the existing
    data is correct)
  - Backfill historical winner_id (that's verify_all_winners.py)

Run locally:
  export SUPABASE_URL='...'
  export SUPABASE_SECRET_KEY='...'
  python weekly_refresh.py

Run on Railway:
  Cron schedule: 0 6 * * 0,1,3,5  (Sun/Mon/Wed/Fri at 06:00 UTC)
  Start command: python weekly_refresh.py

Tunable env vars:
  RECENT_EVENT_DAYS    — how far back to refresh events (default 14)
  RECENT_FIGHTER_DAYS  — how far back to refresh fighter stats (default 14)
"""

import os
import re
import time
import sys
import requests
from datetime import datetime, date, timedelta
from bs4 import BeautifulSoup
from supabase import create_client, Client
from challenge import make_session, get as challenge_get
from promotion import tables_for, non_ufc_promotion, is_missing_table_error, UFC_TABLES, NON_UFC_TABLES
from card_sync import retire_dropped_bouts

# Status lines use unicode (→, ✓). On Windows the default console encoding
# (cp1252) can't encode those and crashes mid-run; force UTF-8 stdout.
try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

# =============================================================================
# Config
# =============================================================================

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY")
RATE_LIMIT_SECONDS = 1.5
HEADERS = {"User-Agent": "CannonFightLab/1.0 (Personal UFC stats project)"}

# Shared HTTP session that transparently solves UFCStats' proof-of-work
# interstitial (see challenge.py). One session per run so the clearance
# cookie is reused across every request.
SESSION = make_session()

RECENT_EVENT_DAYS = int(os.environ.get("RECENT_EVENT_DAYS", "14"))
RECENT_FIGHTER_DAYS = int(os.environ.get("RECENT_FIGHTER_DAYS", "14"))
# Phase 5 re-scrapes at most this many completed fights per run that hold a
# result but no round records. UFCStats sometimes posts results before stats,
# and phase 2 stops looking after RECENT_EVENT_DAYS, so without this a fight
# scraped too early kept no rounds forever (UFC Fight Night: Song vs.
# Figueiredo, 2026-05-30, three bouts).
REPAIR_MAX_FIGHTS = int(os.environ.get("REPAIR_MAX_FIGHTS", "60"))
FETCH_ATTEMPTS = 3

# The client exists only when credentials do. main() refuses to run without
# them; source_check.py imports this module with none, to reuse the parsers,
# and then holds no client at all, so it has nothing to write with.
supabase: Client = (create_client(SUPABASE_URL, SUPABASE_SECRET_KEY)
                    if SUPABASE_URL and SUPABASE_SECRET_KEY else None)

# Stats for the run summary
STATS = {
    "events_seen": 0,
    "events_upserted": 0,
    "fights_upserted": 0,
    "bouts_retired": 0,
    "fighters_lazy_fetched": 0,
    "fighters_refreshed": 0,
    "null_fighters_resolved": 0,
    "completed_without_rounds": 0,
    "rounds_repaired": 0,
    "rounds_source_empty": 0,
    "rounds_fetch_failed": 0,
    "errors": 0,
    # Fetch accounting, so a run can say how much of the source it reached.
    "pages_fetched": 0,
    "pages_failed": 0,
    "upcoming_events_listed": 0,
}

# Phases that ran to their end. main() compares this with the full list, so a
# run that stopped part-way cannot report as complete.
PHASES_DONE = []


# =============================================================================
# Shared HTTP helper
# =============================================================================

def get_soup(url):
    """Fetch a URL with rate limiting. Returns BeautifulSoup or None.
    Routes through the challenge-solving session so the UFCStats PoW
    interstitial is handled transparently."""
    from challenge import is_challenge
    last = None
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        # Back off a little more on each retry; the first try keeps the
        # normal rate limit.
        time.sleep(RATE_LIMIT_SECONDS * attempt)
        try:
            r = challenge_get(SESSION, fetch_url(url), timeout=30)
            # A 404 is an answer, not a transient failure: do not retry it.
            if r.status_code == 404:
                last = "HTTP 404"
                break
            r.raise_for_status()
            if is_challenge(r.text):
                last = "still challenged after solve attempts"
                continue
            STATS["pages_fetched"] += 1
            return BeautifulSoup(r.text, "html.parser")
        except Exception as e:
            last = str(e)
    print(f"  ! Error fetching {url} after {FETCH_ATTEMPTS} attempts: {last}")
    STATS["errors"] += 1
    STATS["pages_failed"] += 1
    return None


# Every UFCStats URL we store is http://www.ufcstats.com/<path>: 15,000+ rows
# are keyed on that exact text (fighters upsert on ufc_url). Since the site
# rebuild (first seen 2026-12-08) its links are relative ("/fight-details/..")
# and it redirects http to https. canonical_url() puts any link back into the
# stored form, so a rebuilt page can never mint a second row for a fighter we
# already hold; fetch_url() is the address actually requested.
CANONICAL_BASE = "http://www.ufcstats.com"
_UFCSTATS_HOST = re.compile(r"^https?://(www\.)?ufcstats\.com(:\d+)?(?=/|$)", re.IGNORECASE)

def canonical_url(href):
    if not href:
        return None
    href = href.strip()
    if href.startswith("/"):
        return CANONICAL_BASE + href
    if _UFCSTATS_HOST.match(href):
        return CANONICAL_BASE + _UFCSTATS_HOST.sub("", href, count=1)
    return href

def fetch_url(url):
    if url and url.startswith(CANONICAL_BASE + "/"):
        return "https://www.ufcstats.com" + url[len(CANONICAL_BASE):]
    return url

def row_link(row):
    """The page a clickable table row opens: data-link before the rebuild,
    data-href since."""
    return canonical_url(row.get("data-link") or row.get("data-href"))


# =============================================================================
# Parsing helpers — shared between event and fighter scrapers
# =============================================================================

def extract_id_from_url(url):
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
    if not s:
        return (None, None)
    m = re.match(r"\s*(\d+)\s*of\s*(\d+)", s.strip())
    if m:
        return (int(m.group(1)), int(m.group(2)))
    return (None, None)

def parse_ctrl_time(s):
    if not s or s.strip() == "--":
        return None
    m = re.match(r"(\d+):(\d+)", s.strip())
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return None

def parse_event_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s.strip(), "%B %d, %Y").date().isoformat()
    except Exception:
        return None

def parse_height(s):
    if not s or s == "--":
        return None
    m = re.match(r"(\d+)' (\d+)\"", s.strip())
    if m:
        return int(m.group(1)) * 12 + int(m.group(2))
    return None

def parse_reach(s):
    if not s or s == "--":
        return None
    m = re.match(r"([\d.]+)", s.strip())
    return float(m.group(1)) if m else None

def parse_pct(s):
    if not s or s == "--":
        return None
    m = re.match(r"(\d+)", s.strip())
    return int(m.group(1)) if m else None

def parse_num(s):
    if not s or s == "--":
        return None
    try:
        return float(s.strip())
    except ValueError:
        return None

def parse_dob(s):
    if not s or s == "--":
        return None
    try:
        return datetime.strptime(s.strip(), "%b %d, %Y").date()
    except ValueError:
        return None

def calc_age(dob):
    if not dob:
        return None
    today = date.today()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


# =============================================================================
# Fighter cache — same logic as in events_scraper.py and backfill_winners.py.
# Loads once at the start of the run, then we add to it as we lazy-fetch.
# =============================================================================

_fighter_by_url = None
_fighter_by_name = None

def _url_variants(url):
    if not url:
        return []
    variants = {url}
    variants.add(url.replace("http://", "https://"))
    variants.add(url.replace("https://", "http://"))
    for v in list(variants):
        if "://www." in v:
            variants.add(v.replace("://www.", "://"))
        else:
            variants.add(v.replace("://", "://www.", 1))
    return list(variants)

def _load_fighter_cache():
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
                if key not in _fighter_by_name:
                    _fighter_by_name[key] = row["id"]
        if len(res.data) < 1000:
            break
        from_idx += 1000
    print(f"  Loaded fighter cache: {len(_fighter_by_name)} unique names, {len(_fighter_by_url)} URL variants.")

def _add_to_cache(fighter_id, name, ufc_url):
    """When we lazy-fetch a new fighter, immediately register them in the cache
    so subsequent fights on the same card can resolve them."""
    if not _fighter_by_url and not _fighter_by_name:
        return
    if ufc_url:
        for v in _url_variants(ufc_url):
            _fighter_by_url[v] = fighter_id
    if name:
        key = name.strip().lower()
        if key not in _fighter_by_name:
            _fighter_by_name[key] = fighter_id

def get_fighter_id(ufc_url, name=None):
    if _fighter_by_url is None:
        _load_fighter_cache()
    if ufc_url:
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


# =============================================================================
# Fighter scraper (parse_fighter, upsert_fighter, lazy_fetch_fighter)
# Duplicated from cage-metrics-scrapper/scraper.py.
# TODO: merge repos so this duplication goes away.
# =============================================================================

DIVISION_MAP = {
    "Strawweight": "Strawweight", "Flyweight": "Flyweight",
    "Bantamweight": "Bantamweight", "Featherweight": "Featherweight",
    "Lightweight": "Lightweight", "Welterweight": "Welterweight",
    "Middleweight": "Middleweight", "Light Heavyweight": "Light Heavyweight",
    "Heavyweight": "Heavyweight",
    "Women's Strawweight": "Women's Strawweight",
    "Women's Flyweight": "Women's Flyweight",
    "Women's Bantamweight": "Women's Bantamweight",
    "Women's Featherweight": "Women's Featherweight",
}

def extract_division(soup):
    rows = soup.select("tr.b-fight-details__table-row")
    for row in rows:
        if row.get("class") and "b-fight-details__table-row_type_head" in row.get("class", []):
            continue
        cols = row.select("td.b-fight-details__table-col")
        if not cols:
            continue
        for col in cols:
            text = col.get_text(" ", strip=True)
            for wc, clean in DIVISION_MAP.items():
                if wc.lower() in text.lower():
                    return clean
        break
    return None

def extract_last_fight_date(soup):
    """Pull the most recent fight date from the fight history table."""
    rows = soup.select("tr.b-fight-details__table-row")
    for row in rows:
        if row.get("class") and "b-fight-details__table-row_type_head" in row.get("class", []):
            continue
        cols = row.select("td.b-fight-details__table-col")
        if not cols:
            continue
        # Date is in the last column; format like "May. 03, 2025"
        date_text = cols[-1].get_text(" ", strip=True)
        try:
            # Try common formats
            for fmt in ("%b. %d, %Y", "%b %d, %Y", "%B %d, %Y"):
                try:
                    return datetime.strptime(date_text, fmt).date().isoformat()
                except ValueError:
                    continue
        except Exception:
            pass
        break
    return None

def parse_fighter(url):
    """Scrape one fighter's profile page. Same logic as scraper.py:parse_fighter
    plus we also extract last_fight_date here."""
    soup = get_soup(url)
    if not soup:
        return None

    name_el = soup.select_one("span.b-content__title-highlight")
    name = name_el.get_text(strip=True) if name_el else None
    nick_el = soup.select_one("p.b-content__Nickname")
    nickname = nick_el.get_text(strip=True) if nick_el else None
    if nickname:
        nickname = nickname.strip('"').strip()

    record_el = soup.select_one("span.b-content__title-record")
    wins = losses = draws = 0
    if record_el:
        rtext = record_el.get_text(strip=True).replace("Record:", "").strip()
        m = re.match(r"(\d+)-(\d+)-(\d+)", rtext)
        if m:
            wins, losses, draws = int(m.group(1)), int(m.group(2)), int(m.group(3))

    info = {}
    for li in soup.select("li.b-list__box-list-item"):
        title = li.select_one("i.b-list__box-item-title")
        if not title:
            continue
        key = title.get_text(strip=True).rstrip(":").lower()
        title.extract()
        value = li.get_text(strip=True)
        info[key] = value

    dob = parse_dob(info.get("dob"))
    age = calc_age(dob)
    division = extract_division(soup)
    last_fight_date = extract_last_fight_date(soup)

    return {
        "name": name,
        "nickname": nickname or None,
        "division": division,
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "height_in": parse_height(info.get("height")),
        "reach_in": parse_reach(info.get("reach")),
        "stance": info.get("stance") if info.get("stance") and info.get("stance") != "--" else None,
        "dob": dob.isoformat() if dob else None,
        "age": age,
        "slpm": parse_num(info.get("slpm")),
        "str_acc": parse_pct(info.get("str. acc.")),
        "sapm": parse_num(info.get("sapm")),
        "str_def": parse_pct(info.get("str. def")),
        "td_avg": parse_num(info.get("td avg.")),
        "td_acc": parse_pct(info.get("td acc.")),
        "td_def": parse_pct(info.get("td def.")),
        "sub_avg": parse_num(info.get("sub. avg.")),
        "last_fight_date": last_fight_date,
        "ufc_url": url,
    }

# Fields this page parse has never reliably filled (the fighter page carries
# no weight class, and the date is not in the column the parser reads). Sent
# as NULL they erased what the roster scraper had stored, on every refresh, for
# every fighter who had just fought. A value that was read is still written.
NEVER_ERASE = ("division", "last_fight_date", "nickname")

def upsert_fighter(fighter):
    """Upsert into fighters table. Returns the row id, or None on failure."""
    fighter = {k: v for k, v in fighter.items() if not (k in NEVER_ERASE and v is None)}
    try:
        res = supabase.table("fighters").upsert(fighter, on_conflict="ufc_url").execute()
        if res.data:
            return res.data[0]["id"]
        existing = supabase.table("fighters").select("id").eq("ufc_url", fighter.get("ufc_url")).execute()
        if existing.data:
            return existing.data[0]["id"]
        return None
    except Exception as e:
        print(f"  ! Fighter upsert error for {fighter.get('name')}: {e}")
        STATS["errors"] += 1
        return None

def lazy_fetch_fighter(url, name=None):
    """If a fighter URL appears in event/fight parsing but they aren't in our
    cache, fetch them now, insert into the database, and add to the cache.
    Returns the new fighter id, or None if scrape failed.
    
    This is the fix for the Marwan/Schmid bug — short-notice replacements get
    discovered immediately instead of being silently dropped as NULL fighter_id.
    """
    if not url:
        return None
    print(f"    → lazy-fetch {name or '(unknown)'}: {url}")
    fighter = parse_fighter(url)
    if not fighter or not fighter.get("name"):
        print(f"    ! lazy-fetch failed for {url}")
        return None
    fid = upsert_fighter(fighter)
    if fid:
        _add_to_cache(fid, fighter["name"], url)
        STATS["fighters_lazy_fetched"] += 1
        print(f"    ✓ added fighter id={fid} name={fighter['name']}")
    return fid


# =============================================================================
# Event & fight scraper (from events_scraper.py)
# Modified: get_fighter_id now lazy-fetches when missing.
# =============================================================================

def get_event_urls(upcoming=False):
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
        STATS["errors"] += 1
        return None, []

    info = {}
    for li in soup.select("li.b-list__box-list-item"):
        text = li.get_text(separator="|", strip=True)
        parts = text.split("|", 1)
        if len(parts) == 2:
            key = parts[0].rstrip(":").lower().strip()
            info[key] = parts[1].strip()

    event = {
        "ufc_event_id": extract_id_from_url(url),
        "name": name,
        "event_date": parse_event_date(info.get("date")),
        "location": info.get("location"),
        "is_upcoming": is_upcoming,
        "ufc_url": url,
    }
    fight_urls = []
    for r in soup.select("tr.b-fight-details__table-row"):
        link = row_link(r)
        if link and "fight-details" in link and link not in fight_urls:
            fight_urls.append(link)
    return event, fight_urls

def get_or_lazy_fetch_fighter_id(url, name):
    """Wrapper: try cache first, then lazy-fetch if missing."""
    fid = get_fighter_id(url, name)
    if fid is not None:
        return fid
    # Cache miss → fetch the fighter now
    return lazy_fetch_fighter(url, name)

def parse_fight(url):
    soup = get_soup(url)
    if not soup:
        return None, []
    fight = {"ufc_fight_id": extract_id_from_url(url), "ufc_url": url}

    persons = soup.select("div.b-fight-details__person")
    if len(persons) < 2:
        return None, []

    fighter_data = []
    for p in persons:
        a = p.select_one("a.b-fight-details__person-link")
        name = a.get_text(strip=True) if a else None
        f_url = canonical_url(a.get("href")) if a else None
        status_el = p.select_one("i.b-fight-details__person-status")
        status = status_el.get_text(strip=True) if status_el else None
        fighter_data.append({"name": name, "url": f_url, "status": status})

    # Lazy-fetch fighters if not in cache. This is the bug fix.
    fight["fighter_a_name"] = fighter_data[0]["name"]
    fight["fighter_b_name"] = fighter_data[1]["name"]
    fight["fighter_a_id"] = get_or_lazy_fetch_fighter_id(fighter_data[0]["url"], fighter_data[0]["name"])
    fight["fighter_b_id"] = get_or_lazy_fetch_fighter_id(fighter_data[1]["url"], fighter_data[1]["name"])

    if fighter_data[0]["status"] == "W":
        fight["winner_id"] = fight["fighter_a_id"]
    elif fighter_data[1]["status"] == "W":
        fight["winner_id"] = fight["fighter_b_id"]
    else:
        fight["winner_id"] = None

    fight_head = soup.select_one("div.b-fight-details__fight")
    if fight_head:
        title_el = fight_head.select_one("i.b-fight-details__fight-title")
        if title_el:
            title_text = title_el.get_text(separator=" ", strip=True)
            fight["is_title_fight"] = "Title" in title_text or "Championship" in title_text
            wc = re.sub(r"(UFC )?(Interim )?(Women's )?(.*?)(Title Bout|Bout)?$", r"\4", title_text).strip()
            fight["weight_class"] = wc or title_text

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
                m = re.match(r"(\d+)", value)
                if m:
                    fight["scheduled_rounds"] = int(m.group(1))

        detail_el = fight_head.select_one("p.b-fight-details__text:nth-of-type(2)")
        if detail_el:
            fight["method_detail"] = detail_el.get_text(strip=True)

    rounds_data = parse_round_stats(soup, fight["fighter_a_id"], fight["fighter_b_id"])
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
    """Per-round tables. Unchanged from events_scraper.py except for how a
    "Round N" heading is found: it used to be a <thead> inside the one
    <tbody>, and since the December 2026 rebuild it is a <tbody> of its own
    beside the data. Walking the whole table reads both layouts."""
    rounds = {}
    per_round_tables = soup.select("table.js-fight-table")
    for table in per_round_tables:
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
        round_num = 0
        for el in table.find_all(["thead", "tbody", "tr"], recursive=True):
            classes = el.get("class") or []
            if "b-fight-details__table-row_type_head" in classes:
                m = re.search(r"Round\s*(\d+)", el.get_text(strip=True))
                if m:
                    round_num = int(m.group(1))
                continue
            if el.name != "tr" or "b-fight-details__table-row" not in classes or round_num == 0:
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
                "round_number": round_num, "fighter_a_id": fighter_a_id, "fighter_b_id": fighter_b_id,
            })
            if section_type == "totals" and len(cols) >= 10:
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
        STATS["errors"] += 1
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
        STATS["errors"] += 1
        return None

def upsert_rounds(fight_id, rounds, tables=UFC_TABLES):
    """Write the round rows for one fight. Returns True when they are stored.

    Upsert first, prune second. This used to delete every round and then
    insert, so an insert that failed left the fight with NO rounds and only a
    log line to show for it — the likely way UFC fight 7349 lost its rounds
    while keeping its fight totals. Now a failed write leaves the previous
    rows in place, and only rounds the source no longer lists are removed,
    after the new ones are safely stored."""
    if not rounds or not fight_id:
        return False
    rows = [{**r, "fight_id": fight_id} for r in rounds]
    try:
        supabase.table(tables["rounds"]).upsert(rows, on_conflict="fight_id,round_number").execute()
        max_round = max(r["round_number"] for r in rows)
        supabase.table(tables["rounds"]).delete().eq("fight_id", fight_id).gt("round_number", max_round).execute()
        return True
    except Exception as e:
        print(f"  ! Rounds upsert error for fight {fight_id}: {e}")
        STATS["errors"] += 1
        return False


def note_missing_rounds(fight, fight_url):
    """A fight with a result but no round tables is never skipped in silence."""
    if fight.get("method") or fight.get("winner_id"):
        print(f"  ! Completed fight has no round stats on the source page: {fight_url}")
        STATS["completed_without_rounds"] += 1


# =============================================================================
# PHASE FUNCTIONS
# =============================================================================

def phase_1_upcoming_events():
    """Refresh the upcoming events list. Pulls every upcoming card and its
    fight list. Late-replacement fighters get caught here via lazy_fetch."""
    print("\n[PHASE 1] Refreshing upcoming events...")
    upcoming_urls = get_event_urls(upcoming=True)
    STATS["upcoming_events_listed"] = len(upcoming_urls)
    print(f"  Found {len(upcoming_urls)} upcoming events")
    for ev_idx, event_url in enumerate(upcoming_urls, 1):
        print(f"\n  [{ev_idx}/{len(upcoming_urls)}] {event_url}")
        event, fight_urls = parse_event(event_url, is_upcoming=True)
        if not event:
            continue
        STATS["events_seen"] += 1
        event_db_id, tables = upsert_event(event)
        if not event_db_id:
            continue
        STATS["events_upserted"] += 1
        print(f"    {event.get('name')} ({event.get('event_date')}) — {len(fight_urls)} fights")
        for f_idx, fight_url in enumerate(fight_urls, 1):
            fight, rounds = parse_fight(fight_url)
            if not fight:
                continue
            fight["event_id"] = event_db_id
            fight["is_main_event"] = (f_idx == 1)
            fight["is_active"] = True  # listed on the card now; re-activates a returning bout
            fight_id = upsert_fight(fight, tables)
            STATS["fights_upserted"] += 1
            if fight_id and rounds:
                upsert_rounds(fight_id, rounds, tables)
        # A cancelled bout just stops being listed. Retire it (card_sync.py).
        STATS["bouts_retired"] += retire_dropped_bouts(supabase, tables["fights"], event_db_id, fight_urls)


def phase_2_recent_completed_events():
    """Re-scrape recently completed events to capture results from the
    last weekend. Bounded by RECENT_EVENT_DAYS (default 14)."""
    print(f"\n[PHASE 2] Refreshing events from last {RECENT_EVENT_DAYS} days...")
    cutoff = (date.today() - timedelta(days=RECENT_EVENT_DAYS)).isoformat()
    res = (supabase.table("events")
           .select("id, ufc_url, event_date")
           .eq("is_upcoming", False)
           .gte("event_date", cutoff)
           .order("event_date", desc=True)
           .execute())
    targets = res.data or []
    # Also flip is_upcoming=true rows whose date passed (data hygiene)
    stale_res = (supabase.table("events")
                 .select("id, ufc_url, event_date")
                 .eq("is_upcoming", True)
                 .lt("event_date", date.today().isoformat())
                 .execute())
    targets.extend(stale_res.data or [])
    # Non-UFC cards (T-086) need their results too. Re-scraping one routes it
    # back to events_non_ufc by name, never to `events`.
    try:
        nu = (supabase.table(NON_UFC_TABLES["events"])
              .select("id, ufc_url, event_date")
              .gte("event_date", cutoff)
              .lt("event_date", date.today().isoformat())
              .execute())
        targets.extend(nu.data or [])
    except Exception as e:
        if not is_missing_table_error(e):
            raise
    print(f"  {len(targets)} events to refresh")
    for ev_idx, ev in enumerate(targets, 1):
        print(f"\n  [{ev_idx}/{len(targets)}] {ev['ufc_url']} ({ev.get('event_date')})")
        event, fight_urls = parse_event(ev["ufc_url"], is_upcoming=False)
        if not event:
            continue
        STATS["events_seen"] += 1
        event_db_id, tables = upsert_event(event)
        if not event_db_id:
            continue
        STATS["events_upserted"] += 1
        for f_idx, fight_url in enumerate(fight_urls, 1):
            fight, rounds = parse_fight(fight_url)
            if not fight:
                continue
            fight["event_id"] = event_db_id
            fight["is_main_event"] = (f_idx == 1)
            fight_id = upsert_fight(fight, tables)
            STATS["fights_upserted"] += 1
            if fight_id and rounds:
                upsert_rounds(fight_id, rounds, tables)
            elif fight_id:
                note_missing_rounds(fight, fight_url)
        # A bout cancelled in fight week never gets a result and is not listed
        # on the completed card. Retire it (card_sync.py).
        STATS["bouts_retired"] += retire_dropped_bouts(supabase, tables["fights"], event_db_id, fight_urls)


def phase_3_resolve_null_fighters():
    """Final sweep: any fights with NULL fighter_a_id or fighter_b_id, try to
    resolve from the now-fresh cache (which includes any lazy-fetched fighters
    from phases 1 & 2)."""
    print("\n[PHASE 3] Resolving any remaining NULL fighter_id rows...")
    res = (supabase.table("fights")
           .select("id, ufc_url, fighter_a_id, fighter_b_id, fighter_a_name, fighter_b_name")
           .or_("fighter_a_id.is.null,fighter_b_id.is.null")
           .execute())
    null_rows = res.data or []
    print(f"  {len(null_rows)} fights have at least one NULL fighter_id")
    if not null_rows:
        return
    for row in null_rows:
        # Re-fetch the fight page to get the fighter URLs
        soup = get_soup(row["ufc_url"])
        if not soup:
            continue
        persons = soup.select("div.b-fight-details__person")
        if len(persons) < 2:
            continue
        update = {}
        for idx, p in enumerate(persons[:2]):
            a = p.select_one("a.b-fight-details__person-link")
            f_url = canonical_url(a.get("href")) if a else None
            f_name = a.get_text(strip=True) if a else None
            current_key = "fighter_a_id" if idx == 0 else "fighter_b_id"
            if row.get(current_key) is None:
                fid = get_or_lazy_fetch_fighter_id(f_url, f_name)
                if fid:
                    update[current_key] = fid
        if update:
            try:
                supabase.table("fights").update(update).eq("id", row["id"]).execute()
                STATS["null_fighters_resolved"] += len(update)
                print(f"    ✓ resolved {len(update)} fighter id(s) for fight {row['id']}")
            except Exception as e:
                print(f"    ! update error: {e}")
                STATS["errors"] += 1


def phase_4_refresh_recent_fighters():
    """Re-scrape every fighter who fought in the last RECENT_FIGHTER_DAYS days.
    Their stats just changed (new record, new last_fight_date, updated career
    averages)."""
    print(f"\n[PHASE 4] Refreshing fighters who fought in last {RECENT_FIGHTER_DAYS} days...")
    cutoff = (date.today() - timedelta(days=RECENT_FIGHTER_DAYS)).isoformat()
    # Find fight ids from recent completed events
    ev_res = (supabase.table("events")
              .select("id")
              .eq("is_upcoming", False)
              .gte("event_date", cutoff)
              .execute())
    event_ids = [r["id"] for r in (ev_res.data or [])]
    if not event_ids:
        print("  No completed events in window — nothing to refresh.")
        return
    fight_res = (supabase.table("fights")
                 .select("fighter_a_id, fighter_b_id")
                 .in_("event_id", event_ids)
                 .execute())
    fighter_ids = set()
    for row in (fight_res.data or []):
        if row.get("fighter_a_id"): fighter_ids.add(row["fighter_a_id"])
        if row.get("fighter_b_id"): fighter_ids.add(row["fighter_b_id"])
    if not fighter_ids:
        print("  No fighters found in window.")
        return
    # Fetch their UFC URLs
    fighter_ids = list(fighter_ids)
    urls = []
    # Batch by 100s to avoid query bloat
    for i in range(0, len(fighter_ids), 100):
        batch = fighter_ids[i:i+100]
        res = supabase.table("fighters").select("ufc_url").in_("id", batch).execute()
        urls.extend([r["ufc_url"] for r in (res.data or []) if r.get("ufc_url")])
    print(f"  Refreshing {len(urls)} fighters who recently fought...")
    for i, url in enumerate(urls, 1):
        if i % 10 == 0:
            print(f"    [{i}/{len(urls)}] refreshed so far")
        fighter = parse_fighter(url)
        if fighter and fighter.get("name"):
            if upsert_fighter(fighter):
                STATS["fighters_refreshed"] += 1


# =============================================================================
# Main
# =============================================================================

def _page_all(build, page=1000):
    """Read every row of a PostgREST query, `page` rows at a time."""
    out, start = [], 0
    while True:
        rows = build().range(start, start + page - 1).execute().data or []
        out.extend(rows)
        if len(rows) < page:
            return out
        start += page


def fights_missing_rounds():
    """Completed UFC fights from past cards that hold no round records."""
    today = date.today().isoformat()
    past_events = {e["id"] for e in _page_all(lambda: supabase.table("events")
                   .select("id").lt("event_date", today).order("id"))}
    fights = _page_all(lambda: supabase.table("fights")
                       .select("id, event_id, ufc_url, method, winner_id")
                       .order("id"))
    have = {r["fight_id"] for r in _page_all(lambda: supabase.table("fight_rounds")
            .select("fight_id").order("id"))}
    return [f for f in fights
            if f["event_id"] in past_events
            and (f.get("method") or f.get("winner_id"))
            and f["id"] not in have
            and f.get("ufc_url")]


def repair_fight(f):
    """Re-scrape one fight that has a result but no rounds. Returns one of
    'repaired', 'source_empty', 'fetch_failed', 'write_failed'.

    Only what the source page states is written. Keys the parse could not
    fill are dropped rather than sent as NULL, so a repair never erases a
    value already on record; event_id is the one the fight already has."""
    fight, rounds = parse_fight(f["ufc_url"])
    if not fight:
        return "fetch_failed"
    if not rounds:
        return "source_empty"
    row = {k: v for k, v in fight.items() if v is not None}
    row["event_id"] = f["event_id"]
    fight_id = upsert_fight(row)
    if not fight_id or not upsert_rounds(fight_id, rounds):
        return "write_failed"
    return "repaired"


def phase_5_repair_missing_rounds():
    """Completed fights with no round records: re-scrape and classify each.

    Nothing is estimated. A fight whose UFCStats page carries no round
    tables is reported as source_empty and left as it is; downstream
    analytics already read a fight with no rounds as 'no data'."""
    print(f"\n[PHASE 5] Completed fights without round records (max {REPAIR_MAX_FIGHTS})...")
    try:
        targets = fights_missing_rounds()
    except Exception as e:
        print(f"  ! Could not list fights without rounds: {e}")
        STATS["errors"] += 1
        return
    print(f"  {len(targets)} completed fights have no round records")
    key = {"repaired": "rounds_repaired", "source_empty": "rounds_source_empty",
           "fetch_failed": "rounds_fetch_failed", "write_failed": "rounds_fetch_failed"}
    for f in targets[:REPAIR_MAX_FIGHTS]:
        outcome = repair_fight(f)
        STATS[key[outcome]] += 1
        print(f"  fight {f['id']}: {outcome.upper()} {f['ufc_url']}")


PHASES = [
    ("upcoming_events", lambda: phase_1_upcoming_events()),
    ("recent_completed_events", lambda: phase_2_recent_completed_events()),
    ("resolve_null_fighters", lambda: phase_3_resolve_null_fighters()),
    ("refresh_recent_fighters", lambda: phase_4_refresh_recent_fighters()),
    ("repair_missing_rounds", lambda: phase_5_repair_missing_rounds()),
]


def run_verdict(stats, phases_done, phase_names, crashed=None):
    """Why this run may not report success: a list of plain reasons, empty
    when it may. Pure, so the rules are tested without a network or database.

    A run is a failure when it could not look (nothing scraped), when it did
    not finish, or when anything it tried went wrong. Work already written
    stays written; the exit code only says whether a person should look."""
    reasons = []
    if crashed:
        reasons.append(f"stopped by an unhandled error: {crashed}")
    missing = [p for p in phase_names if p not in phases_done]
    if missing:
        reasons.append("did not finish; phases not completed: " + ", ".join(missing))
    if stats.get("upcoming_events_listed", 0) == 0:
        reasons.append("the upcoming-events list came back empty (the UFC always has cards announced)")
    if stats.get("events_seen", 0) == 0:
        reasons.append("no event page could be read in any phase")
    elif stats.get("fights_upserted", 0) == 0:
        reasons.append("events were read but not one bout was written")
    if stats.get("errors", 0) > 0:
        reasons.append(f"{stats['errors']} error(s) during the run "
                       f"({stats.get('pages_failed', 0)} page(s) could not be fetched)")
    if stats.get("rounds_fetch_failed", 0) > 0:
        reasons.append(f"{stats['rounds_fetch_failed']} round-stat repair(s) failed")
    return reasons


def write_report(stats, phases_done, reasons, elapsed_min):
    """Counts for people (GitHub step summary) and for machines (JSON)."""
    import json
    report = {
        "ok": not reasons,
        "reasons": reasons,
        "phases_completed": list(phases_done),
        "runtime_minutes": round(elapsed_min, 1),
        "stats": dict(stats),
    }
    out = os.environ.get("REFRESH_JSON_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        lines = ["## Weekly refresh: " + ("completed" if not reasons else "FAILED"), ""]
        lines += [f"- **{r}**" for r in reasons]
        lines += ["", "| count | value |", "|---|---|"]
        lines += [f"| {k.replace('_', ' ')} | {v} |" for k, v in stats.items()]
        lines += [f"| phases completed | {len(phases_done)} of {len(PHASES)} |",
                  f"| runtime (minutes) | {elapsed_min:.1f} |", ""]
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    return report


def main():
    if supabase is None:
        raise SystemExit("Missing SUPABASE_URL or SUPABASE_SECRET_KEY environment variables")
    print("=" * 64)
    print("CFL Weekly Refresh")
    print(f"Started at {datetime.now().isoformat()}")
    print("=" * 64)
    started = time.time()

    crashed = None
    try:
        _load_fighter_cache()
        for name, phase in PHASES:
            phase()
            PHASES_DONE.append(name)
    except Exception as e:  # report what was done before failing, never swallow
        import traceback
        traceback.print_exc()
        crashed = f"{type(e).__name__}: {e}"

    elapsed_min = (time.time() - started) / 60
    print()
    print("=" * 64)
    print("DONE" if not crashed else "STOPPED EARLY")
    print("=" * 64)
    print(f"  Runtime:                  {elapsed_min:.1f} minutes")
    print(f"  Phases completed:         {len(PHASES_DONE)} of {len(PHASES)}")
    print(f"  Pages fetched / failed:   {STATS['pages_fetched']} / {STATS['pages_failed']}")
    print(f"  Upcoming events listed:   {STATS['upcoming_events_listed']}")
    print(f"  Events seen:              {STATS['events_seen']}")
    print(f"  Events upserted:          {STATS['events_upserted']}")
    print(f"  Fights upserted:          {STATS['fights_upserted']}")
    print(f"  Dropped bouts retired:    {STATS['bouts_retired']}")
    print(f"  Fighters lazy-fetched:    {STATS['fighters_lazy_fetched']}")
    print(f"  Fighters refreshed:       {STATS['fighters_refreshed']}")
    print(f"  Null fighter ids resolved:{STATS['null_fighters_resolved']}")
    print(f"  Completed, no round stats:{STATS['completed_without_rounds']}")
    print(f"  Rounds repaired:          {STATS['rounds_repaired']}")
    print(f"  Rounds absent at source:  {STATS['rounds_source_empty']}")
    print(f"  Rounds fetch/write failed:{STATS['rounds_fetch_failed']}")
    print(f"  Errors:                   {STATS['errors']}")
    print("=" * 64)

    # A green run has to mean the database is current. This used to exit
    # non-zero only when it saw zero events, so a run that failed to read the
    # upcoming list, or half its pages, still reported success.
    reasons = run_verdict(STATS, PHASES_DONE, [n for n, _ in PHASES], crashed)
    write_report(STATS, PHASES_DONE, reasons, elapsed_min)
    if reasons:
        for r in reasons:
            print(f"FAILED: {r}")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
