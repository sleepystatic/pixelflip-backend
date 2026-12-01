# -*- coding: utf-8 -*-
"""
OfferUp's shared browser page (2026-11-24) — offline, over a fake driver.

Production (Render, 2026-11-23) showed OfferUp refusing the browser-free
request AND the lean warm-up, with only a full homepage load passing — paid
per TERM at ~75s on 0.1 CPU. The fix keeps ONE warm page on its own thread and
sends every search and listing lookup through it. Pinned here:

  1. the loading ladder: lean -> full+light -> full, each refusal remembered
     by its own breaker so it is not paid again; a page refused after a fresh
     load twice rests (no 60s reloads for nothing); max-age reload
  2. lifecycle: one browser for many callers, served one at a time; idle
     shutdown releases the browser slot; it steps aside for a thread waiting
     on a slot; a caller times out instead of hanging; a launch failure
     answers everyone and rests after two
  3. no deadlock: callers wait for the page while holding the OfferUp pace
     lock, alongside another browser user and an old-style pace-then-slot user
  4. routing: browser-free refused -> page; two refusals -> browser-free rests
     (one plain line, nothing red); the old one-browser-per-search path is NOT
     used while the page works, IS used when the page is off or the stored
     query drifted; a resting page skips it; /health reports the routes
  5. listing lookups ride the same page when browser-free is refused
  6. END TO END: a whole OfferUp scan with browser-free refused — search and
     description lookups through the page, a body-only include works, and
     the console carries no red line
"""
import json
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Suite, bootstrap, FIXTURES

bootstrap()
import scraper_multi_user as S
import curl_cffi.requests as cffi_requests

t = Suite('offerup-browser-page')
os.environ.update({'OFFERUP_TERM_DELAY_SEC': '0', 'OFFERUP_PAGE_IDLE_SEC': '60',
                   'SEARCH_CACHE_ENABLED': '0', 'MAX_LISTING_AGE_DAYS': '3650',
                   'OFFERUP_ITEM_PAGE_DELAY_SEC': '0'})
for k in ('OFFERUP_PAGE_MAX_AGE_SEC', 'OFFERUP_LEAN_WARMUP', 'OFFERUP_PAGE_LIGHTEN',
          'OFFERUP_BROWSERLESS', 'OFFERUP_DESC_LOOKUPS_PER_SCAN'):
    os.environ.pop(k, None)

# ------------------------------------------------------------------ fake driver
POLICY = {}
LOG = {}
REPLY = {'fn': None}
LOG_LOCK = threading.Lock()


def reset_fake(**policy):
    POLICY.clear()
    POLICY.update({'lean': 403, 'light': 200, 'full': 200, 'lighten_ok': True,
                   'load_sec': 0.0, 'post_sec': 0.0, 'start_raises': False})
    POLICY.update(policy)
    LOG.clear()
    LOG.update({'starts': 0, 'loads': [], 'lightens': 0, 'posts': [], 'closes': 0,
                'active': 0, 'max_active': 0})
    REPLY['fn'] = None
    for w in (S._OU_LEAN_WALL, S._OU_LIGHT_WALL, S._OU_PAGE_WALL, S._OU_CURL_WALL,
              S._OU_LISTING_WALL):
        w.update(fails=0, until=0.0)


class FakeDriver(object):
    def __init__(self):
        self.mode = None

    def start(self):
        if POLICY['start_raises']:
            raise RuntimeError('no chromium here')
        LOG['starts'] += 1

    def load(self, mode):
        time.sleep(POLICY['load_sec'])
        LOG['loads'].append(mode)
        self.mode = mode

    def lighten(self):
        LOG['lightens'] += 1
        if POLICY['lighten_ok']:
            self.mode = 'light'
            return True
        return False

    def post(self, body, timeout_ms):
        with LOG_LOCK:
            LOG['active'] += 1
            LOG['max_active'] = max(LOG['max_active'], LOG['active'])
        try:
            time.sleep(POLICY['post_sec'])
            LOG['posts'].append((self.mode, body))
            status = POLICY[self.mode]
            if status != 200:
                return {'status': status, 'text': '<title>Access blocked | OfferUp</title>'}
            if REPLY['fn']:
                s, txt = REPLY['fn'](body)
                return {'status': s, 'text': txt}
            return {'status': 200, 'text': '{"data":{}}'}
        finally:
            with LOG_LOCK:
                LOG['active'] -= 1

    def close(self):
        LOG['closes'] += 1


