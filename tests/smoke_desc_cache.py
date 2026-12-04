# -*- coding: utf-8 -*-
"""
Facebook and Mercari remember a listing's description (2026-12-02).

A listing whose BODY filtered it out is never saved, so known_links cannot skip
it, and before this every scan bought its item page again: every five minutes,
~170KB and ~4s on Facebook through the metered residential proxy, ~232KB on
Mercari. OfferUp has had the same cache since 2026-11-23 (smoke_ou_description).

Offline: committed fixtures, fake fetchers, a time shim that records pauses
instead of sleeping, and the database is a tripwire.
"""
import io
import json
import os
import re
import sys
import threading
import time as _real_time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Suite, bootstrap, fixture_glob

bootstrap()
os.environ['FB_TERM_DELAY_SEC'] = '0'
os.environ['FB_LEAN_FETCH'] = '1'
os.environ['FB_BROWSERLESS'] = '1'
os.environ['FB_PROXY_URL'] = ''               # no proxy rotation
os.environ['MERCARI_FETCH_ITEM_POSTED'] = '0'  # no posted-date request per row
os.environ['MAX_LISTING_AGE_DAYS'] = '3650'
os.environ.pop('DESCRIPTION_CACHE_TTL_SEC', None)
import scraper_multi_user as S

t = Suite('description-cache')

# The local .env database is PRODUCTION: count any attempt to reach it.
DB_CALLS = []


def _db_tripwire(*a, **k):
    DB_CALLS.append(1)
    raise RuntimeError('test: the database was touched')


S.get_db_connection = _db_tripwire

FB = {}
for _p in fixture_glob('fb_item_*.html'):
    FB[os.path.basename(_p)[len('fb_item_'):-len('.html')]] = io.open(_p, encoding='utf-8').read()
_mc = fixture_glob('mc_item_*.html')
if len(FB) < 2 or not _mc:
    t.skip('need two fb_item_*.html fixtures and one mc_item_*.html')
A_ID, B_ID = sorted(FB)[:2]
MC_HTML = io.open(_mc[0], encoding='utf-8').read()
MC_ID = re.search(r'"ItemDetail:(m\d+)"', MC_HTML).group(1)

CON = []


def con(uid, msg, kind='info'):
    CON.append((kind, msg))


def reds():
    # The region lookup is stubbed out, which has its own (expected) red line.
    return [m for k, m in CON if k == 'error' and 'Could not map' not in m]


def note(platform):
    lines = [m for k, m in CON if m.startswith('%s complete' % platform)]
    return lines[0] if lines else ''


def word_only_in(body, *others):
    """A word the include matcher finds in `body` and in none of `others`."""
    for w in re.findall(r'[a-z]{5,}', (body or '').lower()):
        if (S._include_matches(body.lower(), w)
                and not any(S._include_matches(o.lower(), w) for o in others)):
            return w
    return None


class TimeShim(object):
    """The scraper's `time`, except that sleep is recorded, not slept."""

    def __init__(self):
        self.sleeps = []

    def sleep(self, s):
        self.sleeps.append(s)

    def __getattr__(self, name):
        return getattr(_real_time, name)


# =============================================================================
t.section('1. The cache itself: per platform, expiring, bounded, thread-safe')
S._DESC_CACHE.clear()
t.eq(S._desc_cache_get('facebook', '1'), None, 'empty -> None')
S._desc_cache_put('facebook', '1', 'a body')
t.eq(S._desc_cache_get('facebook', '1'), 'a body', 'a stored body comes back')
t.eq(S._desc_cache_get('facebook', 1), 'a body', 'ids compare as strings')
t.eq(S._desc_cache_get('mercari', '1'), None, 'keyed per platform: the same id on Mercari is a miss')
S._desc_cache_put('mercari', 'm2', None)
t.eq(S._desc_cache_get('mercari', 'm2'), '',
     "a blank body is stored as '' (an answer), distinct from None (nothing stored)")
S._desc_cache_put('facebook', None, 'x')
S._desc_cache_put('facebook', '', 'x')
t.eq(len(S._DESC_CACHE), 2, 'no item id -> nothing stored')
t.eq(S._desc_cache_get('facebook', None), None, 'no item id -> None')

