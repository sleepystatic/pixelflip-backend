# -*- coding: utf-8 -*-
"""
Facebook's browser fallbacks never launch a browser the server cannot afford
(2026-12-02). Offline: memory is stubbed, Playwright is replaced by a module
that records any launch attempt, and every Facebook request is a fake.

Why: on the 512 MB free tier the lean browser ran in 20 of 57 scans, and the
one-off full render twice; during one render /health read 99 MB free of 512.
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Suite, bootstrap

bootstrap()
os.environ['FB_TERM_DELAY_SEC'] = '0'
os.environ['FB_ITEM_DELAY_SEC'] = '0'
os.environ['FB_LEAN_FETCH'] = '1'
os.environ['FB_BROWSERLESS'] = '1'
os.environ['FB_PROXY_URL'] = ''          # no proxy rotation: one browser attempt per term
for _k in ('FB_BROWSER_MIN_FREE_MB', 'FB_FULL_RENDER_MIN_FREE_MB', 'INSTANCE_MEMORY_MB',
           'FB_FETCH_ATTEMPTS', 'FB_LEAN_FALLBACK'):
    os.environ.pop(_k, None)
import scraper_multi_user as S

t = Suite('facebook-browser-memory')

# The local .env database is PRODUCTION: count any attempt to reach it.
DB_CALLS = []


def _db_tripwire(*a, **k):
    DB_CALLS.append(1)
    raise RuntimeError('test: the database was touched')


S.get_db_connection = _db_tripwire

# Any attempt to start Playwright is recorded and then fails, so a regression
# shows up as a failed assertion, never as a real Chromium on this machine.
LAUNCHES = []


class _NoLaunch(object):
    def start(self):
        LAUNCHES.append('start')
        raise RuntimeError('test: a browser launch was attempted')

    def __enter__(self):
        LAUNCHES.append('enter')
        raise RuntimeError('test: a browser launch was attempted')

    def __exit__(self, *a):
        return False


_fake_pw = types.ModuleType('playwright.sync_api')
_fake_pw.sync_playwright = lambda: _NoLaunch()
_fake_pw.TimeoutError = TimeoutError
_real_pw = sys.modules.get('playwright.sync_api')
sys.modules['playwright.sync_api'] = _fake_pw

MEM = {'v': (512.0, 119.0), 'calls': 0}


def fake_mem():
    MEM['calls'] += 1
    return MEM['v']


_real_mem = S._container_memory_usage_mb
S._container_memory_usage_mb = fake_mem


def free(mb_free, limit=512.0):
    MEM['v'] = (limit, limit - mb_free)


# =============================================================================
t.section("1. The bars, against memory readings taken from production")
# (free MB, lean allowed?, label). A full render is never allowed on 512 MB.
for mb, lean_ok, label in (
        (393, True, 'idle after a day (live 2026-12-01)'),
        (358, True, 'at the 04:45 scan start (live 2026-12-02)'),
        (273, True, 'a minute after a boot (live 2026-12-01)'),
        (171, False, 'mid-scan as the full render started (live 2026-12-02)'),
        (99, False, 'during that full render (live 2026-12-02)')):
    free(mb)
    t.eq(S._fb_browser_ok()[0], lean_ok, '512 MB, %d free, %s: lean browser %s'
         % (mb, label, 'allowed' if lean_ok else 'REFUSED'))
    t.eq(S._fb_browser_ok(full_render=True)[0], False,
         '512 MB, %d free, %s: full render REFUSED' % (mb, label))

free(171)
t.eq(S._fb_browser_ok()[1], '171 MB free of 512 MB; a browser needs about 260',
     'the refusal names the numbers (lean bar 260)')
free(393)
t.ok('needs about 500' in S._fb_browser_ok(full_render=True)[1],
     'the full-render bar is 500 (its 455 MB peak plus margin)')

free(1748, limit=2048.0)
t.eq((S._fb_browser_ok()[0], S._fb_browser_ok(full_render=True)[0]), (True, True),
     'a 2 GB instance: both allowed')
MEM['v'] = (None, None)
t.eq((S._fb_browser_ok()[0], S._fb_browser_ok(full_render=True)[0]), (True, True),
     'unknown memory (local dev): never blocked')

free(1748, limit=2048.0)
os.environ['INSTANCE_MEMORY_MB'] = '512'
t.eq(S._fb_browser_ok()[0], False,
     'INSTANCE_MEMORY_MB=512 caps a container that reports 2 GB (212 MB "free")')
os.environ.pop('INSTANCE_MEMORY_MB')

free(99)
os.environ['FB_BROWSER_MIN_FREE_MB'] = '0'
os.environ['FB_FULL_RENDER_MIN_FREE_MB'] = '0'
t.eq((S._fb_browser_ok()[0], S._fb_browser_ok(full_render=True)[0]), (True, True),
     '0 switches each guard off')
os.environ.pop('FB_BROWSER_MIN_FREE_MB')
os.environ.pop('FB_FULL_RENDER_MIN_FREE_MB')

free(393)
ok, why = S._ou_browser_ok()
t.ok(not ok and 'needs about 450' in why,
     "OfferUp's guard is unchanged by the shared helper (%s)" % why)

t.section('2. /health')
free(273)
h = S.facebook_browser_health()
t.eq(h.get('browser_memory'), 'ok', 'lean browser: ok at 273 MB free')
t.eq(h.get('full_render_memory'),
     'too little memory: 273 MB free of 512 MB; a browser needs about 500',
     'full render: refused, with the numbers')

# =============================================================================
t.section('3. The launchers refuse BEFORE starting Playwright')
URL = 'https://www.facebook.com/marketplace/search/?query=gameboy'

free(99)
del LAUNCHES[:]
MEM['calls'] = 0
sess = S._FbLeanSession()
try:
    sess.fetch(URL)
    raised = None
except S._NoBrowserMemory as e:
    raised = str(e)
t.ok(raised and '99 MB free of 512 MB' in raised, 'lean session: refused (%s)' % raised)
t.eq(LAUNCHES, [], '...Playwright never started')
t.eq(MEM['calls'], 1, '...after ONE reading: fetch() does not retry a refusal (FB_FETCH_ATTEMPTS=2)')
t.eq((sess._browser, sess._pw, sess._slot), (None, None, None), '...and the session holds nothing')
with S._browser_slot(blocking=False) as got:
    t.eq(got, True, '...its browser slot was given back')

del LAUNCHES[:]
free(393)
try:
    S._fb_fetch_with_playwright(URL)
    raised = None
except S._NoBrowserMemory as e:
    raised = str(e)
t.ok(raised and 'needs about 500' in raised,
     'full page render: refused at 393 MB free, the best idle reading on 512 MB (%s)' % raised)
free(171)
try:
    S._fb_fetch_with_playwright(URL, lean=True)
    raised = None
except S._NoBrowserMemory as e:
    raised = str(e)
t.ok(raised and 'needs about 260' in raised, 'lean page fetch: refused at 171 MB free (%s)' % raised)
t.eq(LAUNCHES, [], '...neither started Playwright')
with S._browser_slot(blocking=False) as got:
    t.eq(got, True, '...and the slot taken by @_uses_browser was given back')

# =============================================================================
t.section('4. End to end: scrape_facebook_for_user on a short box')

SEARCH_PAGE = '<html>' + (S._FB_JSON_TITLE_KEY + ':x') * 400 + '</html>'
ITEMS = [{'title': 'Gameboy Color console', 'price': 40.0,
          'link': 'https://www.facebook.com/marketplace/item/111222333/?ref=search',
          'image_url': 'http://img/1.jpg', 'city': None, 'creation_time': None}]
BL = {'calls': [], 'fail_terms': set(), 'items_ok': False}
CONSOLE = []
SESSION_FETCHES = []
FULL = []


def fake_browserless(url, label='', log_callback=None, user_id=None, debug=False):
    BL['calls'].append(url)
    if '/marketplace/item/' in url:
        return ('<html>item</html>', True) if BL['items_ok'] else ('', False)
    for term in BL['fail_terms']:
        if 'query=' + term.replace(' ', '+') in url:
            return '', False
    return SEARCH_PAGE, True


class BlockedSession(object):
    """A lean browser that launches fine but gets a wall, on every exit."""

    def __init__(self, *a, **k):
        pass

    def fetch(self, url):
        SESSION_FETCHES.append(url)
        return '<html>blocked</html>'

    def rotate(self, p):
        pass

    def close(self):
        pass


_o = {}


def run(terms, scan_description=False, session_cls=None, full_render=None):
    del BL['calls'][:]
    del CONSOLE[:]
    del SESSION_FETCHES[:]
    del FULL[:]
    del LAUNCHES[:]
    _o.update(bl=S._fb_browserless_fetch, ai=S.check_image_with_ai, act=S.is_user_active,
              zip=S._zip_to_latlon, reg=S.fb_region_for_zip, col=S._fb_collect_from_json,
              sess=S._FbLeanSession, full=S._fb_fetch_with_playwright)
    S._fb_browserless_fetch = fake_browserless
    S.check_image_with_ai = lambda *a, **k: True
    S.is_user_active = lambda *a, **k: True
    S._zip_to_latlon = lambda *a, **k: None
    S.fb_region_for_zip = lambda *a, **k: None
    S._fb_collect_from_json = lambda h: list(ITEMS) if h == SEARCH_PAGE else []
    if session_cls is not None:
        S._FbLeanSession = session_cls
    if full_render is not None:
        S._fb_fetch_with_playwright = full_render
    try:
        return S.scrape_facebook_for_user(
            'mem-user', '95212', 25, terms, [], False, 'balanced', debug=True,
            log_callback=lambda u, m, k='info': CONSOLE.append((k, m)),
            known_links=set(), scan_description=scan_description)
    finally:
        S._fb_browserless_fetch = _o['bl']
        S.check_image_with_ai, S.is_user_active = _o['ai'], _o['act']
        S._zip_to_latlon, S.fb_region_for_zip = _o['zip'], _o['reg']
        S._fb_collect_from_json = _o['col']
        S._FbLeanSession, S._fb_fetch_with_playwright = _o['sess'], _o['full']


def reds():
    # The region lookup is stubbed out, which has its own (expected) red line.
    return [m for k, m in CONSOLE if k == 'error' and 'Could not map' not in m]


def cfg(**k):
    return dict(dict(min=None, max=None, exclusions=[], includes=[]), **k)


# A: the browser-free route fails for one term and there is no memory for the
# lean browser. That term is skipped with one red line; the next term runs.
free(171)
BL['fail_terms'] = {'gameboy advance sp'}
res = run({'gameboy advance sp': cfg(), 'gameboy': cfg()})
r = reds()
t.eq(LAUNCHES, [], 'A: no browser launched')
t.eq(len(r), 1, 'A: exactly one red line (%s)' % r)
t.ok(r and r[0].startswith("Facebook 'gameboy advance sp' not scanned this time")
     and '171 MB free of 512 MB; a browser needs about 260' in r[0]
     and 'tried again next scan' in r[0] and 'other terms and marketplaces are unaffected' in r[0],
     'A: ...naming the term, the numbers, and that it is retried (%s)' % (r[:1],))
t.ok(not any('Two independent exits' in m for k, m in CONSOLE),
     'A: not misreported as a proxy/selector problem')
t.ok(not any('(Playwright) error' in m or 'full render' in m for k, m in CONSOLE),
     'A: no crash line, and the full render was never reached')
t.eq([x['link'] for x in res], [ITEMS[0]['link']], "A: the next term ('gameboy') still scanned")
t.eq(len(BL['calls']), 2, 'A: each term tried browser-free first')

# B: the lean browser is affordable (393 MB free) and runs, but is walled; the
# one-off full render is not affordable on 512 MB, so it is skipped.
free(393)
BL['fail_terms'] = {'gameboy advance sp'}
res = run({'gameboy advance sp': cfg()}, session_cls=BlockedSession,
          full_render=lambda url, proxy_override=None, lean=False: (FULL.append(url), '')[1])
t.eq(len(SESSION_FETCHES), 1, 'B: the lean browser still ran (it fits on 512 MB)')
t.eq(FULL, [], 'B: the full render was NOT launched')
t.ok(any(k == 'info' and 'skipped the one-off full render' in m and 'needs about 500' in m
         for k, m in CONSOLE), 'B: one info line says it was skipped, and why')
t.ok(not any('falling back to a full render once' in m for k, m in CONSOLE),
     'B: no "falling back to a full render" line for a render that never ran')
t.eq(len([m for m in reds() if "Facebook 'gameboy advance sp': no listings returned" in m]), 1,
     'B: the term is still reported as not returning listings')

# C: the same on a 2 GB instance: the full render runs exactly as before.
free(1748, limit=2048.0)
res = run({'gameboy advance sp': cfg()}, session_cls=BlockedSession,
          full_render=lambda url, proxy_override=None, lean=False: (FULL.append(url), '')[1])
t.eq(len(FULL), 1, 'C: 2 GB: the one-off full render runs, as before')
t.ok(any('falling back to a full render once' in m for k, m in CONSOLE),
     'C: ...and says so as before')

# D: description scanning. The search is browser-free; the item page is not,
# and there is no memory for the lean browser it falls back to.
free(171)
BL['fail_terms'] = set()
BL['items_ok'] = False
res = run({'gameboy': cfg(includes=['zebra'])}, scan_description=True)
t.eq(LAUNCHES, [], 'D: no browser launched for the item page')
notes = [m for k, m in CONSOLE if 'needed a web browser' in m]
t.eq(len(notes), 1, 'D: one line for the listing whose body could not be read')
t.ok(notes and '111222333' in notes[0] and '171 MB free of 512 MB' in notes[0]
     and 'fell back to the title' in notes[0], 'D: ...naming the listing and the numbers')
t.ok(any(k == 'error' and 'descriptions unavailable this scan' in m for k, m in CONSOLE),
     'D: the existing red line still says descriptions were unavailable this scan')
t.ok(not any('fetch failed' in m or '(Playwright) error' in m for k, m in CONSOLE),
     'D: not reported as a crash')
t.eq(res, [], "D: title-only fallback: 'zebra' is not in the title, so it is not alerted")

# E: with the memory, the description fallback still opens the lean browser.
free(393)
res = run({'gameboy': cfg(includes=['zebra'])}, scan_description=True, session_cls=BlockedSession)
t.eq(len(SESSION_FETCHES), 1, 'E: enough memory: the item page falls back to the browser as before')

t.eq(len(DB_CALLS), 0, 'no database connection was attempted by any of the above')

# -----------------------------------------------------------------------------
S._container_memory_usage_mb = _real_mem
if _real_pw is not None:
    sys.modules['playwright.sync_api'] = _real_pw
else:
    sys.modules.pop('playwright.sync_api', None)
t.done()