def new_page():
    return S._OfferUpPage(driver_factory=FakeDriver)


def modes():
    return [m for m, _ in LOG['posts']]


def wait_closed(page, limit=5.0):
    end = time.time() + limit
    while time.time() < end:
        if page.health()['state'] != 'open':
            return True
        time.sleep(0.05)
    return False


def slot_free():
    if S._BROWSER_SLOTS.acquire(blocking=False):
        S._BROWSER_SLOTS.release()
        return True
    return False


BODY = '{"operationName":"GetModularFeed"}'

# =============================================================================
t.section('1. Loading ladder')
reset_fake()                                  # production today: lean refused, light accepted
page = new_page()
r = page.call(BODY)
t.eq(r['status'], 200, 'first call answered')
t.eq(LOG['loads'], ['lean', 'full'], 'lean tried first, then the full homepage...')
t.eq(LOG['lightens'], 1, '...which is then left for the light page')
t.eq(modes(), ['lean', 'light'], 'refused on lean, answered on light')
t.ok(S._ou_item_wall_open(S._OU_LEAN_WALL), 'the refused lean warm-up rests (no ~10s retry per call)')
t.ok(not S._ou_item_wall_open(S._OU_LIGHT_WALL), 'the light page is kept')
r = page.call(BODY)
t.eq((r['status'], LOG['loads'], modes()[-1]), (200, ['lean', 'full'], 'light'),
     'second call: same page, no reload')
t.eq(LOG['starts'], 1, 'one browser launch for both')
page.shutdown()

reset_fake(light=403)                         # OfferUp wants more than cookies
page = new_page()
r = page.call(BODY)
t.eq((r['status'], modes()), (200, ['lean', 'light', 'full']),
     'light refused -> the full homepage is kept open and answers')
t.ok(S._ou_item_wall_open(S._OU_LIGHT_WALL), 'the light step rests')
page.call(BODY)
t.eq((LOG['loads'], modes()[-1]), (['lean', 'full', 'full'], 'full'), 'next call: no reload, stays full')
page.shutdown()

reset_fake(lean=403, light=403, full=403)     # OfferUp refusing this server's browser too
page = new_page()
r = page.call(BODY)
t.eq(r['status'], 403, 'everything refused -> the refusal is returned')
t.ok(not S._ou_item_wall_open(S._OU_PAGE_WALL), 'one such call does not rest the page...')
n = len(LOG['posts'])
page.call(BODY)
t.ok(S._ou_item_wall_open(S._OU_PAGE_WALL), '...two do')
n2, loads = len(LOG['posts']), len(LOG['loads'])
r = page.call(BODY)
t.eq((r['status'], len(LOG['posts']), len(LOG['loads'])), (0, n2, loads),
     'resting page: answered at once, no request and no 60s reload')
t.ok(n2 - n <= 2, 'the second call tried at most two fresh loads')
page.shutdown()

reset_fake(lean=200)                          # if OfferUp relaxes, lean is enough
os.environ['OFFERUP_PAGE_MAX_AGE_SEC'] = '0.2'
page = new_page()
page.call(BODY)
time.sleep(0.3)
page.call(BODY)
t.eq(LOG['loads'], ['lean', 'lean'], 'lean accepted: no homepage at all; aged page reloaded')
os.environ.pop('OFFERUP_PAGE_MAX_AGE_SEC')
page.shutdown()

# =============================================================================
t.section('2. Lifecycle')
reset_fake(post_sec=0.05)
page = new_page()
results = []
threads = [threading.Thread(target=lambda: results.append(page.call(BODY)['status'])) for _ in range(6)]
for th in threads:
    th.start()
for th in threads:
    th.join(20)
t.eq(sorted(results), [200] * 6, 'six concurrent callers all answered')
t.eq(LOG['starts'], 1, '...by ONE browser')
t.eq(LOG['max_active'], 1, '...one request at a time')
page.shutdown()

reset_fake()
os.environ['OFFERUP_PAGE_IDLE_SEC'] = '0.3'
page = new_page()
page.call(BODY)
t.eq(page.health()['state'], 'open', 'warm after a call')
t.ok(wait_closed(page), 'idle -> it shuts itself down')
time.sleep(0.1)
t.ok(LOG['closes'] == 1 and slot_free(), '...closing the browser and releasing the slot')
os.environ['OFFERUP_PAGE_IDLE_SEC'] = '60'

