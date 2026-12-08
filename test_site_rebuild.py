"""The December 2026 UFCStats rebuild, and what a run is allowed to call success.

    python -m unittest test_site_rebuild -v

UFCStats changed four things at once and the weekly refresh read none of them:
the challenge page states its difficulty differently, http redirects to https,
every link is relative, and a "Round N" heading moved into its own <tbody>.
Each run then saw zero events and exited non-zero, which is what Railway
reported as a crash.

The markup below is cut from pages fetched on 2026-12-08, beside the layout
the parsers were written for, so both keep working.

No network and no database, same arrangement as test_promotion.py.
"""
from __future__ import annotations

import os
import subprocess
import sys
import types
import unittest

from bs4 import BeautifulSoup

os.environ.setdefault("SUPABASE_URL", "http://test.invalid")
os.environ.setdefault("SUPABASE_SECRET_KEY", "test")

import challenge
import test_promotion

NEW_CHALLENGE = '''<p>Checking your browser…</p><script>
var nonce="2d66ccb88826fe50",
    target="00";
var n=0;
while(sha256(nonce+':'+n).slice(0,target.length)!==target){n++;}
xhr.open('POST',"/__c",true);</script>'''

OLD_CHALLENGE = '''<p>Checking your browser…</p><script>
var nonce="2d66ccb88826fe50", target = new Array(2 + 1).join('0');
xhr.open('POST',"/__c",true);</script>'''

NEW_EVENT = '''<span class="b-content__title-highlight">UFC Fight Night: Adesanya vs. Kopylov</span>
<ul><li class="b-list__box-list-item"><i>Date:</i> December 05, 2026</li>
<li class="b-list__box-list-item"><i>Location:</i> Riyadh, Riyadh, Saudi Arabia</li></ul>
<table><thead><tr class="b-fight-details__table-row"><th>W/L</th></tr></thead><tbody>
<tr class="b-fight-details__table-row b-fight-details__table-row__hover row-clickable" data-href="/fight-details/87d213d3fe0bfe05">
<td><a class="b-flag" href="/fight-details/87d213d3fe0bfe05">Win</a></td></tr>
<tr class="b-fight-details__table-row b-fight-details__table-row__hover row-clickable" data-href="/fight-details/31241b65fa0fe5a4">
<td><a class="b-flag" href="/fight-details/31241b65fa0fe5a4">Win</a></td></tr>
</tbody></table>'''

OLD_EVENT = NEW_EVENT.replace('data-href="/fight-details/', 'data-link="http://www.ufcstats.com/fight-details/')

PLACEHOLDER_EVENT = '''<span class="b-content__title-highlight">Untitled event</span>
<p>No fights listed for this event.</p>'''

EVENT_LIST = '''<table>
<tr class="b-statistics__table-row"><td><a class="b-link b-link_style_black" href="/event-details/fa2fca260beeb9c0">UFC 335</a></td></tr>
<tr class="b-statistics__table-row"><td><a class="b-link b-link_style_black" href="https://www.ufcstats.com:443/event-details/6bbb8dc6e128779e">UFC FN</a></td></tr>
</table>'''


def _cell(a, b):
    return ('<td class="b-fight-details__table-col"><p class="b-fight-details__table-text">'
            f'{a}</p><p class="b-fight-details__table-text">{b}</p></td>')


def _totals_row(sig_a, sig_b):
    return ('<tr class="b-fight-details__table-row">' + _cell("A", "B") + _cell(0, 1)
            + _cell(sig_a, sig_b) + _cell("67%", "35%") + _cell("20 of 30", "9 of 22")
            + _cell("0 of 0", "2 of 3") + _cell("0%", "66%") + _cell(0, 1) + _cell(0, 0)
            + _cell("0:00", "1:07") + "</tr>")


_TOTALS_HEAD = ('<thead class="b-fight-details__table-head_rnd"><tr class="b-fight-details__table-row">'
                + "".join(f'<th class="b-fight-details__table-col">{h}</th>' for h in
                          ("Fighter", "KD", "Sig. str.", "Sig. str. %", "Total str.", "Td %", "Td %",
                           "Sub. att", "Rev.", "Ctrl")) + "</tr></thead>")

# Since the rebuild: each "Round N" heading is a <tbody> of its own.
NEW_ROUNDS = ('<table class="b-fight-details__table js-fight-table">' + _TOTALS_HEAD
              + '<tbody class="b-fight-details__table-row_type_head"><tr><th class="b-fight-details__table-col" colspan="10">Round 1</th></tr></tbody>'
              + "<tbody>" + _totals_row("19 of 28", "7 of 20") + "</tbody>"
              + '<tbody class="b-fight-details__table-row_type_head"><tr><th class="b-fight-details__table-col" colspan="10">Round 2</th></tr></tbody>'
              + "<tbody>" + _totals_row("18 of 32", "15 of 31") + "</tbody></table>")

