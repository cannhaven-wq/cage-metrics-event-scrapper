"""Links on UFCStats pages, in the one form the database is keyed on.

Shared by weekly_refresh.py and events_scraper.py so the two cannot disagree
about what a fighter's, bout's or event's stored URL looks like.
"""
import re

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
