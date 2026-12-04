# -*- coding: utf-8 -*-
"""
The SCHEDULER hands every scan its description setting (2026-12-02).

Description scanning never ran in production from 2026-11-20 to 2026-12-02. The
scheduler in main() builds each scan's config from its own user_settings
SELECT, and that SELECT never named scan_description, so every scheduled scan
passed scan_description=False. get_active_users() did read and clamp it, and
smoke_pro_gate tests it there, but production never calls get_active_users().
That suite's fake cursor also returns every column whatever the SELECT asks
for, so it could not have caught this anyway.

This suite drives the REAL main() for exactly one cycle against a fake database
that answers ONLY the columns a SELECT names. It captures the configs main()
would start scans with, then runs them through the real scan body to the
marketplace scrapers' scan_description argument and to the console.

Offline: no browser, no marketplace, and any other SQL trips an assertion.
"""
import contextlib
import io
import os
import re
import sys
import time as _real_time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _harness import Suite, bootstrap

bootstrap()
import scraper_multi_user as S

t = Suite('scheduler-config')

UID = 'sched000-0000-4000-8000-000000000000'
ALL_PLATFORMS = {'craigslist': True, 'offerup': True, 'mercari': True, 'facebook': True}


def settings_row(**kw):
    """A FULL user_settings row, including columns the scheduler never selects."""
    r = {'user_id': UID, 'zip_code': '95212', 'search_radius': 100,
         'platforms': {'facebook': True}, 'ai_enabled': False,
         'ai_strictness': 'balanced', 'check_interval_minutes': 5,
         'plan_tier': 'pro', 'is_pro': True,
         'buyer_include_local': True, 'buyer_include_shipping': True,
         'scan_description': True, 'is_active': True,
         'last_scraped_ts': None,            # EXTRACT(EPOCH FROM last_scraped_at)
         # Never selected by the scheduler. If one reaches a config, the fake is
         # leaking columns and every check below could pass for the wrong reason.
         'stripe_customer_id': 'cus_not_selected', 'contact_phone': 'not-selected'}
    r.update(kw)
    return r


def term_rows():
    return [{'user_id': UID, 'search_term': term, 'is_priority': True,
             'interval_minutes': 5, 'last_scraped_ts': None}
            for term in ('gameboy', 'gameboy advance', 'gameboy advance sp')]


# ---------------------------------------------------------------- honest fake DB
SELECT_RE = re.compile(r'^SELECT (.*?) FROM (user_settings|user_search_terms)\b', re.I)
SQL_SEEN = []


def selected_columns(sql):
    """Output column names of a single-table SELECT, aliases resolved."""
    m = SELECT_RE.search(sql)
    if not m:
        return None, None
    cols = []
    for item in m.group(1).split(','):
        item = item.strip()
        alias = re.search(r'\bas\s+(\w+)$', item, re.I)
        cols.append(alias.group(1) if alias else item.split('.')[-1])
    return cols, m.group(2).lower()


class ProjectingCursor(object):
    def __init__(self, db):
        self.db, self.rows = db, []

    def execute(self, sql, args=None):
        s = ' '.join(sql.split())
        SQL_SEEN.append(s)
        cols, table = selected_columns(s)
        if not cols or 'is_active = TRUE' not in s:
            raise AssertionError('UNFAKED SQL reached the fake DB: ' + s[:140])
        source = self.db['settings'] if table == 'user_settings' else self.db['terms']
        # r[c], not r.get(c): a SELECT naming a column the fake row lacks must
        # fail loudly rather than quietly come back as None.
        self.rows = [{c: r[c] for c in cols} for r in source]

    def fetchall(self):
        return list(self.rows)

    def close(self):
        pass


class FakeConn(object):
    def __init__(self, db):
        self.db = db

    def cursor(self, cursor_factory=None):
        return ProjectingCursor(self.db)

    def close(self):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass


# ---------------------------------------------------------------- one real cycle
class _CycleDone(BaseException):
    """Ends main() after its first dispatch. BaseException, so the loop's own
    `except Exception` cannot swallow it and spin."""


class _TimeShim(object):
    """S.time during main(): real clock, but any sleep ends the run instead of
    blocking, so a cycle that dispatches nothing fails fast, not hangs."""

    def __getattr__(self, name):
        return getattr(_real_time, name)

    @staticmethod
    def sleep(sec):
        raise _CycleDone('main() went to sleep(%s) without dispatching' % sec)


def set_master(master):
    if master is None:
        os.environ.pop('DESCRIPTION_SCAN_ENABLED', None)     # as on the live service
    else:
        os.environ['DESCRIPTION_SCAN_ENABLED'] = master