# Before: one <tbody>, with each heading a <thead> inside it.
OLD_ROUNDS = ('<table class="b-fight-details__table js-fight-table">' + _TOTALS_HEAD + "<tbody>"
              + '<thead class="b-fight-details__table-row b-fight-details__table-row_type_head"><tr><th colspan="10">Round 1</th></tr></thead>'
              + _totals_row("19 of 28", "7 of 20")
              + '<thead class="b-fight-details__table-row b-fight-details__table-row_type_head"><tr><th colspan="10">Round 2</th></tr></thead>'
              + _totals_row("18 of 32", "15 of 31") + "</tbody></table>")


class Challenge(unittest.TestCase):

    def test_reads_the_new_literal_target(self):
        self.assertEqual(challenge.challenge_difficulty(NEW_CHALLENGE), 2)

    def test_still_reads_the_original_form(self):
        self.assertEqual(challenge.challenge_difficulty(OLD_CHALLENGE), 2)

    def test_unknown_form_is_refused_not_guessed(self):
        self.assertIsNone(challenge.challenge_difficulty('var nonce="ab12", target=makeTarget();'))
        self.assertFalse(challenge.solve_challenge(None, 'var nonce="ab12", target=makeTarget();'))

    def test_absurd_difficulty_is_refused(self):
        html = 'var nonce="ab12", target="' + "0" * (challenge.MAX_DIFFICULTY + 1) + '";'
        self.assertFalse(challenge.solve_challenge(None, html))

    def test_solution_is_posted_to_the_origin_that_served_the_challenge(self):
        posts = []

        class Session:
            def __init__(self):
                self.gets = 0

            def get(self, url, timeout=None):
                self.gets += 1
                # http:// is redirected, so the response's own URL is https.
                body = NEW_CHALLENGE if self.gets == 1 else "<html>real page</html>"
                return types.SimpleNamespace(text=body, status_code=200,
                                             url="https://www.ufcstats.com:443/statistics/events/upcoming")

            def post(self, url, data=None, headers=None, timeout=None):
                posts.append((url, data))
                return types.SimpleNamespace(status_code=204)

        r = challenge.get(Session(), "http://www.ufcstats.com/statistics/events/upcoming")
        self.assertEqual(r.text, "<html>real page</html>")
        self.assertEqual(len(posts), 1)
        url, data = posts[0]
        self.assertTrue(url.startswith("https://"), f"a redirected POST becomes a GET: {url}")
        import hashlib
        digest = hashlib.sha256(f"{data['nonce']}:{data['n']}".encode()).hexdigest()
        self.assertTrue(digest.startswith("00"))