reset_fake()
page = new_page()
page.call(BODY)
t.ok(not slot_free(), 'a warm page holds the browser slot')
got = []


def take_slot():
    with S._browser_slot():
        got.append(time.time())


t0 = time.time()
waiter = threading.Thread(target=take_slot)
waiter.start()
waiter.join(8)
t.ok(got and got[0] - t0 < 3.0, 'another thread waiting on a slot gets it within seconds')
t.ok(wait_closed(page), '...because the page stepped aside')
r = page.call(BODY)
t.eq((r['status'], LOG['starts']), (200, 2), 'the next call simply starts it again')
page.shutdown()

reset_fake(post_sec=1.0)
page = new_page()
r = page.call(BODY, timeout=0.2)
t.eq(r['status'], 0, 'a stuck page: the caller times out instead of hanging')
t.ok('timed out' in r['text'], '...and says so')
time.sleep(1.2)
POLICY['post_sec'] = 0.0
t.eq(page.call(BODY)['status'], 200, '...and the page serves the next call')
page.shutdown()

reset_fake(start_raises=True)
page = new_page()
r = page.call(BODY)
t.eq(r['status'], 0, 'browser will not launch -> answered, not hung')
t.ok('could not start' in r['text'], '...with the reason')
page.call(BODY)
t.ok(S._ou_item_wall_open(S._OU_PAGE_WALL), 'two launch failures -> the page rests')
t0 = time.time()
r = page.call(BODY)
t.ok(r['status'] == 0 and time.time() - t0 < 0.2, '...and later calls return at once')
page.shutdown()

# =============================================================================
t.section('3. No deadlock with the pace lock and other browser users')
reset_fake(post_sec=0.05)
page = new_page()
done = []


def paced_caller():
    with S._paced('offerup'):
        done.append(('page', page.call(BODY)['status']))


def other_browser():
    with S._browser_slot():
        time.sleep(0.2)
        done.append(('other', True))


def old_style():
    with S._paced('offerup'):              # the old fallback: pace THEN slot
        with S._browser_slot():
            done.append(('old', True))


ths = [threading.Thread(target=f) for f in (paced_caller, other_browser, paced_caller, old_style,
                                            paced_caller)]
for th in ths:
    th.start()
    time.sleep(0.02)
for th in ths:
    th.join(30)
t.ok(not any(th.is_alive() for th in ths), 'all five finished (no deadlock)')
t.eq(sorted(k for k, _ in done), ['old', 'other', 'page', 'page', 'page'], '...each did its work')
page.shutdown()

# =============================================================================
t.section('4. Routing: browser-free -> shared page -> old path')
with open(os.path.join(FIXTURES, 'offerup_search_graphql.json'), 'rb') as f:
    SEARCH = f.read().decode('utf-8')
N_ROWS = len(S._offerup_tiles_to_items(json.loads(SEARCH)))
CURL = {'posts': 0, 'status': 403}


class FakeCurl(object):
    def __init__(self, *a, **k):
        pass

    def get(self, url, **k):
        class R(object):
            status_code, content, text = 200, b'ok', 'ok'
        return R()

    def post(self, url, json=None, **k):
        CURL['posts'] += 1

        class R(object):
            pass
        r = R()
        r.status_code = CURL['status']
        r.text = '<title>Access blocked | OfferUp</title>' if CURL['status'] != 200 else SEARCH
        r.content = r.text.encode('utf-8')
        return r

    def close(self):
        pass


cffi_requests.Session = FakeCurl
LEGACY = []
S._offerup_fetch_via_graphql_browser = lambda *a, **k: LEGACY.append(1) or ([], 'legacy')
CONSOLE = []
S._set_active_log('route-test', lambda u, m, k='info': CONSOLE.append((k, m)))


def page_reply(body):
    b = json.loads(body)
    if b.get('operationName') == 'GetModularFeed':
        return 200, SEARCH
    lid = b['variables']['listingId']
    return 200, json.dumps({'data': {'listing': {
        'listingId': lid, 'description': BODIES.get(lid, 'Plain body.'),
        'postDate': '2026-11-23T20:00:00.000Z'}}})


BODIES = {}
reset_fake(load_sec=1.05)
REPLY['fn'] = page_reply
S._offerup_drop_curl_session()
os.environ['OFFERUP_BROWSER_PAGE'] = '1'
S._OU_PAGE = new_page()
items, err = S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.eq((err, len(items or [])), (None, N_ROWS), 'browser-free refused -> rows from the shared page')
t.eq(CURL['posts'], 1, 'browser-free was tried once')
t.ok(any(k == 'info' and 'refused (HTTP 403)' in m for k, m in CONSOLE), 'said as a plain line')
t.ok(any(k == 'info' and 'opened OfferUp in a browser page' in m for k, m in CONSOLE),
     'the one-time page load is explained')
