"""
source_check.py — can this machine still read UFCStats? READ-ONLY.

Runs the same fetch and the same parsers weekly_refresh.py uses, against a
handful of live pages, and says whether each one still yields what the
refresh needs: an upcoming card with bouts, a completed card with a winner,
a method and per-round statistics, and a fighter profile.

IT CANNOT WRITE TO THE DATABASE, by construction rather than by promise:

  * it refuses to start if a Supabase key is present in the environment;
  * weekly_refresh builds its database client only when a key exists, so the
    module it imports holds no client (asserted below);
  * the one parser path that would look a fighter up or add one is replaced
    with a stand-in that touches nothing.

The workflow that runs it passes no secret to the job at all. About ten page
requests, at the scraper's normal rate limit.

  python source_check.py [evidence.json]

Exit 0 only when every check passed. A page that could not be fetched, a
challenge that could not be solved and a page that parsed to nothing are all
failures: "I could not look" is not "nothing is wrong".
"""

import json
import os
import sys
from datetime import datetime, timezone

_KEYS = ("SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_DB_URL")


def _refuse_if_credentialed(env=None):
    env = os.environ if env is None else env
    held = [k for k in _KEYS if env.get(k)]
    if held:
        raise SystemExit("source_check.py is read-only and will not run with database "
                         "credentials in its environment: " + ", ".join(held))


_refuse_if_credentialed()

import challenge  # noqa: E402
import weekly_refresh as wr  # noqa: E402

assert wr.supabase is None, "weekly_refresh built a database client; refusing to continue"

# Fighter ids normally come from the database. Here they are the UFCStats id
# from the fighter's own link, which is enough to tell which corner won.
wr._fighter_by_url, wr._fighter_by_name = {}, {}
wr.lazy_fetch_fighter = lambda url, name=None: wr.extract_id_from_url(url)

CHALLENGES = {"met": 0, "solved": 0}
_real_solve = challenge.solve_challenge


def _counting_solve(session, html, base=challenge.BASE):
    CHALLENGES["met"] += 1
    ok = _real_solve(session, html, base=base)
    CHALLENGES["solved"] += 1 if ok else 0
    return ok


challenge.solve_challenge = _counting_solve

CHECKS = []


def check(name, ok, detail):
    CHECKS.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"  [{'ok' if ok else 'FAIL'}] {name}: {detail}")
    return bool(ok)


def run():
    upcoming = wr.get_event_urls(upcoming=True)
    check("upcoming events list", len(upcoming) >= 1, f"{len(upcoming)} cards listed")

    completed = wr.get_event_urls(upcoming=False)
    check("completed events list", len(completed) >= 100, f"{len(completed)} cards listed")

    if upcoming:
        ev, fights = wr.parse_event(upcoming[0], is_upcoming=True)
        check("next card", bool(ev and ev.get("name") and ev.get("event_date")),
              f"{(ev or {}).get('name')} on {(ev or {}).get('event_date')}")
        check("next card lists bouts", len(fights) >= 1, f"{len(fights)} bouts")
        if fights:
            f, _ = wr.parse_fight(fights[0])
            check("upcoming bout", bool(f and f.get("fighter_a_name") and f.get("fighter_b_name")
                                        and f.get("fighter_a_id") and f.get("fighter_b_id")),
                  f"{(f or {}).get('fighter_a_name')} vs {(f or {}).get('fighter_b_name')}")

    if completed:
        ev, fights = wr.parse_event(completed[0], is_upcoming=False)
        check("latest completed card", bool(ev and ev.get("name") and ev.get("event_date")),
              f"{(ev or {}).get('name')} on {(ev or {}).get('event_date')}")
        check("completed card lists bouts", len(fights) >= 1, f"{len(fights)} bouts")
        if fights:
            f, rounds = wr.parse_fight(fights[0])
            f = f or {}
            check("result", bool(f.get("method") and f.get("end_round") and f.get("end_time")),
                  f"{f.get('fighter_a_name')} vs {f.get('fighter_b_name')}: {f.get('method')}, "
                  f"round {f.get('end_round')} at {f.get('end_time')}")
            # A draw or no contest has no winner; a method is still required above.
            check("winner", f.get("winner_id") is not None or "draw" in (f.get("method") or "").lower()
                  or "no contest" in (f.get("method") or "").lower() or "overturned" in (f.get("method") or "").lower(),
                  "winner read" if f.get("winner_id") else "no winner marked")
            complete = [r for r in rounds if r.get("a_sig_str_landed") is not None
                        and r.get("a_head_landed") is not None]
            check("round statistics", len(rounds) >= 1 and len(complete) == len(rounds)
                  and len(rounds) == f.get("end_round"),
                  f"{len(rounds)} rounds parsed for a fight that ended in round {f.get('end_round')}")
            person = wr.parse_fighter(wr.canonical_url("/fighter-details/" + str(f.get("fighter_a_id"))))
            person = person or {}
            check("fighter profile", bool(person.get("name") == f.get("fighter_a_name")
                                          and person.get("wins", 0) + person.get("losses", 0) > 0),
                  f"{person.get('name')} {person.get('wins')}-{person.get('losses')}-{person.get('draws')}")

    check("every page fetched", wr.STATS["pages_failed"] == 0,
          f"{wr.STATS['pages_fetched']} fetched, {wr.STATS['pages_failed']} failed")
    check("challenge handled", CHALLENGES["met"] == CHALLENGES["solved"],
          f"{CHALLENGES['met']} challenge page(s) met, {CHALLENGES['solved']} solved")


def main(argv):
    print("UFCStats source check (read-only, no database)")
    try:
        run()
    except Exception as e:
        check("ran to the end", False, f"{type(e).__name__}: {e}")
    failed = [c for c in CHECKS if not c["ok"]]
    evidence = {
        "ok": not failed and bool(CHECKS),
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "runner": {k: os.environ.get(k) for k in
                   ("GITHUB_ACTIONS", "RUNNER_OS", "RUNNER_ENVIRONMENT", "GITHUB_RUN_ID",
                    "GITHUB_REPOSITORY", "GITHUB_SHA", "GITHUB_EVENT_NAME")},
        "database_client": "none",
        "pages_fetched": wr.STATS["pages_fetched"],
        "pages_failed": wr.STATS["pages_failed"],
        "challenges": dict(CHALLENGES),
        "checks": CHECKS,
    }
    if len(argv) > 1:
        with open(argv[1], "w", encoding="utf-8") as fh:
            json.dump(evidence, fh, indent=2)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        lines = ["## UFCStats source check: " + ("passed" if evidence["ok"] else "FAILED"), "",
                 "Read-only. No database client, no secret in this job.", "",
                 "| check | result | detail |", "|---|---|---|"]
        lines += [f"| {c['check']} | {'ok' if c['ok'] else '**FAIL**'} | {c['detail']} |" for c in CHECKS]
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    print(f"\n{len(CHECKS) - len(failed)} of {len(CHECKS)} checks passed")
    return 0 if evidence["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