t.eq(S._desc_cache_ttl(), 21600.0, "default TTL: 6 hours, OfferUp's")
now = _real_time.time()
S._DESC_CACHE[('facebook', 'old')] = (now - 21601, 'stale')
S._DESC_CACHE[('facebook', 'young')] = (now - 21500, 'fresh')
t.eq(S._desc_cache_get('facebook', 'old'), None, 'older than 6h -> miss')
t.ok(('facebook', 'old') not in S._DESC_CACHE, '...and it is dropped')
t.eq(S._desc_cache_get('facebook', 'young'), 'fresh', 'younger than 6h -> hit')
os.environ['DESCRIPTION_CACHE_TTL_SEC'] = '60'
S._DESC_CACHE[('facebook', 'ttl')] = (now - 61, 'x')
t.eq(S._desc_cache_get('facebook', 'ttl'), None, 'DESCRIPTION_CACHE_TTL_SEC=60: 61s old -> miss')
S._DESC_CACHE[('facebook', 'ttl')] = (now - 50, 'x')
t.eq(S._desc_cache_get('facebook', 'ttl'), 'x', '...50s old -> hit')
os.environ['DESCRIPTION_CACHE_TTL_SEC'] = 'soon'
t.eq(S._desc_cache_ttl(), 21600.0, 'unreadable TTL -> the default')
os.environ['DESCRIPTION_CACHE_TTL_SEC'] = '0'
S._desc_cache_put('facebook', 'off', 'x')
t.ok(('facebook', 'off') not in S._DESC_CACHE, 'TTL 0 = off: nothing stored')
t.eq(S._desc_cache_get('facebook', 'young'), None, 'TTL 0 = off: nothing served, even a fresh entry')
os.environ.pop('DESCRIPTION_CACHE_TTL_SEC')

_orig_max = S._DESC_CACHE_MAX
S._DESC_CACHE_MAX = 10
S._DESC_CACHE.clear()
for i in range(10):
    S._DESC_CACHE[('facebook', 'k%d' % i)] = (now - 100 + i, 'b%d' % i)
S._desc_cache_put('facebook', 'new', 'n')
t.eq(len(S._DESC_CACHE), 9, 'over the cap (10): trimmed to 90%')
t.ok(('facebook', 'k0') not in S._DESC_CACHE and ('facebook', 'k1') not in S._DESC_CACHE
     and ('facebook', 'k2') in S._DESC_CACHE, '...oldest first')
t.eq(S._desc_cache_get('facebook', 'new'), 'n', '...and the new entry is kept')
S._DESC_CACHE.clear()
for i in range(10):
    S._DESC_CACHE[('facebook', 'k%d' % i)] = ((now - 30000) if i % 2 else (now - 100 + i), 'b')
S._desc_cache_put('facebook', 'new', 'n')
t.eq(len(S._DESC_CACHE), 6, 'over the cap: the 5 expired entries go first, nothing fresh is lost')
t.ok(all(('facebook', 'k%d' % i) in S._DESC_CACHE for i in range(0, 10, 2)),
     '...every fresh entry kept')

S._DESC_CACHE.clear()
S._DESC_CACHE_MAX = 200
_errs = []