S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.ok(S._ou_item_wall_open(S._OU_CURL_WALL), 'second refusal -> browser-free rests')
t.ok(any(k == 'info' and 'refusing browser-free requests' in m and '30min' in m for k, m in CONSOLE),
     '...announced once, with how long')
before, lines = CURL['posts'], len(CONSOLE)
items, err = S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.eq((err, CURL['posts'], len(CONSOLE)), (None, before, lines),
     'while resting: straight to the page, no request, no new line')
t.eq(LEGACY, [], 'the old one-browser-per-search path was never used')
t.eq(LOG['starts'], 1, 'all three searches on one browser')
t.ok(not any(k == 'error' for k, m in CONSOLE), 'nothing red in the console')
h = S.offerup_route_health()
t.ok(h['browser_free'].startswith('resting') and h['browser_page']['state'] == 'open'
     and h['browser_page']['calls'] == 3, '/health shows the route in use (%s)' % h)

REPLY['fn'] = lambda body: (200, json.dumps({'errors': [{'message': 'Unknown field'}]}))
S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.eq(LEGACY, [1], "the page says the stored query drifted -> the old path, which re-captures it")
REPLY['fn'] = page_reply
S._OU_PAGE_WALL.update(fails=5, until=time.time() + 600)
items, err = S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.ok(items == [] and 'resting' in err and LEGACY == [1],
     'page resting -> an error for the HTML fallback, NOT one browser per search')
S._OU_PAGE_WALL.update(fails=0, until=0.0)
os.environ['OFFERUP_BROWSER_PAGE'] = '0'
S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.eq(LEGACY, [1, 1], 'OFFERUP_BROWSER_PAGE=0 -> the old path (the kill switch)')
os.environ['OFFERUP_BROWSER_PAGE'] = '1'

# =============================================================================
t.section('5. Listing lookups ride the same page')
os.environ['OFFERUP_LISTING_API'] = '1'
S._OU_DETAIL_CACHE.clear()
BODIES['lid-1'] = 'Comes with a cobalt dock.'
n = len(LOG['posts'])
ok, post_raw, desc = S._offerup_listing_via_graphql('lid-1')
t.eq((ok, desc), (True, 'Comes with a cobalt dock.'), 'browser-free resting -> answered by the page')
body = json.loads(LOG['posts'][-1][1])
t.eq((body['operationName'], body['variables']), ('GetListingDetailByListingId', {'listingId': 'lid-1'}),
     "OfferUp's own lookup, through the page")
t.ok('owner' not in body['query'] and 'profile' not in body['query'], '...still asking nothing about the seller')
S._offerup_listing_via_graphql('lid-1')
t.eq(len(LOG['posts']), n + 1, 'cached: the second lookup costs nothing')
POLICY['light'] = POLICY['full'] = 403
S._OU_DETAIL_CACHE.clear()
ok, _, _ = S._offerup_listing_via_graphql('lid-2')
t.eq(ok, False, 'page refused too -> no answer')
t.eq(S._OU_LISTING_WALL['fails'], 1, '...counted against the lookup breaker')
S._OU_PAGE.shutdown()

# =============================================================================
t.section('6. END TO END: an OfferUp scan with browser-free refused')
reset_fake()
TILES = {'data': {'modularFeed': {'looseTiles': [
    {'__typename': 'ModularFeedTileListing', 'listing': {
        'listingId': 'e2e-a', 'title': 'Nintendo Switch bundle', 'price': '150',
        'locationName': 'Stockton, CA', 'flags': ['LOCAL_PICKUP'], 'image': {'url': None}}},
    {'__typename': 'ModularFeedTileListing', 'listing': {
        'listingId': 'e2e-b', 'title': 'Nintendo Switch lite', 'price': '120',
        'locationName': 'Stockton, CA', 'flags': ['LOCAL_PICKUP'], 'image': {'url': None}}},
]}}}
BODIES.update({'e2e-a': 'Includes the cobalt joycons.', 'e2e-b': 'Screen has scratches.'})


def e2e_reply(body):
    b = json.loads(body)
    if b.get('operationName') == 'GetModularFeed':
        return 200, json.dumps(TILES)
    return page_reply(body)