class Parsing(unittest.TestCase):

    def setUp(self):
        self.rec = test_promotion.Recorder()
        self.wr = test_promotion.load("weekly_refresh", self.rec)
        self.wr.time.sleep = lambda *_a: None

    def serve(self, html):
        self.wr.get_soup = lambda _url: BeautifulSoup(html, "html.parser")

    def test_links_are_stored_in_the_form_the_database_is_keyed_on(self):
        c = self.wr.canonical_url
        want = "http://www.ufcstats.com/fighter-details/9d83f6da776ff7d6"
        for href in ("/fighter-details/9d83f6da776ff7d6",
                     "http://www.ufcstats.com/fighter-details/9d83f6da776ff7d6",
                     "https://www.ufcstats.com/fighter-details/9d83f6da776ff7d6",
                     "https://www.ufcstats.com:443/fighter-details/9d83f6da776ff7d6",
                     "http://ufcstats.com/fighter-details/9d83f6da776ff7d6"):
            with self.subTest(href=href):
                self.assertEqual(c(href), want)
        self.assertIsNone(c(None))
        self.assertEqual(c("https://example.com/x"), "https://example.com/x")
        self.assertEqual(self.wr.fetch_url(want), "https://www.ufcstats.com/fighter-details/9d83f6da776ff7d6")

    def test_event_list_links(self):
        self.serve(EVENT_LIST)
        self.assertEqual(self.wr.get_event_urls(upcoming=True),
                         ["http://www.ufcstats.com/event-details/fa2fca260beeb9c0",
                          "http://www.ufcstats.com/event-details/6bbb8dc6e128779e"])

    def test_event_page_bouts_new_and_old_layout(self):
        want = ["http://www.ufcstats.com/fight-details/87d213d3fe0bfe05",
                "http://www.ufcstats.com/fight-details/31241b65fa0fe5a4"]
        for label, html in (("rebuilt", NEW_EVENT), ("original", OLD_EVENT)):
            with self.subTest(layout=label):
                self.serve(html)
                event, fights = self.wr.parse_event("http://www.ufcstats.com/event-details/a1bf037613180253")
                self.assertEqual(fights, want)
                self.assertEqual(event["name"], "UFC Fight Night: Adesanya vs. Kopylov")
                self.assertEqual(event["event_date"], "2026-12-05")
                self.assertEqual(event["ufc_event_id"], "a1bf037613180253")

    def test_placeholder_event_page_is_a_failed_read(self):
        self.serve(PLACEHOLDER_EVENT)
        event, fights = self.wr.parse_event("http://www.ufcstats.com/event-details/doesnotexist")
        self.assertIsNone(event)
        self.assertEqual(fights, [])
        self.assertEqual(self.wr.STATS["errors"], 1)
        self.assertEqual(self.rec.calls, [], "a placeholder page must write nothing")

    def test_round_stats_new_and_old_layout(self):
        for label, html in (("rebuilt", NEW_ROUNDS), ("original", OLD_ROUNDS)):
            with self.subTest(layout=label):
                rounds = self.wr.parse_round_stats(BeautifulSoup(html, "html.parser"), 11, 22)
                self.assertEqual([r["round_number"] for r in rounds], [1, 2])
                self.assertEqual((rounds[0]["a_sig_str_landed"], rounds[0]["a_sig_str_attempted"]), (19, 28))
                self.assertEqual((rounds[1]["b_sig_str_landed"], rounds[1]["b_sig_str_attempted"]), (15, 31))
                self.assertEqual(rounds[1]["b_ctrl_seconds"], 67)
                self.assertEqual(rounds[0]["b_td_landed"], 2)
                self.assertEqual((rounds[0]["fighter_a_id"], rounds[0]["fighter_b_id"]), (11, 22))

    def test_a_refresh_never_erases_a_field_it_could_not_read(self):
        self.wr.upsert_fighter({"name": "Roman Kopylov", "ufc_url": "http://www.ufcstats.com/fighter-details/x",
                                "wins": 17, "division": None, "last_fight_date": None,
                                "nickname": None, "stance": None})
        payload = [p for t, op, p in self.rec.calls if t == "fighters" and op == "upsert"][0]
        for gone in ("division", "last_fight_date", "nickname"):
            self.assertNotIn(gone, payload)
        self.assertEqual(payload["wins"], 17)
        self.assertIn("stance", payload)
        self.wr.upsert_fighter({"name": "X", "ufc_url": "u", "division": "Middleweight"})
        payload = [p for t, op, p in self.rec.calls if t == "fighters" and op == "upsert"][1]
        self.assertEqual(payload["division"], "Middleweight")


class Verdict(unittest.TestCase):
    """What may exit green."""

    NAMES = ["upcoming_events", "recent_completed_events", "resolve_null_fighters",
             "refresh_recent_fighters", "repair_missing_rounds"]
    GOOD = {"upcoming_events_listed": 6, "events_seen": 8, "fights_upserted": 90,
            "errors": 0, "pages_failed": 0, "rounds_fetch_failed": 0}

    def setUp(self):
        self.wr = test_promotion.load("weekly_refresh", test_promotion.Recorder())

    def verdict(self, done=None, crashed=None, **changes):
        return self.wr.run_verdict({**self.GOOD, **changes},
                                   self.NAMES if done is None else done, self.NAMES, crashed)

    def test_the_phase_list_is_the_one_main_runs(self):
        self.assertEqual([n for n, _ in self.wr.PHASES], self.NAMES)

    def test_a_clean_complete_run_passes(self):
        self.assertEqual(self.verdict(), [])

    def test_fights_absent_at_source_do_not_fail_a_run(self):
        self.assertEqual(self.verdict(rounds_source_empty=21, completed_without_rounds=2), [])

    def test_empty_scrape_fails(self):
        self.assertTrue(self.verdict(upcoming_events_listed=0))
        self.assertTrue(self.verdict(events_seen=0, fights_upserted=0))
        self.assertTrue(self.verdict(fights_upserted=0))

    def test_any_error_fails(self):
        self.assertTrue(self.verdict(errors=1, pages_failed=1))
        self.assertTrue(self.verdict(rounds_fetch_failed=1))

    def test_an_unfinished_run_fails_and_names_what_is_missing(self):
        reasons = self.verdict(done=self.NAMES[:2])
        self.assertEqual(len(reasons), 1)
        self.assertIn("repair_missing_rounds", reasons[0])
        self.assertTrue(self.verdict(crashed="RuntimeError: boom"))

    def test_main_stops_non_zero_when_a_phase_raises_and_still_reports(self):
        wr = self.wr
        wr._load_fighter_cache = lambda: None

        def boom():
            raise RuntimeError("database went away")
        wr.PHASES = [("upcoming_events", lambda: wr.STATS.update(upcoming_events_listed=6, events_seen=6,
                                                                 fights_upserted=70)),
                     ("recent_completed_events", boom),
                     ("resolve_null_fighters", lambda: self.fail("ran a phase after a crash"))]
        out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_test_report.json")
        os.environ["REFRESH_JSON_OUT"] = out
        try:
            with self.assertRaises(SystemExit) as ctx:
                wr.main()
            self.assertEqual(ctx.exception.code, 1)
            import json
            report = json.load(open(out))
            self.assertFalse(report["ok"])
            self.assertEqual(report["phases_completed"], ["upcoming_events"])
            self.assertEqual(report["stats"]["fights_upserted"], 70)
        finally:
            os.environ.pop("REFRESH_JSON_OUT", None)
            if os.path.exists(out):
                os.remove(out)


