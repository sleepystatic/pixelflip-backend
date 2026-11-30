# -*- coding: utf-8 -*-
"""
The REAL Playwright driver behind OfferUp's shared page (2026-11-24), in a
real local Chromium, with every request answered inside the browser by a fake
OfferUp (context.route) — nothing reaches the network.

The fake reproduces what production showed on 2026-11-23: /api/graphql is
refused (403) unless the request carries a cookie that the homepage's
JavaScript sets. That pins the real mechanics smoke_ou_browser_page.py fakes:
Playwright started and used on the page's own thread, lean refused -> full
homepage -> light page, the JS-earned cookie surviving the move to the light
page, the in-page fetch (AbortController, credentials) and a clean shutdown
that releases the browser slot.
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Suite, bootstrap

bootstrap()
import scraper_multi_user as S

t = Suite('offerup-page-driver')
try:
    from playwright.sync_api import sync_playwright  # noqa: F401
except ImportError:
    t.skip('playwright not installed in this interpreter (use .venv)')

HITS = {'home': 0, 'robots': 0, 'gql_ok': 0, 'gql_refused': 0, 'other': 0}
HOME = ('<!doctype html><html><head><title>OfferUp</title>'
        '<script>document.cookie = "ou_js_ok=1; path=/";</script></head>'
        '<body>home</body></html>')


def fake_offerup(route):
    req = route.request
    url = req.url
    if url.startswith('https://offerup.com/api/graphql'):
        cookie = (req.all_headers() or {}).get('cookie', '')
        if 'ou_js_ok=1' in cookie:
            HITS['gql_ok'] += 1
            body = json.loads(req.post_data or '{}')
            return route.fulfill(status=200, content_type='application/json',
                                 body=json.dumps({'data': {'echo': body.get('operationName')}}))
        HITS['gql_refused'] += 1
        return route.fulfill(status=403, content_type='text/html',
                             body='<title>Access blocked | OfferUp</title>')
    if url.rstrip('/') == 'https://offerup.com':
        HITS['home'] += 1
        return route.fulfill(status=200, content_type='text/html', body=HOME)
    if url.startswith('https://offerup.com/robots.txt'):
        HITS['robots'] += 1
        return route.fulfill(status=200, content_type='text/plain', body='User-agent: *\n')
    HITS['other'] += 1
    return route.abort()


_real_new_context = S._pw_new_context


def offline_context(*a, **k):
    ctx = _real_new_context(*a, **k)
    ctx.route('**/*', fake_offerup)          # registered last = runs first
    return ctx


S._pw_new_context = offline_context
for w in (S._OU_LEAN_WALL, S._OU_LIGHT_WALL, S._OU_PAGE_WALL):
    w.update(fails=0, until=0.0)
os.environ['OFFERUP_PAGE_IDLE_SEC'] = '60'

t.section('1. Real Chromium: lean refused -> homepage -> light page')
page = S._OfferUpPage()                      # the real _OfferUpPageDriver
t0 = time.time()
r = page.call(json.dumps({'operationName': 'GetModularFeed'}), timeout=180)
print('  first call: %s in %.1fs, %s' % (r.get('status'), time.time() - t0, r.get('text', '')[:80]))
t.eq(r.get('status'), 200, 'answered through the real page')
t.eq(json.loads(r.get('text') or '{}').get('data', {}).get('echo'), 'GetModularFeed',
     'the in-page fetch carried our body')
t.eq(HITS['gql_refused'], 1, 'the lean page was refused once (no JS cookie)...')
t.ok(S._ou_item_wall_open(S._OU_LEAN_WALL), '...and lean now rests')
t.eq(HITS['home'], 1, 'the homepage was loaded once (its JavaScript set the cookie)')
t.eq(page.health().get('mode'), 'light', 'then the page moved to the light page...')
t.ok(not S._ou_item_wall_open(S._OU_LIGHT_WALL), '...and the cookie survived the move (light accepted)')
t.ok(r.get('warmed_sec', 0) >= 0, 'warm-up time reported')

home_before = HITS['home']
r2 = page.call(json.dumps({'operationName': 'GetListingDetailByListingId'}), timeout=60)
t.eq((r2.get('status'), HITS['home']), (200, home_before), 'second call: same warm page, no reload')
t.eq(HITS['other'], 0, 'nothing else was requested (no request left the fake)')

t.section('2. Clean shutdown')
page.shutdown(wait=30)
t.eq(page.health()['state'], 'closed', 'the page thread exited')
free = S._BROWSER_SLOTS.acquire(blocking=False)
if free:
    S._BROWSER_SLOTS.release()
t.ok(free, 'and released the browser slot')
t.done()