REPLY['fn'] = e2e_reply
S._OU_CURL_WALL.update(fails=0, until=0.0)
# Production's steady state: the lean warm-up is already known to be refused,
# so the page loads straight to light (otherwise the first search is posted
# twice — once refused on lean — which section 1 already pins).
S._OU_LEAN_WALL.update(fails=1, until=time.time() + 3600)
S._OU_DETAIL_CACHE.clear()
S._offerup_drop_curl_session()
S._OU_PAGE = new_page()
del CONSOLE[:]
CURL['posts'] = 0
_o = dict(ai=S.check_image_with_ai, act=S.is_user_active, zip=S._zip_to_latlon, city=S.city_to_latlon)
S.check_image_with_ai = lambda *a, **k: True
S.is_user_active = lambda *a, **k: True
S._zip_to_latlon = lambda *a, **k: (38.0, -121.26)
S.city_to_latlon = lambda city, *a, **k: (37.96, -121.29)
try:
    res = S.scrape_offerup_for_user(
        'e2e', '95212', 25, {'switch': {'min': None, 'max': None, 'exclusions': [],
                                        'includes': ['cobalt']}},
        [], False, 'balanced', debug=True,
        log_callback=lambda u, m, k='info': CONSOLE.append((k, m)),
        known_links=set(), scan_description=True)
finally:
    S.check_image_with_ai, S.is_user_active = _o['ai'], _o['act']
    S._zip_to_latlon, S.city_to_latlon = _o['zip'], _o['city']
links = sorted(r['link'].rsplit('/', 1)[-1] for r in res)
t.eq(links, ['e2e-a'], "a body-only include ('cobalt') works with browser-free refused")
ops = [json.loads(b)['operationName'] for _, b in LOG['posts']]
t.eq((ops.count('GetModularFeed'), ops.count('GetListingDetailByListingId')), (1, 2),
     'one search and two lookups, all through the page')
t.eq(LOG['starts'], 1, '...on one browser')
t.ok(any('descriptions: 2 read' in m for k, m in CONSOLE), 'both descriptions read')
t.ok(not any(k == 'error' for k, m in CONSOLE),
     'no red line in the scan (%s)' % [m for k, m in CONSOLE if k == 'error'][:2])
S._OU_PAGE.shutdown()

# =============================================================================
t.section('7. Memory guard: OfferUp never launches a browser the server cannot afford')
import tempfile                                            # noqa: E402

root = tempfile.mkdtemp(prefix='cg2-')
for name, val in (('memory.max', str(512 * 1048576)), ('memory.current', str(300 * 1048576)),
                  ('memory.stat', 'anon 1\ninactive_file %d\nactive_file 5\n' % (60 * 1048576))):
    with open(os.path.join(root, name), 'w') as f:
        f.write(val)
S._CGROUP_ROOT = root
lim, used = S._container_memory_usage_mb()
t.eq((round(lim), round(used)), (512, 240), 'cgroup v2: limit, and usage minus reclaimable page cache')
root1 = tempfile.mkdtemp(prefix='cg1-')
os.makedirs(os.path.join(root1, 'memory'))
for name, val in (('memory.limit_in_bytes', str(1024 * 1048576)),
                  ('memory.usage_in_bytes', str(500 * 1048576)),
                  ('memory.stat', 'total_inactive_file %d\n' % (100 * 1048576))):
    with open(os.path.join(root1, 'memory', name), 'w') as f:
        f.write(val)
S._CGROUP_ROOT = root1
lim, used = S._container_memory_usage_mb()
t.eq((round(lim), round(used)), (1024, 400), 'cgroup v1 read the same way')
S._CGROUP_ROOT = os.path.join(root, 'nope')
os.environ.pop('RENDER', None)
os.environ.pop('INSTANCE_MEMORY_MB', None)
t.eq(S._container_memory_usage_mb(), (None, None), 'no cgroup and no declared size -> unknown')