DISARMED, PREFETCHED = [], []


def one_cycle(settings, master=None):
    """Run the real main() for one cycle. Returns (configs it would start, stdout)."""
    set_master(master)
    db = {'settings': settings, 'terms': term_rows()}
    started = []

    def fake_start(cfgs, run_one, cap):
        started.extend(dict(c) for c in cfgs)
        raise _CycleDone('dispatched')

    def fake_prefetch(terms, max_rows=None):
        PREFETCHED.append(sorted(terms))
        return 0, None

    names = ('get_db_connection', '_start_scrapes', 'memory_detection_report',
             '_patchright_clean_ua', '_scrape_concurrency_cap', 'mercari_prefetch_cycle',
             '_disarm_unpaid', 'time')
    saved = {n: getattr(S, n) for n in names}
    S.get_db_connection = lambda *a, **k: FakeConn(db)
    S._start_scrapes = fake_start
    S.memory_detection_report = lambda: ''
    S._patchright_clean_ua = lambda: 'Mozilla/5.0 (test)'      # never launch a browser
    S._scrape_concurrency_cap = lambda: 1
    S.mercari_prefetch_cycle = fake_prefetch
    S._disarm_unpaid = lambda uid: DISARMED.append(uid)
    S.time = _TimeShim()
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            S.main(log_callback=lambda uid, m, k='info': None)
    except _CycleDone:
        pass
    finally:
        for n, v in saved.items():
            setattr(S, n, v)
    return started, out.getvalue()


CASES = [
    # label,                                       row overrides,                         master, want
    ('Pro, toggle on, master unset (production)',  {},                                     None,   True),
    ('Pro, toggle on, master ON',                  {},                                     '1',    True),
    ('Pro, toggle off',                            {'scan_description': False},            None,   False),
    ('Pro, toggle NULL',                           {'scan_description': None},             None,   False),
    ('Basic with the toggle forced on',            {'plan_tier': 'basic', 'is_pro': False}, None,  False),
    ('is_pro, no plan_tier (resolves to Basic)',   {'plan_tier': None, 'is_pro': True},    None,   False),
    ('Pro, toggle on, master OFF',                 {},                                     '0',    False),
]

t.section('1. The real scheduler (one main() cycle) hands the scan its description setting')
for label, over, master, want in CASES:
    del SQL_SEEN[:]
    started, out = one_cycle([settings_row(**over)], master)
    if not started:
        print('    main() output:\n' + '\n'.join('      ' + ln for ln in out.splitlines()[-8:]))
    t.eq(len(started), 1, '%s: main() dispatched one scan' % label)
    t.eq(started[0].get('scan_description') if started else 'no scan',
         want, '%s -> scan_description=%s' % (label, want))

started, _ = one_cycle([settings_row()])
cfg = started[0] if started else {}
t.ok('stripe_customer_id' not in cfg and 'contact_phone' not in cfg,
     'the fake answers ONLY selected columns (an unselected one never reaches the config)')
t.ok(any('scan_description' in s for s in SQL_SEEN if 'FROM user_settings' in s),
     "the scheduler's own user_settings SELECT names scan_description")
t.eq(DISARMED, [], 'no armed row was disarmed (every case had a paid plan)')
t.eq(PREFETCHED, [], 'no Mercari prefetch for a Facebook-only user')

t.section('2. get_active_users() agrees, through the same honest fake')
_real_conn = S.get_db_connection
for label, over, master, want in CASES:
    set_master(master)
    db = {'settings': [settings_row(**over)], 'terms': []}
    S.get_db_connection = lambda *a, **k: FakeConn(db)
    try:
        users = S.get_active_users()
    finally:
        S.get_db_connection = _real_conn
    t.eq(bool(users and users[0].get('scan_description')), want, '%s -> %s' % (label, want))

t.section('3. The scan body passes it to every marketplace, and the console says so')
GOT, LOGS = {}, []


def make_platform(label):
    def stub(*a, **k):
        GOT[label] = k.get('scan_description')
        return []
    return stub


def no_db(*a, **k):
    raise AssertionError('the scan body touched the database')