def _hammer(n):
    try:
        for i in range(3000):
            S._desc_cache_put('facebook', '%d-%d' % (n, i), 'b')
            S._desc_cache_get('facebook', '%d-%d' % (n, i // 2))
    except Exception as e:                       # pragma: no cover
        _errs.append(e)


_threads = [threading.Thread(target=_hammer, args=(n,)) for n in range(4)]
for _th in _threads:
    _th.start()
for _th in _threads:
    _th.join(60)
t.eq(_errs, [], '4 threads x 3000 puts and gets: no error')
t.ok(len(S._DESC_CACHE) <= 200, '...and the cap held (%d entries)' % len(S._DESC_CACHE))
S._DESC_CACHE_MAX = _orig_max
S._DESC_CACHE.clear()

# =============================================================================
t.section("2. Which pages are answers: the listing's own record, blank or not")


def blank_variant(html):
    """The page with this listing's redacted_description set to null."""
    m = re.search(re.escape(S._FB_DESC_KEY) + r'\s*:\s*', html)
    _, end = json.JSONDecoder().raw_decode(html, m.end())
    return html[:m.end()] + 'null' + html[end:]


BODY = {}
for _iid in (A_ID, B_ID):
    _found, BODY[_iid] = S._fb_item_body(FB[_iid], _iid)
    t.ok(_found and BODY[_iid], 'Facebook %s: (True, body)' % _iid)
    t.eq(S._fb_description_from_item_html(FB[_iid], _iid), BODY[_iid],
         '...and the old helper still returns the same body')
A_BLANK = blank_variant(FB[A_ID])
t.eq(S._fb_item_body(A_BLANK, A_ID), (True, None),
     "Facebook, the listing's record with redacted_description null: (True, None) = blank, an answer")
t.eq(S._fb_description_from_item_html(A_BLANK, A_ID), None, '...the old helper says None, as before')
t.eq(S._fb_item_body(FB[A_ID], '9999999999999'), (False, None), "another listing's page: no answer")
t.eq(S._fb_item_body(FB[A_ID].replace(S._FB_DESC_KEY, '"moved_description"'), A_ID), (False, None),
     'description key gone (a layout change): no answer, NOT a blank body')
t.eq(S._fb_item_body('', A_ID), (False, None), 'empty page: no answer')

_found, MC_BODY = S._mercari_item_body(MC_HTML, MC_ID)
t.ok(_found and MC_BODY, 'Mercari %s: (True, body)' % MC_ID)


def mc_page(item_id, desc):
    state = {'props': {'pageProps': {'serverState': {
        'ItemDetail:%s' % item_id: {'description': desc}}}}}
    return ('<html><script id="__NEXT_DATA__" type="application/json">%s</script></html>'
            % json.dumps(state))


t.eq(S._mercari_item_body(mc_page('m1', ''), 'm1'), (True, None),
     "Mercari, the item's record with an empty body: (True, None)")
t.eq(S._mercari_item_body(mc_page('m2', 'x'), 'm1'), (False, None),
     'Mercari, redirected to another item: no answer')
t.eq(S._mercari_item_body(MC_HTML, 'm00000000000'), (False, None),
     'Mercari fixture under the wrong id: no answer')

# =============================================================================
t.section('3. A read is stored only when it is an answer')


class PageSession(object):
    def __init__(self, page=None, exc=None):
        self.page, self.exc = page, exc

    def fetch(self, url):
        if self.exc:
            raise self.exc
        return self.page

    def close(self):
        pass


NOT_STORED = 'NOT STORED'


def fb_read(page=None, exc=None, iid=A_ID):
    S._DESC_CACHE.clear()
    del CON[:]
    out = S._fb_fetch_description(PageSession(page, exc), S._fb_item_url(iid), con, 'u', True)
    return out, S._DESC_CACHE.get(('facebook', iid), (None, NOT_STORED))[1]


os.environ['FB_BROWSERLESS'] = '0'      # straight to the session for these
t.eq(fb_read(FB[A_ID]), (BODY[A_ID], BODY[A_ID]), 'Facebook body: returned and stored')
t.eq(fb_read(A_BLANK), (None, ''), "Facebook blank: None as before, stored as ''")
t.ok(any('seller left it blank' in m for k, m in CON), '...and logged as a blank body')
t.eq(fb_read('<html>blocked</html>'), (None, NOT_STORED), 'Facebook wall: NOT stored (retried next scan)')
t.eq(fb_read(FB[A_ID].replace(S._FB_DESC_KEY, '"moved_description"')), (None, NOT_STORED),
     "a page without the listing's record: NOT stored")
t.ok(any('did not carry its details' in m for k, m in CON)
     and not any('seller left it blank' in m for k, m in CON),
     '...and logged as that, not as a blank body')
t.eq(fb_read(exc=S._NoBrowserMemory('171 MB free of 512 MB')), (None, NOT_STORED),
     'no memory for the browser: NOT stored')
t.eq(fb_read(exc=RuntimeError('connection reset')), (None, NOT_STORED), 'fetch error: NOT stored')
os.environ['FB_BROWSERLESS'] = '1'


def mc_read(page, iid=MC_ID):
    S._DESC_CACHE.clear()
    del CON[:]
    out = S._mercari_fetch_description(
        PageSession(page), 'https://www.mercari.com/us/item/%s/' % iid, con, 'u', True)
    return out, S._DESC_CACHE.get(('mercari', iid), (None, NOT_STORED))[1]


t.eq(mc_read(MC_HTML), (MC_BODY, MC_BODY), 'Mercari body: returned and stored')
t.eq(mc_read(mc_page('m1', ''), 'm1'), (None, ''), "Mercari blank: None as before, stored as ''")
t.eq(mc_read('<html><title>Just a moment...</title></html>'), (None, NOT_STORED),
     'Cloudflare challenge: NOT stored')
t.eq(mc_read(''), (None, NOT_STORED), 'HTTP error (empty page): NOT stored')
t.eq(mc_read(mc_page('m2', 'x'), 'm1'), (None, NOT_STORED), 'redirected to another item: NOT stored')
t.ok(any('did not carry its details' in m for k, m in CON), '...and logged as that')
S._DESC_CACHE.clear()

# =============================================================================
t.section('4. Facebook end to end: the next scan buys no item page')

SEARCH = '<html>' + (S._FB_JSON_TITLE_KEY + ':x') * 400 + '</html>'
MODE = {}            # listing id -> 'ok' (default) | 'blank' | 'fail'
REQ = []             # item pages requested browser-free
SESSION_REQ = []     # item pages that fell back to the (walled) browser


def fake_browserless(url, label='', log_callback=None, user_id=None, debug=False):
    m = re.search(r'/marketplace/item/(\d+)/', url)
    if not m:
        return SEARCH, True
    iid = m.group(1)
    REQ.append(iid)
    mode = MODE.get(iid, 'ok')
    if mode == 'fail':
        return '', False
    return (blank_variant(FB[iid]) if mode == 'blank' else FB[iid]), True


class WalledSession(object):
    def __init__(self, *a, **k):
        pass

    def fetch(self, url):
        SESSION_REQ.append(url)
        return '<html>blocked</html>'

    def rotate(self, p):
        pass

    def close(self):
        pass


def fb_item(iid, title):
    return {'title': title, 'price': 50.0,
            'link': 'https://www.facebook.com/marketplace/item/%s/?ref=search' % iid,
            'image_url': 'http://img/%s.jpg' % iid, 'city': None, 'creation_time': None}


ITEMS = [fb_item(A_ID, 'Nintendo item listing'), fb_item(B_ID, 'Nintendo second listing')]
A_LINK, B_LINK = ITEMS[0]['link'], ITEMS[1]['link']
FB_DELAY = 7.0
os.environ['FB_ITEM_DELAY_SEC'] = str(FB_DELAY)


def fb_scan(cfg, known=(), user='fb-user'):
    """One real scrape_facebook_for_user. Returns (saved links, item-page pauses)."""
    del REQ[:]
    del SESSION_REQ[:]
    del CON[:]
    shim = TimeShim()
    o = dict(bl=S._fb_browserless_fetch, ai=S.check_image_with_ai, act=S.is_user_active,
             zip=S._zip_to_latlon, reg=S.fb_region_for_zip, col=S._fb_collect_from_json,
             sess=S._FbLeanSession, full=S._fb_fetch_with_playwright, time=S.time)
    S._fb_browserless_fetch = fake_browserless
    S.check_image_with_ai = lambda *a, **k: True
    S.is_user_active = lambda *a, **k: True
    S._zip_to_latlon = lambda *a, **k: None
    S.fb_region_for_zip = lambda *a, **k: None
    S._fb_collect_from_json = lambda h: list(ITEMS) if h == SEARCH else []
    S._FbLeanSession = WalledSession
    S._fb_fetch_with_playwright = lambda *a, **k: ''
    S.time = shim
    try:
        res = S.scrape_facebook_for_user(
            user, '95212', 25, {'nintendo': cfg}, [], False, 'balanced', debug=True,
            log_callback=con, known_links=set(known), scan_description=True)
    finally:
        S._fb_browserless_fetch, S.check_image_with_ai = o['bl'], o['ai']
        S.is_user_active, S._zip_to_latlon = o['act'], o['zip']
        S.fb_region_for_zip, S._fb_collect_from_json = o['reg'], o['col']
        S._FbLeanSession, S._fb_fetch_with_playwright = o['sess'], o['full']
        S.time = o['time']
    return [x['link'] for x in res], [s for s in shim.sleeps if s == FB_DELAY]


TITLES = [i['title'] for i in ITEMS]
WORD_A = word_only_in(BODY[A_ID], BODY[B_ID], *TITLES)
WORD_B = word_only_in(BODY[B_ID], BODY[A_ID], *TITLES)
t.ok(WORD_A and WORD_B, "a word only in A's body (%r) and one only in B's (%r)" % (WORD_A, WORD_B))
print("  include words: %r (A's body), %r (B's body)" % (WORD_A, WORD_B))
CFG_A = {'min': None, 'max': None, 'exclusions': [], 'includes': [WORD_A]}
CFG_B = dict(CFG_A, includes=[WORD_B])
DESC_NOTE = '(descriptions: %d read, 1 reused from earlier scans, 1 filtered out on body keywords)'

S._DESC_CACHE.clear()
got, pauses = fb_scan(CFG_A)
t.eq(got, [A_LINK], 'scan 1: A kept (its body has %r), B dropped on its body' % WORD_A)
t.eq(sorted(REQ), sorted([A_ID, B_ID]), 'scan 1: both item pages bought')
t.eq(len(pauses), 1, 'scan 1: one pause, between the two requests')
t.ok('(descriptions: 2 read, 1 filtered out on body keywords)' in note('Facebook'),
     'scan 1 note: %s' % note('Facebook'))

# A was saved, so known_links skips it. B was not, and is met again.
got, pauses = fb_scan(CFG_A, known=[A_LINK])
t.eq(got, [], 'scan 2: B still dropped on its body')
t.eq(REQ, [], 'scan 2: ZERO item pages bought (before: one per scan, every scan)')
t.eq(SESSION_REQ, [], 'scan 2: no browser either')
t.eq(pauses, [], 'scan 2: no pause for a remembered body')
t.ok(DESC_NOTE % 0 in note('Facebook'), 'scan 2 note: %s' % note('Facebook'))
t.eq(reds(), [], 'scan 2: no red line')

got, pauses = fb_scan(CFG_B, known=[A_LINK])
t.eq(got, [B_LINK], "scan 3, keywords changed to %r: B KEPT on its remembered body" % WORD_B)
t.eq(REQ, [], 'scan 3: still no request (the text is stored, never the verdict)')

got, pauses = fb_scan(CFG_A, user='other-user')
t.eq(got, [A_LINK], 'another user meeting both listings: same verdict')
t.eq(REQ, [], '...with no request (one read serves every user)')

S._DESC_CACHE.pop(('facebook', B_ID))
got, pauses = fb_scan(CFG_A)
t.eq(REQ, [B_ID], 'one remembered, one new: only the new one is requested')
t.eq(pauses, [], '...and not delayed: only requests count toward the spacing')

for _k in list(S._DESC_CACHE):
    S._DESC_CACHE[_k] = (S._DESC_CACHE[_k][0] - 21601, S._DESC_CACHE[_k][1])
got, pauses = fb_scan(CFG_A, known=[A_LINK])
t.eq(REQ, [B_ID], 'after 6 hours B is read again (a seller edit shows within one TTL)')

S._DESC_CACHE.clear()
MODE[B_ID] = 'fail'
got, pauses = fb_scan(CFG_A, known=[A_LINK])
t.eq((REQ, len(SESSION_REQ)), ([B_ID], 1), 'walled item page: browser-free, then the browser, both walled')
t.ok(('facebook', B_ID) not in S._DESC_CACHE, 'walled: NOT remembered')
t.ok(any('descriptions unavailable this scan' in m for m in reds()),
     'walled: the red "descriptions unavailable" line, as before')
got, pauses = fb_scan(CFG_A, known=[A_LINK])
t.eq(REQ, [B_ID], 'walled: the next scan tries again')

# A remembered, B walled. Before the cache A was fetched again every scan and
# counted as read, so one walled page among read ones drew no red line. A
# remembered body must count the same, or the cache invents a false alarm.
S._DESC_CACHE.clear()
fb_scan(CFG_A)                          # A read and stored, B walled
got, pauses = fb_scan(CFG_A)
t.eq(REQ, [B_ID], 'A remembered, B walled: only B is requested')
t.eq([m for m in reds() if 'descriptions unavailable' in m], [],
     'A remembered + B walled: no red line, exactly as when A was fetched every scan')

S._DESC_CACHE.clear()
MODE[B_ID] = 'blank'
got, pauses = fb_scan(CFG_A, known=[A_LINK])
red_when_fetched = any('descriptions unavailable this scan' in m for m in reds())
print("  a fetched blank body shows the red line: %s (behaviour from before the cache)"
      % red_when_fetched)
t.eq(S._DESC_CACHE.get(('facebook', B_ID), (0, None))[1], '', "blank body: remembered as ''")
got, pauses = fb_scan(CFG_A, known=[A_LINK])
t.eq(REQ, [], 'blank body: not requested again')
t.eq(any('descriptions unavailable this scan' in m for m in reds()), red_when_fetched,
     'a remembered blank behaves on the red line exactly as when fetched (%s)' % red_when_fetched)
t.ok(DESC_NOTE % 0 in note('Facebook'), 'blank body note: %s' % note('Facebook'))
MODE.clear()

os.environ['DESCRIPTION_CACHE_TTL_SEC'] = '0'
S._DESC_CACHE.clear()
fb_scan(CFG_A, known=[A_LINK])
fb_scan(CFG_A, known=[A_LINK])
t.eq(REQ, [B_ID], 'DESCRIPTION_CACHE_TTL_SEC=0: every scan requests again, as before the cache')
t.eq(len(S._DESC_CACHE), 0, '...and nothing is stored')
os.environ.pop('DESCRIPTION_CACHE_TTL_SEC')

# =============================================================================
t.section('5. Mercari end to end: the same, and no item session is even built')

MC_OTHER_ID = 'm55555555555'
OTHER_BODY = 'used console, small scratch on the screen, works perfectly'
# The body occurs twice: verbatim in JSON-LD and newline-escaped in __NEXT_DATA__.
MC_OTHER = MC_HTML.replace(MC_ID, MC_OTHER_ID)
MC_OTHER = MC_OTHER.replace(MC_BODY, OTHER_BODY).replace(
    MC_BODY.replace(chr(10), chr(92) + 'n'), OTHER_BODY)
t.eq(S._mercari_item_body(MC_OTHER, MC_OTHER_ID), (True, OTHER_BODY), 'second Mercari page took')
MC_PAGES = {MC_ID: MC_HTML, MC_OTHER_ID: MC_OTHER}
MC_REQ = []
MC_SESSIONS = []
MC_MODE = {}         # item id -> 'ok' (default) | 'challenge'


class FakeMcSession(object):
    def __init__(self, ctx=None):
        MC_SESSIONS.append(1)

    def fetch(self, url):
        for iid, html in MC_PAGES.items():
            if iid in url:
                MC_REQ.append(iid)
                if MC_MODE.get(iid) == 'challenge':
                    return '<html><title>Just a moment...</title></html>'
                return html
        return ''

    def close(self):
        pass


_recent = datetime.now(timezone.utc)
MC_ROWS = [
    {'title': 'Mercari listing one', 'price': 30.0,
     'link': 'https://www.mercari.com/us/item/%s/' % MC_ID,
     'image_url': 'http://img/a.jpg', 'listed_at': _recent},
    {'title': 'Mercari listing two', 'price': 80.0,
     'link': 'https://www.mercari.com/us/item/%s/' % MC_OTHER_ID,
     'image_url': 'http://img/b.jpg', 'listed_at': _recent},
]
MC_ONE, MC_TWO = MC_ROWS[0]['link'], MC_ROWS[1]['link']
MC_DELAY = 5.0
os.environ['MERCARI_ITEM_DELAY_SEC'] = str(MC_DELAY)


def mc_scan(cfg, known=()):
    """One real scrape_mercari_for_user. Returns (saved links, item-page pauses)."""
    del MC_REQ[:]
    del MC_SESSIONS[:]
    del CON[:]
    shim = TimeShim()
    o = dict(s=S._MercariItemSession, api=S._mercari_fetch_via_api, ai=S.check_image_with_ai,
             act=S.is_user_active, cool=S._mercari_in_cooldown, time=S.time)
    S._MercariItemSession = FakeMcSession
    S._mercari_fetch_via_api = lambda terms, n: ({x: list(MC_ROWS) for x in terms}, None)
    S.check_image_with_ai = lambda *a, **k: True
    S.is_user_active = lambda *a, **k: True
    S._mercari_in_cooldown = lambda *a, **k: 0
    S.time = shim
    try:
        res = S.scrape_mercari_for_user(
            'mc-user', '95212', 25, {'mercari': cfg}, [], False, 'balanced', debug=True,
            log_callback=con, known_links=set(known), scan_description=True)
    finally:
        S._MercariItemSession, S._mercari_fetch_via_api = o['s'], o['api']
        S.check_image_with_ai, S.is_user_active = o['ai'], o['act']
        S._mercari_in_cooldown, S.time = o['cool'], o['time']
    return [x['link'] for x in res], [s for s in shim.sleeps if s == MC_DELAY]


MC_TITLES = [r['title'] for r in MC_ROWS]
WORD_ONE = word_only_in(MC_BODY, OTHER_BODY, *MC_TITLES)
WORD_TWO = word_only_in(OTHER_BODY, MC_BODY, *MC_TITLES)
t.ok(WORD_ONE and WORD_TWO, 'a word only in body one (%r) and one only in body two (%r)'
     % (WORD_ONE, WORD_TWO))
print("  include words: %r (body one), %r (body two)" % (WORD_ONE, WORD_TWO))
MCFG = {'min': None, 'max': None, 'exclusions': [], 'includes': [WORD_ONE]}

S._DESC_CACHE.clear()
got, pauses = mc_scan(MCFG)
t.eq(got, [MC_ONE], 'scan 1: the listing whose body matched is kept, the other dropped')
t.eq(sorted(MC_REQ), sorted([MC_ID, MC_OTHER_ID]), 'scan 1: both item pages bought')
t.eq(len(pauses), 1, 'scan 1: one pause, between the two requests')

got, pauses = mc_scan(MCFG, known=[MC_ONE])
t.eq(got, [], 'scan 2: the other is still dropped on its body')
t.eq(MC_REQ, [], 'scan 2: ZERO item pages bought')
t.eq(MC_SESSIONS, [], 'scan 2: no item-page session even built')
t.eq(pauses, [], 'scan 2: no pause')
t.ok(DESC_NOTE % 0 in note('Mercari'), 'scan 2 note: %s' % note('Mercari'))
t.eq(reds(), [], 'scan 2: no red line')

got, pauses = mc_scan(dict(MCFG, includes=[WORD_TWO]), known=[MC_ONE])
t.eq(got, [MC_TWO], 'keywords changed to %r: kept on its remembered body' % WORD_TWO)
t.eq(MC_REQ, [], '...with no request')

S._DESC_CACHE.pop(('mercari', MC_OTHER_ID))
got, pauses = mc_scan(MCFG)
t.eq(MC_REQ, [MC_OTHER_ID], 'one remembered, one new: only the new one is requested')
t.eq(pauses, [], '...and not delayed')

S._DESC_CACHE.clear()
MC_MODE[MC_OTHER_ID] = 'challenge'
mc_scan(MCFG)                           # one read and stored, the other challenged
t.ok(('mercari', MC_OTHER_ID) not in S._DESC_CACHE, 'challenged: NOT remembered')
got, pauses = mc_scan(MCFG)
t.eq(MC_REQ, [MC_OTHER_ID], 'challenged: the next scan tries again, the remembered one is not requested')
t.eq([m for m in reds() if 'descriptions unavailable' in m], [],
     'one remembered + one challenged: no red line, exactly as when both were fetched')
MC_MODE.clear()

S._DESC_CACHE.clear()
S._DESC_CACHE[('facebook', MC_OTHER_ID)] = (_real_time.time(), 'zzz')
mc_scan(MCFG, known=[MC_ONE])
t.eq(MC_REQ, [MC_OTHER_ID], "a Facebook entry under the same id never answers for Mercari")

t.eq(len(DB_CALLS), 0, 'no database connection was attempted by any of the above')
S._DESC_CACHE.clear()

t.done()