_real_mem = S._container_memory_usage_mb
MEM = {'v': (512.0, 250.0)}
S._container_memory_usage_mb = lambda: MEM['v']
os.environ.pop('OFFERUP_BROWSER_MIN_FREE_MB', None)
S._OU_PAGE = new_page()
ok, why = S._ou_browser_ok()
t.ok(not ok and '262 MB free of 512 MB' in why, 'free tier, app at 250MB -> NO browser (%s)' % why)
# 2026-12-01: live /health read "393 MB free of 512 MB" after a day idle (7 MB
# under the old 400 MB bar) and 273 MB free a minute after a boot. Readings
# swing that much, so an app leaner still must never get a browser on 512 MB.
for used, label in ((119.0, 'the live idle reading'), (100.0, 'an app leaner than that reading'),
                    (70.0, 'an implausibly lean app')):
    MEM['v'] = (512.0, used)
    ok, why = S._ou_browser_ok()
    t.ok(not ok, 'free tier, %s (%d MB used) -> NO browser (%s)' % (label, used, why or 'allowed'))
t.ok('needs about 450' in S._ou_browser_ok()[1], 'the console/health wording names the 450 MB bar')
MEM['v'] = (2048.0, 300.0)
t.eq(S._ou_browser_ok()[0], True, 'a 2GB instance -> browser allowed')
MEM['v'] = (None, None)
t.eq(S._ou_browser_ok()[0], True, 'unknown memory (local dev) -> not blocked')
MEM['v'] = (512.0, 250.0)
os.environ['OFFERUP_BROWSER_MIN_FREE_MB'] = '0'
t.eq(S._ou_browser_ok()[0], True, 'OFFERUP_BROWSER_MIN_FREE_MB=0 switches the guard off')
os.environ.pop('OFFERUP_BROWSER_MIN_FREE_MB')

reset_fake()
REPLY['fn'] = page_reply
r = S._OU_PAGE.call(BODY)
t.ok(r['status'] == 0 and r['text'].startswith(S._OU_NO_BROWSER), 'the shared page refuses to launch')
t.eq((LOG['starts'], S._OU_PAGE.is_open()), (0, False), '...and no browser was started')

del LEGACY[:]
CURL['posts'] = 0
S._OU_CURL_WALL.update(fails=0, until=0.0)
S._offerup_drop_curl_session()
items, err = S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.ok(items == [] and err.startswith(S._OU_NO_BROWSER), 'search: browser-free refused + no memory -> skip')
t.eq((LEGACY, LOG['starts']), ([], 0), '...neither the page nor the old per-search browser ran')

MEM['v'] = (2048.0, 300.0)
items, err = S._offerup_fetch_via_graphql('switch', 38.03, -121.26, force_no_proxy=True)
t.eq((err, LOG['starts']), (None, 1), 'with the memory: the page is used as before')
t.ok(S._ou_browser_ok()[0], 'once the page is open it is never refused for memory it already holds')
S._OU_PAGE.shutdown()

# A whole scan on the short box: one red line, OfferUp stopped after the first term.
MEM['v'] = (512.0, 250.0)
reset_fake()
S._OU_PAGE = new_page()
S._OU_CURL_WALL.update(fails=0, until=0.0)
S._offerup_drop_curl_session()
CURL['posts'] = 0
del CONSOLE[:]
S.check_image_with_ai = lambda *a, **k: True
S.is_user_active = lambda *a, **k: True
S._zip_to_latlon = lambda *a, **k: (38.0, -121.26)
try:
    res = S.scrape_offerup_for_user(
        'mem', '95212', 25, {'switch': dict(min=None, max=None, exclusions=[], includes=[]),
                             'gameboy': dict(min=None, max=None, exclusions=[], includes=[]),
                             'ds lite': dict(min=None, max=None, exclusions=[], includes=[])},
        [], False, 'balanced', debug=True,
        log_callback=lambda u, m, k='info': CONSOLE.append((k, m)),
        known_links=set(), scan_description=False)
finally:
    S.check_image_with_ai, S.is_user_active = _o['ai'], _o['act']
    S._zip_to_latlon = _o['zip']
reds = [m for k, m in CONSOLE if k == 'error']
t.eq(res, [], 'the scan returns (no crash, no rows)')
t.eq(CURL['posts'], 1, 'OfferUp stopped after the first term (not retried for every term)')
t.eq(LOG['starts'], 0, 'no browser launched at all')
t.eq(len([m for m in reds if m.startswith('OfferUp not scanned')]), 1, 'exactly one red line says why...')
t.ok(any('262 MB free of 512 MB' in m and 'other marketplaces are unaffected' in m for m in reds),
     '...with the numbers, in plain words')
t.ok(not any('falling back to HTML' in m for m in reds), 'and no HTML-fallback browser was attempted')
S._container_memory_usage_mb = _real_mem
S._CGROUP_ROOT = '/sys/fs/cgroup'

t.done()