def scan(cfg, terms):
    """The real _scrape_for_user_impl over stubbed marketplaces and storage."""
    GOT.clear()
    del LOGS[:]
    names = ('scrape_craigslist_for_user', 'scrape_offerup_for_user',
             'scrape_mercari_for_user', 'scrape_facebook_for_user',
             'get_user_search_terms', 'get_seen_listings', 'get_blocked_links_and_fingerprints',
             'get_recent_listing_signatures', 'get_user_exclusions',
             'get_user_notification_prefs', 'save_listings_bulk', 'stamp_terms_scraped',
             'is_user_active', 'reset_geocode_budget', 'get_alerted_links',
             'record_alerted_listings', 'get_db_connection')
    saved = {n: getattr(S, n) for n in names}
    S.scrape_craigslist_for_user = make_platform('Craigslist')
    S.scrape_offerup_for_user = make_platform('OfferUp')
    S.scrape_mercari_for_user = make_platform('Mercari')
    S.scrape_facebook_for_user = make_platform('Facebook')
    S.get_user_search_terms = lambda uid: {
        term: {'min': None, 'max': None, 'includes': inc, 'exclusions': exc,
               'is_priority': True, 'interval_minutes': 5, 'last_scraped_ts': 0.0}
        for term, inc, exc in terms}
    S.get_seen_listings = lambda uid: set()
    S.get_blocked_links_and_fingerprints = lambda uid: (set(), set())
    S.get_recent_listing_signatures = lambda *a, **k: set()
    S.get_user_exclusions = lambda uid: []
    S.get_user_notification_prefs = lambda uid: {}
    S.save_listings_bulk = lambda uid, rows: set()
    S.stamp_terms_scraped = lambda uid, terms: None
    S.is_user_active = lambda *a, **k: True
    S.reset_geocode_budget = lambda *a, **k: None
    S.get_alerted_links = lambda uid: set()
    S.record_alerted_listings = lambda uid, rows: None
    S.get_db_connection = no_db
    try:
        S._scrape_for_user_impl(dict(cfg), debug=True,
                                log_callback=lambda uid, m, k='info': LOGS.append((m, k)))
    finally:
        for n, v in saved.items():
            setattr(S, n, v)


def desc_lines():
    return [m for m, _ in LOGS if m.startswith('Description scan:')]


BRYANS_TERMS = [('gameboy', ['console'], []),           # include only
                ('gameboy advance', [], []),            # neither: no body bought
                ('gameboy advance sp', ['sp'], [])]     # include only

on_cfg = one_cycle([settings_row(platforms=ALL_PLATFORMS)])[0]
t.eq(len(on_cfg), 1, 'scheduler dispatched the all-marketplace Pro user')
t.eq(PREFETCHED[-1:], [['gameboy', 'gameboy advance', 'gameboy advance sp']],
     '...through the (stubbed) Mercari prefetch, so that path ran too')
set_master(None)
scan(on_cfg[0] if on_cfg else {}, BRYANS_TERMS)
t.eq(GOT, {'Craigslist': True, 'OfferUp': True, 'Mercari': True, 'Facebook': True},
     'toggle on: all four marketplaces get scan_description=True')
t.eq(len(desc_lines()), 1, '...and the console gets ONE "Description scan" line')
t.ok(bool(desc_lines()) and desc_lines()[0].startswith(
    "Description scan: on for 'gameboy', 'gameboy advance sp' (terms with include or exclude words)."),
     '...naming exactly the terms with include/exclude words: %r' % (desc_lines()[:1],))
active = [i for i, (m, _) in enumerate(LOGS) if m.startswith('Active terms')]
first_desc = [i for i, (m, _) in enumerate(LOGS) if m.startswith('Description scan:')]
t.ok(bool(active and first_desc) and first_desc[0] == active[0] + 1,
     '...right after the "Active terms" line')

scan(on_cfg[0] if on_cfg else {}, [('gameboy', [], []), ('gameboy advance', [], ['broken'])])
t.ok(bool(desc_lines()) and desc_lines()[0].startswith(
    "Description scan: on for 'gameboy advance' ("),
     'an exclude-only term counts too; a term with neither does not')

scan(on_cfg[0] if on_cfg else {}, [('gameboy', [], []), ('gameboy advance', [], [])])
t.eq(GOT.get('Facebook'), True, 'toggle on, no term has include/exclude words: still passed on')
t.eq(desc_lines(), [], '...but no "Description scan" line (nothing would be read)')

off_cfg = one_cycle([settings_row(platforms=ALL_PLATFORMS, scan_description=False)])[0]
scan(off_cfg[0] if off_cfg else {}, BRYANS_TERMS)
t.eq(GOT, {'Craigslist': False, 'OfferUp': False, 'Mercari': False, 'Facebook': False},
     'toggle off: all four marketplaces get scan_description=False')
t.eq(desc_lines(), [], '...and no "Description scan" line')

set_master(None)
t.done()