class EventsScraperReadsTheRebuiltSiteToo(unittest.TestCase):
    """events_scraper.py is the repo's default start command (nixpacks.toml),
    so whichever script a deployment runs must read the same pages."""

    def setUp(self):
        self.es = test_promotion.load("events_scraper", test_promotion.Recorder())
        self.es.time.sleep = lambda *_a: None

    def serve(self, html):
        self.es.get_soup = lambda _url: BeautifulSoup(html, "html.parser")

    def test_event_list_and_bouts(self):
        self.serve(EVENT_LIST)
        self.assertEqual(self.es.get_event_urls(upcoming=True),
                         ["http://www.ufcstats.com/event-details/fa2fca260beeb9c0",
                          "http://www.ufcstats.com/event-details/6bbb8dc6e128779e"])
        for html in (NEW_EVENT, OLD_EVENT):
            self.serve(html)
            _event, fights = self.es.parse_event("http://www.ufcstats.com/event-details/a1bf037613180253")
            self.assertEqual(fights, ["http://www.ufcstats.com/fight-details/87d213d3fe0bfe05",
                                      "http://www.ufcstats.com/fight-details/31241b65fa0fe5a4"])
        self.serve(PLACEHOLDER_EVENT)
        self.assertEqual(self.es.parse_event("http://www.ufcstats.com/event-details/nope"), (None, []))

    def test_round_stats_new_and_old_layout(self):
        for html in (NEW_ROUNDS, OLD_ROUNDS):
            rounds = self.es.parse_round_stats(BeautifulSoup(html, "html.parser"), 11, 22)
            self.assertEqual([r["round_number"] for r in rounds], [1, 2])
            self.assertEqual(rounds[1]["b_ctrl_seconds"], 67)

    def test_a_run_that_read_nothing_does_not_finish_green(self):
        self.es.get_event_urls = lambda upcoming=False: []
        with self.assertRaises(SystemExit):
            self.es.main()


class SourceCheckIsReadOnly(unittest.TestCase):

    HERE = os.path.dirname(os.path.abspath(__file__))

    def test_refuses_to_start_with_a_database_key(self):
        for key in ("SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_DB_URL"):
            with self.subTest(key=key):
                env = {k: v for k, v in os.environ.items() if not k.startswith("SUPABASE_")}
                env[key] = "anything"
                p = subprocess.run([sys.executable, "source_check.py"], cwd=self.HERE, env=env,
                                   capture_output=True, text=True, timeout=60)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("read-only", p.stderr)
                self.assertNotIn("Fetching", p.stdout, "it must refuse before any request")

    def test_without_credentials_the_scraper_module_holds_no_client(self):
        code = ("import os, sys\n"
                "[os.environ.pop(k) for k in list(os.environ) if k.startswith('SUPABASE_')]\n"
                "import weekly_refresh as wr\n"
                "assert wr.supabase is None\n"
                "try:\n    wr.main()\nexcept SystemExit as e:\n    assert 'Missing SUPABASE' in str(e); print('refused')\n")
        p = subprocess.run([sys.executable, "-c", code], cwd=self.HERE, capture_output=True,
                           text=True, timeout=60)
        self.assertEqual(p.stdout.strip(), "refused", p.stderr)

    def test_the_check_names_no_write_operation(self):
        src = open(os.path.join(self.HERE, "source_check.py"), encoding="utf-8").read()
        for word in (".upsert(", ".insert(", ".update(", ".delete(", "create_client"):
            self.assertNotIn(word, src)


if __name__ == "__main__":
    unittest.main()
