import time
import tempfile
import shutil
import traceback
import os
import sys
import re
import json
import hashlib
import threading
import queue
import functools
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import requests
import psycopg2
from psycopg2 import errorcodes
from psycopg2.extras import RealDictCursor
from urllib.parse import urlparse, quote, quote_plus, urlencode, unquote, parse_qs
from datetime import datetime, timezone, timedelta
from bs4 import BeautifulSoup
from dotenv import load_dotenv
import search_cache

load_dotenv()

# Console output must never be able to raise. This module prints emoji in
# several places, including INSIDE the per-platform exception handler ("one
# marketplace failing is not the scrape failing"). On a Windows console, whose
# default encoding is cp1252, that print raises UnicodeEncodeError from within
# the handler and converts a handled platform failure into an unhandled one that
# kills the whole scrape — the exact opposite of what the handler is for.
# Render's stdout is UTF-8 so this is a no-op there; locally it degrades an
# unencodable character to '?' instead of taking the run down.
try:
    sys.stdout.reconfigure(errors='replace')
    sys.stderr.reconfigure(errors='replace')
except Exception:
    pass

print("Multi-user scraper loaded", flush=True)


def _startup_environment_check():
    """
    Fail loudly at import time if the browser deps are missing.

    Without this the failure is silent and deeply misleading: every browser
    scraper returns an empty string, the dashboard reports "0 rows", and it
    looks like the sites are blocking us rather than the process simply
    lacking Playwright. This is what happens when the backend is started with
    a system Python instead of the project venv.
    """
    _sys = sys
    problems = []
    try:
        import playwright  # noqa: F401
    except ImportError:
        problems.append('playwright (Facebook, OfferUp, Mercari fallback)')
    try:
        import patchright  # noqa: F401
    except ImportError:
        problems.append('patchright (Mercari)')

    if problems:
        print('=' * 78, flush=True)
        print('!! SCRAPER DEPENDENCIES MISSING — browser scrapers WILL return 0 results', flush=True)
        print(f'!! python: {_sys.executable}', flush=True)
        for p in problems:
            print(f'!!   missing: {p}', flush=True)
        print('!! Start the backend with the project venv instead:', flush=True)
        print('!!   .venv\\Scripts\\python.exe app.py', flush=True)
        print('=' * 78, flush=True)
    return not problems


_startup_environment_check()

# Users currently in scrape_for_user (same process as Flask when
# ENABLE_SCRAPER_THREAD=1). Maps user_id -> start time so a scrape that hangs
# can't pin the dashboard in "SCRAPING..." forever: entries older than
# SCRAPE_STALE_SECONDS are ignored. `user_id in SCRAPING_USERS` still works
# because this is a dict.
SCRAPING_USERS = {}
_SCRAPING_LOCK = threading.Lock()

try:
    SCRAPE_STALE_SECONDS = int(os.getenv('SCRAPE_STALE_SECONDS', '1800'))
except ValueError:
    SCRAPE_STALE_SECONDS = 1800

# Browser/network failures happen deep inside the fetch helpers, which have no
# log_callback of their own. Printing them only reaches the server terminal, so
# a user watching the dashboard sees "0 rows" with no reason. Stash the active
# callback per-thread (each user's scrape runs on its own thread) so low-level
# errors reach the dashboard too.
_LOG_STATE = threading.local()


def _set_active_log(user_id, log_callback):
    _LOG_STATE.user_id = user_id
    _LOG_STATE.cb = log_callback


def _emit(message, level='error'):
    """Print to the server log AND surface to the dashboard when possible."""
    print(message, flush=True)
    cb = getattr(_LOG_STATE, 'cb', None)
    uid = getattr(_LOG_STATE, 'user_id', None)
    if cb and uid is not None:
        try:
            cb(uid, message, level)
        except Exception:
            pass


def scrape_lease_sec():
    """
    How long a claim is held before anyone else may take the user.

    Must exceed the worst honest scrape or a slow-but-healthy run gets stolen
    mid-flight and scraped twice — the thing the lease exists to prevent.
    Production scrapes measured 184-247s, so 900s leaves a wide margin without
    stranding a user for long if a worker dies.
    """
    try:
        return max(60, int(os.getenv('SCRAPE_LEASE_SEC', '900')))
    except (TypeError, ValueError):
        return 900


def claim_user_for_scrape(user_id, lease_sec=None):
    """
    Try to become the one instance scraping `user_id`. True if we won it.

    ONE conditional UPDATE does the whole thing. That is the point: a
    read-then-write ("is it claimed? no? claim it") leaves a window where two
    instances both read 'no' and both proceed, which is exactly the bug being
    fixed. Postgres settles it inside a single statement instead.

    Returns True when there was NO live claim and we installed ours. A worker
    that loses simply skips that user this cycle; another instance has them.

    Fails OPEN: if the database cannot be reached the scrape still runs. A
    scraper that refuses to work whenever the lease table is unhappy is worse
    than one that occasionally double-scrapes, and single-instance deployments —
    which is everyone today — are unaffected either way.
    """
    lease = int(lease_sec or scrape_lease_sec())
    conn = cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return True
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE user_settings
               SET scrape_claimed_until = NOW() + (%s * INTERVAL '1 second')
             WHERE user_id = %s
               AND (scrape_claimed_until IS NULL OR scrape_claimed_until < NOW())
            RETURNING user_id
            """,
            (lease, str(user_id)),
        )
        won = cursor.fetchone() is not None
        conn.commit()
        return won
    except Exception as e:
        print(f"[lease] claim failed for {str(user_id)[:8]} ({e}) — scraping anyway",
              flush=True)
        return True
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            conn.close()


def release_user_scrape_claim(user_id):
    """
    Hand the user back immediately rather than waiting out the lease.

    Only ever clears OUR claim conceptually — in practice any instance clearing
    a finished scrape is correct, and the expiry is the real safety net for the
    case this never runs at all (an OOM-killed worker).
    """
    conn = cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE user_settings SET scrape_claimed_until = NULL WHERE user_id = %s",
            (str(user_id),),
        )
        conn.commit()
    except Exception as e:
        # Not fatal: the lease expires on its own. Worst case the user waits
        # out the remainder before their next scan.
        print(f"[lease] release failed for {str(user_id)[:8]}: {e}", flush=True)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            conn.close()


def set_user_scraping(user_id, active):
    with _SCRAPING_LOCK:
        if active:
            SCRAPING_USERS[user_id] = time.time()
        else:
            SCRAPING_USERS.pop(user_id, None)


def is_user_scraping(user_id):
    """
    True only while a scrape is genuinely in flight.

    A hung run (a browser that never returns, a killed thread) used to leave
    the flag set permanently, which reads as "stuck on and won't stop" in the
    UI and makes the scheduler skip that user on every later cycle. Treat an
    entry older than SCRAPE_STALE_SECONDS as dead and clear it.
    """
    with _SCRAPING_LOCK:
        started = SCRAPING_USERS.get(user_id)
        if started is None:
            return False
        if time.time() - started > SCRAPE_STALE_SECONDS:
            SCRAPING_USERS.pop(user_id, None)
            print(f"[scrape] clearing stale in-progress flag for {user_id}", flush=True)
            return False
        return True


_ACTIVE_CACHE = {}          # user_id -> (checked_at, is_active)
try:
    _ACTIVE_CACHE_TTL = float(os.getenv('ACTIVE_CHECK_TTL_SEC', '3'))
except ValueError:
    _ACTIVE_CACHE_TTL = 3.0


def _invalidate_active_cache(user_id=None):
    """Call after anything that flips is_active so STOP still feels immediate."""
    if user_id is None:
        _ACTIVE_CACHE.clear()
    else:
        _ACTIVE_CACHE.pop(user_id, None)


def is_user_active(user_id, force=False):
    """
    Live check used for mid-scrape abort support.

    Cached for a few seconds because this is called once PER LISTING in the
    result loop, and each uncached call opens a fresh TLS connection to Supabase
    — measured at ~350ms, so a 295-listing scrape spent ~103 seconds doing
    nothing but asking "are we still on?".

    A few seconds of staleness is harmless here: the worst case is that a scrape
    processes a couple more listings after STOP before noticing, and every
    platform boundary passes force=True so the big waits are never stale.
    """
    now = time.time()
    if not force:
        hit = _ACTIVE_CACHE.get(user_id)
        if hit and (now - hit[0]) < _ACTIVE_CACHE_TTL:
            return hit[1]

    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT is_active FROM user_settings WHERE user_id = %s", (user_id,))
        row = cursor.fetchone()
        active = True if row is None else bool(row[0])
        _ACTIVE_CACHE[user_id] = (now, active)
        return active
    except Exception:
        # Fail open, and cache it: a DB blip must not abort a running scrape,
        # and must not make every subsequent check retry the dead connection.
        _ACTIVE_CACHE[user_id] = (now, True)
        return True
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


# ===========================
# DATABASE CONNECTION
# ===========================
def get_db_connection():
    """
    Get a database connection, retrying briefly on transient failures.

    Without this, a momentary DNS or network blip reaching Supabase raises on
    the scrape's very first query. The scrape then dies in milliseconds, and
    because the finish stamp is written in a finally block, the user's next-scan
    countdown starts as though a scan had happened — they silently lose an
    interval to a hiccup. A couple of short retries makes that survivable.
    """
    database_url = os.getenv('DATABASE_URL')
    if not database_url:
        raise Exception("DATABASE_URL not set")

    try:
        attempts = int(os.getenv('DB_CONNECT_RETRIES', '3'))
    except ValueError:
        attempts = 3

    # Borrowed from the shared pool rather than dialled fresh: the handshake to
    # Supabase costs ~287ms against ~44ms for the query, and once users are
    # scraped in parallel a connection-per-call also blows the pooler's client
    # limit. conn.close() returns it to the pool, so callers are unchanged.
    from db_pool import get_pooled_connection

    last_err = None
    conn = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            conn = get_pooled_connection()
            break
        except (psycopg2.OperationalError, RuntimeError) as e:
            last_err = e
            if attempt >= attempts:
                break
            wait = 2 ** (attempt - 1)  # 1s, 2s
            print(f"[db] connect failed ({str(e).strip()[:90]}) — retry {attempt}/{attempts - 1} in {wait}s",
                  flush=True)
            time.sleep(wait)
    if conn is None:
        raise last_err if last_err else Exception('Database connection failed')
    from db_schema import schema_ensure_enabled
    if not schema_ensure_enabled():
        # SCHEMA_ENSURE=0 (the test harness sets it): never apply migrations from
        # a test run. smoke_scrape_lease uses the REAL database, and on 2026-11-20
        # this chain applied migration 018 to production days before it shipped.
        return conn
    try:
        from db_schema import (ensure_buyer_delivery_columns, ensure_listing_uniqueness_per_user,
                               ensure_priority_term_columns, ensure_term_interval_column,
                               ensure_scraper_state_table, ensure_term_include_table,
                               ensure_scan_description_column, ensure_scrape_lease_column,
                               ensure_alerted_listings_table)
        ensure_buyer_delivery_columns(conn)
        # save_listing lives in this module and targets ON CONFLICT (user_id, link),
        # so the matching index has to be guaranteed on the scraper's own
        # connection — test_scraper.py never goes through app.py's.
        ensure_listing_uniqueness_per_user(conn)
        # The scheduler reads is_priority / last_scraped_at on every cycle, and
        # the worker may reach the database before app.py ever does.
        ensure_priority_term_columns(conn)
        # Same reason, for interval_minutes (migration 012). The master cycle
        # selects it on the FIRST cycle, seconds after start-up — long before
        # any HTTP request has caused app.py to run its own ensure chain. Miss
        # this and every cycle dies on UndefinedColumn, which surfaces as a
        # scanner that says "armed" and then never scrapes anything.
        ensure_term_interval_column(conn)
        # Mercari's captured bearer lives here so one capture serves every
        # instance — and so a machine with no room for Chrome can still scrape.
        ensure_scraper_state_table(conn)
        # Per-term include keywords. Read on every scrape, so the scraper's own
        # connection has to guarantee the table exists — same reason as above.
        ensure_term_include_table(conn)
        # Same reason again, for scan_description (migration 015).
        # The scheduler in main() SELECTs the column on its very first cycle (as
        # does get_active_users()), and the
        # scraper thread starts at app.py IMPORT time — before any HTTP request
        # has caused app.py to run its own ensure chain. Miss this and the query
        # dies on UndefinedColumn, which surfaces as a scanner that says "armed"
        # and then never scrapes anything.
        ensure_scan_description_column(conn)
        # Migration 016. The scheduler claims users on its FIRST cycle, so this
        # has to exist before any scrape is attempted — same reason as every
        # other column in this chain.
        ensure_scrape_lease_column(conn)
        # Persistent alert dedup. _scrape_for_user_impl reads it at the start of
        # every scrape (get_alerted_links) and writes it after saving, so the
        # scraper's own connection must guarantee the table — same reason as the
        # rest of this chain.
        ensure_alerted_listings_table(conn)
        # Migration 018 adds user_settings columns. The scraper never reads them,
        # but the rule for user_settings columns is "ensure in BOTH chains": the
        # scraper thread can reach the database before app.py's chain has run.
        from db_schema import ensure_trial_tracking
        ensure_trial_tracking(conn)
    except Exception as schema_err:
        print(f"Schema ensure (buyer prefs) warning: {schema_err}", flush=True)
    return conn


# ===========================
# USER DATA FUNCTIONS
# ===========================
def get_active_users():
    """
    Get all users with active scraping enabled.

    try/finally is load-bearing, not style: without it a query that raises
    leaks the connection, and Supabase's session-mode pooler allows only 15.
    Fifteen leaks and every request 500s with 'max clients reached'.
    """
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute('''
            SELECT user_id, zip_code, search_radius, platforms,
                   ai_enabled, ai_strictness, check_interval_minutes,
                   plan_tier, is_pro,
                   buyer_include_local, buyer_include_shipping,
                   scan_description
            FROM user_settings
            WHERE is_active = TRUE
        ''')

        users = []
        for row in cursor.fetchall():
            tier = (row.get('plan_tier') or '').strip().lower()
            if tier not in ('basic', 'pro'):
        # is_pro with no plan_tier means they paid for SOMETHING but the
        # record does not say what. Resolve DOWN to the cheapest paid tier:
        # guessing 'pro' hands the most expensive plan to anyone whose row
        # was written by a path other than Stripe (a manual grant, a
        # pre-beta flag, a restored backup). Migration 017 made every
        # legacy row explicit, so this now only governs genuinely new
        # ambiguity. 'inactive' would be the opposite mistake — cutting
        # off someone who is actually paying.
                tier = 'basic' if row.get('is_pro') else 'inactive'
            # Pro-only AI image pipeline (Basic never runs Vision, regardless of DB flag)
            eff_ai = bool(row.get('ai_enabled')) and tier == 'pro'

            users.append({
                'user_id': row['user_id'],
                'zip_code': row['zip_code'] or '95212',
                'search_radius': row['search_radius'] or 25,
                'platforms': _coerce_platforms_dict(row.get('platforms')),
                'buyer_include_local': bool(row.get('buyer_include_local', True)),
                'buyer_include_shipping': bool(row.get('buyer_include_shipping', True)),
                'ai_enabled': eff_ai,
                'ai_strictness': row['ai_strictness'] or 'balanced',
                'check_interval': row['check_interval_minutes'] or 10,
                'plan_tier': tier,
                # Pro-gated here as well as on save, for the same reason
                # eff_ai is: a row that predates a downgrade, or one edited
                # directly, must not buy a fetch-per-listing on three
                # marketplaces. Same helper as the scheduler in main().
                'scan_description': _scan_description_allowed(row, tier),
            })
        return users
    finally:
        cursor.close()
        conn.close()


def _disarm_unpaid(user_id):
    """
    Switch OFF the scanner of an armed account that has no paid plan.

    /api/start refuses to arm such an account; this catches the rest: rows armed
    before that check existed, rows edited by hand, and subscriptions that lapse
    while the scanner is on (customer.subscription.deleted sets plan_tier to
    'inactive' but leaves is_active alone). Switching it off, rather than
    skipping it every cycle, keeps the dashboard truthful (stopped, not
    running) and frees its capacity spot; re-subscribing and pressing START
    resumes it. Returns True when it switched something off.
    """
    conn = get_db_connection()
    if conn is None:
        return False
    try:
        cur = conn.cursor()
        cur.execute("UPDATE user_settings SET is_active = FALSE "
                    "WHERE user_id = %s AND is_active = TRUE;", (user_id,))
        changed = cur.rowcount > 0
        conn.commit()
        cur.close()
    except Exception as e:
        print(f"  ⚠ could not switch off unpaid scanner {str(user_id)[:8]}: {e}", flush=True)
        return False
    finally:
        conn.close()
    _invalidate_active_cache(user_id)
    if changed:
        print(f"  ⏹ {str(user_id)[:8]}: scanner switched off (no paid plan)", flush=True)
        try:
            import scrape_logs
            scrape_logs.add_log(user_id, "Scanner stopped: this account has no active plan. "
                                         "Choose Basic or Pro, then press START.", 'error')
        except Exception:
            pass
    return changed


def get_user_search_terms(user_id):
    """
    Search terms with their price bounds and their own exclusion keywords.

    A NULL bound means "any price" and must stay None — coercing it to 0.0
    would turn an unbounded search into one that matches nothing.
    """
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('SELECT search_term, min_price, max_price, is_priority, '
                       'interval_minutes, '
                       'EXTRACT(EPOCH FROM last_scraped_at) '
                       'FROM user_search_terms WHERE user_id = %s', (user_id,))
        terms = {
            row[0]: {
                'min': float(row[1]) if row[1] is not None else None,
                'max': float(row[2]) if row[2] is not None else None,
                'exclusions': [],
                # Include keywords are OR'd: a listing survives if it matches
                # ANY of them. Empty means "no positive filter", not "match
                # nothing" — see is_excluded().
                'includes': [],
                # is_priority is derived from the interval now and kept only so
                # a rollback still finds the column populated.
                'is_priority': bool(row[3]),
                'interval_minutes': (int(row[4]) if row[4] is not None
                                     else DEFAULT_TERM_INTERVAL_MINUTES),
                'last_scraped_ts': float(row[5]) if row[5] is not None else 0.0,
            }
            for row in cursor.fetchall()
        }

        cursor.execute(
            'SELECT keyword, search_term FROM user_exclusions WHERE user_id = %s AND search_term IS NOT NULL',
            (user_id,),
        )
        for keyword, term in cursor.fetchall():
            if term in terms:
                terms[term]['exclusions'].append(keyword)

        # Separate query rather than a join: a term with three excludes and two
        # includes would otherwise come back as six rows to de-duplicate.
        try:
            cursor.execute(
                'SELECT keyword, search_term FROM user_includes '
                'WHERE user_id = %s AND search_term IS NOT NULL',
                (user_id,),
            )
            for keyword, term in cursor.fetchall():
                if term in terms:
                    terms[term]['includes'].append(keyword)
        except Exception as e:
            # A missing table (migration 014 not applied yet) must not take the
            # whole scrape down — no includes simply means no positive filter.
            conn.rollback()
            print(f"[terms] include keywords unavailable: {e}", flush=True)
        return terms
    finally:
        cursor.close()
        conn.close()


def get_user_exclusions(user_id):
    """
    Deprecated: exclusions are per search term now and travel inside
    get_user_search_terms(). Kept so the scrape call signature is unchanged.
    """
    return []


def get_seen_listings(user_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('SELECT DISTINCT link FROM listings WHERE user_id = %s', (user_id,))
        return set(row[0] for row in cursor.fetchall())
    finally:
        cursor.close()
        conn.close()


def get_user_notification_prefs(user_id):
    """notification_channels + contact_phone for new-listing alerts (delivery wired separately)."""
    default_ch = {'email': True, 'sms': False, 'push': False}
    try:
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        try:
            cursor.execute(
                "SELECT notification_channels, contact_phone FROM user_settings WHERE user_id = %s",
                (user_id,),
            )
            row = cursor.fetchone()
        finally:
            cursor.close()
            conn.close()
        if not row:
            return {'notification_channels': default_ch, 'contact_phone': None}
        ch = row.get('notification_channels') or {}
        if isinstance(ch, str):
            try:
                ch = json.loads(ch)
            except Exception:
                ch = {}
        if not isinstance(ch, dict):
            ch = {}
        norm = {
            'email': bool(ch.get('email', True)),
            'sms': bool(ch.get('sms', False)),
            'push': bool(ch.get('push', False)),
        }
        return {'notification_channels': norm, 'contact_phone': row.get('contact_phone')}
    except Exception:
        return {'notification_channels': default_ch, 'contact_phone': None}


def get_user_auth_email(user_id):
    """Supabase auth email for Mailgun alerts (requires DB role to read auth.users)."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('SELECT email FROM auth.users WHERE id = %s::uuid', (user_id,))
            row = cursor.fetchone()
            return (row[0] or '').strip() if row else None
        finally:
            cursor.close()
            conn.close()
    except Exception:
        return None


def warn_descriptions_unavailable(platform, fetched, missing, log_callback, user_id):
    """
    Say plainly, in red, when description scanning produced NOTHING on a platform.

    This is the gap that kept DESCRIPTION_SCAN_ENABLED switched off. OfferUp's
    item pages started returning 403 and its descriptions quietly became None.
    Every cheaper filter still ran, so the scan looked entirely normal while that
    one platform had fallen back to matching titles only.

    The all-or-nothing rule was never really that every platform must work — it
    was that the user must be able to TELL. A platform that degrades loudly is
    survivable. One that degrades silently is not, because the user cannot know
    whether the listing they wanted was filtered out or simply never examined.

    Only fires when the platform got nothing at all. A scan that read some bodies
    and missed others is ordinary — sellers leave descriptions blank — and
    warning about that would train the user to ignore the line that matters.
    """
    if not log_callback or fetched or not missing:
        return
    log_callback(
        user_id,
        "%s: descriptions unavailable this scan (%d listing%s checked) %s its "
        "keyword filters matched TITLES ONLY. Your other marketplaces are "
        "unaffected." % (platform, missing, '' if missing == 1 else 's', '—'),
        'error',
    )


# ---------------------------------------------------------------------------
# Description cache for Facebook and Mercari (2026-12-02)
# ---------------------------------------------------------------------------
# (platform, item id) -> (stored_at, body text; '' = the seller wrote nothing).
#
# A listing whose DESCRIPTION filtered it out is never saved, so known_links
# cannot skip it, and every scan bought its item page again: every five
# minutes, for as long as it stayed in the search results. That is ~170KB and
# ~4s per page on Facebook through the metered residential proxy, ~232KB on
# Mercari, and the same item pages hit over and over is the pattern most likely
# to look automated. OfferUp has had this cache since 2026-11-23
# (_OU_DETAIL_CACHE); Craigslist reads its body from a page it fetches anyway.
#
# The TEXT is stored, never the verdict, so every scan re-judges the listing
# against the user's CURRENT keywords, and one read serves every user who meets
# that listing. Only an answer about the listing asked for is stored (its own
# record was on the page): never a wall, a challenge, a failed fetch or a page
# that did not carry it. Those are retried on the next scan, as before.
#
# The cost is staleness: a seller's edit is seen up to one TTL late.
# DESCRIPTION_CACHE_TTL_SEC=0 turns the cache off.
_DESC_CACHE = {}
_DESC_CACHE_LOCK = threading.Lock()
_DESC_CACHE_MAX = 4000


def _desc_cache_ttl():
    """Seconds a description is reused. Default 6h, like OfferUp's."""
    try:
        return float(os.getenv('DESCRIPTION_CACHE_TTL_SEC', '21600'))
    except ValueError:
        return 21600.0


def _desc_cache_get(platform, item_id):
    """The remembered body ('' = the seller left it blank), or None."""
    ttl = _desc_cache_ttl()
    if not item_id or ttl <= 0:
        return None
    key = (platform, str(item_id))
    with _DESC_CACHE_LOCK:
        hit = _DESC_CACHE.get(key)
        if hit is None:
            return None
        if time.time() - hit[0] > ttl:
            del _DESC_CACHE[key]
            return None
        return hit[1]


def _desc_cache_put(platform, item_id, description):
    """Remember one ANSWERED read. Callers must not store a failure."""
    ttl = _desc_cache_ttl()
    if not item_id or ttl <= 0:
        return
    with _DESC_CACHE_LOCK:
        now = time.time()
        _DESC_CACHE[(platform, str(item_id))] = (now, description or '')
        if len(_DESC_CACHE) > _DESC_CACHE_MAX:
            # Expired entries first (a get only removes the one it touches),
            # then the oldest, down to 90% so this is not a sort on every put.
            for k in [k for k, v in _DESC_CACHE.items() if now - v[0] > ttl]:
                del _DESC_CACHE[k]
            keep = int(_DESC_CACHE_MAX * 0.9)
            if len(_DESC_CACHE) > keep:
                oldest = sorted(_DESC_CACHE, key=lambda k2: _DESC_CACHE[k2][0])
                for k in oldest[:len(_DESC_CACHE) - keep]:
                    del _DESC_CACHE[k]


def _notify_scrape_digest(user_id, new_listings, prefs, log_callback=None,
                          first_scan=False):
    """One email/SMS per scrape with all new matches (avoids inbox flooding)."""
    if not new_listings:
        return
    from listing_notifications import dispatch_scrape_digest_notifications

    ch = prefs.get('notification_channels') or {}
    if not any(ch.get(k) for k in ('email', 'sms', 'push')):
        return
    email = get_user_auth_email(user_id)
    errs = dispatch_scrape_digest_notifications(user_id, new_listings, prefs, user_email=email,
                                               first_scan=first_scan)
    if errs:
        line = 'Notify issues: ' + '; '.join(errs)
        print(f"📣 user={str(user_id)[:10]}… {line}", flush=True)
        if log_callback:
            log_callback(user_id, line, 'error')
    elif log_callback:
        n = len(new_listings)
        ch_bits = [k for k in ('email', 'sms') if ch.get(k)]
        if ch_bits:
            log_callback(
                user_id,
                f"Sent digest alert ({n} listing{'s' if n != 1 else ''}) via {', '.join(ch_bits)}.",
                'info',
            )


def _title_fingerprint(title):
    cleaned = re.sub(r'[^a-z0-9\s]', ' ', (title or '').lower())
    tokens = [t for t in cleaned.split() if len(t) > 1 and t not in {'the', 'and', 'for', 'with'}]
    if not tokens:
        return ''
    core = ' '.join(sorted(tokens)[:10])
    return hashlib.sha1(core.encode('utf-8')).hexdigest()[:20]


def get_blocked_links_and_fingerprints(user_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    blocked_links = set()
    blocked_fingerprints = set()
    try:
        cursor.execute(
            "SELECT link, title_fingerprint FROM listings_feedback WHERE user_id = %s",
            (user_id,)
        )
        for link, fp in cursor.fetchall():
            if link:
                blocked_links.add(link)
            if fp:
                blocked_fingerprints.add(fp)
    except Exception:
        pass
    finally:
        cursor.close()
        conn.close()
    return blocked_links, blocked_fingerprints


def get_recent_listing_signatures(user_id):
    conn = get_db_connection()
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute(
            """
            SELECT COALESCE(title_fingerprint, '') AS title_fingerprint, price
            FROM listings
            WHERE user_id = %s
              AND created_at >= NOW() - INTERVAL '14 days'
            """,
            (user_id,)
        )
        rows = cursor.fetchall()
    except Exception:
        rows = []
    finally:
        cursor.close()
        conn.close()
    return rows


def _alerted_retention_days():
    try:
        return max(1, int(os.getenv('ALERTED_RETENTION_DAYS', '60')))
    except ValueError:
        return 60


def get_alerted_links(user_id):
    """
    Links this user has ALREADY been alerted about, within the retention window.

    This is the dedup that `listings` cannot provide on its own: `listings` is
    purged after 7 days, so a still-live listing re-appears as "new" after that
    and re-alerts. These links are held for ALERTED_RETENTION_DAYS (default 60,
    longer than Facebook's 45-day max), so a listing is alerted at most once for
    as long as it stays up. Fails OPEN — an empty set on any DB error means the
    worst case is one duplicate alert, never a scrape that refuses to run.
    """
    conn = cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return set()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT link FROM alerted_listings "
            "WHERE user_id = %s "
            "  AND first_alerted_at >= NOW() - (%s * INTERVAL '1 day')",
            (user_id, _alerted_retention_days()),
        )
        return {r[0] for r in cursor.fetchall()}
    except Exception as e:
        print(f"get_alerted_links warning for {str(user_id)[:8]}: {e}", flush=True)
        return set()
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


def record_alerted_listings(user_id, listings):
    """
    Record that these listings have now been alerted, so no later scrape alerts
    them again while they stay live. ON CONFLICT DO NOTHING keeps the ORIGINAL
    first_alerted_at, so retention is measured from the first alert, not the most
    recent sighting. Never raises: a missed record costs one possible future
    duplicate, which is strictly better than failing the scrape after the user
    was already (correctly) notified.
    """
    if not listings:
        return
    from psycopg2.extras import execute_values
    conn = cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return
        cursor = conn.cursor()
        rows = [(user_id, l['link'], l.get('title_fingerprint')) for l in listings if l.get('link')]
        if not rows:
            return
        execute_values(
            cursor,
            "INSERT INTO alerted_listings (user_id, link, title_fingerprint) "
            "VALUES %s ON CONFLICT (user_id, link) DO NOTHING",
            rows, page_size=200,
        )
        conn.commit()
    except Exception as e:
        if conn:
            conn.rollback()
        print(f"record_alerted_listings warning for {str(user_id)[:8]}: {e}", flush=True)
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


def save_listing(user_id, listing):
    """Persist listing; `console_type` column holds the matched search term (legacy name)."""
    # Bound before the try so the finally can reference them even when
    # get_db_connection() itself raises.
    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        try:
            cursor.execute('''
                INSERT INTO listings (user_id, title, price, link, platform, console_type, threshold, image_url, location, title_fingerprint, listed_at, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (user_id, link) DO NOTHING
            ''', (
            user_id, listing['title'], listing['price'], listing['link'], listing['platform'], listing.get('console_type'),
            listing.get('threshold'), listing.get('image_url'), listing.get('location'), listing.get('title_fingerprint'),
            listing.get('listed_at')))
        except psycopg2.ProgrammingError as e:
            conn.rollback()
            if e.pgcode != errorcodes.UNDEFINED_COLUMN and 'listed_at' not in str(e):
                raise
            cursor.execute('''
                INSERT INTO listings (user_id, title, price, link, platform, console_type, threshold, image_url, location, title_fingerprint, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (user_id, link) DO NOTHING
            ''', (
            user_id, listing['title'], listing['price'], listing['link'], listing['platform'], listing.get('console_type'),
            listing.get('threshold'), listing.get('image_url'), listing.get('location'), listing.get('title_fingerprint')))
        inserted = cursor.rowcount > 0
        conn.commit()
        return inserted
    except Exception as e:
        print(f"❌ Save error: {e}", flush=True)
        return False
    finally:
        # Previously closed only on the success path, so any raise leaked a
        # pooler slot — 15 of those and every request 500s.
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


_BULK_COLUMNS = ('user_id', 'title', 'price', 'link', 'platform', 'console_type',
                 'threshold', 'image_url', 'location', 'title_fingerprint', 'listed_at')


def save_listings_bulk(user_id, listings):
    """
    Insert many listings in ONE round trip; return the set of links that were new.

    save_listing() opens a fresh connection per row, and connecting to Supabase
    costs ~287ms of TCP+TLS against ~44ms for the insert itself — so a
    295-listing scrape burned roughly 98 seconds on handshakes alone. One
    execute_values call does the same work in ~160ms.

    RETURNING is what makes this safe to swap in: it reports the rows that
    actually landed, so a link that lost the ON CONFLICT race is correctly not
    treated as a new match and cannot trigger a duplicate alert.
    """
    if not listings:
        return set()
    from psycopg2.extras import execute_values

    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        rows = [
            (user_id, l['title'], l['price'], l['link'], l['platform'],
             l.get('console_type'), l.get('threshold'), l.get('image_url'),
             l.get('location'), l.get('title_fingerprint'), l.get('listed_at'))
            for l in listings
        ]
        try:
            inserted = execute_values(
                cursor,
                f"""INSERT INTO listings ({', '.join(_BULK_COLUMNS)}, created_at)
                    VALUES %s
                    ON CONFLICT (user_id, link) DO NOTHING
                    RETURNING link""",
                rows,
                template='(' + ','.join(['%s'] * len(_BULK_COLUMNS)) + ',NOW())',
                page_size=200,
                fetch=True,
            )
        except psycopg2.ProgrammingError as e:
            # Same pre-migration fallback save_listing carries: a DB without the
            # listed_at column still works, just without posted dates.
            conn.rollback()
            if e.pgcode != errorcodes.UNDEFINED_COLUMN and 'listed_at' not in str(e):
                raise
            cursor.close()
            cursor = conn.cursor()
            cols = _BULK_COLUMNS[:-1]
            inserted = execute_values(
                cursor,
                f"""INSERT INTO listings ({', '.join(cols)}, created_at)
                    VALUES %s
                    ON CONFLICT (user_id, link) DO NOTHING
                    RETURNING link""",
                [r[:-1] for r in rows],
                template='(' + ','.join(['%s'] * len(cols)) + ',NOW())',
                page_size=200,
                fetch=True,
            )
        conn.commit()
        return {r[0] for r in (inserted or [])}
    except Exception as e:
        if conn:
            conn.rollback()
        print(f"❌ Bulk save error: {e}", flush=True)
        return set()
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


# ===========================
# UTILITY FUNCTIONS
# ===========================
def extract_price(price_text):
    if not price_text: return None
    match = re.search(r'[\$](\d+(?:,\d{3})*(?:\.\d{2})?)', str(price_text))
    if match: return float(match.group(1).replace(',', ''))
    return None


_SHIP_HINT = re.compile(
    r'\b(shipp(?:ed|ing|s)|ships to(?: you)?|\+\s*\$?\s*\d{1,3}\s*(?:ship|delivery)|delivery available|\busps\b|fedex|parcel locker)\b',
    re.I,
)
_LOCAL_HINT = re.compile(
    r'\b(local pickup|pickup only|meet(?:\s*-?ups?)?|porch|c\.o\.r\.|cash only|meet at|meet\s+@\s|pick\s*-\s*up)\b',
    re.I,
)


# How each marketplace actually delivers. This is far more reliable than
# scanning titles for "pickup only": OfferUp removed shipping entirely,
# Craigslist has never had it, and Mercari local pickup is rare enough to treat
# as shipping-only. Facebook is the one that genuinely does both, so it falls
# through to the text hints below.
PLATFORM_DELIVERY = {
    'craigslist': 'local',
    'offerup': 'local',
    'mercari': 'shipping',
    'facebook': 'both',
}


def platform_delivery_mode(platform_name):
    return PLATFORM_DELIVERY.get((platform_name or '').strip().lower(), 'both')


def platform_matches_buyer_delivery_prefs(platform_name, buyer_include_local=True,
                                          buyer_include_shipping=True):
    """
    Whether a whole platform can satisfy the buyer's delivery preference.

    Used to skip a platform before scraping it — a shipping-only buyer has no
    use for Craigslist results, so fetching them wastes a scrape and proxy
    bandwidth as well as producing alerts they didn't want.
    """
    if buyer_include_local and buyer_include_shipping:
        return True
    mode = platform_delivery_mode(platform_name)
    if mode == 'both':
        return True
    if mode == 'local':
        return bool(buyer_include_local)
    return bool(buyer_include_shipping)


def listing_matches_buyer_delivery_prefs(entry, buyer_include_local=True, buyer_include_shipping=True):
    """
    Per-listing safety net. The platform check above does the real work; this
    only refines platforms that carry both kinds (Facebook), using title and
    location phrases. Ambiguous rows are kept so we never over-filter.
    """
    if buyer_include_local and buyer_include_shipping:
        return True

    platform = str(entry.get('platform') or '')
    mode = platform_delivery_mode(platform)
    if mode == 'local':
        return bool(buyer_include_local)
    if mode == 'shipping':
        return bool(buyer_include_shipping)

    # 'both' — fall back to text hints. NOTE: platform name is deliberately not
    # in the blob; matching on it would be circular now that mode is explicit.
    blob = ' '.join([
        str(entry.get('title') or ''),
        str(entry.get('location') or ''),
    ])
    ships = bool(_SHIP_HINT.search(blob))
    local = bool(_LOCAL_HINT.search(blob))
    if not ships and not local:
        return True
    if buyer_include_local and not buyer_include_shipping:
        return not (ships and not local)
    if buyer_include_shipping and not buyer_include_local:
        return not (local and not ships)
    return True


def _extract_lazy_image_url(img_elem):
    """Craigslist/OfferUp often use data-src or srcset instead of a usable src."""
    if not img_elem:
        return None
    for attr in ('data-src', 'data-original', 'data-lazy-src', 'src'):
        v = img_elem.get(attr) if hasattr(img_elem, 'get') else None
        if v and str(v).strip() and not str(v).startswith('data:'):
            return str(v).strip()
    srcset = (img_elem.get('srcset') or '') if hasattr(img_elem, 'get') else ''
    if srcset:
        part = srcset.split(',')[0].strip().split()
        if part:
            return part[0]
    return None


def _normalize_iso8601_tz(s):
    """Craigslist uses e.g. -0700; Python's fromisoformat expects -07:00."""
    if not s:
        return s
    m = re.search(r'([+-])(\d{2})(\d{2})$', str(s).strip())
    if m:
        return str(s).strip()[: m.start()] + f"{m.group(1)}{m.group(2)}:{m.group(3)}"
    return str(s).strip()


def _parse_source_datetime(val):
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, (int, float)):
        x = float(val)
        if x > 1e12:
            x = x / 1000.0
        if x > 1e9:
            try:
                return datetime.fromtimestamp(x, tz=timezone.utc)
            except Exception:
                return None
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        s = _normalize_iso8601_tz(s.replace('Z', '+00:00'))
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _search_term_matches_title(term, title_lower):
    """Relaxed matching: exact substring, compact (ignore spaces/punctuation), or all words (2+ chars)."""
    tl = (term or '').lower().strip()
    if not tl:
        return False
    if tl in title_lower:
        return True
    compact_term = re.sub(r'[^a-z0-9]', '', tl)
    compact_title = re.sub(r'[^a-z0-9]', '', title_lower)
    if len(compact_term) >= 4 and compact_term in compact_title:
        return True
    words = [w for w in re.split(r'\s+', tl) if w]
    if len(words) >= 2:
        def _word_in_title(w):
            if len(w) <= 3:
                return bool(re.search(r'(?<![a-z0-9])' + re.escape(w) + r'(?![a-z0-9])', title_lower))
            return w in title_lower

        return all(_word_in_title(w) for w in words)
    if len(words) == 1:
        w = words[0]
        if len(w) <= 3:
            return bool(re.search(r'(?<![a-z0-9])' + re.escape(w) + r'(?![a-z0-9])', title_lower))
        return w in title_lower
    return False


def check_price_threshold(title, price, search_terms):
    """
    Match a listing title to a search term and its price bounds.

    A bound of None means "unbounded" — a user tracking an item at any price
    should not have to invent a ceiling. Only bounds that are actually set
    filter anything.
    """
    title_lower = title.lower()
    for term, thresholds in sorted(search_terms.items(), key=lambda x: len(x[0]), reverse=True):
        if not _search_term_matches_title(term, title_lower):
            continue
        lo = thresholds.get('min')
        hi = thresholds.get('max')
        if lo is not None and price < lo:
            continue
        if hi is not None and price > hi:
            continue
        return True, term, hi
    return False, None, None


def is_excluded(title, price, exclusions, search_terms=None, matched_term=None,
                description=None, check_includes=True):
    """
    Exclusions belong to a single search term: a keyword attached to one term
    must not filter listings found by another — excluding "case" from a console
    search shouldn't also kill a search for phone cases.

    `exclusions` is the retired global list; it is always empty now and is kept
    only so the call signature stays stable.

    INCLUDES (migration 014) are the positive counterpart and are checked here
    too, so every platform gets them from one place. They are OR'd — a listing
    survives if it matches ANY include — because that is what a user means by
    'size 6' plus 'size 7'. AND would require a shoe to be both at once.

    Exclusions OUTRANK includes: an excluded word rejects even when an include
    matched. The more specific instruction wins.

    `description` is passed only when the user has description scanning on
    (migration 015, Pro, opt-in). Titles are short and sellers put the details
    people actually filter on — size, colour, storage, faults — in the body. It
    stays opt-in because no platform returns descriptions in its search
    response, so it costs one extra fetch per new listing on three of the four.
    Left None, behaviour is exactly title-only as before.

    `check_includes=False` runs the EXCLUSION half only. It exists for the
    two-pass flow a platform uses when it has to fetch the description itself:

      pass 1 (title only, check_includes=False) — an exclude hit on the title is
        final, because a description can only ever ADD reasons to reject. Such a
        listing is dropped before anything pays for its item page.
      pass 2 (after the fetch, description=..., includes back on) — an include
        MISS on the title is NOT final: the keyword may be in the body, which is
        the entire point of the feature.

    Dropping on includes in pass 1 would make description scanning a silent
    no-op for includes — the listing the user was trying to surface would be
    discarded before its description was ever read.
    """
    title_lower = title.lower()
    # With description scanning on (Pro, opt-in), keyword filters see the
    # description too. Kept as SEPARATE haystacks rather than one concatenated
    # string so a keyword can never match across the seam: a title ending
    # "...blue" followed by a description starting "tooth..." must not read as
    # "bluetooth".
    haystacks = [title_lower]
    if description:
        haystacks.append(str(description).lower())

    # Optional floor (default: off). The old hard-coded $10 rule dropped $0–$9 deals and "free" posts.
    try:
        min_listing = float(os.getenv('MIN_LISTING_PRICE', '0'))
    except ValueError:
        min_listing = 0.0
    if min_listing > 0 and price < min_listing:
        return True
    for keyword in (exclusions or []):
        if keyword and any(keyword.lower() in h for h in haystacks):
            return True
    if search_terms and matched_term:
        cfg = search_terms.get(matched_term) or {}
        for keyword in (cfg.get('exclusions') or []):
            if keyword and any(keyword.lower() in h for h in haystacks):
                return True
        # Empty means "no positive filter", NOT "match nothing" — getting this
        # backwards would silently drop every listing for every term that has no
        # includes, which is all of them today.
        if check_includes:
            includes = [k for k in (cfg.get('includes') or []) if k and str(k).strip()]
            if includes and not any(_include_matches(h, k)
                                    for k in includes for h in haystacks):
                return True
    return False


def _include_matches(title_lower, keyword):
    """
    Word-boundary match for one include keyword.

    Exclusions match as plain substrings, which is fine for a NEGATIVE filter —
    over-matching there only costs you a listing you probably did not want. A
    POSITIVE filter over-matching is worse: it silently admits the listings the
    user was trying to filter down to, so the feature looks broken rather than
    strict.

    On the real examples: substring matching would have 'blue' match
    "iPhone XR Bluetooth case" and 'red' match "one hundred dollars", while
    'size 6' matched "size 65". Boundaries fix all three and still allow
    'size 6' to match "size 6.5", because '.' is not a word character.

    Lookarounds rather than \\b: \\b is defined relative to word characters, so a
    keyword starting or ending in punctuation ('+', '6.5', 'iphone!') would
    anchor unpredictably. (?<!\\w) and (?!\\w) behave the same for ordinary words
    and degrade sanely for everything else.
    """
    kw = str(keyword).strip().lower()
    if not kw:
        return False
    try:
        return re.search(r'(?<!\w)' + re.escape(kw) + r'(?!\w)', title_lower) is not None
    except re.error:
        # A keyword that cannot be compiled must not take the scrape down; fall
        # back to the looser behaviour rather than dropping every listing.
        return kw in title_lower


def _is_recent_timestamp(dt_text, max_age_days):
    if not dt_text:
        return True
    try:
        # Craigslist usually emits ISO-like datetimes
        dt = datetime.fromisoformat(_normalize_iso8601_tz(dt_text.replace('Z', '+00:00')))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - dt
        return age.total_seconds() <= max_age_days * 86400
    except Exception:
        return True


def _parse_mercari_item_posted_text(txt):
    """
    Mercari item detail shows Posted as MM/DD/YY (e.g. 04/30/26).
    Returns a UTC datetime at noon on that calendar day for stable DB ordering.
    """
    if not txt:
        return None
    t = str(txt).strip()
    m = re.match(r'^(\d{1,2})/(\d{1,2})/(\d{2})$', t)
    if not m:
        return None
    mo, da, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
    year = 2000 + yy if yy < 70 else 1900 + yy
    try:
        return datetime(year, mo, da, 12, 0, 0, tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_flexible_marketplace_date(val):
    """ISO / epoch-ish values plus Mercari-style MM/DD/YY."""
    if val is None or val == '':
        return None
    dt = _parse_source_datetime(val)
    if dt:
        return dt
    if isinstance(val, str):
        return _parse_mercari_item_posted_text(val)
    return None



def _env_flag(name, default=False):
    raw = (os.getenv(name) or '').strip().lower()
    if not raw:
        return default
    return raw in ('1', 'true', 'yes', 'on')


def _description_scan_enabled():
    """
    Master switch for description scanning, mirroring app.py's function of the
    same name. All-or-nothing by Bryan's decision: a filter that works on one
    marketplace and silently does nothing on another is worse than no filter,
    because the user cannot tell whether it applied.

    Checked HERE as well as in app.py because app.py only gates what the UI
    offers and what a settings POST may store. A row that predates the switch
    being turned off, or one edited directly in the database, would otherwise
    still buy a fetch-per-listing at scrape time. Same defensive reasoning as
    the Pro clamp it sits next to.

    ON by default since 2026-12-01. Bryan switched the feature on 2026-11-23,
    but only through DESCRIPTION_SCAN_ENABLED=1 in render.yaml, and the
    Blueprint has never been applied to the live service, so the value never
    reached production: Pro accounts saw the toggle locked. The decision now
    lives here; DESCRIPTION_SCAN_ENABLED=0 on Render is the off switch.
    """
    return _env_flag('DESCRIPTION_SCAN_ENABLED', True)


def _scan_description_allowed(row, tier):
    """
    May this scan buy description fetches? The user's own toggle
    (user_settings.scan_description), a Pro plan, and the master switch.

    The ONE place that decides it, for both readers of user_settings. Until
    2026-12-02 only get_active_users() applied it, and production never calls
    get_active_users(): the scheduler in main() builds each scan's config from
    its own SELECT, which never asked for the column. So every scheduled scan
    passed scan_description=False, and the feature never ran in production
    from 2026-11-20 to 2026-12-02 (handoff §24). The tests exercised
    get_active_users() with a fake cursor that returned every column whatever
    the SELECT named, so they could not see it.
    """
    return (bool((row or {}).get('scan_description'))
            and (tier or '').strip().lower() == 'pro'
            and _description_scan_enabled())



def _mercari_listed_at_from_item_page(link, headers, polite_delay_sec):
    """
    Optional posted-date enrichment. Off by default.
    Enable with MERCARI_FETCH_ITEM_POSTED=true (direct HTTP first; set MERCARI_ITEM_PAGE_PLAYWRIGHT=true for Playwright fallback).
    """
    if not _env_flag('MERCARI_FETCH_ITEM_POSTED', False):
        return None
    if not link or '/item/' not in link:
        return None
    u = link if link.startswith('http') else f'https://www.mercari.com{link}'
    out = None
    try:
        r = requests.get(u, headers=headers, timeout=12)
        if r.status_code == 200:
            soup = BeautifulSoup(r.text or '', 'html.parser')
            el = soup.select_one('[data-testid="ItemDetailsPosted"]')
            if el:
                out = _parse_mercari_item_posted_text(el.get_text(' ', strip=True))
        if out is None and _env_flag('MERCARI_ITEM_PAGE_PLAYWRIGHT', False):
            html = _mercari_fetch_with_playwright(u)
            if html:
                soup = BeautifulSoup(html, 'html.parser')
                el = soup.select_one('[data-testid="ItemDetailsPosted"]')
                if el:
                    out = _parse_mercari_item_posted_text(el.get_text(' ', strip=True))
    except Exception:
        return None
    finally:
        time.sleep(max(0.0, polite_delay_sec))
    return out


# ===========================
# OPTIONAL AI IMAGE FILTER (GOOGLE VISION)
# ===========================
GOOGLE_VISION_API_KEY = os.getenv('GOOGLE_VISION_API_KEY')


def _ai_allowed_for_tier(tier):
    """
    Vision image filtering is a Pro feature.

    app.py forces ai_enabled False for non-Pro when settings are SAVED, but the
    stored flag outlives a downgrade — a user who was Pro keeps a stale
    ai_enabled=True in the row until they touch settings again. Re-check the
    tier at scrape time so entitlement follows the current plan.
    """
    return (tier or '').strip().lower() == 'pro'


def _ai_enabled_for_platform(platform_name):
    """Comma-separated platforms (lowercase) that may use Vision when configured. Empty = none."""
    raw = os.getenv('AI_IMAGE_FILTER_PLATFORMS', '').lower()
    allowed = {p.strip() for p in raw.split(',') if p.strip()}
    return platform_name.lower() in allowed


def _vision_label_substrings_from_env(var_name):
    raw = os.getenv(var_name, '').strip()
    if not raw:
        return []
    return [x.strip().lower() for x in raw.split(',') if x.strip()]


def _vision_blob_matches_substrings(blob_items, substrings):
    """Each substring may match anywhere in any label/object string (Vision returns short phrases)."""
    if not substrings:
        return False
    for item in blob_items:
        for frag in substrings:
            if frag in item:
                return True
    return False


def check_image_with_ai(image_url, ai_enabled, ai_strictness, debug=False, log_callback=None,
                        user_id=None, platform_name='', matched_term=None, term_exclusions=None):
    """
    Vision-based image filter, driven by the user's own search term and
    exclusions rather than a global label list.

    Measured behaviour that shapes the rules below: for a real DS Lite photo
    Vision returned ['Video game console', 'Handheld game console',
    'Nintendo DS', 'Gadget', ...] and a best guess of 'nintendo ds'. The search
    term "ds lite" matched NONE of it.

    So the two directions are not symmetric:
      * exclusions make good NEGATIVES — words like case/cable/box line up with
        Vision's vocabulary, and a hit is strong evidence of a wrong item.
      * search terms make poor POSITIVES — Vision names categories and brands,
        not model variants, so requiring a match would bin correct listings.
        Positives are therefore advisory: they can only reject under 'strict',
        and only when the term shares no token at all with what Vision saw.
    """
    if not _ai_enabled_for_platform(platform_name or ''):
        return True
    if not ai_enabled or not GOOGLE_VISION_API_KEY or not image_url:
        return True

    # Per-term config first; env lists stay as a global fallback.
    negatives = [w.lower() for w in (term_exclusions or []) if w]
    if not negatives:
        negatives = _vision_label_substrings_from_env('AI_IMAGE_NEGATIVE_LABELS')

    positives = []
    if matched_term:
        # Drop 1-2 char tokens ("sp", "ds") — too short to match safely.
        positives = [t for t in re.split(r'\W+', matched_term.lower()) if len(t) > 2]
    if not positives:
        positives = _vision_label_substrings_from_env('AI_IMAGE_POSITIVE_LABELS')

    if not positives and not negatives:
        return True

    try:
        url = f"https://vision.googleapis.com/v1/images:annotate?key={GOOGLE_VISION_API_KEY}"
        # WEB_DETECTION is what surfaces product-ish names ('nintendo ds') that
        # a user's search term can actually match; LABEL/OBJECT alone only give
        # generic categories.
        payload = {"requests": [{"image": {"source": {"imageUri": image_url}},
                                 "features": [{"type": "LABEL_DETECTION", "maxResults": 15},
                                              {"type": "OBJECT_LOCALIZATION", "maxResults": 8},
                                              {"type": "WEB_DETECTION", "maxResults": 10}]}]}
        response = requests.post(url, json=payload, timeout=10)

        if response.status_code != 200:
            return True

        result = response.json()
        if 'responses' not in result or not result['responses']:
            return True

        data = result['responses'][0]
        labels = [label['description'].lower() for label in data.get('labelAnnotations', [])]
        objects = [obj['name'].lower() for obj in data.get('localizedObjectAnnotations', [])]
        web = data.get('webDetection', {}) or {}
        web_terms = [e['description'].lower() for e in web.get('webEntities', []) if e.get('description')]
        web_terms += [b['label'].lower() for b in web.get('bestGuessLabels', []) if b.get('label')]
        all_detected = labels + objects + web_terms

        has_pos = _vision_blob_matches_substrings(all_detected, positives) if positives else True
        has_neg = _vision_blob_matches_substrings(all_detected, negatives) if negatives else False

        if ai_strictness == 'strict':
            passed = (has_pos if positives else True) and not has_neg
        elif ai_strictness == 'balanced':
            passed = (not has_neg) if not positives else (has_pos or not has_neg)
        else:
            passed = not has_neg

        if not passed and log_callback and user_id and all_detected:
            log_callback(user_id, f"AI image filter: labels {all_detected[:5]}", "error")

        return passed
    except Exception:
        return True


# ===========================
# CRAIGSLIST SCRAPER
# ===========================
def _best_craigslist_gallery_image(soup):
    """Listing detail pages include images.craigslist.org URLs; tiles may use lazy attrs instead of src."""
    best = None
    best_area = -1
    for img in soup.find_all('img'):
        src = _extract_lazy_image_url(img)
        if not src or 'images.craigslist.org' not in src:
            continue
        if src.startswith('//'):
            src = 'https:' + src
        m = re.search(r'(\d+)x(\d+)', src)
        area = int(m.group(1)) * int(m.group(2)) if m else 0
        if area > best_area:
            best_area = area
            best = src
    if best:
        return best
    og = soup.find('meta', attrs={'property': 'og:image'})
    if not og:
        og = soup.find('meta', attrs={'name': 'twitter:image'})
    if og and og.get('content'):
        c = (og.get('content') or '').strip()
        if 'images.craigslist.org' in c:
            if c.startswith('//'):
                return 'https:' + c
            return c
    return None


def _craigslist_image_from_data_ids(node):
    """
    Craigslist search tiles often include data-ids like:
    "1:00A0A_f5VJoaEzY8A_0ak07K,2:..."
    Build an image URL even when <img> tags are omitted.
    """
    if not node:
        return None
    raw = (node.get('data-ids') or node.get('data_ids') or '').strip()
    if not raw:
        return None
    first = raw.split(',')[0].strip()
    if ':' in first:
        first = first.split(':', 1)[1]
    first = first.strip()
    if not first:
        return None
    return f"https://images.craigslist.org/{first}_600x450.jpg"


def _is_craigslist_placeholder_price(price):
    """CL search (and some ads) use placeholder prices like $1,234."""
    if price is None:
        return False
    try:
        v = float(price)
    except (TypeError, ValueError):
        return False
    raw = os.getenv('CRAIGSLIST_PLACEHOLDER_PRICES', '1234')
    for part in raw.split(','):
        p = part.strip()
        if not p:
            continue
        try:
            if abs(v - float(p)) < 0.01:
                return True
        except ValueError:
            continue
    return False


def _extract_craigslist_price_from_listing_soup(soup):
    """Real asking price from a listing detail page."""
    for sel in ('span.price', 'h1.price', '.price'):
        el = soup.select_one(sel)
        if el:
            p = extract_price(el.get_text(' ', strip=True))
            if p is not None and not _is_craigslist_placeholder_price(p):
                return p
    return None


_CL_LOCAL = threading.local()


def _craigslist_session():
    """
    One requests.Session per thread.

    Sessions are not thread-safe, and the detail fetches now run in a pool.
    Sharing one across workers corrupts the connection pool under load.
    """
    s = getattr(_CL_LOCAL, 'session', None)
    if s is None:
        s = requests.Session()
        s.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                          '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        })
        _CL_LOCAL.session = s
    return s


def _craigslist_title_match(title, search_terms):
    """
    The matched term for this title, or None — using ONLY the title.

    Split out of check_price_threshold so it can run BEFORE the detail fetch.
    Measured 2026-08-12 across 659 tiles: 45% fail the title filter, and every
    one of them was costing a page GET plus a polite-delay sleep before being
    discarded. Price bounds still run after enrichment, because 5.5% of tiles
    have no price until the detail page supplies one.
    """
    tl = (title or '').lower()
    if not tl:
        return None
    for term in sorted(search_terms.keys(), key=len, reverse=True):
        if _search_term_matches_title(term, tl):
            return term
    return None


_CL_DESC_JUNK_SELECTORS = (
    # Print-only artefact Craigslist injects into every posting body.
    '.print-information',
    '.print-qrcode-container',
    # The placeholder behind which the phone number is hidden until clicked.
    '.show-contact',
)


def _craigslist_description_from_soup(soup):
    """
    The seller's body text from a detail page, or None.

    FREE, unlike the other three platforms: the detail page is already being
    fetched for the posted time, the gallery image and the price the tile
    sometimes omits, so this is a parse of soup already in hand rather than a
    request. Craigslist is the reason the feature is worth having at all — it
    proves the pipeline at zero bandwidth.

    Two pieces of boilerplate have to come out first, and BOTH appear on every
    posting (measured on live listings, 2026-08-29):
      * '.print-information' / '.print-qrcode-container' renders as
        "QR Code Link to This Post"
      * '.show-contact' renders as "show contact info"
    Leave them in and every Craigslist description contains the word "contact",
    so a user excluding that keyword would silently lose the whole platform —
    and every description would match an include of "post".

    The subtree is COPIED before anything is removed. The caller reuses the same
    soup for the price and the gallery image, so decomposing in place would make
    this function order-dependent in a way nothing else here is.
    """
    el = soup.select_one('#postingbody')
    if el is None:
        return None
    try:
        import copy  # local, matching the other helpers in this module
        el = copy.copy(el)  # bs4's Tag.__copy__ duplicates the whole subtree
        for sel in _CL_DESC_JUNK_SELECTORS:
            for junk in el.select(sel):
                junk.decompose()
        text = el.get_text('\n', strip=True)
    except Exception:
        # A parse quirk must not cost the listing the rest of its enrichment.
        return None
    text = re.sub(r'\n{3,}', '\n\n', text or '').strip()
    return text or None


def _enrich_craigslist_from_detail(session, listing, max_age_days, polite_delay_sec,
                                   want_description=False):
    """GET the listing detail page for posted time, gallery image, and price when the tile omits it."""
    try:
        r = session.get(listing['link'], timeout=22)
        time.sleep(max(0.0, polite_delay_sec))
        if r.status_code == 404:
            return False
        if r.status_code != 200:
            return True
        soup = BeautifulSoup(r.content, 'html.parser')
        time_el = soup.select_one('time[datetime]')
        if not time_el:
            time_el = soup.find('time', class_='date')
        dt_text = time_el.get('datetime') if time_el else None
        if dt_text:
            if not _is_recent_timestamp(dt_text, max_age_days):
                return False
            listing['listed_at'] = _parse_source_datetime(dt_text)
        detail_price = _extract_craigslist_price_from_listing_soup(soup)
        if detail_price is not None:
            if listing.get('price') is None or _is_craigslist_placeholder_price(listing.get('price')):
                listing['price'] = detail_price
        img = _best_craigslist_gallery_image(soup)
        if img:
            listing['image_url'] = img
        if want_description:
            # Transient by design: PASS 3 reads it once for filtering and pops
            # it. `listings` is written through an explicit column allowlist
            # (_BULK_COLUMNS), so it could not reach the database regardless.
            listing['description'] = _craigslist_description_from_soup(soup)
        return True
    except Exception:
        return True


def scrape_craigslist_for_user(user_id, zip_code, search_radius, search_terms, exclusions, ai_enabled, ai_strictness,
                               debug=False, log_callback=None, known_links=None,
                               scan_description=False):
    listings = []
    # One subdomain is enough: Craigslist's static search is scoped by the
    # postal + search_distance params, NOT by the subdomain. Measured — stockton,
    # sacramento, sfbay and modesto returned byte-identical result sets (27/27
    # overlap), so listing extra sites here just multiplies requests and creates
    # duplicates for the dedup layer to strip.
    sites_env = os.getenv('CRAIGSLIST_SITES', 'stockton')
    subdomains = [s.strip() for s in sites_env.split(',') if s.strip()]
    # `sss` = general for-sale; narrow category codes exclude many real listings — override with CRAIGSLIST_SEARCH_CAT if needed.
    cl_cat = os.getenv('CRAIGSLIST_SEARCH_CAT', 3 * 's').strip() or (3 * 's')
    max_age_days = int(os.getenv('MAX_LISTING_AGE_DAYS', '7'))
    fetch_detail = os.getenv('CRAIGSLIST_FETCH_DETAIL', '1').strip().lower() not in ('0', 'false', 'no')
    # Free here — the detail page is already fetched — so this is gated only on
    # a term actually having a keyword to test the body against, not on cost.
    # Computed once rather than per listing.
    desc_wanted = bool(scan_description) and any(
        _term_wants_description(cfg) for cfg in (search_terms or {}).values())
    cl_desc_read = 0
    cl_desc_missing = 0
    cl_desc_filtered = 0
    # Per-request politeness. Lower than the old 0.35 because the fetches are no
    # longer serial — with a pool of N, the effective rate is delay/N, so keeping
    # 0.35 alongside parallelism would have been a real rate increase. 0.25/6 is
    # gentler per-connection than 0.35 sequential was.
    try:
        detail_delay = float(os.getenv('CRAIGSLIST_DETAIL_DELAY_SEC', '0.25'))
    except ValueError:
        detail_delay = 0.25
    # Craigslist was the ONLY platform without a row cap. Facebook caps at 40 and
    # Mercari at 30, but a broad Craigslist term returns everything: measured
    # 2026-08-12, "road bike" gave 340 tiles and "nintendo switch" 300, each
    # costing a detail page. That is the whole reason Craigslist dominated the
    # 10-user stress test at 1,374s. Results come back sort=date, so the first N
    # are the newest — exactly what a deal alert wants.
    try:
        cl_max_rows = int(os.getenv('CRAIGSLIST_MAX_ROWS_PER_TERM', '40'))
    except ValueError:
        cl_max_rows = 40
    try:
        cl_workers = max(1, int(os.getenv('CRAIGSLIST_DETAIL_WORKERS', '6')))
    except ValueError:
        cl_workers = 6
    # Grows on each 403 and resets on the first 200, so a throttled run slows
    # down instead of hammering harder.
    cl_throttle_backoff = 2.0

    session = requests.Session()
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
    })

    if log_callback:
        log_callback(user_id, "Waking up Craigslist scraper...", "info")
        if fetch_detail and debug:
            log_callback(user_id, "Craigslist: fetching each listing page for photos + posted time (search tiles omit them).", "info")
        if scan_description and not fetch_detail:
            # All-or-nothing means the user must never be left guessing whether
            # their filter applied. With no detail page there is no body to read.
            log_callback(user_id,
                         "Description scanning is on, but CRAIGSLIST_FETCH_DETAIL "
                         "is off — Craigslist keyword filters are matching the "
                         "title only for this scan.", 'error')

    for subdomain in subdomains:
        if not is_user_active(user_id):
            if debug and log_callback:
                log_callback(user_id, "Craigslist stopped by user.", "info")
            return listings
        for term in search_terms.keys():
            if not is_user_active(user_id):
                if debug and log_callback:
                    log_callback(user_id, "Craigslist stopped by user.", "info")
                return listings
            url = f"https://{subdomain}.craigslist.org/search/{cl_cat}?query={term.replace(' ', '+')}&sort=date&postal={zip_code}&search_distance={search_radius}"
            try:
                response = session.get(url, timeout=15)
                _record_bytes('craigslist', len(response.content or b''))

                # A throttled Craigslist answers 403 with an empty body, which
                # parsed to zero tiles and was reported as "scanned 0 rows" —
                # identical to a genuinely empty search. Measured 2026-08-12
                # while load-testing: two 403s then a 200, so it is rate limiting
                # rather than a ban, and it is recoverable by backing off.
                # Saying so matters because "0 results" sent debugging toward
                # search terms instead of request volume.
                if response.status_code != 200:
                    if log_callback:
                        log_callback(
                            user_id,
                            f"Craigslist returned HTTP {response.status_code} for "
                            f"'{term}' — rate limited, not empty. Backing off; "
                            "lower CRAIGSLIST_DETAIL_WORKERS if this persists.",
                            'error',
                        )
                    time.sleep(min(30.0, max(1.0, cl_throttle_backoff)))
                    cl_throttle_backoff = min(30.0, cl_throttle_backoff * 2)
                    continue
                cl_throttle_backoff = 2.0

                soup = BeautifulSoup(response.content, 'html.parser')
                items = soup.find_all('li', class_='cl-static-search-result')
                if debug and log_callback:
                    # Say when the row cap bit. "scanned 284 rows" followed by
                    # "29 skipped on title" does not add up for anyone reading
                    # it — 255 rows went unmentioned because only the newest
                    # CRAIGSLIST_MAX_ROWS_PER_TERM are ever considered.
                    kept = min(len(items), max(1, cl_max_rows))
                    detail = (f"{len(items)} rows found, newest {kept} considered"
                              if len(items) > kept else f"scanned {len(items)} rows")
                    log_callback(user_id,
                                 f"Craigslist {subdomain} '{term}': {detail}", "info")

                # PASS 1 — everything decidable without a network call.
                # Each survivor costs a detail page, so every filter that can run
                # on tile data alone belongs here rather than after the fetch.
                candidates = []
                skipped_title = 0
                for item in items[:max(1, cl_max_rows)]:
                    if not is_user_active(user_id):
                        if debug and log_callback:
                            log_callback(user_id, "Craigslist stopped by user.", "info")
                        return listings
                    try:
                        title_elem = item.find('div', class_='title')
                        title = title_elem.text.strip() if title_elem else None
                        if not title:
                            continue

                        time_elem = item.find('time')
                        dt_text = time_elem.get('datetime') if time_elem else None
                        if dt_text and not _is_recent_timestamp(dt_text, max_age_days):
                            continue

                        link_elem = item.find('a')
                        link = link_elem['href'] if link_elem else None
                        if link and not link.startswith('http'):
                            link = f'https://{subdomain}.craigslist.org' + link
                        if not link:
                            continue

                        price_elem = item.find('div', class_='price')
                        price = extract_price(price_elem.text if price_elem else None)
                        if not price:
                            price = extract_price(item.get_text(" ", strip=True))
                        if _is_craigslist_placeholder_price(price):
                            price = None

                        # Placed before the detail fetch, not just before Vision:
                        # a listing we already hold costs a page GET plus a
                        # polite-delay sleep here, and it would be discarded by
                        # the dedup pass minutes later regardless.
                        if known_links and link in known_links:
                            continue

                        # Title match on tile data. 45% of tiles fail this, and
                        # each one used to buy a detail page first.
                        matched_term = _craigslist_title_match(title, search_terms)
                        if not matched_term:
                            skipped_title += 1
                            continue
                        # Price bounds too, when the tile already knows the price
                        # (94.5% of the time). The 5.5% without one fall through
                        # and get checked after enrichment.
                        if price is not None:
                            meets, _mt, _mx = check_price_threshold(title, price, search_terms)
                            if not meets:
                                continue

                        candidates.append({
                            'entry': {
                                'title': title,
                                'price': price,
                                'link': link,
                                'platform': 'Craigslist',
                                'console_type': None,
                                'threshold': None,
                                'image_url': None,
                                'listed_at': _parse_source_datetime(dt_text) if dt_text else None,
                                'location': f'Craigslist ({subdomain}) · {zip_code} ({search_radius} mi)',
                            },
                            'item': item,
                        })
                    except Exception:
                        continue

                if debug and log_callback and skipped_title:
                    log_callback(
                        user_id,
                        f"Craigslist {subdomain} '{term}': {len(candidates)} to enrich "
                        f"({skipped_title} skipped on title before any page fetch)",
                        'info',
                    )

                # PASS 2 — enrich the survivors in parallel. Craigslist is plain
                # HTTP with no proxy, so this is bounded by latency, not by
                # anything expensive: serially it was ~1s per listing.
                if fetch_detail and candidates:
                    def _enrich(c):
                        try:
                            keep = _enrich_craigslist_from_detail(
                                _craigslist_session(), c['entry'], max_age_days, detail_delay,
                                want_description=desc_wanted)
                        except Exception:
                            keep = True
                        return c, keep

                    enriched = []
                    with ThreadPoolExecutor(max_workers=min(cl_workers, len(candidates)),
                                            thread_name_prefix='cl-detail') as pool:
                        for c, keep in pool.map(_enrich, candidates):
                            if keep:
                                enriched.append(c)
                    candidates = enriched

                # PASS 3 — filters that need the enriched fields.
                for c in candidates:
                    if not is_user_active(user_id):
                        return listings
                    try:
                        entry, item = c['entry'], c['item']
                        if not entry.get('image_url'):
                            entry['image_url'] = _craigslist_image_from_data_ids(item)
                        if not fetch_detail and not entry.get('image_url'):
                            try:
                                entry['image_url'] = _extract_lazy_image_url(item.find('img'))
                            except Exception:
                                pass

                        if entry.get('price') is None or _is_craigslist_placeholder_price(entry.get('price')):
                            continue

                        title = entry['title']
                        meets_threshold, matched_term, max_price = check_price_threshold(
                            title, entry['price'], search_terms)
                        if not meets_threshold:
                            continue
                        # Read once for filtering, then dropped, so a transient
                        # field cannot travel onward with the listing. Craigslist
                        # needs no two-pass dance: the detail page is fetched in
                        # PASS 2, so the body is already in hand by the time this
                        # runs. Facebook has to fetch its own, which is why it
                        # splits the include check out (see is_excluded).
                        description = entry.pop('description', None)
                        if description:
                            cl_desc_read += 1
                        elif desc_wanted:
                            # Wanted one and the detail page yielded none.
                            cl_desc_missing += 1
                        if is_excluded(title, entry['price'], exclusions, search_terms,
                                       matched_term, description=description):
                            # Only credit the body when the title alone would
                            # have KEPT it. Counting every exclusion here would
                            # claim ordinary title filtering as the feature's
                            # work, and the number is meant to tell the user
                            # whether their description filter did anything.
                            if description and not is_excluded(
                                    title, entry['price'], exclusions,
                                    search_terms, matched_term):
                                cl_desc_filtered += 1
                            continue
                        entry['console_type'] = matched_term
                        entry['threshold'] = max_price

                        if not check_image_with_ai(
                            entry['image_url'], ai_enabled, ai_strictness, debug, log_callback, user_id, platform_name='craigslist',
                        matched_term=matched_term,
                        term_exclusions=(search_terms.get(matched_term) or {}).get('exclusions')):
                            continue

                        listings.append(entry)
                    except Exception:
                        continue
                time.sleep(1)
            except Exception:
                pass
    warn_descriptions_unavailable('Craigslist', cl_desc_read, cl_desc_missing,
                                  log_callback, user_id)
    if debug and log_callback:
        desc_note = ''
        if cl_desc_read or cl_desc_filtered:
            desc_note = (f' (descriptions: {cl_desc_read} read'
                         + (f', {cl_desc_filtered} filtered out on body keywords'
                            if cl_desc_filtered else '')
                         + ')')
        log_callback(user_id,
                     f"Craigslist complete: {len(listings)} candidate matches{desc_note}",
                     "info")
    return listings


def _mercari_items_from_next_data(html_text):
    """Pull listing cards from Next.js __NEXT_DATA__ when present (SSR/hydration)."""
    out = []
    try:
        soup = BeautifulSoup(html_text, 'html.parser')
        tag = soup.find('script', id='__NEXT_DATA__')
        if not tag or not tag.string:
            return out
        data = json.loads(tag.string)

        def walk(obj):
            if isinstance(obj, dict):
                # Mercari __NEXT_DATA__ shape changes frequently; be permissive on keys.
                name = (obj.get('name') or obj.get('title') or obj.get('displayName') or '').strip()
                pid = str(
                    obj.get('id')
                    or obj.get('item_id')
                    or obj.get('itemId')
                    or obj.get('listingId')
                    or ''
                ).strip()
                link = (
                    obj.get('url')
                    or obj.get('href')
                    or obj.get('path')
                    or ''
                )
                if link and isinstance(link, str) and '/item/' in link and not link.startswith('http'):
                    link = f"https://www.mercari.com{link}"
                if not link and pid:
                    link = f"https://www.mercari.com/us/item/{pid}/"

                price_obj = (
                    obj.get('price')
                    if 'price' in obj
                    else obj.get('itemPrice')
                    or obj.get('listingPrice')
                    or obj.get('price_amount')
                )
                if isinstance(price_obj, dict):
                    amt = (
                        price_obj.get('amount')
                        or price_obj.get('value')
                        or price_obj.get('displayValue')
                        or price_obj.get('price')
                    )
                else:
                    amt = price_obj
                if amt is None:
                    amt = extract_price(
                        str(obj.get('displayPrice') or obj.get('formattedPrice') or obj.get('priceText') or '')
                    )

                price = None
                if amt is not None:
                    try:
                        # Treat integral values as dollars by default; false cent conversion
                        # was filtering real listings out by dropping price 100x.
                        price = float(amt)
                    except (TypeError, ValueError):
                        price = extract_price(str(amt))

                if name and link and price:
                    thumb = None
                    photos = obj.get('photos') or obj.get('thumbnails') or obj.get('images') or []
                    if photos:
                        if isinstance(photos[0], dict):
                            thumb = photos[0].get('url') or photos[0].get('imageUrl') or photos[0].get('thumbnailUrl')
                        elif isinstance(photos[0], str):
                            thumb = photos[0]
                    listed_dt = None
                    for lk in ('created', 'created_at', 'item_created_at', 'listed_at', 'updated', 'created_time', 'posted_at'):
                        if lk in obj and obj[lk] is not None:
                            listed_dt = _parse_source_datetime(obj.get(lk))
                            if listed_dt:
                                break
                    out.append({
                        'title': str(name).strip(),
                        'price': price,
                        'link': str(link).strip(),
                        'image_url': thumb,
                        'listed_at': listed_dt,
                    })
                for v in obj.values():
                    walk(v)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v)

        walk(data)
        # Last-resort fallback: extract inline item links + nearby price text from serialized JSON.
        if not out:
            blob = tag.string
            for m in re.finditer(r'"/(?:us/)?item/[^"]+"', blob):
                try:
                    frag = m.group(0).strip('"')
                    link = f"https://www.mercari.com{frag}"
                    window = blob[max(0, m.start() - 220): m.end() + 220]
                    p = extract_price(window)
                    if not p:
                        continue
                    out.append({
                        'title': 'Mercari listing',
                        'price': p,
                        'link': link,
                        'image_url': None,
                        'listed_at': None,
                    })
                except Exception:
                    continue
    except Exception:
        pass
    return out


def _mercari_dedupe_raw(raw_items):
    seen_links = set()
    deduped = []
    for r in raw_items:
        lk = r.get('link')
        if not lk or lk in seen_links:
            continue
        seen_links.add(lk)
        deduped.append(r)
    return deduped


def _mercari_collect_from_html(html_text):
    raw_items = _mercari_items_from_next_data(html_text)
    lower_html = (html_text or '').lower()
    if not raw_items:
        soup = BeautifulSoup(html_text, 'html.parser')
        # Current Mercari grid cards (observed): a[data-testid='ProductThumbWrapper'] + p[data-testid='ItemPrice']
        product_cards = soup.select("a[data-testid='ProductThumbWrapper'][href*='/item/']")
        for a in product_cards[:120]:
            try:
                href = a.get('href') or ''
                if not href or '/item/' not in href:
                    continue
                link = href if href.startswith('http') else f"https://www.mercari.com{href}"
                img = a.find('img')
                title = ((img.get('alt') if img else None) or a.get('aria-label') or '').strip()
                if not title:
                    title = (a.get_text(" ", strip=True) or '').strip()
                price_el = a.select_one("[data-testid='ItemPrice']")
                price = extract_price(price_el.get_text(" ", strip=True) if price_el else a.get_text(" ", strip=True))
                text_blob = a.get_text(" ", strip=True).lower()
                if 'sold' in text_blob or 'item sold' in text_blob or 'soldlisting' in text_blob:
                    continue
                if title and price:
                    raw_items.append({
                        'title': title,
                        'price': price,
                        'link': link,
                        'image_url': _extract_lazy_image_url(img) if img else None,
                    })
            except Exception:
                continue

        anchors = soup.select("a[href*='/item/']")
        for a in anchors[:80]:
            try:
                href = a.get('href') or ''
                if not href or '/item/' not in href:
                    continue
                link = href if href.startswith('http') else f"https://www.mercari.com{href}"
                title = (a.get('aria-label') or a.get_text(" ", strip=True) or '').strip()
                full_text = a.get_text(" ", strip=True)
                lower_text = full_text.lower()
                if 'sold' in lower_text or 'item sold' in lower_text or 'soldlisting' in lower_text:
                    continue
                price = extract_price(full_text)
                if title and price:
                    _img = a.find('img')
                    raw_items.append({
                        'title': title,
                        'price': price,
                        'link': link,
                        'image_url': _extract_lazy_image_url(_img) if _img else None,
                    })
            except Exception:
                continue
    if 'item sold' in lower_html or 'data-testid="soldlisting"' in lower_html:
        raw_items = [r for r in raw_items if 'sold' not in (r.get('title') or '').lower()]
    return _mercari_dedupe_raw(raw_items)


def _mercari_items_from_json_ld(html_text):
    out = []
    try:
        soup = BeautifulSoup(html_text, 'html.parser')
        tags = soup.find_all('script', attrs={'type': 'application/ld+json'})
        for tag in tags:
            raw = (tag.string or tag.get_text() or '').strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
            except Exception:
                continue
            nodes = data if isinstance(data, list) else [data]
            for node in nodes:
                if not isinstance(node, dict):
                    continue
                # Support ItemList and Product-like nodes.
                if str(node.get('@type', '')).lower() == 'itemlist':
                    for li in node.get('itemListElement') or []:
                        item = li.get('item') if isinstance(li, dict) else None
                        if isinstance(item, dict):
                            nodes.append(item)
                    continue
                name = (node.get('name') or '').strip()
                url = (node.get('url') or '').strip()
                img = node.get('image')
                if isinstance(img, list):
                    img = img[0] if img else None
                if isinstance(img, dict):
                    img = img.get('url')
                offers = node.get('offers') if isinstance(node.get('offers'), dict) else {}
                availability = str(offers.get('availability') or node.get('availability') or '').lower()
                if 'soldout' in availability or 'outofstock' in availability:
                    continue
                price_raw = offers.get('price') or node.get('price')
                try:
                    price = float(price_raw)
                except (TypeError, ValueError):
                    price = extract_price(str(price_raw))
                listed_at = _parse_source_datetime(node.get('datePosted') or node.get('dateCreated'))
                if name and url and price:
                    out.append({
                        'title': name,
                        'price': price,
                        'link': url if url.startswith('http') else f"https://www.mercari.com{url}",
                        'image_url': img if isinstance(img, str) else None,
                        'listed_at': listed_at,
                    })
    except Exception:
        pass
    return out


def _mercari_extract_items_from_script_blobs(html_text):
    """Last-resort parser for embedded JSON blobs with listing card fields."""
    out = []
    if not html_text:
        return out
    try:
        blobs = re.findall(r'\{[^{}]*"id"[^{}]*"name"[^{}]*"price"[^{}]*\}', html_text)
    except Exception:
        blobs = []
    for b in blobs[:300]:
        try:
            obj = json.loads(b)
            name = (obj.get('name') or obj.get('title') or '').strip()
            pid = str(obj.get('id') or obj.get('item_id') or '').strip()
            if not (name and pid):
                continue
            price_raw = obj.get('price')
            price = float(price_raw) if isinstance(price_raw, (int, float, str)) else None
            if price is None:
                continue
            out.append({
                'title': name,
                'price': price,
                'link': f"https://www.mercari.com/us/item/{pid}/",
                'image_url': None,
                'listed_at': _parse_source_datetime(obj.get('created_at') or obj.get('created')),
            })
        except Exception:
            continue
    return out


def _normalize_proxy(p):
    """
    Normalize a proxy string into http://user:pass@host:port format.
    Handles multiple common export formats:
      host:port                    → http://host:port
      host:port:user:pass          → http://user:pass@host:port  (ProxyScrape / Webshare export)
      user:pass:host:port          → http://user:pass@host:port  (some providers)
      http://user:pass@host:port   → unchanged
    """
    p = (p or '').strip()
    if not p:
        return None
    if '://' in p:
        return p
    parts = p.split(':')
    if len(parts) == 4:
        # Determine format by checking if part[0] looks like an IP or hostname
        # host:port:user:pass → parts[0] is IP-like (digits/dots) or hostname
        # user:pass:host:port → parts[2] is IP-like
        import re as _re
        if _re.match(r'^[\d.]+$', parts[0]) or '.' in parts[0]:
            # host:port:user:pass
            host, port, user, pw = parts
        else:
            # user:pass:host:port
            user, pw, host, port = parts
        return f'http://{user}:{pw}@{host}:{port}'
    if len(parts) == 2:
        return f'http://{p}'
    return f'http://{p}'


def _pick_from_proxy_list(raw):
    """Pick one proxy at random from a comma/newline-separated string."""
    raw = (raw or '').strip()
    if not raw:
        return None
    try:
        import random
        parts = [p.strip() for p in re.split(r'[,\n]', raw)]
        proxies = [_normalize_proxy(p) for p in parts if p and not p.startswith('#')]
        proxies = [p for p in proxies if p]
        return random.choice(proxies) if proxies else None
    except Exception:
        return None


def _pick_from_proxy_file(path):
    """Pick one proxy at random from a newline-delimited proxy file."""
    path = (path or '').strip()
    if not path or not os.path.isfile(path):
        return None
    try:
        import random
        with open(path, 'r') as f:
            proxies = [
                _normalize_proxy(ln) for ln in f
                if ln.strip() and not ln.lstrip().startswith('#')
            ]
        proxies = [p for p in proxies if p]
        return random.choice(proxies) if proxies else None
    except Exception:
        return None


def _get_proxy(platform=None):
    """
    Return the proxy URL to use for one fetch, routed per platform.

    Facebook is deliberately kept OFF the rotating pool. An authenticated
    session that hops between IPs looks like account takeover, so Facebook
    only ever uses a single pinned proxy (or none at all):
      FB_NO_PROXY=true  — force the real egress IP, ignoring FB_PROXY_URL
      FB_PROXY_URL      — one sticky-session endpoint (use on Render, where
                          egress is a datacenter IP); unset locally so the
                          scrape runs from your own residential IP
    Facebook never falls through to the shared pool below.

    Every platform supports the same two overrides, so paying for residential
    bandwidth on a site that doesn't need it is always avoidable:
      <PLATFORM>_NO_PROXY=true  — force the real egress IP for that platform
      <PLATFORM>_PROXY_URL      — a dedicated endpoint for that platform
    e.g. OFFERUP_NO_PROXY=true (OfferUp does not IP-filter, so the shared pool
    is wasted spend) or MERCARI_PROXY_URL=<sticky> (Cloudflare binds its
    clearance cookie to one IP, so rotation actively hurts there).

    Anything without an override falls through to the shared pool, where
    rotation is pure upside:
      PROXY_URL   — single proxy, used as-is
      PROXY_FILE  — path to a TXT file, one proxy per line (ProxyScrape export)
      PROXY_LIST  — comma-separated proxies in the env var itself
    """
    plat = (platform or '').strip().lower()
    # 'facebook' -> FB_* for backwards compatibility with existing env/Render config.
    prefix = 'FB' if plat == 'facebook' else plat.upper()

    if prefix:
        if _env_flag(f'{prefix}_NO_PROXY', False):
            return None
        dedicated = _normalize_proxy(os.getenv(f'{prefix}_PROXY_URL') or '')
        if dedicated:
            return dedicated
        # A per-platform pool, so a platform that only needs cheap datacenter
        # IPs never falls through to metered residential. The *_LIST form is
        # what production uses: a proxy file can't be committed (credentials),
        # so on Render the pool has to arrive as an env var.
        picked = _pick_from_proxy_list(os.getenv(f'{prefix}_PROXY_LIST') or '')
        if picked:
            return picked
        picked = _pick_from_proxy_file(os.getenv(f'{prefix}_PROXY_FILE') or '')
        if picked:
            return picked

    # Facebook never falls through to the rotating pool: an authenticated
    # session hopping between IPs looks like account takeover.
    if plat == 'facebook':
        return None

    single = _normalize_proxy(os.getenv('PROXY_URL') or '')
    if single:
        return single

    proxy_file = (os.getenv('PROXY_FILE') or '').strip()
    if proxy_file and os.path.isfile(proxy_file):
        try:
            import random
            with open(proxy_file, 'r') as f:
                proxies = [_normalize_proxy(ln) for ln in f if ln.strip() and not ln.lstrip().startswith('#')]
            proxies = [p for p in proxies if p]
            if proxies:
                return random.choice(proxies)
        except Exception:
            pass

    proxy_list_raw = (os.getenv('PROXY_LIST') or '').strip()
    if proxy_list_raw:
        import random
        proxies = [_normalize_proxy(p) for p in proxy_list_raw.split(',')]
        proxies = [p for p in proxies if p]
        if proxies:
            return random.choice(proxies)

    return None


def _mercari_collect_from_search_urls(urls, headers, log_callback=None, user_id=None, term=None, debug=False):
    """Try direct HTTP, then Playwright across Mercari search URL variants."""
    raw_items = []
    saw_403 = False
    skip_direct = (os.getenv('MERCARI_SKIP_DIRECT', '') or '').strip().lower() in ('1', 'true', 'yes')

    if not skip_direct:
        for url in urls:
            try:
                response = requests.get(url, headers=headers, timeout=20)
            except requests.RequestException as exc:
                if debug and log_callback and user_id is not None:
                    log_callback(
                        user_id,
                        f"Mercari {term!r}: direct fetch failed ({exc.__class__.__name__})",
                        'info',
                    )
                continue
            if response.status_code != 200:
                if response.status_code == 403:
                    saw_403 = True
                continue
            html = response.text or ''
            raw_items = _mercari_collect_from_html(html)
            if not raw_items:
                raw_items = _mercari_items_from_json_ld(html)
            if not raw_items:
                raw_items = _mercari_extract_items_from_script_blobs(html)
            if raw_items:
                return raw_items, 'direct'

    if raw_items:
        return raw_items, 'empty'

    if debug and log_callback and user_id is not None:
        log_callback(
            user_id,
            f"Mercari {term!r}: direct fetch {'blocked (403)' if saw_403 else 'empty'} — trying Playwright…",
            'info',
        )

    pw_url = urls[0]

    # patchright first: it is the only path measured to clear Cloudflare and
    # get /v1/api to return 200 instead of 403. Plain Playwright is kept as a
    # fallback only for environments where patchright/Chrome isn't available.
    if _env_flag('MERCARI_USE_PATCHRIGHT', True):
        html = _mercari_fetch_with_patchright(pw_url)
        if html:
            raw_items = (_mercari_collect_from_html(html)
                         or _mercari_items_from_json_ld(html)
                         or _mercari_extract_items_from_script_blobs(html))
            if raw_items:
                return raw_items, 'patchright'

    html = _mercari_fetch_with_playwright(pw_url)
    if html:
        raw_items = _mercari_collect_from_html(html) or _mercari_items_from_json_ld(html)
        if not raw_items:
            raw_items = _mercari_extract_items_from_script_blobs(html)
        if raw_items:
            return raw_items, 'playwright'

    return [], 'playwright_empty'


# ===========================
# PLAYWRIGHT FETCH HELPERS (OfferUp, Mercari, Facebook)
# ===========================
_OFFERUP_STEALTH_INIT = """
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
    Object.defineProperty(navigator, 'plugins', {get: () => [{name:'Chrome PDF Plugin'},{name:'Chrome PDF Viewer'}]});
    Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
    window.chrome = {runtime: {}, loadTimes: function(){}, csi: function(){}, app: {}};
    Object.defineProperty(navigator, 'permissions', {
        get: () => ({query: () => Promise.resolve({state: 'prompt'})})
    });
    Object.defineProperty(screen, 'colorDepth', {get: () => 24});
"""


def _offerup_is_geo_blocked(html):
    """
    OfferUp serves a ~45KB "we weren't able to determine your location / turn
    off your proxy" page when it identifies the exit IP as a proxy or VPN.

    This is distinct from rate limiting: no amount of retrying helps, and
    switching to another proxy from the same provider usually doesn't either,
    since they share ASNs. The only fix is a different kind of IP.
    """
    if not html:
        return False
    low = html.lower()
    return (
        "weren't able to determine your location" in low
        or 'were not able to determine your location' in low
        or ('only available in the us' in low and 'proxy' in low)
    )


def _offerup_html_is_blocked(html):
    """
    A page is only 'blocked' if it carries no listings.

    Do NOT treat the substring 'captcha' as a block signal: OfferUp ships
    captcha-related JS on perfectly good pages, so that check fired on every
    successful 273KB/22-listing fetch and forced a pointless stealth refetch
    each time. Real blocks show up as the ~215KB listing-less shell, which the
    item-link count already catches.
    """
    if not html or len(html) < 5000:
        return True
    lower = html.lower()
    if '/unavailable/blk' in lower:
        return True
    if lower.count('/item/detail/') < 2 and html.count('/item/') < 2:
        return True
    return False


_PW_STEALTH_INIT = _OFFERUP_STEALTH_INIT

_PW_LAUNCH_ARGS = [
    '--disable-blink-features=AutomationControlled',
    '--no-sandbox',
    '--disable-dev-shm-usage',
    '--disable-gpu',
    '--disable-extensions',
]

# Extra flags for small containers (Render Starter is a hard 512MB, shared with
# Flask and the scraper thread — an OOM kills the whole service mid-scrape).
#
# None of these change WHAT is scraped: no fewer pages, terms or platforms.
# They cut what Chrome allocates per page.
#
#   --single-process        renderer in the browser process, so no second
#                           ~150MB process per tab. The largest single saving,
#                           and the least stable flag here — hence its own
#                           toggle below.
#   --renderer-process-limit=1  caps renderers when not single-process.
#   --js-flags=--max-old-space-size=192  bounds V8's heap; marketplace pages
#                           are DOM-heavy, not JS-heavy, so this is headroom
#                           we are not using.
#   --disable-software-rasterizer / --disable-background-* / --mute-audio
#                           drop subsystems a headless scrape never touches.
_PW_LOW_MEMORY_ARGS = [
    '--renderer-process-limit=1',
    '--js-flags=--max-old-space-size=192',
    '--disable-software-rasterizer',
    '--disable-background-networking',
    '--disable-background-timer-throttling',
    '--disable-backgrounding-occluded-windows',
    '--disable-client-side-phishing-detection',
    '--disable-component-extensions-with-background-pages',
    '--disable-default-apps',
    '--disable-sync',
    '--no-first-run',
    '--mute-audio',
    '--metrics-recording-only',
]


def _pw_memory_args():
    """Low-memory Chrome flags. PW_LOW_MEMORY=0 disables; on by default."""
    if not _env_flag('PW_LOW_MEMORY', True):
        return []
    args = list(_PW_LOW_MEMORY_ARGS)
    # Off by default: --single-process saves the most but is the flag most
    # likely to destabilise a page. Turn it on only if OOMs continue.
    if _env_flag('PW_SINGLE_PROCESS', False):
        args.append('--single-process')
    return args


# ===========================
# BANDWIDTH ACCOUNTING
#
# Residential proxy bandwidth is the dominant marginal cost of this product and
# the number nobody had. Facebook and Mercari use the expensive pool; OfferUp
# goes direct via GraphQL and Craigslist is plain requests, so both are free.
#
# Counted per platform per scrape so a real day of running yields a real
# monthly projection instead of an extrapolation from test traffic.
# ===========================
_BYTES = {}
_BYTES_LOCK = threading.Lock()

# Which platforms spend residential bandwidth. Used only for reporting.
_PROXIED_PLATFORMS = {'facebook', 'mercari'}


def _record_bytes(platform, n):
    if not n or n <= 0:
        return
    with _BYTES_LOCK:
        _BYTES[platform] = _BYTES.get(platform, 0) + int(n)


def _reset_bytes():
    with _BYTES_LOCK:
        _BYTES.clear()


def _bytes_snapshot():
    with _BYTES_LOCK:
        return dict(_BYTES)


def _attach_byte_counter(page, platform):
    """
    Sum response sizes for one page.

    'requestfinished' rather than 'response' because request.sizes() is only
    populated once the transfer completes — reading it earlier reports zero.
    Wrapped in try/except throughout: byte accounting must never be able to
    break a scrape.
    """
    def on_finished(request):
        try:
            sizes = request.sizes()
            total = (sizes.get('responseBodySize') or 0) + (sizes.get('responseHeadersSize') or 0)
            _record_bytes(platform, total)
        except Exception:
            pass

    try:
        page.on('requestfinished', on_finished)
    except Exception:
        pass


def _format_bytes(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if abs(n) < 1024 or unit == 'GB':
            return f"{n:.1f}{unit}" if unit != 'B' else f"{int(n)}B"
        n /= 1024.0
    return f"{n:.1f}GB"


def _log_bandwidth(log_callback=None, user_id=None):
    """Report this scrape's traffic, and what it implies at 5-minute intervals."""
    snap = _bytes_snapshot()
    if not snap:
        return
    total = sum(snap.values())
    proxied = sum(v for k, v in snap.items() if k in _PROXIED_PLATFORMS)
    parts = ', '.join(f"{k} {_format_bytes(v)}" for k, v in sorted(snap.items(), key=lambda x: -x[1]))

    # 288 scans/day at a 5-minute interval, 30 days.
    monthly_gb = (proxied * 288 * 30) / (1024 ** 3)
    msg = (f"Bandwidth this scan: {_format_bytes(total)} total ({parts}). "
           f"Residential (Facebook+Mercari): {_format_bytes(proxied)} "
           f"-> ~{monthly_gb:.1f}GB/month per user at 5-minute scans.")
    print(f"📊 {msg}", flush=True)
    if log_callback and _env_flag('LOG_BANDWIDTH', False):
        log_callback(user_id, msg, 'info')


def _process_tree_rss_mb():
    """
    Resident memory of this process AND its children, in MB, or None off Linux.

    Children matter more than the parent here: Chrome's renderers are separate
    processes, and Render's OOM killer counts the whole container. Reading only
    our own RSS would show a comfortable 150MB right up until the instance dies.
    """
    try:
        pids = [os.getpid()]
        # Walk /proc for anything whose parent chain reaches us. Cheap enough at
        # the handful of processes a scrape creates.
        for entry in os.listdir('/proc'):
            if not entry.isdigit():
                continue
            try:
                with open(f'/proc/{entry}/stat', 'r') as f:
                    ppid = int(f.read().split(') ')[1].split()[1])
                if ppid in pids or ppid == os.getpid():
                    pids.append(int(entry))
            except Exception:
                continue
        total_kb = 0
        for pid in set(pids):
            try:
                with open(f'/proc/{pid}/status', 'r') as f:
                    for line in f:
                        if line.startswith('VmRSS:'):
                            total_kb += int(line.split()[1])
                            break
            except Exception:
                continue
        return round(total_kb / 1024, 1) if total_kb else None
    except Exception:
        return None


def _log_memory(label, log_callback=None, user_id=None):
    """Report container memory at a platform boundary, when it is worth seeing."""
    mb = _process_tree_rss_mb()
    if mb is None:
        return
    try:
        limit = int(os.getenv('MEMORY_LIMIT_MB', '512'))
    except ValueError:
        limit = 512
    pct = (mb / limit) * 100 if limit else 0
    msg = f"Memory after {label}: {mb:.0f}MB of {limit}MB ({pct:.0f}%)"
    if pct >= 80:
        print(f"⚠️  {msg}", flush=True)
        if log_callback:
            log_callback(user_id, msg + " — close to the container limit", 'error')
    else:
        print(msg, flush=True)
        if log_callback and _env_flag('LOG_MEMORY_ALWAYS', False):
            log_callback(user_id, msg, 'info')


def _pw_viewport():
    """
    Viewport drives raster memory: it is width x height x 4 bytes per surface,
    so 1280x800 costs roughly 2.6x what 800x600 does.

    Kept at 1280 wide by default because marketplace grids drop to fewer columns
    on narrow viewports and lazy-loading yields fewer tiles — a smaller window
    would quietly return fewer listings, which is the one trade we are not
    making. PW_VIEWPORT_WIDTH/HEIGHT exist if you decide otherwise.
    """
    try:
        w = int(os.getenv('PW_VIEWPORT_WIDTH', '1280'))
        h = int(os.getenv('PW_VIEWPORT_HEIGHT', '800'))
    except ValueError:
        w, h = 1280, 800
    return {'width': w, 'height': h}


def _pw_proxy_dict(proxy_url):
    """
    Playwright requires proxy credentials split out from the server URL.
    Converts http://user:pass@host:port into {'server': 'http://host:port', 'username': ..., 'password': ...}.
    """
    from urllib.parse import urlparse
    parsed = urlparse(proxy_url)
    server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    d = {'server': server}
    if parsed.username:
        d['username'] = parsed.username
    if parsed.password:
        d['password'] = parsed.password
    return d


# Analytics / telemetry hosts that cost residential bandwidth and return nothing
# we parse. Blocking them also shrinks the fingerprinting surface.
_BLOCKED_HOSTS = (
    'google-analytics.com', 'googletagmanager.com', 'doubleclick.net',
    'facebook.net', 'segment.io', 'segment.com', 'amplitude.com',
    'mixpanel.com', 'branch.io', 'bugsnag.com', 'sentry.io',
    'hotjar.com', 'newrelic.com', 'nr-data.net', 'optimizely.com',
    'scorecardresearch.com', 'quantserve.com', 'adsrvr.org',
)


def _pw_block_heavy_requests(ctx, block_scripts=False):
    """
    Drop request types whose bytes we never use. Image *URLs* survive this —
    they live in the <img src> attribute, and the DOM keeps them whether or not
    Chromium downloads the pixels. Google Vision fetches images server-side by
    URI, and the dashboard embeds URLs for the end user's browser to load, so
    nothing downstream needs the bytes on our side.

    First-party JS is deliberately left alone: lazy-loaded listings and the
    antibot checks depend on it.

    `block_scripts` is the exception, used only by Facebook's lean fetch. There
    the listings are server-rendered as JSON inside the HTML document, so the
    1.9MB of JS renders a DOM we would only parse back into the data we already
    had. Measured 2026-08-11: 1,651KB -> 111KB with identical listings. It stays
    opt-in because dropping JS is exactly what breaks scrapers that DO need it.
    """
    blocked_types = {'image', 'media', 'font'}
    if _env_flag('PW_BLOCK_CSS', True):
        blocked_types.add('stylesheet')
    if block_scripts:
        blocked_types.add('script')

    def _route(route, request):
        try:
            if request.resource_type in blocked_types:
                return route.abort()
            host = (urlparse(request.url).hostname or '').lower()
            if any(host == b or host.endswith('.' + b) for b in _BLOCKED_HOSTS):
                return route.abort()
            return route.continue_()
        except Exception:
            try:
                return route.continue_()
            except Exception:
                return

    try:
        ctx.route('**/*', _route)
    except Exception:
        pass


def _pw_launch_kwargs(platform=None):
    """
    Launch args. The proxy is deliberately NOT set here: headless Chromium
    fails authenticated launch-level proxies with ERR_PROXY_AUTH_UNSUPPORTED.
    Credentials only work on the context (see _pw_new_context).
    """
    launch_kwargs = dict(headless=True, args=_PW_LAUNCH_ARGS + _pw_memory_args())
    chromium_path = os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH') or None
    if chromium_path:
        launch_kwargs['executable_path'] = chromium_path
    return launch_kwargs


def _pw_new_context(browser, stealth=True, extra_headers=None, platform=None, storage_state=None,
                    force_no_proxy=False, proxy_override=None, block_scripts=False):
    """
    New browser context with per-platform proxy routing (see _get_proxy).

    `proxy_override` bypasses that routing for a single context. It exists for
    retrying on a different sticky session after a block — see
    _rotate_sticky_session.

    `block_scripts` additionally drops JS. Only Facebook's lean fetch sets it —
    see _pw_block_heavy_requests.
    """
    proxy_url = None if force_no_proxy else (proxy_override or _get_proxy(platform))
    ctx_kwargs = dict(
        user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        viewport=_pw_viewport(),
        locale='en-US',
        extra_http_headers={'Accept-Language': 'en-US,en;q=0.9', **(extra_headers or {})},
    )
    if proxy_url:
        ctx_kwargs['proxy'] = _pw_proxy_dict(proxy_url)
    if storage_state:
        ctx_kwargs['storage_state'] = storage_state
    ctx = browser.new_context(**ctx_kwargs)
    if stealth:
        ctx.add_init_script(_PW_STEALTH_INIT)
    if _env_flag('PW_BLOCK_HEAVY_REQUESTS', True):
        _pw_block_heavy_requests(ctx, block_scripts=block_scripts)
    elif block_scripts:
        # The lean fetch's saving IS the script block, so honour it even when
        # the general heavy-request router is turned off.
        _pw_block_heavy_requests(ctx, block_scripts=True)
    return ctx


# ---------------------------------------------------------------------------
# OfferUp via GraphQL
#
# OfferUp ignores every location URL param (postal_code / zip / lat / lon) and
# every client-side override (geolocation, cookies, localStorage) — measured.
# Search results are geolocated from the exit IP, which meant every user got
# listings near whatever the proxy happened to be, not near themselves.
#
# Their own page calls GetModularFeed with lat/lon in searchParams, and that
# DOES control location. Calling it directly fixes location and drops the
# payload from ~400KB of HTML to ~30KB of JSON (~93% less proxy bandwidth).
#
# The call must be issued from inside the page: a plain requests POST is
# refused with 403 "Request has been Blocked" (TLS fingerprint / session).
# ---------------------------------------------------------------------------

_OFFERUP_QUERY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   'offerup_modularfeed.graphql')
_OFFERUP_QUERY_CACHE = None

_OFFERUP_GQL_JS = """
async ([query, term, lat, lon, limit]) => {
  const params = [
    {key:'q', value: term},
    {key:'platform', value:'web'},
    {key:'lon', value: String(lon)},
    {key:'lat', value: String(lat)},
  ];
  if (limit) params.push({key:'limit', value: String(limit)});
  const res = await fetch('/api/graphql', {
    method:'POST',
    headers:{'content-type':'application/json'},
    credentials:'include',
    body: JSON.stringify({operationName:'GetModularFeed',
                          variables:{debug:false, searchParams: params},
                          query: query})
  });
  return {status: res.status, text: await res.text()};
}
"""


def _offerup_query(force_reload=False):
    """The GetModularFeed document, read from disk once per process."""
    global _OFFERUP_QUERY_CACHE
    if _OFFERUP_QUERY_CACHE and not force_reload:
        return _OFFERUP_QUERY_CACHE
    try:
        with open(_OFFERUP_QUERY_PATH, 'r', encoding='utf-8') as f:
            _OFFERUP_QUERY_CACHE = f.read().strip()
    except Exception:
        _OFFERUP_QUERY_CACHE = None
    return _OFFERUP_QUERY_CACHE


def _offerup_capture_query(page):
    """
    Re-capture GetModularFeed from a live page load and persist it.

    This is the self-healing path: when OfferUp changes their schema the stored
    document starts erroring, and rather than needing a code release we grab the
    current one straight off their own page and carry on.
    """
    captured = {}

    def on_req(r):
        if '/api/graphql' in r.url and r.method == 'POST' and not captured:
            try:
                body = json.loads(r.post_data or '{}')
                if body.get('operationName') == 'GetModularFeed' and body.get('query'):
                    captured['query'] = body['query']
            except Exception:
                pass

    page.on('request', on_req)
    try:
        page.goto('https://offerup.com/search/?q=laptop', wait_until='domcontentloaded', timeout=40000)
        page.wait_for_timeout(6000)
        for _ in range(3):
            if captured:
                break
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(2500)
    except Exception as e:
        _emit(f"[offerup] query re-capture navigation failed: {e}")
    finally:
        try:
            page.remove_listener('request', on_req)
        except Exception:
            pass

    q = captured.get('query')
    if q:
        global _OFFERUP_QUERY_CACHE
        _OFFERUP_QUERY_CACHE = q
        try:
            with open(_OFFERUP_QUERY_PATH, 'w', encoding='utf-8') as f:
                f.write(q)
            _emit("[offerup] refreshed GetModularFeed query from live page", 'info')
        except Exception:
            pass
    return q


def _offerup_tiles_to_items(payload):
    """ModularFeed tiles -> the listing dicts the rest of the pipeline expects."""
    out = []
    try:
        tiles = (payload.get('data', {}).get('modularFeed', {}) or {}).get('looseTiles') or []
    except Exception:
        return out
    for t in tiles:
        try:
            if t.get('__typename') != 'ModularFeedTileListing':
                continue          # skip ads and seller promos
            l = t.get('listing') or {}
            lid, title = l.get('listingId'), (l.get('title') or '').strip()
            # GraphQL returns a bare number ("45"); extract_price expects a
            # currency symbol and would return None for every listing.
            try:
                price = float(str(l.get('price') or '').replace(',', '').strip() or 'nan')
            except ValueError:
                price = None
            if not (lid and title and price and price == price and price > 0):
                continue
            flags = l.get('flags') or []
            out.append({
                'title': title,
                'price': price,
                'link': f'https://offerup.com/item/detail/{lid}',
                'image_url': (l.get('image') or {}).get('url'),
                'city': l.get('locationName'),
                # OfferUp states delivery outright — no title-phrase guessing.
                'is_local': 'LOCAL_PICKUP' in flags,
                'is_shipping': any('SHIP' in str(f).upper() for f in flags),
            })
        except Exception:
            continue
    return out


def _offerup_gql_call(page, query, term, lat, lon):
    """One GetModularFeed call on an already-warmed page. Returns (items, err)."""
    res = page.evaluate(_OFFERUP_GQL_JS, [query, term, lat, lon, 60])
    if res.get('status') != 200:
        return None, f"graphql HTTP {res.get('status')}"
    try:
        payload = json.loads(res.get('text') or '{}')
    except Exception:
        return None, 'unparseable graphql response'
    if payload.get('errors'):
        return None, 'graphql errors: ' + json.dumps(payload['errors'])[:160]
    return _offerup_tiles_to_items(payload), None


def _offerup_lean_attempt(browser, query, term, lat, lon, force_no_proxy):
    """
    GetModularFeed behind the cheapest warm-up that still carries a session.

    The API refuses a plain requests POST, but what it is actually checking is
    the session cookie, the origin and Chromium's TLS fingerprint — none of
    which come from OfferUp's own JavaScript. So the warm-up does not have to be
    the homepage, and does not have to run scripts.

    Measured 2026-08-11, identical 5 items from all three:

        homepage,   scripts on   14,860KB   <- what this used to do
        homepage,   scripts off      91KB
        robots.txt, scripts off       2.5KB  <- this

    The homepage was fetching ~13MB of feed XHR we then threw away. Returns
    (items, err); any error sends the caller to the full path.
    """
    ctx = _pw_new_context(browser, stealth=True, platform='offerup',
                          force_no_proxy=force_no_proxy, block_scripts=True)
    try:
        page = ctx.new_page()
        _attach_byte_counter(page, 'offerup')
        warm_url = os.getenv('OFFERUP_WARMUP_URL', 'https://offerup.com/robots.txt')
        try:
            page.goto(warm_url, wait_until='domcontentloaded', timeout=40000)
            page.wait_for_timeout(1500)
        except Exception as e:
            return None, f'lean warm-up navigation failed: {e}'
        try:
            return _offerup_gql_call(page, query, term, lat, lon)
        except Exception as e:
            return None, f'lean evaluate failed: {type(e).__name__}: {e}'
    finally:
        try:
            ctx.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# MULTI-USER SAFETY: process-wide pacing and a browser budget.
#
# Both exist because SCRAPE_MAX_WORKERS > 1 used to multiply two things that
# must not grow with the user count:
#
# 1. REQUEST RATE PER MARKETPLACE. The politeness pauses were per scrape, so
#    three concurrent scrapes hit OfferUp three times as often — and OfferUp's
#    antibot is rate-based (measured: retrying faster returns 0 rows, switching
#    proxy does not help). Facebook's concurrent scrapes all exit through the
#    SAME sticky residential IP. _paced() makes the gap process-wide: at most one
#    request in flight per platform, with the configured gap between the end of
#    one and the start of the next — exactly the old single-scrape rhythm, no
#    matter how many scrapes run at once.
#
# 2. BROWSERS. Steady state launches none (every platform is browser-free), but
#    the FALLBACKS still do, and one lean Chromium peaks ~206MB. On a 512MB box
#    two at once is an OOM that takes the API down with the scraper.
#    _browser_slot() caps live browsers process-wide (BROWSER_MAX_CONCURRENT,
#    default 1), which is also what lets memory_capped_workers() allow more than
#    one browser-free scrape on a small box.
#
# Lock order is acyclic: a browser slot is never held while waiting for a pace
# lock EXCEPT the Facebook lean session (which then takes the facebook pace
# lock), and a facebook pace holder never needs a browser slot because the only
# thing that could launch one inside it — the User-Agent probe — is warmed once
# at boot (see main()).
# ---------------------------------------------------------------------------
_PACE_LOCKS = {'offerup': threading.Lock(), 'facebook': threading.Lock()}
_PACE_LAST_END = {'offerup': 0.0, 'facebook': 0.0}
_PACE_ENV = {'offerup': ('OFFERUP_TERM_DELAY_SEC', 3.0),
             'facebook': ('FB_TERM_DELAY_SEC', 0.75)}


def _pace_gap(platform):
    name, default = _PACE_ENV[platform]
    try:
        return max(0.0, float(os.getenv(name, str(default))))
    except ValueError:
        return default


@contextmanager
def _paced(platform, cached=None):
    """
    One request to `platform` at a time, process-wide, with the gap between.

    `cached` (optional) is called once the lock is held, BEFORE the gap: if it
    returns rows, they are yielded as {'hit': rows} and no request is made, so no
    gap is consumed. That is what stops users who share a search from queueing
    3s apart behind each other just to read the same cached result.
    """
    with _PACE_LOCKS[platform]:
        if cached is not None:
            hit = cached()
            if hit is not None:
                yield {'hit': hit}
                return
        wait = _PACE_LAST_END[platform] + _pace_gap(platform) - time.time()
        if wait > 0:
            time.sleep(wait)
        try:
            yield {'hit': None}
        finally:
            _PACE_LAST_END[platform] = time.time()


def _browser_budget():
    try:
        return max(1, int(os.getenv('BROWSER_MAX_CONCURRENT', '1')))
    except ValueError:
        return 1


_BROWSER_SLOTS = threading.BoundedSemaphore(_browser_budget())
_BROWSER_TL = threading.local()
# Threads currently blocked waiting for a slot. The shared OfferUp page
# (_OfferUpPage) holds a slot for as long as it stays warm, so it reads this
# between requests and steps aside for anyone waiting.
_BROWSER_WAITERS = [0]
_BROWSER_WAITERS_LOCK = threading.Lock()


def _browser_waiters():
    with _BROWSER_WAITERS_LOCK:
        return _BROWSER_WAITERS[0]


@contextmanager
def _browser_slot(blocking=True):
    """
    Hold one of the process-wide browser slots; yields True when held.

    Re-entrant per thread, because some launchers call others (the Mercari
    capture calls the UA probe) and a plain semaphore would deadlock a thread on
    itself. blocking=False yields False instead of waiting — the UA probe uses it
    so it can never wait on a slot while its caller holds a pace lock.
    """
    depth = getattr(_BROWSER_TL, 'depth', 0)
    if depth == 0:
        if blocking:
            with _BROWSER_WAITERS_LOCK:
                _BROWSER_WAITERS[0] += 1
            try:
                _BROWSER_SLOTS.acquire()
            finally:
                with _BROWSER_WAITERS_LOCK:
                    _BROWSER_WAITERS[0] -= 1
        elif not _BROWSER_SLOTS.acquire(blocking=False):
            yield False
            return
    _BROWSER_TL.depth = depth + 1
    try:
        yield True
    finally:
        _BROWSER_TL.depth -= 1
        if _BROWSER_TL.depth == 0:
            _BROWSER_SLOTS.release()


def _uses_browser(fn):
    """Decorator for a function that launches (and closes) its own browser."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        with _browser_slot():
            return fn(*a, **k)
    return wrapper


# One curl_cffi session per scraping THREAD, reused across terms and scrapes.
# The warm-up GET that earns OfferUp's __cf_bm cookie used to run before EVERY
# term (measured 0.58s, and one extra request each time). The cookie lasts far
# longer than a scrape, so it is now earned once and reused until it ages out or
# a request fails. Thread-local because a curl_cffi Session is not thread-safe.
_OU_SESSION_TL = threading.local()


def _offerup_curl_session(cffi, impersonate, proxies, timeout):
    """(session, warmed_now) — reuse this thread's warm session when still fresh."""
    try:
        max_age = float(os.getenv('OFFERUP_SESSION_MAX_AGE_SEC', '600'))
    except ValueError:
        max_age = 600.0
    cur = getattr(_OU_SESSION_TL, 'state', None)
    if (cur and cur['proxies'] == proxies and cur['impersonate'] == impersonate
            and time.time() - cur['born'] < max_age):
        return cur['session'], False
    _offerup_drop_curl_session()
    s = cffi.Session(impersonate=impersonate)
    warm = s.get(os.getenv('OFFERUP_WARMUP_URL', 'https://offerup.com/robots.txt'),
                 proxies=proxies, timeout=timeout)
    _record_bytes('offerup', len(warm.content or b''))
    _OU_SESSION_TL.state = {'session': s, 'born': time.time(),
                            'proxies': proxies, 'impersonate': impersonate}
    return s, True


def _offerup_drop_curl_session():
    cur = getattr(_OU_SESSION_TL, 'state', None)
    _OU_SESSION_TL.state = None
    if cur:
        try:
            cur['session'].close()
        except Exception:
            pass


def _offerup_fetch_via_curl(term, lat, lon, force_no_proxy=False):
    """
    Browser-free GetModularFeed over curl_cffi — the OfferUp equivalent of
    browserless Facebook. Returns (items, error_or_None).

    The search API's gate is the TLS fingerprint plus a session cookie and the
    Origin header — NOT OfferUp's own JavaScript — so curl_cffi impersonating
    Chrome clears it with no browser at all. Measured 2026-10-19: one warm-up GET
    to /robots.txt (which sets the __cf_bm cookie) then the credentialed POST
    returned HTTP 200 and 49 listing tiles in ~38KB / ~0.5s, versus a full
    Chromium launch per term before. The old "a plain requests POST gets 403"
    note was `requests`, not curl_cffi — the same lesson Facebook taught.

    The item PAGE is NOT reachable this way (it serves a Cloudflare JS challenge),
    so this yields search rows, not per-item post dates — see the first-seen
    stamp in scrape_offerup_for_user. Any error returns the caller to the browser
    path, exactly like Facebook's fallback.
    """
    query = _offerup_query()
    if not query:
        # The browser path can self-heal a missing document; curl cannot capture
        # one (that needs the request OfferUp's own JS issues), so defer to it.
        return None, 'no stored GetModularFeed document for the browser-free path'
    try:
        from curl_cffi import requests as cffi
    except ImportError as e:
        return None, f'curl_cffi missing ({e})'

    proxies = None
    if not force_no_proxy:
        px = _get_proxy('offerup')
        if px:
            n = _normalize_proxy(px)
            proxies = {'http': n, 'https': n}
    impersonate = (os.getenv('OFFERUP_TLS_IMPERSONATE') or 'chrome').strip()
    timeout = int(os.getenv('OFFERUP_HTTP_TIMEOUT_SEC', '30'))
    body = _offerup_search_body(query, term, lat, lon)
    try:
        # The warm-up GET (robots.txt, 2.6KB) earns OfferUp's __cf_bm cookie,
        # which the credentialed POST then carries — the browser's handshake
        # without the browser. Earned once per thread and reused across terms;
        # see _offerup_curl_session.
        s, _ = _offerup_curl_session(cffi, impersonate, proxies, timeout)
        r = s.post('https://offerup.com/api/graphql', json=body, proxies=proxies,
                   timeout=timeout,
                   headers={'content-type': 'application/json', 'accept': '*/*',
                            'origin': 'https://offerup.com', 'referer': 'https://offerup.com/'})
        _record_bytes('offerup', len(r.content or b''))
    except Exception as e:
        _offerup_drop_curl_session()
        return None, f'{type(e).__name__}: {str(e)[:120]}'
    if r.status_code != 200:
        # A stale or flagged session is the likeliest cause, so the next call
        # re-warms from scratch instead of reusing it.
        _offerup_drop_curl_session()
        return None, f'HTTP {r.status_code}'
    try:
        payload = json.loads(r.text or '{}')
    except Exception:
        _offerup_drop_curl_session()
        return None, 'unparseable graphql response'
    if payload.get('errors'):
        return None, 'graphql errors: ' + json.dumps(payload['errors'])[:160]
    return _offerup_tiles_to_items(payload), None


# ---------------------------------------------------------------------------
# OfferUp's shared browser page (2026-11-24).
#
# Production Live Console, 2026-11-23 (commit 292673d, Render free tier): OfferUp
# now refuses /api/graphql to anything that has not run its homepage
# JavaScript. From Render, the browser-free request AND the lean warm-up
# (robots.txt, scripts blocked) both got HTTP 403; only a full homepage load in
# Chromium passed. On 0.1 CPU that load takes ~60s, and the old fallback paid
# it — after a fresh Chromium launch and a doomed lean attempt — for EVERY
# term: ~75s a term, ~12 minutes of OfferUp in a 10-term Pro scan.
#
# OfferUp requests are already one at a time, process-wide (_paced), so one
# page can serve all of them at no cost in throughput. It is loaded once, kept
# warm, and every search term and listing lookup from every user becomes an
# in-page fetch on it (~1s). Playwright's sync API belongs to the thread that
# started it, so the page lives on its own thread and callers hand it requests.
#
# Lock order stays acyclic: callers hold the OfferUp pace lock while they wait
# for the page, and the page thread holds a browser slot but NEVER takes a pace
# lock. While warm it keeps that slot, so between requests it steps aside for
# any thread waiting on one (_browser_waiters) and shuts itself down after
# OFFERUP_PAGE_IDLE_SEC without work.
#
# Loading, cheapest first, each step remembered by a breaker so a load that
# OfferUp refused is not paid again for hours:
#   lean  — robots.txt with scripts blocked (refused from Render since 11-23)
#   light — the full homepage, then straight to robots.txt on the same origin:
#           the cookies its JavaScript earned stay, its JS heap does not, which
#           matters on 512MB. Unproven: if OfferUp wants more than cookies, the
#           first refusal trips _OU_LIGHT_WALL and the page stays...
#   full  — ...on the homepage itself.
# ---------------------------------------------------------------------------
_OU_CURL_WALL = {'fails': 0, 'until': 0.0, 'what': 'browser-free requests',
                 'cool_env': 'OFFERUP_CURL_REST_SEC', 'cool_def': 1800,
                 'then': 'using the shared browser page'}
_OU_LEAN_WALL = {'fails': 0, 'until': 0.0, 'what': 'the lean warm-up', 'limit': 1,
                 'cool_env': 'OFFERUP_LEAN_REST_SEC', 'cool_def': 21600,
                 'then': 'loading the full homepage instead'}
_OU_LIGHT_WALL = {'fails': 0, 'until': 0.0, 'what': 'the light page', 'limit': 1,
                  'cool_env': 'OFFERUP_LIGHT_REST_SEC', 'cool_def': 21600,
                  'then': 'keeping the full homepage open'}
_OU_PAGE_WALL = {'fails': 0, 'until': 0.0, 'what': 'the shared browser page',
                 'cool_env': 'OFFERUP_PAGE_REST_SEC', 'cool_def': 1800,
                 'then': 'falling back to one browser per search'}

_OU_PAGE_FETCH_JS = """
async ([body, timeoutMs]) => {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const res = await fetch('/api/graphql', {
      method: 'POST', credentials: 'include', signal: ctl.signal,
      headers: {'content-type': 'application/json'}, body: body});
    return {status: res.status, text: await res.text()};
  } catch (e) {
    return {status: 0, text: String((e && e.message) || e)};
  } finally {
    clearTimeout(timer);
  }
}
"""
_OU_PAGE_RELOAD_ON = (0, 401, 403)


def _offerup_page_enabled():
    """ON by default. OFFERUP_BROWSER_PAGE=0 restores one browser per search."""
    return _env_flag('OFFERUP_BROWSER_PAGE', True)


def _ou_env_num(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return float(default)


def _ou_light_url():
    return os.getenv('OFFERUP_WARMUP_URL', 'https://offerup.com/robots.txt')


class _OfferUpPageDriver(object):
    """The real Chromium behind _OfferUpPage. Every method runs on the page's own thread."""

    def __init__(self):
        self._pw = self._browser = self._ctx = self._page = None

    def start(self):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(**_pw_launch_kwargs('offerup'))

    def load(self, mode):
        """'lean' = robots.txt with scripts blocked; 'full' = the homepage with its JavaScript."""
        self._close_ctx()
        self._ctx = _pw_new_context(self._browser, stealth=True, platform='offerup',
                                    force_no_proxy=_env_flag('OFFERUP_GRAPHQL_NO_PROXY', True),
                                    block_scripts=(mode == 'lean'))
        self._page = self._ctx.new_page()
        _attach_byte_counter(self._page, 'offerup')
        url = _ou_light_url() if mode == 'lean' else 'https://offerup.com/'
        try:
            self._page.goto(url, wait_until='domcontentloaded',
                            timeout=int(_ou_env_num('OFFERUP_PAGE_NAV_TIMEOUT_MS', 60000)))
        except Exception as e:
            # Not fatal: the cookies are often set before the timeout, and the
            # first request will say whether they were.
            print('[offerup page] %s navigation: %s' % (mode, str(e)[:140]), flush=True)
        self._page.wait_for_timeout(1500 if mode == 'lean' else 3000)

    def lighten(self):
        """Leave the homepage for a tiny same-origin page, keeping its cookies."""
        try:
            self._page.goto(_ou_light_url(), wait_until='domcontentloaded', timeout=40000)
            return True
        except Exception as e:
            print('[offerup page] light navigation: %s' % str(e)[:140], flush=True)
            return False

    def post(self, body, timeout_ms):
        return self._page.evaluate(_OU_PAGE_FETCH_JS, [body, int(timeout_ms)])

    def _close_ctx(self):
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
        self._ctx = self._page = None

    def close(self):
        self._close_ctx()
        for obj, meth in ((self._browser, 'close'), (self._pw, 'stop')):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception:
                    pass
        self._browser = self._pw = None


class _OfferUpPage(object):
    """
    One warm OfferUp page on its own thread, serving every caller in turn.
    See the block comment above. `driver_factory` is swapped in tests.
    """

    def __init__(self, driver_factory=None):
        self._factory = driver_factory or _OfferUpPageDriver
        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._state = {'mode': None, 'loaded_at': 0.0}
        self.stats = {'starts': 0, 'warmups': 0, 'calls': 0, 'refusals': 0}

    # ---------------------------------------------------------------- callers
    def call(self, body, timeout=None):
        """
        POST `body` (a JSON string) to /api/graphql from the warm page.
        Returns {'status', 'text', 'warmed_sec'}; status 0 = no answer. Safe to
        call while holding the OfferUp pace lock: the page thread never takes one.
        """
        if _ou_item_wall_open(_OU_PAGE_WALL):
            return {'status': 0, 'text': 'shared browser page resting after failures',
                    'warmed_sec': 0.0}
        ok, why = _ou_browser_ok()
        if not ok:
            return {'status': 0, 'text': '%s (%s)' % (_OU_NO_BROWSER, why), 'warmed_sec': 0.0}
        box = {'ev': threading.Event(), 'res': None}
        with self._lock:
            self._q.put((body, box))
            if self._thread is None:
                self._stop.clear()
                self._thread = threading.Thread(target=self._run, name='offerup-page', daemon=True)
                self._thread.start()
        wait = _ou_env_num('OFFERUP_PAGE_CALL_TIMEOUT_SEC', 240) if timeout is None else timeout
        if not box['ev'].wait(wait):
            box['abandoned'] = True
            return {'status': 0, 'text': 'timed out waiting for the shared browser page',
                    'warmed_sec': 0.0}
        return box['res']

    def is_open(self):
        """A page thread exists (its browser is running or starting): already paid for."""
        t = self._thread
        return t is not None and t.is_alive()

    def health(self):
        t = self._thread
        st = self._state
        out = {'state': 'open' if (t is not None and t.is_alive()) else 'closed',
               'mode': st.get('mode'), 'warmups': self.stats['warmups'],
               'calls': self.stats['calls'], 'refusals': self.stats['refusals']}
        if st.get('mode') and st.get('loaded_at'):
            out['page_age_min'] = round((time.time() - st['loaded_at']) / 60.0, 1)
        if _ou_item_wall_open(_OU_PAGE_WALL):
            out['state'] = 'resting'
        return out

    def shutdown(self, wait=10.0):
        """Tests and process exit: close the page at the next idle moment."""
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(wait)

    # ------------------------------------------------------------ page thread
    @staticmethod
    def _answer(box, res):
        box['res'] = res
        box['ev'].set()

    def _fail_all(self, why):
        """Answer everything queued, and let the next call start a fresh thread."""
        with self._lock:
            while True:
                try:
                    _, box = self._q.get_nowait()
                except queue.Empty:
                    break
                self._answer(box, {'status': 0, 'text': why, 'warmed_sec': 0.0})
            if self._thread is threading.current_thread():
                self._thread = None

    def _run(self):
        st = self._state = {'mode': None, 'loaded_at': 0.0}
        with _browser_slot():
            drv = None
            try:
                drv = self._factory()
                try:
                    drv.start()
                except Exception as e:
                    _ou_item_wall_record(False, 'launch %s' % type(e).__name__, wall=_OU_PAGE_WALL)
                    self._fail_all('could not start a browser (%s)' % type(e).__name__)
                    return
                self.stats['starts'] += 1
                last = time.time()
                idle = _ou_env_num('OFFERUP_PAGE_IDLE_SEC', 420)
                while True:
                    try:
                        body, box = self._q.get(timeout=0.5)
                    except queue.Empty:
                        with self._lock:
                            if self._q.empty() and (self._stop.is_set()
                                                    or time.time() - last >= idle
                                                    or _browser_waiters() > 0):
                                self._thread = None
                                return
                        continue
                    if box.get('abandoned'):
                        continue
                    try:
                        res = self._serve(drv, body, st)
                    except Exception as e:
                        # The browser itself failed (crashed, killed, unusable).
                        # Answer everyone; the next call starts a fresh one.
                        _ou_item_wall_record(False, type(e).__name__, wall=_OU_PAGE_WALL)
                        self._answer(box, {'status': 0, 'warmed_sec': 0.0,
                                           'text': 'browser page failed (%s)' % type(e).__name__})
                        self._fail_all('browser page restarting')
                        return
                    self._answer(box, res)
                    last = time.time()
            except Exception as e:
                self._fail_all('browser page failed (%s)' % type(e).__name__)
            finally:
                st['mode'] = None
                if drv is not None:
                    try:
                        drv.close()
                    except Exception:
                        pass
                with self._lock:
                    if self._thread is threading.current_thread():
                        self._thread = None

    def _load(self, drv):
        if _env_flag('OFFERUP_LEAN_WARMUP', True) and not _ou_item_wall_open(_OU_LEAN_WALL):
            drv.load('lean')
            return 'lean'
        drv.load('full')
        if _env_flag('OFFERUP_PAGE_LIGHTEN', True) and not _ou_item_wall_open(_OU_LIGHT_WALL):
            if drv.lighten():
                return 'light'
        return 'full'

    def _post(self, drv, body):
        try:
            out = drv.post(body, _ou_env_num('OFFERUP_PAGE_FETCH_TIMEOUT_MS', 30000)) or {}
            return {'status': int(out.get('status') or 0), 'text': out.get('text') or ''}
        except Exception as e:
            # The PAGE failed, not necessarily the browser: reload it next attempt.
            return {'status': 0, 'text': 'page evaluate failed (%s)' % type(e).__name__}

    def _serve(self, drv, body, st):
        warmed, res = 0.0, {'status': 0, 'text': ''}
        max_age = _ou_env_num('OFFERUP_PAGE_MAX_AGE_SEC', 1500)
        for attempt in range(3):
            if st['mode'] is None or time.time() - st['loaded_at'] > max_age:
                t0 = time.time()
                st['mode'] = self._load(drv)
                st['loaded_at'] = time.time()
                warmed += time.time() - t0
                self.stats['warmups'] += 1
            res = self._post(drv, body)
            if res['status'] not in _OU_PAGE_RELOAD_ON:
                break
            # Refused: blame how the page was loaded, and load it differently.
            self.stats['refusals'] += 1
            mode, st['mode'] = st['mode'], None
            why = 'HTTP %s' % res['status'] if res['status'] else res['text'][:60]
            if mode == 'lean':
                _ou_item_wall_record(False, why, wall=_OU_LEAN_WALL)
            elif mode == 'light':
                _ou_item_wall_record(False, why, wall=_OU_LIGHT_WALL)
            elif attempt >= 1:
                break            # a freshly loaded homepage was refused too
        self.stats['calls'] += 1
        if res['status'] == 200:
            _ou_item_wall_record(True, wall=_OU_PAGE_WALL)
        elif res['status'] in _OU_PAGE_RELOAD_ON:
            # Refused even on a freshly loaded homepage: OfferUp is refusing
            # this server's browser too. Two such calls in a row and the page
            # rests, so no caller pays a ~60s reload for nothing.
            _ou_item_wall_record(False, 'refused after a fresh load (%s)'
                                 % ('HTTP %s' % res['status'] if res['status']
                                    else res['text'][:60]), wall=_OU_PAGE_WALL)
        res['warmed_sec'] = round(warmed, 1)
        return res


_OU_PAGE = _OfferUpPage()


# ---------------------------------------------------------------------------
# Memory guard for OfferUp's browser (2026-11-25 outage).
#
# Production, 2026-11-25 16:58:28 UTC: a scan logged "retrying with a full page
# load" for OfferUp and then NOTHING — no error, no "scan complete". The whole
# process was killed, and with it the API: every dashboard sat on VERIFYING
# CLEARANCE (it asked for settings once and never retried) until the service
# came back ~27 minutes later, and the next OfferUp full load killed it again
# (~17:24:49). OfferUp's homepage in Chromium does not reliably fit next to
# the app in a 512MB instance, and the platform kills the whole service when
# the total goes over.
#
# So a browser for OfferUp is launched only when the container can afford one:
# at least OFFERUP_BROWSER_MIN_FREE_MB (default 450) free. Otherwise OfferUp is
# skipped for that scan, said once in the console, and the server stays up — a
# missing marketplace beats a dead API for everyone. Set it to 0 to disable the
# guard (e.g. on a larger instance where it would never trip anyway).
#
# Why 450, not the original 400 (2026-12-01): live readings swing by over
# 100 MB (273 MB free a minute after a boot, 393 MB free after a day idle), so
# 400 left a 7 MB margin at the quiet end, which is no margin at all. At 450 a
# 512 MB box never qualifies (the app alone is well over 62 MB); a 2 GB one
# always does.
# ---------------------------------------------------------------------------
_CGROUP_ROOT = '/sys/fs/cgroup'
_OU_NO_BROWSER = 'needs a browser this server cannot afford'


def _read_first(path):
    with open(path, 'r') as f:
        return f.read().strip()


def _stat_value(path, key):
    try:
        with open(path, 'r') as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2 and parts[0] == key:
                    return int(parts[1])
    except Exception:
        pass
    return 0


def _proc_tree_rss_mb():
    """RSS of this process and all its descendants (Linux /proc), or None."""
    try:
        me = os.getpid()
        parent = {}
        for name in os.listdir('/proc'):
            if not name.isdigit():
                continue
            try:
                stat = _read_first('/proc/%s/stat' % name)
                parent[int(name)] = int(stat[stat.rfind(')') + 2:].split()[1])
            except Exception:
                continue
        tree, frontier = {me}, [me]
        while frontier:
            p = frontier.pop()
            for c, pp in parent.items():
                if pp == p and c not in tree:
                    tree.add(c)
                    frontier.append(c)
        total_kb = 0
        for pid in tree:
            total_kb += _stat_value('/proc/%d/status' % pid, 'VmRSS:')
        return total_kb / 1024.0
    except Exception:
        return None


def _container_memory_usage_mb():
    """
    (limit_mb, used_mb) for this container, or (None, None) when unknowable
    (local Windows dev). Used = cgroup usage minus reclaimable page cache.
    Falls back to INSTANCE_MEMORY_MB (512 on Render when no cgroup limit is
    visible) against this process tree's RSS.
    """
    root = _CGROUP_ROOT
    try:                                                     # cgroup v2
        raw = _read_first(os.path.join(root, 'memory.max'))
        limit = None if raw == 'max' else int(raw)
        cur = int(_read_first(os.path.join(root, 'memory.current')))
        cur -= _stat_value(os.path.join(root, 'memory.stat'), 'inactive_file')
        if limit:
            return limit / 1048576.0, max(0, cur) / 1048576.0
    except Exception:
        pass
    try:                                                     # cgroup v1
        limit = int(_read_first(os.path.join(root, 'memory', 'memory.limit_in_bytes')))
        cur = int(_read_first(os.path.join(root, 'memory', 'memory.usage_in_bytes')))
        cur -= _stat_value(os.path.join(root, 'memory', 'memory.stat'), 'total_inactive_file')
        if limit < (1 << 60):
            return limit / 1048576.0, max(0, cur) / 1048576.0
    except Exception:
        pass
    declared = os.getenv('INSTANCE_MEMORY_MB') or ('512' if os.getenv('RENDER') else '')
    try:
        limit_mb = float(declared) if declared else None
    except ValueError:
        limit_mb = None
    if not limit_mb:
        return None, None
    used = _proc_tree_rss_mb()
    return (limit_mb, used) if used is not None else (None, None)


def _ou_browser_ok():
    """(ok, detail): may OfferUp launch a browser right now?"""
    if _OU_PAGE.is_open():
        return True, ''                     # already running: nothing new to afford
    return _browser_memory_ok('OFFERUP_BROWSER_MIN_FREE_MB', 450)


def _browser_memory_ok(env_name, default_mb):
    """
    (ok, detail): is there room for a browser that needs `env_name` MB free?

    Shared by every guarded launcher: OfferUp above, Facebook's fallbacks
    (_fb_browser_ok). 0 switches a guard off.
    """
    need = _ou_env_num(env_name, default_mb)
    if need <= 0:
        return True, ''
    limit, used = _container_memory_usage_mb()
    if limit is None or used is None:
        return True, ''                     # cannot tell (local dev): do not block
    # An explicit size wins over a container that reports more than the plan
    # actually allows (the platform, not the cgroup, may be what kills us).
    declared = _ou_env_num('INSTANCE_MEMORY_MB', 0)
    if declared > 0:
        limit = min(limit, declared)
    free = limit - used
    if free >= need:
        return True, ''
    return False, '%d MB free of %d MB; a browser needs about %d' % (free, limit, need)


def _offerup_search_body(query, term, lat, lon, limit=None):
    if limit is None:
        try:
            limit = int(os.getenv('OFFERUP_MAX_ROWS_PER_TERM', '30')) or 30
        except ValueError:
            limit = 30
    params = [
        {'key': 'q', 'value': term},
        {'key': 'platform', 'value': 'web'},
        {'key': 'lon', 'value': str(lon)},
        {'key': 'lat', 'value': str(lat)},
        {'key': 'limit', 'value': str(limit)},
    ]
    return {'operationName': 'GetModularFeed',
            'variables': {'debug': False, 'searchParams': params},
            'query': query}


def _ou_note_page_warmup(res):
    """One plain line when a request had to wait for the page to load."""
    sec = (res or {}).get('warmed_sec') or 0
    if sec >= 1:
        _emit("[offerup] opened OfferUp in a browser page (%ds on this server); "
              "the next searches reuse it" % sec, 'info')


def _offerup_search_on_page(query, term, lat, lon):
    """GetModularFeed through the shared page. Returns (items, err)."""
    res = _OU_PAGE.call(json.dumps(_offerup_search_body(query, term, lat, lon)))
    _ou_note_page_warmup(res)
    if res.get('status') != 200:
        return None, ('page HTTP %s' % res.get('status') if res.get('status')
                      else (res.get('text') or 'no answer')[:120])
    try:
        payload = json.loads(res.get('text') or '{}')
    except Exception:
        return None, 'unparseable graphql response'
    if payload.get('errors'):
        return None, 'graphql errors: ' + json.dumps(payload['errors'])[:160]
    return _offerup_tiles_to_items(payload), None


def _ou_curl_refused(err):
    """
    Count a failed browser-free request. Refusals (401/403) feed _OU_CURL_WALL;
    the console hears about it once when the route starts resting, in plain
    words, not in red on every term as before.
    """
    err = str(err or '')
    if err.startswith('HTTP 401') or err.startswith('HTTP 403'):
        if _ou_item_wall_record(False, err, wall=_OU_CURL_WALL):
            _emit("[offerup] OfferUp is refusing browser-free requests from this server — "
                  "using the shared browser page for the next %s"
                  % _ou_span(_ou_wall_cooldown(_OU_CURL_WALL)), 'info')
        else:
            _emit("[offerup] browser-free request refused (%s) — using the browser page" % err,
                  'info')
    else:
        _emit("[offerup] browser-free request failed (%s) — using the browser page" % err, 'info')


def offerup_route_health():
    """In-memory OfferUp route state for /health. Makes no request."""
    now = time.time()

    def rest(wall):
        left = wall['until'] - now
        return 'resting %s' % _ou_span(int(left) + 59) if left > 0 else 'ok'

    try:
        ok, why = _ou_browser_ok()
        memory = 'ok' if ok else 'too little memory for a browser: ' + why
    except Exception as e:
        memory = 'unknown (%s)' % type(e).__name__
    return {
        'browser_free': rest(_OU_CURL_WALL) if _env_flag('OFFERUP_BROWSERLESS', True) else 'off',
        'browser_page': _OU_PAGE.health() if _offerup_page_enabled() else 'off',
        'browser_memory': memory,
        'listing_lookups': rest(_OU_LISTING_WALL) if offerup_listing_api_enabled() else 'off',
    }


def _offerup_fetch_via_graphql(term, lat, lon, force_no_proxy=False):
    """
    Search OfferUp at explicit coordinates. Returns (items, error_or_None).

    Routes, cheapest first:
      1. browser-free curl_cffi (OFFERUP_BROWSERLESS) — skipped while OfferUp
         has been refusing it (_OU_CURL_WALL: 2 refusals -> rest 30 min);
      2. the shared warm browser page (_OU_PAGE; OFFERUP_BROWSER_PAGE=0 = off);
      3. one browser per search (the old fallback), which can re-capture a
         drifted query document — used when the page is off or resting, or
         its reply says the stored document no longer matches theirs.
    An error from 2 is returned as is: the caller's HTML fallback runs next.
    """
    if _env_flag('OFFERUP_BROWSERLESS', True) and not _ou_item_wall_open(_OU_CURL_WALL):
        items, err = _offerup_fetch_via_curl(term, lat, lon, force_no_proxy=force_no_proxy)
        if not err:
            _ou_item_wall_record(True, wall=_OU_CURL_WALL)
            return items, None
        _ou_curl_refused(err)
    # Every route below launches Chromium. On 2026-11-25 that killed the whole
    # 512MB service mid-scan (API included), so it needs the memory first.
    ok, why = _ou_browser_ok()
    if not ok:
        return [], '%s (%s)' % (_OU_NO_BROWSER, why)
    query = _offerup_query()
    if query and _offerup_page_enabled():
        if _ou_item_wall_open(_OU_PAGE_WALL):
            # Resting because a fresh browser was refused or kept failing: one
            # browser per search would hit the same wall at ~75s a term.
            return [], 'shared browser page resting after repeated failures'
        items, err = _offerup_search_on_page(query, term, lat, lon)
        if not err:
            return items, None
        if not err.startswith('graphql errors'):
            return [], 'browser page: ' + err
        _emit("[offerup] stored search document no longer matches OfferUp's — "
              "re-capturing it", 'info')
    return _offerup_fetch_via_graphql_browser(term, lat, lon, force_no_proxy=force_no_proxy)


@_uses_browser
def _offerup_fetch_via_graphql_browser(term, lat, lon, force_no_proxy=False):
    """The Chromium fallback for GetModularFeed. Holds a process-wide browser slot."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        return [], f'playwright missing ({e})'

    query = _offerup_query()
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(**_pw_launch_kwargs('offerup'))
        except Exception as e:
            return [], f'launch failed: {e}'
        try:
            # Lean warm-up needs a stored query document: re-capturing one means
            # intercepting the request OfferUp's own JS issues, and lean mode
            # does not load that JS. No document -> go straight to the full path,
            # which can self-heal.
            if (query and _env_flag('OFFERUP_LEAN_WARMUP', True)
                    and not _ou_item_wall_open(_OU_LEAN_WALL)):
                items, err = _offerup_lean_attempt(browser, query, term, lat, lon,
                                                   force_no_proxy)
                if not err:
                    return items, None
                if '403' in err or '401' in err:
                    # Refused, not broken: skip this step for hours (shared with
                    # the browser page's loader) instead of paying it every term.
                    _ou_item_wall_record(False, err, wall=_OU_LEAN_WALL)
                _emit(f"[offerup] lean warm-up failed ({err}) — "
                      "retrying with a full page load", 'info')

            ctx = _pw_new_context(browser, stealth=True, platform='offerup',
                                  force_no_proxy=force_no_proxy)
            page = ctx.new_page()
            _attach_byte_counter(page, 'offerup')
            # One real page load first: the API rejects requests that don't
            # carry a browser session.
            try:
                page.goto('https://offerup.com/', wait_until='domcontentloaded', timeout=40000)
                page.wait_for_timeout(3000)
            except Exception as e:
                _emit(f"[offerup] warm-up navigation failed: {e}")

            if not query:
                query = _offerup_capture_query(page)
                if not query:
                    return [], 'no GetModularFeed query available'

            for attempt in (1, 2):
                items, err = _offerup_gql_call(page, query, term, lat, lon)
                if not err:
                    return items, None
                if 'unparseable' in err:
                    return [], err
                if attempt == 1:
                    # Most likely our stored document drifted from theirs.
                    query = _offerup_capture_query(page) or query
                    continue
                return [], err
            return [], 'graphql retry exhausted'
        finally:
            try:
                browser.close()
            except Exception:
                pass


@_uses_browser
def _offerup_fetch_with_playwright(url, stealth=False, force_no_proxy=False):
    """Fetch OfferUp search page using Playwright headless Chromium."""
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError as e:
        _emit(f"[offerup] Playwright not importable ({e}). "
              f"THIS BACKEND IS RUNNING: {sys.executable} — "
              "it must be <project>/.venv/Scripts/python.exe")
        return ''
    try:
        nav_wait_ms = int(os.getenv('OFFERUP_PLAYWRIGHT_WAIT_MS', '8000'))
    except ValueError:
        nav_wait_ms = 8000
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(**_pw_launch_kwargs('offerup'))
        except Exception as e:
            _emit(f"[offerup] chromium launch failed: {e}")
            return ''
        ctx = _pw_new_context(browser, stealth=stealth, platform='offerup',
                              force_no_proxy=force_no_proxy)
        page = ctx.new_page()
        _attach_byte_counter(page, 'offerup')
        try:
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=30000)
            except Exception as e:
                _emit(f"[offerup nav warning] {e}")
            try:
                page.wait_for_selector("a[href*='/item/']", timeout=nav_wait_ms)
            except PWTimeout:
                pass

            # OfferUp lazy-loads tiles on scroll. Without this a page settles at
            # only a handful of listings (measured 5 rows / 229KB) while the same
            # search scrolled reaches 31+ rows / 290KB. Stop early once the page
            # stops growing so we don't scroll a short result set pointlessly.
            try:
                scroll_count = int(os.getenv('OFFERUP_SCROLL_COUNT', '4'))
            except ValueError:
                scroll_count = 4
            last_height = 0
            for _ in range(max(0, scroll_count)):
                try:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1500)
                    height = page.evaluate("document.body.scrollHeight") or 0
                    if height <= last_height:
                        break
                    last_height = height
                except Exception:
                    break

            page.wait_for_timeout(1500)
            return page.content()
        except Exception as e:
            _emit(f"[offerup playwright error] {e}")
            try:
                return page.content()
            except Exception:
                return ''
        finally:
            browser.close()


_PATCHRIGHT_UA_CACHE = None
_PATCHRIGHT_UA_LOCK = threading.Lock()


def _patchright_clean_ua():
    """
    Chrome's headless mode puts the literal string 'HeadlessChrome' in the
    User-Agent, which is all Cloudflare needs to block us. Read the browser's
    own UA once and swap that token for 'Chrome'.

    Deriving it (rather than hardcoding) keeps the version in lockstep with the
    Sec-CH-UA client hints Chrome sends — a UA/client-hint version mismatch is
    itself a bot signal. Cached: the discovery launch happens once per process.
    """
    global _PATCHRIGHT_UA_CACHE
    if _PATCHRIGHT_UA_CACHE is not None:
        return _PATCHRIGHT_UA_CACHE
    override = (os.getenv('MERCARI_UA') or '').strip()
    if override:
        _PATCHRIGHT_UA_CACHE = override
        return _PATCHRIGHT_UA_CACHE

    # Serialised, and on a private directory. Measured with 10 concurrent
    # scrapes: every worker saw an empty cache, all ten launched Chrome on the
    # SAME probe profile, Chrome's SingletonLock rejected most of them, and they
    # all fell back to the static UA below — which pins Chrome/150 while the real
    # browser is 151. A UA/client-hint version mismatch is exactly the signal
    # this function exists to avoid, so under load the evasion silently undid
    # itself. Double-checked so the winner's result is reused, not re-probed.
    with _PATCHRIGHT_UA_LOCK:
        if _PATCHRIGHT_UA_CACHE is not None:
            return _PATCHRIGHT_UA_CACHE
        prof = None
        try:
            from patchright.sync_api import sync_playwright
            prof = tempfile.mkdtemp(prefix='pixelflip_ua_probe_')
            with _browser_slot(blocking=False) as got_slot:
                if not got_slot:
                    # Another browser is live. Waiting could deadlock (the caller
                    # may hold a pace lock); the static UA below is the safe answer.
                    raise RuntimeError('browser budget busy')
                with sync_playwright() as p:
                    ctx = p.chromium.launch_persistent_context(
                        prof, headless=True,
                        no_viewport=True,
                        **_mercari_chrome_kwargs(),
                    )
                    ua = ctx.new_page().evaluate('navigator.userAgent')
                    ctx.close()
            _PATCHRIGHT_UA_CACHE = (ua or '').replace('HeadlessChrome', 'Chrome')
        except Exception as e:
            print(f"[mercari] UA probe failed ({e}); falling back to static UA", flush=True)
            _PATCHRIGHT_UA_CACHE = (
                'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                '(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36'
            )
        finally:
            if prof:
                try:
                    shutil.rmtree(prof, ignore_errors=True)
                except Exception:
                    pass
    return _PATCHRIGHT_UA_CACHE


# Chrome flags that shrink the capture render's process tree. Each one removes
# a helper process or a buffer we never read; none of them changes what the page
# renders, so listing counts are unaffected. Enabled with MERCARI_LOWMEM=1.
_MERCARI_LOWMEM_ARGS = [
    '--renderer-process-limit=1',      # one renderer instead of one per frame
    '--disable-gpu',                   # drops the GPU process entirely
    '--disable-software-rasterizer',
    '--disable-extensions',
    '--disable-background-networking',
    '--disable-sync',
    '--mute-audio',
    # We already block image REQUESTS; this also stops Blink allocating decode
    # buffers for anything that slips through (data: URIs, CSS backgrounds).
    '--blink-settings=imagesEnabled=false',
    '--js-flags=--max-old-space-size=128',
]


def _mercari_chrome_kwargs(bundled=False):
    """
    How to reach real Chrome: by channel, or by explicit path.

    `channel='chrome'` asks Playwright to find a system-installed Chrome, which
    on Render's native runtime does not exist — installing it needs apt and
    root. MERCARI_CHROME_PATH points straight at a binary instead, so Chrome can
    be unpacked from its .deb with `dpkg-deb -x` (no root) during the build.

    The two are mutually exclusive in Playwright: passing both raises.

    `bundled=True` returns neither, so patchright uses its OWN Chromium. That is
    viable for the search-API path — measured 2026-08-12, all three combinations
    against the same term:

        patchright + real Chrome        28 items
        patchright + bundled Chromium   28 items
        playwright + bundled Chromium   HTTP 403

    So patchright is the load-bearing part, not the Chrome binary. This matters
    because the rootless `dpkg-deb -x` unpack cannot install Chrome's shared
    library dependencies, and a Chrome that starts (about:blank works) but
    cannot do TLS looks exactly like Cloudflare blocking us.
    """
    if bundled or _env_flag('MERCARI_BUNDLED_CHROMIUM', False):
        return {}
    explicit = (os.getenv('MERCARI_CHROME_PATH') or '').strip()
    if explicit:
        if not os.path.isfile(explicit):
            _emit(f"[mercari] MERCARI_CHROME_PATH set but no file at {explicit} — falling back to channel")
        else:
            return {'executable_path': explicit}
    return {'channel': os.getenv('MERCARI_CHROME_CHANNEL', 'chrome')}


# ---------------------------------------------------------------------------
# Mercari via its own search API (searchFacetQuery)
#
# Measured 2026-08-11, direct from a residential IP:
#
#   full search page render      4,251 KB   (script 3,225, image 468, font 123)
#   searchFacetQuery replay          4.5 KB wire  (54 KB uncompressed)
#
# 945x less per term. The page downloads 3.2MB of JavaScript whose entire job is
# to issue this one API call and render its result, which we then parse back out
# of the DOM. Same shape as the OfferUp and Facebook work.
#
# Three things make it possible:
#   * The call must come from INSIDE the page. Mercari 403s /v1/api for a plain
#     request — it is checking the session cookie, the Cloudflare clearance and
#     Chromium's TLS fingerprint, none of which a `requests` call has.
#
#     ...which is true of `requests`, but NOT of a client that impersonates
#     Chrome's TLS handshake. Measured 2026-08-13, same URL, same moment, with
#     the same captured bearer, the same headers and the same 11 profile cookies
#     including a live cf_clearance:
#
#         in-page   page.evaluate()      : HTTP 200, 28 items
#         requests  direct / via proxy   : HTTP 403, 'Just a moment...' (12 KB)
#         curl_cffi direct               : HTTP 200, 28 items, 0.2s
#         curl_cffi via proxy            : HTTP 200, 28 items, 1.4s
#
#     The gate is the TLS FINGERPRINT ALONE — not the cookies, not the token.
#     That is what _mercari_fetch_browserless exploits: the REPLAY needs no
#     browser, only a client that handshakes like Chrome. A browser is still
#     required once per TTL to mint the bearer, because that comes from
#     Mercari's app JS and cannot be requested directly.
#
#     Do not retry plain requests/httpx here — they fail on the handshake, long
#     before any header you could add matters.
#   * The persistent profile already holds cf_clearance, so the bootstrap can be
#     robots.txt (0.8 KB) rather than a search page.
#   * `authorization: Bearer <jwt>` is NOT in any cookie or localStorage — it
#     comes from Mercari's app JS. So it has to be captured from one real page
#     load and reused, and re-captured when it expires.
#
# Two response-shrinking parameters, both measured:
#   facetTypes: []  200KB -> 138KB   (category/brand/price filter UI we never read)
#   length: 40      138KB ->  55KB   (MERCARI_MAX_ROWS_PER_TERM is 30)
#
# The token used to be kept in memory ONLY, on the reasoning that a restart
# needs a fresh capture anyway because it expires. MEASURED 2026-08-13 and that
# is wrong: a context written to disk and reloaded in a FRESH process returned
# the same 56 listings for two terms at 7.9 KB and 6.3s, against 3,063 KB and
# 15.9s for the same run when it had to capture. The capture render IS Mercari's
# bandwidth — everything else is already 4 KB per term.
#
# It is still a live session credential on disk, which is why it is TTL-bounded
# and written 0600 to the temp dir rather than beside the source. That is the
# same tradeoff already accepted for the persistent Chrome profile, which holds
# cf_clearance — an equivalent credential — for exactly the same reason.
# Staleness is free: a 401/403 triggers the existing single re-capture.
# ---------------------------------------------------------------------------

_MERCARI_API_CTX = None            # {'headers': {...}, 'variables': {...}, 'ext': str}
_MERCARI_API_LOCK = threading.Lock()
# Set when a capture fails, so a broken environment costs one attempt per
# cooldown rather than one per scrape. Without this, an environment where
# mercari.com is unreachable (observed on Render 2026-08-12) burns the full
# navigation timeout every single cycle BEFORE falling back — which is how a
# broken platform ends up delaying every working one behind it.
_MERCARI_API_COOLDOWN_UNTIL = 0.0


def _mercari_ctx_state_key():
    """Overridable so a test never clobbers the live captured token."""
    return (os.getenv('MERCARI_CTX_STATE_KEY') or 'mercari_api_ctx').strip()


def _persist_mercari_ctx(ctx):
    """
    Store the captured search context in the database.

    In Postgres rather than a file because Render instances do not share a disk,
    so a per-instance file meant a per-instance capture — and because the point
    of shared storage here is that the capture can run somewhere else entirely.
    A box with no room for Chrome can scrape Mercari all week off a token minted
    on a laptop or a CI runner. See capture_mercari_token.py.
    """
    if not _env_flag('MERCARI_PERSIST_CTX', True) or not ctx:
        return
    conn = cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO scraper_state (key, value, updated_at) "
            "VALUES (%s, %s::jsonb, NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, "
            "updated_at = EXCLUDED.updated_at;",
            (_mercari_ctx_state_key(),
             json.dumps({'stamp': time.time(), 'ctx': ctx})),
        )
        conn.commit()
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        # Never fatal: a context we cannot store still works for this process.
        print(f"[mercari] could not persist search context: {e}", flush=True)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _mercari_token_expiry(ctx):
    """
    When the captured bearer actually stops working — read from the token itself.

    It is a JWT: base64url header.payload.signature, and the payload carries an
    `exp` claim. Decoded 2026-08-13, Mercari issues these with a 10,080-minute
    (SEVEN DAY) life. Guessing a cache TTL was throwing a perfectly good token
    away and paying a ~1GB browser capture to mint an identical one.

    Reading `exp` is not trusting the token — we never validate its signature or
    act on its contents. It is a hint about when to refresh, and a wrong answer
    costs one 403 and one re-capture.

    Returns an epoch, or None when the token is not a readable JWT.
    """
    import base64
    try:
        tok = ((ctx or {}).get('headers') or {}).get('authorization') or ''
        tok = tok.replace('Bearer ', '').strip()
        parts = tok.split('.')
        if len(parts) != 3:
            return None
        seg = parts[1]
        body = json.loads(base64.urlsafe_b64decode(seg + '=' * (-len(seg) % 4)))
        exp = body.get('exp')
        return float(exp) if exp else None
    except Exception:
        return None


def _mercari_token_state():
    """
    ('ok' | 'expired' | 'absent' | 'unreadable', exp_epoch_or_None) for the STORED
    bearer, read straight from scraper_state.

    _load_persisted_mercari_ctx() returns None for both 'expired' and 'absent',
    which is the right call for "should I use this token" but useless for telling
    the user WHY Mercari is down. This keeps the two apart so the console can say
    "token expired 2026-10-16" instead of a blank "unavailable".
    """
    conn = cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return 'unreadable', None
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM scraper_state WHERE key = %s;",
                       (_mercari_ctx_state_key(),))
        row = cursor.fetchone()
        if not row:
            return 'absent', None
        payload = row[0]
        if isinstance(payload, str):
            payload = json.loads(payload)
        ctx = (payload or {}).get('ctx') if isinstance(payload, dict) else None
        exp = _mercari_token_expiry(ctx)
        if exp is None:
            return 'unreadable', None
        return ('expired' if time.time() >= exp else 'ok'), exp
    except Exception:
        return 'unreadable', None
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


def _mercari_unavailable_reason():
    """Plain-English reason Mercari cannot run on a host that cannot mint tokens."""
    state, exp = _mercari_token_state()
    if state == 'expired' and exp:
        when = datetime.fromtimestamp(exp, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        return (f"Mercari unavailable: access token expired {when} (JWT exp passed). "
                "It renews automatically via the token job — Mercari results resume "
                "once a fresh one is minted.")
    if state == 'absent':
        return ("Mercari unavailable: no access token has been minted yet. The token "
                "job creates it; Mercari results resume once that runs.")
    return ("Mercari unavailable: its access token is unreadable and will be "
            "re-minted by the token job.")


def _load_persisted_mercari_ctx():
    """A recently captured context from disk, or None if absent/stale/unusable."""
    if not _env_flag('MERCARI_PERSIST_CTX', True):
        return None
    # A FALLBACK, not the gate. The token's own `exp` decides below; this only
    # stops a context living forever when the JWT cannot be read at all. Six
    # hours because erring long is the cheap direction — being wrong costs one
    # 403 and one re-capture, while being conservative costs a ~1GB browser
    # launch.
    #
    # It used to be applied IN ADDITION to `exp`, which quietly turned it into a
    # hard six-hour expiry on a seven-day token. Measured 2026-09-15: a context
    # with 7.0 days of JWT remaining was rejected once its stamp was 7 hours
    # old. On a box that cannot capture (MERCARI_ALLOW_CAPTURE=0 on Render) that
    # meant Mercari worked for six hours after each capture and then refused for
    # the rest of the week — defeating the mint-once/scrape-all-week split this
    # store exists to provide.
    try:
        ttl = int(os.getenv('MERCARI_CTX_TTL_SEC', '21600'))
    except ValueError:
        ttl = 21600
    conn = cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return None
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM scraper_state WHERE key = %s;",
                       (_mercari_ctx_state_key(),))
        row = cursor.fetchone()
        if not row:
            return None
        payload = row[0]
        # psycopg2 decodes jsonb to dict already; tolerate a text column too.
        if isinstance(payload, str):
            payload = json.loads(payload)
        if not isinstance(payload, dict):
            return None
        age = time.time() - float(payload.get('stamp') or 0)
        ctx = payload.get('ctx') or None
        # The token's own expiry IS the gate. Refresh a few minutes early rather
        # than discovering expiry as a mid-scrape 403. The age cap applies only
        # when there is no readable expiry to trust — see the note above.
        exp = _mercari_token_expiry(ctx)
        if exp is not None:
            try:
                margin = int(os.getenv('MERCARI_CTX_RENEW_MARGIN_SEC', '300'))
            except ValueError:
                margin = 300
            if time.time() >= exp - max(0, margin):
                _emit(f"[mercari] persisted bearer expires in "
                      f"{int((exp - time.time()) / 60)} min — re-capturing", 'info')
                return None
        elif age > max(0, ttl):
            _emit(f"[mercari] stored context is {int(age / 3600)}h old and its "
                  "expiry is unreadable — re-capturing", 'info')
            return None
        # A hand-edited or partially written row must not become a broken context
        # that fails every replay until the cap expires.
        if not (isinstance(ctx, dict)
                and isinstance(ctx.get('headers'), dict) and ctx['headers']
                and isinstance(ctx.get('variables'), dict) and ctx['variables']
                and isinstance(ctx.get('ext'), str) and ctx['ext']):
            return None
        _emit(f"[mercari] reusing stored search context ({int(age / 60)} min old, "
              f"expires in {int((exp - time.time()) / 3600)}h) — no capture render"
              if exp else
              f"[mercari] reusing stored search context ({int(age / 60)} min old) "
              "— no capture render", 'info')
        return ctx
    except Exception as e:
        # Not fatal — the caller falls through to a browser capture. Say so
        # anyway: a missing table or a permissions problem would otherwise look
        # like "Mercari is just slow" forever.
        print(f"[mercari] could not read stored search context: {e}", flush=True)
        return None
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

# ---------------------------------------------------------------------------
# Cross-user batching
#
# Mercari's search API is user-independent: no per-user session, no location, no
# auth — only the query string changes. So thirty users tracking "gameboy
# advance sp" is thirty identical requests, and one answer serves all of them.
#
# This matters most for MEMORY, which is what actually caps concurrency.
# Measured 2026-08-12 with 10 concurrent users: 6,439MB peak, ~644MB each,
# because every user opened its own real-Chrome persistent context. Batching
# collapses that to ONE browser per cycle regardless of user count, so Mercari
# stops being the reason SCRAPE_MAX_WORKERS has to stay small.
#
# Only the FETCH is shared. Price bounds, exclusions, distance, delivery prefs,
# known_links and Vision all still run per user on the fan-out, so no user sees
# another user's filtering.
# ---------------------------------------------------------------------------
_MERCARI_CYCLE = {}            # term -> (stamp, rows); merged per term across cycles
_MERCARI_CYCLE_LOCK = threading.Lock()


def _mercari_cycle_ttl():
    """
    How long a shared fetch stays usable.

    Bounded below the 5-minute priority floor so a term is never served from a
    cache older than its own scan interval — otherwise a Pro user's 5-minute
    term could be answered with 12-minute-old listings and the speed promise
    quietly stops being true.
    """
    try:
        return max(0, int(os.getenv('MERCARI_SHARED_TTL_SEC', '240')))
    except ValueError:
        return 240


def mercari_prefetch_cycle(terms, max_rows=None):
    """
    Fetch every unique term the starting users need, ONCE. Returns
    (n_terms_fetched, error).

    Called from the scheduler before users fan out to the thread pool, so the
    one browser this opens is the only one Mercari needs for the whole cycle.

    Terms already fetched within the cycle TTL are skipped, and the cache is
    MERGED per term rather than replaced. With continuous dispatch the scheduler
    calls this every cycle (15s) for whichever users it is starting; replacing
    the cache wholesale would re-fetch the same terms every 15s and evict terms
    that a scrape already in flight has not reached yet.
    """
    terms = sorted({(t or '').strip() for t in (terms or []) if (t or '').strip()})
    if not terms:
        return 0, None
    if not (_env_flag('MERCARI_USE_API', True) and _env_flag('MERCARI_SHARED_FETCH', True)):
        return 0, None
    ttl = _mercari_cycle_ttl()
    now = time.time()
    with _MERCARI_CYCLE_LOCK:
        for t in [t for t, (stamp, _) in _MERCARI_CYCLE.items() if now - stamp > ttl]:
            del _MERCARI_CYCLE[t]
        missing = [t for t in terms if t not in _MERCARI_CYCLE]
    if not missing:
        return 0, None
    if max_rows is None:
        try:
            max_rows = int(os.getenv('MERCARI_MAX_ROWS_PER_TERM', '30'))
        except ValueError:
            max_rows = 30

    items, err = _mercari_fetch_via_api(missing, max_rows)
    if items:
        stamp = time.time()
        with _MERCARI_CYCLE_LOCK:
            for t, rows in items.items():
                _MERCARI_CYCLE[t] = (stamp, rows)
    return len(items or {}), err


def _mercari_in_cooldown():
    """Seconds left on the Mercari back-off, or 0 if it is clear to try."""
    if _MERCARI_API_CTX is not None:
        return 0
    left = _MERCARI_API_COOLDOWN_UNTIL - time.time()
    return int(left) if left > 0 else 0


def _mercari_cycle_items(term):
    """This cycle's listings for `term`, or None if not fetched / too old."""
    with _MERCARI_CYCLE_LOCK:
        entry = _MERCARI_CYCLE.get(term)
        if not entry or (time.time() - entry[0]) > _mercari_cycle_ttl():
            return None
        return entry[1]


def _mercari_profile_dir():
    """
    Chrome profile directory for THIS worker.

    Chrome takes a SingletonLock on its profile directory, so concurrent scrapes
    sharing one path collide: the second launch fails or corrupts the profile,
    and what gets lost is the cf_clearance cookie the profile exists to retain —
    so the symptom is Cloudflare challenges returning, not an obvious crash.

    Keyed on the thread name because ThreadPoolExecutor reuses a bounded set of
    threads (scrape_0 .. scrape_N-1, see main()), so this yields exactly one
    profile per worker SLOT rather than one per scrape — profiles stay warm and
    their count is capped by SCRAPE_MAX_WORKERS instead of growing forever.
    """
    base = (os.getenv('PATCHRIGHT_PROFILE_DIR') or '').strip() or \
        os.path.join(tempfile.gettempdir(), 'pixelflip_mercari_profile')
    worker = re.sub(r'[^A-Za-z0-9_.-]', '_', threading.current_thread().name)
    return f'{base}_{worker}'

_MERCARI_REPLAY_JS = """
async ([url, headers]) => {
  const res = await fetch(url, {method: 'GET', headers, credentials: 'include'});
  const text = await res.text();
  return {status: res.status, text: text};
}
"""


def _mercari_api_capture(page, term='ds lite'):
    """
    Capture searchFacetQuery's headers and variables from one real page load.

    Returns the context dict, or None. This is the expensive path (a full search
    render) and exists only to mint a bearer token, so it runs once per process
    and again only when the token stops working.
    """
    captured = {}

    def on_request(r):
        if 'searchFacetQuery' in r.url and not captured:
            try:
                qs = parse_qs(urlparse(r.url).query)
                captured['variables'] = json.loads(unquote(qs['variables'][0]))
                captured['ext'] = unquote(qs['extensions'][0])
                # Drop per-request tracing headers: replaying a stale
                # sentry-trace/baggage is pointless and marks us as a replay.
                captured['headers'] = {
                    k: v for k, v in r.headers.items()
                    if k.lower() not in ('host', 'content-length', 'baggage',
                                         'sentry-trace', 'mercari-client-request-id')
                }
            except Exception:
                pass

    # searchFacetQuery fires during HYDRATION, which is CPU-bound: Mercari ships
    # ~1.9MB of app JS and `domcontentloaded` returns long before any of it has
    # run. This budget was a hardcoded 10s — generous on a laptop, short on a
    # 0.5-CPU container that needs 15-20s just to launch the browser (measured
    # on Render 2026-08-13, where a trivial example.com load took 22-24s).
    #
    # Raising the ceiling is free on the happy path: the loop exits the moment
    # the request arrives, so a fast environment never waits longer than it did.
    # It only spends the extra time when capture is already failing.
    try:
        budget_ms = int(os.getenv('MERCARI_CAPTURE_WAIT_MS', '30000'))
    except ValueError:
        budget_ms = 30000

    page.on('request', on_request)
    nav_ok = True
    try:
        page.goto(f'https://www.mercari.com/search/?keyword={quote(term, safe="")}',
                  wait_until='domcontentloaded',
                  timeout=int(os.getenv('MERCARI_NAV_TIMEOUT_MS', '45000')))
        deadline = time.time() + max(1.0, budget_ms / 1000.0)
        while time.time() < deadline:
            if captured:
                break
            page.wait_for_timeout(500)
    except Exception as e:
        nav_ok = False
        _emit(f"[mercari] api capture navigation failed: {e}")
    finally:
        try:
            page.remove_listener('request', on_request)
        except Exception:
            pass

    if captured.get('headers') and captured.get('variables'):
        # Cookies ride along with the context so the browserless replay can
        # present the same cf_clearance this page load earned. Best-effort: a
        # context without them still works through the in-page path.
        try:
            captured['cookies'] = {c['name']: c['value']
                                   for c in page.context.cookies()}
        except Exception:
            captured['cookies'] = {}
        _emit("[mercari] captured searchFacetQuery context", 'info')
        return captured

    # Exhausting the budget raises nothing, so this returned None in total
    # silence: the caller reported 'could not capture searchFacetQuery context'
    # with no way to tell slow hydration from a Cloudflare block, and the one
    # message the docs tell you to grep for — 'api capture navigation failed' —
    # is only ever printed when the NAVIGATION itself throws. Say which it was.
    if nav_ok:
        try:
            title = (page.title() or '')[:80]
        except Exception:
            title = '<unavailable>'
        low = title.lower()
        blocked = 'moment' in low or 'attention' in low or 'checking' in low
        _emit(f"[mercari] searchFacetQuery never fired within {budget_ms}ms — "
              f"page title {title!r} "
              + ('(Cloudflare challenge did not clear — this is a BLOCK)'
                 if blocked else
                 '(page loaded but hydration never reached the search call — '
                 'try raising MERCARI_CAPTURE_WAIT_MS)'))
    return None


def _mercari_api_url(ctx, term, length):
    """searchFacetQuery URL for one term, with the payload trimmed to what we use."""
    variables = json.loads(json.dumps(ctx['variables']))     # deep copy
    # `variables` used to arrive only from a live capture and was always a dict.
    # It can now come off disk (persisted context), so a truncated or hand-edited
    # file must return None like any other unusable shape rather than raising
    # AttributeError out of the middle of a scrape.
    if not isinstance(variables, dict):
        return None
    criteria = variables.get('criteria')
    if not isinstance(criteria, dict):
        return None
    criteria['query'] = term
    criteria['length'] = max(1, int(length))
    criteria['offset'] = 0
    # Filter-UI payload we never read — worth ~30% of the response on its own.
    criteria['facetTypes'] = []
    return ('https://www.mercari.com/v1/api?operationName=searchFacetQuery'
            f'&variables={quote(json.dumps(variables))}'
            f'&extensions={quote(ctx["ext"])}')


def _mercari_items_from_api(payload):
    """searchFacetQuery itemsList -> the listing dicts the pipeline expects."""
    out = []
    try:
        items = ((payload.get('data') or {}).get('search') or {}).get('itemsList') or []
    except Exception:
        return out
    for it in items:
        try:
            lid = str(it.get('id') or '').strip()
            title = (it.get('name') or '').strip()
            if not (lid and title):
                continue
            # Sold and closed listings are not actionable; alerting on one is
            # worse than missing it.
            if str(it.get('status') or '').lower() not in ('on_sale', ''):
                continue
            # PRICE IS IN CENTS. Verified 2026-08-11 against the DOM parser on
            # the same page: 10/10 items matched at price/100, 0/10 as-is.
            # Getting this backwards silently multiplies every price by 100 and
            # every user's max-price filter stops matching anything.
            try:
                price = float(it.get('price')) / 100.0
            except (TypeError, ValueError):
                continue
            if price <= 0:
                continue
            photos = it.get('photos') or []
            image_url = None
            if photos and isinstance(photos[0], dict):
                image_url = photos[0].get('imageUrl') or photos[0].get('thumbnail')
            out.append({
                'title': title,
                'price': price,
                'link': f'https://www.mercari.com/us/item/{lid}/',
                'image_url': image_url,
                # APPROXIMATE — derived from the photo's cache-buster because the
                # search payload carries no post date. /api/listings flags it to
                # the client by platform; see _mercari_listed_at_from_photo.
                'listed_at': _mercari_listed_at_from_photo(image_url),
            })
        except Exception:
            continue
    return out


def _mercari_listed_at_from_photo(image_url):
    """
    Approximate a Mercari listing's post date from its first photo's URL.

    Mercari's searchFacetQuery carries NO created timestamp — probed 2026-08-13,
    the only date-ish field on an Item is promoteExpireTime, which is a promotion
    expiry and is 0 for most listings. The detail page would have one but costs a
    fetch per listing.

    What the payload does carry is a cache-buster on the photo URL
    (`..._1.jpg?1785048429`) which is a unix timestamp. Measured across six live
    listings: 2026-07-26, 07-31, 07-21, 06-30, 07-16, 08-12 — all plausibly
    recent, all in the past, spread the way real listings are.

    It is the PHOTO UPLOAD time, not strictly the post time. Those coincide for a
    listing created once and left alone, and diverge if the seller later replaces
    the picture — which would read as NEWER than reality. So it is surfaced as
    approximate ('listed_at_approx') and must not be used for anything that
    needs precision, notably FB_MAX_LISTING_AGE_DAYS-style age cutoffs.

    Returns a tz-aware datetime, or None when the URL carries no usable stamp.
    """
    if not image_url or '?' not in str(image_url):
        return None
    raw = str(image_url).rsplit('?', 1)[-1].strip()
    if not raw.isdigit():
        return None
    try:
        ts = int(raw)
    except ValueError:
        return None
    now = time.time()
    # Sanity-bound it. A cache-buster that is not a timestamp (a build number, a
    # random int) would otherwise become a listing date in 1970 or 2087, and a
    # nonsense date on screen is worse than an honest blank.
    if not (946684800 < ts <= now + 86400):        # 2000-01-01 .. tomorrow
        return None
    try:
        return datetime.fromtimestamp(ts, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _mercari_fetch_browserless(terms, max_rows, ctx=None):
    """
    Replay searchFacetQuery over plain HTTP, with no browser in the process.

    Works because Cloudflare's gate here is the TLS handshake, not the headers —
    curl_cffi reproduces Chrome's. Measured 2026-08-13: HTTP 200 and 28 items in
    0.2s direct / 1.4s through the residential proxy, where `requests` with the
    identical bearer, headers and cf_clearance got HTTP 403.

    Returns (results, error). The caller falls back to the browser session on any
    error, so an expired token or a rotated persisted-query hash costs one cheap
    attempt rather than a failure.
    """
    try:
        from curl_cffi import requests as cffi
    except ImportError as e:
        return {}, f'curl_cffi not installed ({e})'

    ctx = ctx or _MERCARI_API_CTX or _load_persisted_mercari_ctx()
    if not (ctx and ctx.get('headers') and ctx.get('variables') and ctx.get('ext')):
        return {}, 'no captured context to replay'

    # Chrome's TLS signature, not its User-Agent. Pinned loosely on purpose:
    # curl_cffi retires old profile names, and 'chrome' tracks its newest.
    imp = (os.getenv('MERCARI_TLS_IMPERSONATE') or 'chrome').strip()
    try:
        timeout_s = int(os.getenv('MERCARI_HTTP_TIMEOUT_SEC', '45'))
    except ValueError:
        timeout_s = 45

    proxies = None
    px = _get_proxy('mercari')
    if px:
        n = _normalize_proxy(px)
        proxies = {'http': n, 'https': n}

    results = {}
    # A Session rather than bare gets. Measured 2026-08-13, the captured jar
    # holds credentials on wildly different clocks: cf_clearance 365 days and
    # the bearer 7 days, but mercarius_session ~14 minutes and __cf_bm ~27,
    # with Cloudflare rotating the latter on its responses. A jar that is never
    # updated therefore goes stale WHILE we are actively using it, and the next
    # cycle pays a ~1GB browser capture to rebuild a session we could simply
    # have kept alive.
    with cffi.Session() as sess:
        try:
            sess.cookies.update(ctx.get('cookies') or {})
        except Exception:
            pass
        for term in terms:
            url = _mercari_api_url(ctx, term, max_rows)
            if not url:
                return results, 'unexpected variables shape'
            try:
                r = sess.get(url, headers=ctx.get('headers') or {},
                             proxies=proxies, impersonate=imp, timeout=timeout_s)
            except Exception as e:
                return results, f'browserless replay failed: {type(e).__name__}: {e}'
            _record_bytes('mercari', len(r.content or b''))
            if r.status_code != 200:
                # 403 is the Cloudflare challenge page: the clearance or the
                # token aged out. The browser path re-earns both, so this is a
                # fall-through, not an error worth alarming on.
                return results, f'browserless replay HTTP {r.status_code}'
            try:
                payload = r.json()
            except Exception:
                return results, 'browserless replay returned non-JSON'
            if payload.get('errors'):
                return results, 'browserless replay returned GraphQL errors'
            results[term] = _mercari_items_from_api(payload)

        # Hand the renewed jar back so the caller can persist it.
        refreshed = {}
        try:
            jar = getattr(sess.cookies, 'jar', None)
            refreshed = ({c.name: c.value for c in jar} if jar is not None
                         else dict(sess.cookies))
        except Exception:
            refreshed = {}
        if refreshed:
            ctx['cookies'] = {**(ctx.get('cookies') or {}), **refreshed}
    return results, None


def _mercari_fetch_via_api(terms, max_rows):
    """
    Search Mercari for several terms, retrying on bundled Chromium if needed.

    The retry was written for a Render failure mode that has since been measured
    and DISPROVEN: the theory was that the rootless Chrome unpack leaves shared
    libraries missing, so real Chrome launches and then hangs on HTTPS. Running
    diagnose_mercari.py on Render on 2026-08-13 showed `ldd` clean, and real
    Chrome loading both example.com and mercari.com successfully. Do not
    reintroduce that explanation.

    The fallback is still worth keeping — patchright's own Chromium is
    measurably sufficient for this path (see _mercari_chrome_kwargs), so trying
    it costs one extra attempt and can only turn a failure into a success — but
    it is no longer evidence of anything about shared libraries.
    """
    global _MERCARI_API_CTX, _MERCARI_API_COOLDOWN_UNTIL

    # Browserless FIRST, and deliberately ahead of the cooldown check: it launches
    # no browser, so there is nothing here for the cooldown to protect. When a
    # persisted context is still good this also rescues a process that would
    # otherwise sit out the full back-off doing nothing at all.
    if _env_flag('MERCARI_BROWSERLESS_REPLAY', True):
        ctx0 = _MERCARI_API_CTX or _load_persisted_mercari_ctx()
        if ctx0:
            jar_before = dict(ctx0.get('cookies') or {})
            items0, err0 = _mercari_fetch_browserless(terms, max_rows, ctx0)
            if not err0 and items0:
                with _MERCARI_API_LOCK:
                    if _MERCARI_API_CTX is None:
                        _MERCARI_API_CTX = ctx0
                # Write back only when the jar actually moved. Cloudflare rotates
                # __cf_bm often but not on every response, and this runs every
                # cycle — no reason to rewrite an unchanged file each time.
                if (ctx0.get('cookies') or {}) != jar_before:
                    _persist_mercari_ctx(ctx0)
                return items0, None
            _emit(f"[mercari] browserless replay unavailable ({err0}) — "
                  "falling back to a browser session")

    # Hard guard for hosts that cannot afford a capture. The browser paths below
    # peak at ~1GB, which does not fit a 512MB instance and takes Flask down with
    # it. Setting MERCARI_ALLOW_CAPTURE=0 there makes that structurally
    # impossible: the box replays a token minted elsewhere (see
    # capture_mercari_token.py) and, if there is no usable token, skips Mercari
    # with a reason instead of OOM-ing the whole service to discover it.
    if not _env_flag('MERCARI_ALLOW_CAPTURE', True):
        # This host cannot mint a token (the browser capture peaks ~1GB and would
        # OOM a 512MB box). Say exactly why there is no usable one — expired vs
        # never-minted — so the dashboard shows "jwt expired", not a blank failure.
        return {}, _mercari_unavailable_reason()

    # Check the cooldown HERE and return without touching it. Doing this inside
    # the session made "in cooldown" look like a fresh failure: the caller then
    # ran the bundled retry (also in cooldown) and re-armed the timer for another
    # 900s, so the cooldown extended itself on every scrape and could never
    # expire. Observed in production 2026-08-12.
    if _MERCARI_API_CTX is None and time.time() < _MERCARI_API_COOLDOWN_UNTIL:
        wait = int(_MERCARI_API_COOLDOWN_UNTIL - time.time())
        return {}, f'search API in cooldown for another {wait}s'

    items, err = _mercari_api_session(terms, max_rows, bundled=False)
    if not err:
        return items, None

    already_bundled = _env_flag('MERCARI_BUNDLED_CHROMIUM', False)
    if _env_flag('MERCARI_CHROMIUM_FALLBACK', True) and not already_bundled:
        _emit(f"[mercari] real Chrome path failed ({err}) — retrying on bundled Chromium")
        items2, err2 = _mercari_api_session(terms, max_rows, bundled=True)
        if not err2:
            _emit("[mercari] bundled Chromium worked. Set MERCARI_BUNDLED_CHROMIUM=1 "
                  "to skip the failing attempt entirely.", 'info')
            return items2, None
        items, err = items2, f'{err} (bundled retry: {err2})'

    # Both engines failed. Back off so a broken environment costs one attempt
    # per cooldown instead of one per scrape, blocking every other platform.
    try:
        cool = int(os.getenv('MERCARI_API_COOLDOWN_SEC', '900'))
    except ValueError:
        cool = 900
    _MERCARI_API_COOLDOWN_UNTIL = time.time() + max(0, cool)
    return items, f'{err} — not retrying for {cool}s'


@_uses_browser
def _mercari_api_session(terms, max_rows, bundled=False):
    """
    Search Mercari for several terms over ONE browser session.

    Returns {term: [items]} for whatever succeeded, plus an error string or None.
    Terms are batched deliberately: the browser launch and the bootstrap are the
    only meaningful costs left, so paying them once for many terms is the point.
    """
    global _MERCARI_API_CTX, _MERCARI_API_COOLDOWN_UNTIL
    try:
        from patchright.sync_api import sync_playwright
    except ImportError as e:
        return {}, f'patchright missing ({e})'

    results = {}
    # Separate profiles per engine: a profile carries the cf_clearance bound to
    # the browser that earned it, so reusing one across engines invites a
    # challenge instead of avoiding one.
    profile_dir = _mercari_profile_dir() + ('_chromium' if bundled else '')

    clean_ua = _patchright_clean_ua()
    args = ['--window-size=1920,1080']
    if _env_flag('MERCARI_HEADLESS', True):
        args.insert(0, '--headless=new')
    if _env_flag('MERCARI_CONTAINER_FLAGS', not sys.platform.startswith('win')):
        args += ['--no-sandbox', '--disable-dev-shm-usage']
    # Mercari's cost is MEMORY, not bandwidth — the search API is already 4.1KB
    # per term, but the capture render spawns a full Chrome process tree that
    # measured 1,125MB peak against a 512MB instance. These collapse it.
    # --single-process is deliberately NOT here: it is the biggest single saving
    # and also a well-known automation signal, so it belongs in
    # MERCARI_CHROME_ARGS where it is an explicit, measured choice.
    if _env_flag('MERCARI_LOWMEM', False):
        args += _MERCARI_LOWMEM_ARGS
    # Free-form escape hatch, space separated, so a box can be tuned from the
    # environment without a deploy.
    extra = (os.getenv('MERCARI_CHROME_ARGS') or '').strip()
    if extra:
        args += [a for a in extra.split() if a]
    args.append(f'--user-agent={clean_ua}')

    launch_kwargs = dict(headless=False, no_viewport=True, args=args,
                         user_agent=clean_ua, **_mercari_chrome_kwargs(bundled=bundled))
    proxy_url = _get_proxy('mercari')
    if proxy_url:
        launch_kwargs['proxy'] = _pw_proxy_dict(proxy_url)

    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(profile_dir, **launch_kwargs)
        except Exception as e:
            return {}, f'patchright launch failed: {e}'
        try:
            # Mercari is the one platform that never blocked heavy requests, so
            # a page render also pulled 468KB of images, 123KB of fonts and 46KB
            # of CSS. Only the capture render loads a real page now, but that
            # render is the expensive one, so it is worth blocking there too.
            if _env_flag('PW_BLOCK_HEAVY_REQUESTS', True):
                _pw_block_heavy_requests(ctx)
            page = ctx.new_page()
            _attach_byte_counter(page, 'mercari')

            # Capture under the lock, double-checked. Measured with 10 concurrent
            # scrapes: all ten found the cache empty and each paid its own ~3.4MB
            # capture render — a thundering herd that also drove peak memory to
            # 5.4GB because ten heavyweight renders overlapped. Serialising it
            # means one render per process instead of one per worker, and the
            # nine that wait are cheaper than the nine that rendered.
            api_ctx = _MERCARI_API_CTX
            captured_here = False
            if api_ctx is None:
                with _MERCARI_API_LOCK:
                    api_ctx = _MERCARI_API_CTX
                    if api_ctx is None:
                        # Disk before browser. A process restart otherwise pays a
                        # full capture render, and on a small instance restarts
                        # are routine — that render is 3MB and the entire reason
                        # Mercari costs more than 4KB per term.
                        api_ctx = _load_persisted_mercari_ctx()
                        if api_ctx is None:
                            api_ctx = _mercari_api_capture(page)
                            if not api_ctx:
                                # Cooldown is the CALLER's decision — setting it
                                # here would make a real-Chrome failure block the
                                # bundled Chromium retry meant to rescue it.
                                return {}, 'could not capture searchFacetQuery context'
                            captured_here = True
                            _persist_mercari_ctx(api_ctx)
                        _MERCARI_API_CTX = api_ctx

            if not captured_here:
                # Capturing already left this page on a Mercari search URL. If we
                # reused a cached context, the page is still blank, so put it on
                # the origin cheaply — fetch() needs the page's cookies and
                # origin, not its content. Same trick as the OfferUp warm-up.
                try:
                    page.goto('https://www.mercari.com/robots.txt',
                              wait_until='domcontentloaded', timeout=30000)
                except Exception as e:
                    _emit(f"[mercari] bootstrap navigation failed: {e}")

            for term in terms:
                url = _mercari_api_url(api_ctx, term, max_rows)
                if not url:
                    return results, 'unexpected variables shape'
                for attempt in (1, 2):
                    try:
                        res = page.evaluate(_MERCARI_REPLAY_JS, [url, api_ctx['headers']])
                    except Exception as e:
                        return results, f'replay failed: {type(e).__name__}: {e}'
                    if res.get('status') == 200:
                        try:
                            payload = json.loads(res.get('text') or '{}')
                        except Exception:
                            break
                        if not payload.get('errors'):
                            results[term] = _mercari_items_from_api(payload)
                            break
                    # A dead token (401/403) or a rotated persisted-query hash
                    # both land here. Re-capture once — that is the whole
                    # self-healing story, and it costs one page render.
                    if attempt == 1:
                        _emit(f"[mercari] api replay returned {res.get('status')} — "
                              "re-capturing the search context")
                        fresh = _mercari_api_capture(page, term)
                        if not fresh:
                            return results, 'api replay failed and re-capture failed'
                        api_ctx = fresh
                        with _MERCARI_API_LOCK:
                            _MERCARI_API_CTX = fresh
                        # Re-persist, or every process would keep reloading the
                        # dead token from disk and re-capturing it in turn.
                        _persist_mercari_ctx(fresh)
                        url = _mercari_api_url(api_ctx, term, max_rows) or url
                        continue
                    return results, f"api replay HTTP {res.get('status')}"
            return results, None
        finally:
            try:
                ctx.close()
            except Exception:
                pass


@_uses_browser
def _mercari_fetch_with_patchright(url):
    """
    Fetch Mercari via patchright (an undetected Playwright fork).

    Mercari sits behind Cloudflare AND rejects its own /v1/api with 403 for
    automated browsers, so a blocked page renders a genuine "0 results" rather
    than a visible block. Standard Playwright cannot get past this at all.

    Measured requirements — dropping any one returns 'Just a moment...':
      * patchright rather than playwright  (patches the CDP leaks CF detects)
      * channel='chrome'    — real Chrome, not bundled Chromium
      * persistent context  — retains the cf_clearance cookie between runs
      * a UA without 'HeadlessChrome'      (see _patchright_clean_ua)
      * '--headless=new' passed as an arg with headless=False, so patchright
        does not also inject the old-headless flags

    Headless IS viable with the UA masked, so no virtual display is needed.
    A sticky proxy is strongly preferred (MERCARI_PROXY_URL): Cloudflare binds
    clearance to one IP, so a rotating pool discards it on every request.
    """
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        _emit("[mercari] patchright not installed in this process — "
              "run: .venv/Scripts/python.exe -m pip install patchright")
        return ''

    try:
        settle_ms = int(os.getenv('MERCARI_SETTLE_MS', '4000'))
    except ValueError:
        settle_ms = 4000
    try:
        cf_wait_s = int(os.getenv('MERCARI_CF_WAIT_SEC', '45'))
    except ValueError:
        cf_wait_s = 45

    # Per-worker, for the same SingletonLock reason as the API path.
    profile_dir = _mercari_profile_dir()

    # Headless is requested via the Chrome flag rather than Playwright's
    # headless=True, so patchright doesn't layer old-headless flags on top.
    args = ['--window-size=1920,1080']
    if _env_flag('MERCARI_HEADLESS', True):
        args.insert(0, '--headless=new')
    # Container flags. Render has no root (so Chrome's sandbox cannot initialise)
    # and a 64MB /dev/shm (so Chrome's default shared-memory use fails). Without
    # these the browser LAUNCHES but its renderers never start, and page.goto
    # then hangs until the timeout — which reads exactly like Cloudflare blocking
    # us, and sent debugging toward proxies and stealth instead of flags.
    # render-build.sh verifies the unpacked Chrome with --no-sandbox for this
    # same reason; the runtime simply was not passing it.
    #
    # Safe for the four-part config: neither flag is observable from page JS, so
    # neither changes what Cloudflare fingerprints. Defaults on everywhere except
    # Windows, where the sandbox works and the local setup is known good.
    if _env_flag('MERCARI_CONTAINER_FLAGS', not sys.platform.startswith('win')):
        args += ['--no-sandbox', '--disable-dev-shm-usage']
    clean_ua = _patchright_clean_ua()
    args.append(f'--user-agent={clean_ua}')

    launch_kwargs = dict(
        headless=False,
        no_viewport=True,
        args=args,
        user_agent=clean_ua,
        **_mercari_chrome_kwargs(),
    )
    proxy_url = _get_proxy('mercari')
    if proxy_url:
        launch_kwargs['proxy'] = _pw_proxy_dict(proxy_url)

    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(profile_dir, **launch_kwargs)
        except Exception as e:
            _emit(f"[mercari patchright launch error] {e}")
            return ''
        page = ctx.new_page()
        _attach_byte_counter(page, 'mercari')
        try:
            try:
                nav_timeout_ms = int(os.getenv('MERCARI_NAV_TIMEOUT_MS', '45000'))
            except ValueError:
                nav_timeout_ms = 45000

            navigated = True
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=nav_timeout_ms)
            except Exception as e:
                navigated = False
                _emit(f"[mercari nav warning] {e}")

            if not navigated:
                # Waiting on Cloudflare cannot help when navigation never
                # completed — there is no page to clear. This path used to cost
                # nav_timeout + cf_wait + settle = ~94s PER TERM to return
                # nothing, making a broken Mercari more expensive than every
                # working platform combined and delaying Facebook behind it.
                _emit("[mercari] navigation never completed — skipping the "
                      "Cloudflare wait and settle")
                return ''

            # Cloudflare's interstitial clears itself for an undetected browser;
            # poll the title until it stops saying "Just a moment...".
            deadline = time.time() + max(5, cf_wait_s)
            while time.time() < deadline:
                try:
                    if 'moment' not in (page.title() or '').lower():
                        break
                except Exception:
                    pass
                page.wait_for_timeout(3000)
            else:
                print("[mercari] Cloudflare challenge did not clear", flush=True)

            page.wait_for_timeout(settle_ms)
            return page.content()
        except Exception as e:
            _emit(f"[mercari patchright error] {e}")
            try:
                return page.content()
            except Exception:
                return ''
        finally:
            try:
                ctx.close()
            except Exception:
                pass


@_uses_browser
def _mercari_fetch_with_playwright(url):
    """Fetch Mercari search page using Playwright headless Chromium."""
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError as e:
        _emit(f"[mercari] Playwright not importable ({e}). "
              f"THIS BACKEND IS RUNNING: {sys.executable} — "
              "it must be <project>/.venv/Scripts/python.exe")
        return ''
    try:
        nav_wait_ms = int(os.getenv('MERCARI_PLAYWRIGHT_WAIT_MS', '6000'))
    except ValueError:
        nav_wait_ms = 6000
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(**_pw_launch_kwargs('mercari'))
        except Exception as e:
            _emit(f"[mercari] chromium launch failed: {e}")
            return ''
        ctx = _pw_new_context(browser, stealth=True, platform='mercari')
        page = ctx.new_page()
        _attach_byte_counter(page, 'mercari')
        try:
            # Mercari holds long-lived connections open, so 'networkidle' never
            # fires and the nav times out even though the page rendered fine.
            # Wait for the DOM instead, then for the listing anchors to appear.
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=30000)
            except Exception as e:
                _emit(f"[mercari nav warning] {e}")
            try:
                page.wait_for_selector("a[href*='/item/']", timeout=nav_wait_ms)
            except PWTimeout:
                pass
            # Listings hydrate client-side; give React a beat to render.
            page.wait_for_timeout(2500)
            return page.content()
        except Exception as e:
            _emit(f"[mercari playwright error] {e}")
            try:
                return page.content()
            except Exception:
                return ''
        finally:
            browser.close()


def _offerup_collect_from_html(html_text):
    out = []
    if not html_text:
        return out
    try:
        soup = BeautifulSoup(html_text, 'html.parser')
        for a in soup.select("a[href*='/item/']")[:200]:
            try:
                href = (a.get('href') or '').strip()
                if not href or '/item/' not in href:
                    continue
                link = href if href.startswith('http') else f"https://offerup.com{href}"
                aria = (a.get('aria-label') or '').strip()
                # aria-label ends with " $XX  in City, ST " — strip that suffix for the title
                clean_aria = re.sub(r'\s+\$[\d,.]+\s.*$', '', aria).strip()
                title = clean_aria or (a.get_text(" ", strip=True) or '').strip()
                text_blob = aria or (a.get_text(" ", strip=True) or '')
                price = extract_price(text_blob)
                if not (title and price):
                    continue
                image_url = None
                img = a.find('img')
                if img:
                    image_url = img.get('src') or img.get('data-src')
                out.append({
                    'title': title,
                    'price': price,
                    'link': link,
                    'image_url': image_url,
                })
            except Exception:
                continue
    except Exception:
        pass
    return out


def _parse_offerup_last_updated_ago(text):
    """
    OfferUp item page shows e.g. 'Last updated 10 days ago' (relative, not true posted time).
    Returns an approximate UTC datetime = now - delta for sorting / age gates.
    """
    if not text:
        return None
    blob = re.sub(r'\s+', ' ', str(text).strip())
    m = re.search(
        r'last\s+updated\s+(\d+)\s+'
        r'(second|seconds|minute|minutes|hour|hours|day|days|week|weeks|month|months|year|years)\s+ago',
        blob,
        re.IGNORECASE,
    )
    if not m:
        return None
    n = int(m.group(1))
    u = m.group(2).lower()
    if u.startswith('second'):
        delta = timedelta(seconds=n)
    elif u.startswith('minute'):
        delta = timedelta(minutes=n)
    elif u.startswith('hour'):
        delta = timedelta(hours=n)
    elif u.startswith('day'):
        delta = timedelta(days=n)
    elif u.startswith('week'):
        delta = timedelta(days=7 * n)
    elif u.startswith('month'):
        delta = timedelta(days=30 * n)
    elif u.startswith('year'):
        delta = timedelta(days=365 * n)
    else:
        return None
    return datetime.now(timezone.utc) - delta


# OfferUp item pages sit behind a Cloudflare JS challenge (403 to curl_cffi since
# ~2026-10). OfferUp's antibot is RATE-based and process-wide, so asking for a
# walled item page once per new listing — which description scanning does — is
# a stream of refusals that counts against the same budget the SEARCH needs.
# After OFFERUP_ITEM_WALL_FAILS refusals in a row, stop asking for
# OFFERUP_ITEM_WALL_COOLDOWN_SEC (6h); one success closes it again. While open,
# listings fall back to title-only (the console already says so).
#
# The listing-details API (_offerup_listing_via_graphql) has its own breaker of
# the same shape: it is a different gate, and one shutting must not switch the
# other off. Its cooldown is shorter (1h) because it is the route that normally
# works — a retry costs one small request.
_OU_ITEM_WALL = {'fails': 0, 'until': 0.0, 'what': 'item pages',
                 'cool_env': 'OFFERUP_ITEM_WALL_COOLDOWN_SEC', 'cool_def': 21600}
_OU_LISTING_WALL = {'fails': 0, 'until': 0.0, 'what': 'listing-detail lookups',
                    'cool_env': 'OFFERUP_LISTING_WALL_COOLDOWN_SEC', 'cool_def': 3600}
_OU_ITEM_WALL_LOCK = threading.Lock()


def offerup_item_pages_enabled():
    """
    OFF by default (2026-11-23). The item pages have been walled since ~2026-10,
    and a live 5-user probe showed that even two refused item pages left the
    browser-free SEARCH answering 403 for the rest of the run, sending every
    OfferUp term to the slow browser fallback (38-40s per Pro scan). So nothing
    asks for them unless OFFERUP_ITEM_PAGES=1 — e.g. to test whether OfferUp has
    lifted the wall — and the breaker below still guards that.
    """
    return _env_flag('OFFERUP_ITEM_PAGES', False)


def _ou_item_wall_open(wall=None):
    wall = _OU_ITEM_WALL if wall is None else wall
    with _OU_ITEM_WALL_LOCK:
        return time.time() < wall['until']


def _ou_item_wall_record(ok, why='', wall=None):
    """
    Count one outcome against a breaker. Returns True only on the call that
    OPENS it, so a caller can tell the user once instead of on every refusal.
    A wall may carry its own 'limit' (refusals in a row before it opens) and
    'then' (what happens instead, for the log line).
    """
    wall = _OU_ITEM_WALL if wall is None else wall
    with _OU_ITEM_WALL_LOCK:
        if ok:
            wall.update(fails=0, until=0.0)
            return False
        wall['fails'] += 1
        cool_def = wall.get('cool_def', 21600)
        try:
            limit = max(1, int(wall.get('limit') or os.getenv('OFFERUP_ITEM_WALL_FAILS', '2')))
            cool = max(60, int(os.getenv(wall.get('cool_env', 'OFFERUP_ITEM_WALL_COOLDOWN_SEC'),
                                         str(cool_def))))
        except ValueError:
            limit, cool = 2, cool_def
        if wall['fails'] >= limit and time.time() >= wall['until']:
            wall['until'] = time.time() + cool
            print('[offerup] %s refused %d time%s in a row (%s) - not trying '
                  'again for %s; %s'
                  % (wall.get('what', 'item pages'), wall['fails'],
                     '' if wall['fails'] == 1 else 's', why, _ou_span(cool),
                     wall.get('then', 'descriptions fall back to titles')),
                  flush=True)
            return True
        return False


def _ou_span(sec):
    return '%dh' % (sec // 3600) if sec >= 3600 else '%dmin' % max(1, sec // 60)


def _ou_wall_cooldown(wall):
    try:
        return max(60, int(os.getenv(wall.get('cool_env', ''), str(wall.get('cool_def', 21600)))))
    except ValueError:
        return wall.get('cool_def', 21600)


# ---------------------------------------------------------------------------
# OfferUp listing details over OfferUp's own GraphQL API (2026-11-23).
#
# offerup.com's logged-out web client asks /api/graphql for a listing with the
# operation GetListingDetailByListingId when a visitor clicks a search result.
# Observed in a real browser on 2026-11-23: HTTP 200, JSON, `description` and
# `postDate` under data.listing, no challenge, no login. The item PAGE is
# Cloudflare-walled; this is the request the site itself makes instead, on the
# same endpoint and browser-free session as the search (_offerup_curl_session).
#
# We send that operation trimmed to the three fields we read. OfferUp's own
# document also asks for the seller's profile, photos and location; we have no
# use for a seller's name, and the trimmed reply is a few hundred bytes instead
# of ~8KB (an item page was ~236KB).
#
# NOT YET SEEN FROM RENDER: on 2026-11-23 Bryan's home IP was refused by
# OfferUp's security for the search AND this lookup alike (an "Access blocked"
# page), so the browser-free request itself was only proven on the search path.
# The breaker above keeps an unverified route cheap: two refusals in a row and
# it stops asking for an hour.
# ---------------------------------------------------------------------------
_OU_LISTING_QUERY = (
    'query GetListingDetailByListingId($listingId: ID!) {\n'
    '  listing(listingId: $listingId) {\n'
    '    listingId\n'
    '    description\n'
    '    postDate\n'
    '  }\n'
    '}'
)

# listingId -> (stored_at, postDate_raw, description). The same listing is
# looked up again and again: by every user tracking that term nearby, and by
# the same user on EVERY scan when its body is what filtered it out — a dropped
# listing is never saved, so known_links cannot skip it, and without this one
# rejected listing would cost a request every few minutes for as long as it
# stayed up. Only answers about the listing asked for are stored, never a
# refusal (the search cache's rule: a cached failure spreads to everyone).
_OU_DETAIL_CACHE = {}
_OU_DETAIL_LOCK = threading.Lock()
_OU_DETAIL_CACHE_MAX = 4000


def offerup_listing_api_enabled():
    """ON by default. OFFERUP_LISTING_API=0 stops every description lookup."""
    return _env_flag('OFFERUP_LISTING_API', True)


def _ou_detail_cache_get(listing_id):
    """(postDate_raw, description) or None."""
    try:
        ttl = float(os.getenv('OFFERUP_DETAIL_CACHE_TTL_SEC', '21600'))
    except ValueError:
        ttl = 21600.0
    with _OU_DETAIL_LOCK:
        hit = _OU_DETAIL_CACHE.get(listing_id)
        if not hit:
            return None
        if time.time() - hit[0] > ttl:
            del _OU_DETAIL_CACHE[listing_id]
            return None
        return hit[1], hit[2]


def _ou_detail_cache_put(listing_id, post_raw, description):
    with _OU_DETAIL_LOCK:
        _OU_DETAIL_CACHE[listing_id] = (time.time(), post_raw, description)
        if len(_OU_DETAIL_CACHE) > _OU_DETAIL_CACHE_MAX:
            # Oldest first, down to 90% so this is not a sort on every put.
            excess = len(_OU_DETAIL_CACHE) - int(_OU_DETAIL_CACHE_MAX * 0.9)
            for k in sorted(_OU_DETAIL_CACHE, key=lambda k2: _OU_DETAIL_CACHE[k2][0])[:excess]:
                del _OU_DETAIL_CACHE[k]


def _offerup_listing_via_graphql(listing_id):
    """
    (answered, postDate_raw, description) for one OfferUp listing.

    answered=False means no usable answer — switched off, breaker open, refused,
    malformed, or an answer about some OTHER listing (fails closed: a stranger's
    text must never filter this listing). answered=True with description '' or
    None means OfferUp answered and the seller wrote nothing.
    """
    if not listing_id or not offerup_listing_api_enabled():
        return False, None, None
    hit = _ou_detail_cache_get(listing_id)
    if hit is not None:
        return True, hit[0], hit[1]
    if _ou_item_wall_open(_OU_LISTING_WALL):
        return False, None, None
    try:
        from curl_cffi import requests as cffi
    except ImportError:
        cffi = None

    # The search's connection: direct unless OFFERUP_GRAPHQL_NO_PROXY=0, since a
    # TLS-terminating proxy breaks this API (see scrape_offerup_for_user).
    proxies = None
    if not _env_flag('OFFERUP_GRAPHQL_NO_PROXY', True):
        px = _get_proxy('offerup')
        if px:
            n = _normalize_proxy(px)
            proxies = {'http': n, 'https': n}
    impersonate = (os.getenv('OFFERUP_TLS_IMPERSONATE') or 'chrome').strip()
    try:
        timeout = int(os.getenv('OFFERUP_HTTP_TIMEOUT_SEC', '30'))
    except ValueError:
        timeout = 30
    body = {'operationName': 'GetListingDetailByListingId',
            'variables': {'listingId': listing_id}, 'query': _OU_LISTING_QUERY}

    # Paced WITH the search, on the same process-wide lock and gap: OfferUp's
    # antibot counts requests, not request types, so a lookup takes its turn
    # instead of adding to the rate. The cache is re-checked once the lock is
    # held, so users queued behind each other for one listing pay for it once.
    #
    # Two routes, as for the search: browser-free first (skipped while OfferUp
    # is refusing it, _OU_CURL_WALL), then the shared browser page, which is
    # the same request offerup.com itself makes when a visitor clicks a listing.
    status, text = 0, ''
    with _paced('offerup', cached=lambda: _ou_detail_cache_get(listing_id)) as slot:
        if slot['hit'] is not None:
            return True, slot['hit'][0], slot['hit'][1]
        if (cffi is not None and _env_flag('OFFERUP_BROWSERLESS', True)
                and not _ou_item_wall_open(_OU_CURL_WALL)):
            try:
                s, _ = _offerup_curl_session(cffi, impersonate, proxies, timeout)
                r = s.post('https://offerup.com/api/graphql', json=body, proxies=proxies,
                           timeout=timeout,
                           headers={'content-type': 'application/json', 'accept': '*/*',
                                    'origin': 'https://offerup.com', 'referer': 'https://offerup.com/'})
                _record_bytes('offerup', len(r.content or b''))
                status, text = r.status_code, (r.text or '')
            except Exception as e:
                status, text = 0, type(e).__name__
            if status == 200:
                _ou_item_wall_record(True, wall=_OU_CURL_WALL)
            else:
                # As on the search: a refused session is likely flagged, so the
                # next request (search or lookup) re-warms from scratch.
                _offerup_drop_curl_session()
                if status in (401, 403):
                    _ou_curl_refused('HTTP %s' % status)
        if (status != 200 and _offerup_page_enabled()
                and not _ou_item_wall_open(_OU_PAGE_WALL)):
            res = _OU_PAGE.call(json.dumps(body))
            _ou_note_page_warmup(res)
            status, text = res.get('status') or 0, res.get('text') or ''

    if status != 200:
        _ou_item_wall_record(False, 'HTTP %s' % status if status else (text[:60] or 'no answer'),
                             wall=_OU_LISTING_WALL)
        return False, None, None
    try:
        payload = json.loads(text or '{}')
        listing = (payload.get('data') or {}).get('listing')
    except Exception:
        _ou_item_wall_record(False, 'unparseable reply', wall=_OU_LISTING_WALL)
        return False, None, None
    if not isinstance(listing, dict) or str(listing.get('listingId') or '') != str(listing_id):
        # Includes a schema change (GraphQL errors, data.listing null): it would
        # fail identically for every listing, so it trips the breaker too.
        why = 'no listing in reply'
        if payload.get('errors'):
            why = 'graphql errors: ' + json.dumps(payload['errors'])[:120]
        _ou_item_wall_record(False, why, wall=_OU_LISTING_WALL)
        return False, None, None
    _ou_item_wall_record(True, wall=_OU_LISTING_WALL)
    desc = listing.get('description')
    desc = desc.strip() if isinstance(desc, str) else ''
    post_raw = listing.get('postDate') if isinstance(listing.get('postDate'), str) else None
    _ou_detail_cache_put(listing_id, post_raw, desc)
    return True, post_raw, desc


def _parse_ou_post_date(raw):
    """OfferUp's ISO postDate -> aware datetime, or None."""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _offerup_item_details(link, polite_delay_sec, want_posted=False, want_description=False):
    """
    The post date AND/OR the body text for one OfferUp listing, from ONE fetch.

    SINCE 2026-11-23 THAT FETCH IS OFFERUP'S LISTING-DETAILS API (a few hundred
    bytes; see _offerup_listing_via_graphql), and the item page described below
    is only a fallback that stays off unless OFFERUP_ITEM_PAGES=1. On the API
    path the date is returned whenever OfferUp sends one, and a seller's blank
    body is '' rather than None.

    Returns (listed_at, description); either may be None. It used to return only
    the date and throw the parsed payload away, which meant description scanning
    would have re-fetched the identical ~236KB page. Both fields live in the
    SAME object, so they cost one request between them.

    Measured 2026-09-10 on two live items: the description is a plain string at
    `props.pageProps.initialApolloState.ROOT_QUERY.listing({"listingId": ...})`,
    the very object `postDate` comes from. Exactly one such object per page.

    Callers pass the flags rather than this reading the environment, because the
    two features are switched on independently: OFFERUP_FETCH_ITEM_POSTED for
    the date, the user's Pro description toggle for the body. Either one alone
    justifies the fetch, and neither should pay for it twice.

    THIS USED TO LAUNCH A WHOLE BROWSER PER LISTING. _offerup_fetch_with_playwright
    opens its own `sync_playwright()` and `chromium.launch()`, so enabling the
    flag meant one Chromium per new listing — 48 of them on a normal scan, which
    OOM-kills a 512MB instance and takes Flask with it. The "~1s per listing"
    figure in the old docs was wrong by orders of magnitude, and nothing ever
    exercised the path to find out.

    It now fetches over HTTP with curl_cffi. Measured 2026-08-14 on a live item:
    plain `requests` gets HTTP 403 (a 1.1KB block page) direct AND through the
    proxy, while curl_cffi impersonating Chrome gets HTTP 200 and 220KB. Same
    gate as Mercari's /v1/api — the TLS handshake, not the headers.

    It also reads a BETTER field. The old parser scraped "last updated N ago",
    which is a bump time; __NEXT_DATA__ carries `postDate`, the original posting.
    Verified it is scoped to this item: exactly one object in the page has
    postDate and its listingId matches the URL.

    Still opt-in, because the cost is BANDWIDTH: measured 235-237KB per item
    page on 2026-09-10, against ~15KB for a whole search. (An earlier table said
    148KB; that figure was low.) Only genuinely new listings pay it — this sits
    after the known_links check — but a first scan of 48 new listings is ~11MB
    through a residential proxy.
    """
    if not (want_posted or want_description):
        return None, None
    if not link or '/item/' not in link:
        return None, None
    item_id = link.rstrip('/').rsplit('/', 1)[-1]

    # First choice since 2026-11-23: the listing-details API, i.e. the request
    # OfferUp's own page makes (see _offerup_listing_via_graphql). The post date
    # rides along at no extra cost, so it is returned whenever OfferUp sends one.
    # A blank body comes back as '' (the seller wrote nothing), distinct from
    # None (no answer), so a scan can tell "empty" from "unavailable".
    answered, post_raw, body = _offerup_listing_via_graphql(item_id)
    if answered:
        return _parse_ou_post_date(post_raw), ((body or '') if want_description else None)

    # The item page, only when explicitly re-enabled (walled since ~2026-10).
    if not offerup_item_pages_enabled() or _ou_item_wall_open():
        return None, None
    try:
        from curl_cffi import requests as cffi
    except ImportError:
        return None, None

    proxies = None
    px = _get_proxy('offerup')
    if px:
        n = _normalize_proxy(px)
        proxies = {'http': n, 'https': n}
    try:
        r = cffi.get(
            link,
            headers={'User-Agent': _patchright_clean_ua()},
            proxies=proxies,
            impersonate=(os.getenv('OFFERUP_TLS_IMPERSONATE') or 'chrome').strip(),
            timeout=int(os.getenv('OFFERUP_HTTP_TIMEOUT_SEC', '30')),
        )
        _record_bytes('offerup', len(r.content or b''))
        time.sleep(max(0.0, polite_delay_sec))
        if r.status_code != 200:
            _ou_item_wall_record(False, 'HTTP %s' % r.status_code)
            return None, None
        m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
        if not m:
            _ou_item_wall_record(False, 'challenge page (no __NEXT_DATA__)')
            return None, None
        _ou_item_wall_record(True)
        data = json.loads(m.group(1))
    except Exception:
        return None, None

    # Scope to the object that IS this listing. The page also embeds related
    # items, so taking the first match would date the listing from whatever
    # OfferUp happened to recommend beside it — and, now, describe it with a
    # stranger's body text.
    found = []

    def _walk(node):
        if found:
            return
        if isinstance(node, dict):
            if (str(node.get('listingId') or '') == item_id
                    or str(node.get('id') or '') == item_id):
                # Anchor on identity, then require one of the two fields we came
                # for. Requiring postDate specifically (as this did) would find
                # nothing on a page fetched only for its description.
                if node.get('postDate') or node.get('description'):
                    found.append(node)
                    return
            for v in node.values():
                _walk(v)
        elif isinstance(node, list):
            for v in node:
                _walk(v)

    _walk(data)
    if not found:
        return None, None
    obj = found[0]

    # Parsed independently: a malformed date must not cost us the body, and a
    # missing body must not cost us the date.
    listed_at = None
    if want_posted and obj.get('postDate'):
        try:
            raw = str(obj['postDate']).replace('Z', '+00:00')
            dt = datetime.fromisoformat(raw)
            listed_at = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except Exception:
            listed_at = None

    description = None
    if want_description:
        # `description` is the plain string; `descriptionHast` beside it is a
        # syntax tree of the same text and is not what we want to match against.
        raw_desc = obj.get('description')
        if isinstance(raw_desc, str) and raw_desc.strip():
            description = raw_desc.strip()

    return listed_at, description


_MERCARI_ITEM_ID_RE = re.compile(r'/item/(m\d+)')


def _mercari_item_id_from_link(link):
    """The mNNNN item id in a Mercari URL, or None."""
    if not link:
        return None
    m = _MERCARI_ITEM_ID_RE.search(str(link))
    return m.group(1) if m else None


def _mercari_item_delay_sec():
    """
    Pause between item pages. Mercari sits behind Cloudflare and a previous
    session earned a block by probing it hard, so item pages are paced a little
    more conservatively than Facebook's.
    """
    try:
        return float(os.getenv('MERCARI_ITEM_DELAY_SEC', '0.6'))
    except ValueError:
        return 0.6


def _mercari_description_from_item_html(html, item_id=None):
    """The seller's body text from a Mercari item page, or None. See _mercari_item_body."""
    return _mercari_item_body(html, item_id)[1]


def _mercari_item_body(html, item_id=None):
    """
    (found, text) for a Mercari item page.

    found=True when the page carried THIS item's own record. text is then its
    body, or None when the seller left it blank, which is still an answer and
    may be cached (_desc_cache_put). found=False means the page did not identify
    the item (a redirect from a removed listing, a layout change): no answer.

    Measured on a live item 2026-09-15. Two usable sources:

      1. __NEXT_DATA__ -> props.pageProps.serverState['ItemDetail:<item_id>']
         .description. PREFERRED, because the KEY carries the item id: the
         object is scoped by construction rather than by searching for it.
      2. The JSON-LD Product block, which carries the identical text. Used only
         when the serverState shape moves.

    NEVER og:description. It reads like a description and is not one — it is
    Mercari's own marketing copy ("Shop smarter... Discover amazing secondhand
    deals daily."), near-identical on every listing. Matching keywords against
    it would make 'new', 'condition' and 'deals' hit the entire platform, which
    is indistinguishable from the filter being broken.
    """
    if not html:
        return False, None
    found = False
    m = re.search(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if m:
        try:
            state = (((json.loads(m.group(1)).get('props') or {})
                      .get('pageProps') or {}).get('serverState') or {})
        except (ValueError, TypeError, AttributeError):
            state = {}
        if isinstance(state, dict):
            if item_id:
                # Keyed lookup only. If we asked for item X and the page does
                # not carry ItemDetail:X, something redirected us — a removed
                # listing lands on a different item — and returning whatever
                # body IS on the page would attribute a stranger's text to X.
                # Fail closed.
                node = state.get('ItemDetail:%s' % item_id)
            else:
                # No id to check against: accept the page's body only when it is
                # unambiguous, i.e. exactly one ItemDetail entry.
                candidates = [v for k, v in state.items()
                              if str(k).startswith('ItemDetail:') and isinstance(v, dict)]
                node = candidates[0] if len(candidates) == 1 else None
            if isinstance(node, dict):
                # The item's own record: from here on, no body means blank.
                found = True
                d = node.get('description')
                if isinstance(d, str) and d.strip():
                    return True, d.strip()

    # JSON-LD carries the identical text but is NOT keyed by id, so it is only
    # trustworthy once we know the page really is about the item we asked for.
    # Without this a redirect (a removed listing lands elsewhere) would hand back
    # the replacement's body under the original's id.
    if item_id and item_id not in html:
        return False, None
    for blob in re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>',
                           html, re.S):
        try:
            body = _mercari_ld_description(json.loads(blob))
        except (ValueError, TypeError):
            continue
        if body:
            return True, body
    return found, None


def _mercari_ld_description(node):
    """The description from a JSON-LD Product block, walking nested graphs."""
    if isinstance(node, dict):
        if str(node.get('@type') or '') == 'Product':
            d = node.get('description')
            if isinstance(d, str) and d.strip():
                return d.strip()
        for v in node.values():
            found = _mercari_ld_description(v)
            if found:
                return found
    elif isinstance(node, list):
        for v in node:
            found = _mercari_ld_description(v)
            if found:
                return found
    return None


class _MercariItemSession:
    """
    One curl_cffi session for item pages, reused across a user's scrape.

    Item pages are Cloudflare-fronted HTML, and the credential that gets through
    is the CAPTURED CONTEXT, not the TLS signature on its own. Measured
    2026-09-15: a curl_cffi GET carrying only a User-Agent got HTTP 403 and a
    "Just a moment..." challenge, while the same client replaying the captured
    header set and cookie jar got HTTP 200 and 234KB. (The handoff's "curl_cffi
    defeats the gate, the gate is the TLS fingerprint alone" was measured
    against /v1/api replaying a captured context — it does not generalise to
    Mercari's HTML pages.)

    So descriptions ride on the context the weekly token capture already
    produces: no second credential, no browser.

    A Session rather than bare gets, for the same reason the search replay uses
    one: __cf_bm and mercarius_session rotate on Cloudflare's responses and
    expire in minutes, so a jar that is never updated goes stale mid-scrape.
    """

    def __init__(self, ctx=None):
        self._ctx = ctx
        self._sess = None
        # Resolved on the first fetch and reused for the rest of the scrape.
        self._proxies = None
        self._route_decided = False

    def _proxy_mode(self):
        """'auto' (default), 'always', or 'never'."""
        raw = (os.getenv('MERCARI_ITEM_PROXY') or 'auto').strip().lower()
        return raw if raw in ('auto', 'always', 'never') else 'auto'

    def _configured_proxies(self):
        px = _get_proxy('mercari')
        if not px:
            return None
        n = _normalize_proxy(px)
        return {'http': n, 'https': n}

    def _decide_route(self, url):
        """
        Choose direct-vs-proxy ONCE per scrape by trying direct first.

        Measured 2026-09-28 from a residential connection: the same item page
        returned HTTP 200 / 232KB both direct and proxied, direct marginally
        faster. Going direct therefore saves the entire ~232KB per new listing
        of METERED residential bandwidth.

        It cannot simply be hardcoded, though: that was a home IP, and
        production runs on Render, whose egress is a datacenter range Cloudflare
        treats far more harshly. Probing once per scrape — rather than per
        listing — caps the cost of being wrong at a single ~6KB challenge page
        and lets the same code be efficient on a laptop and correct on Render.
        """
        mode = self._proxy_mode()
        if mode == 'always':
            self._proxies = self._configured_proxies()
            self._route_decided = True
            return
        if mode == 'never':
            self._proxies = None
            self._route_decided = True
            return

        configured = self._configured_proxies()
        if configured is None:
            # Nothing to fall back to; direct is the only route.
            self._proxies = None
            self._route_decided = True
            return

        # The probe is a real fetch of the url we were asked for, so on success
        # its response IS the answer — it is handed back rather than discarded.
        html = self._get(url, None)
        if html and 'Just a moment' not in html:
            _emit('[mercari desc] item pages reachable WITHOUT the proxy — '
                  'saving residential bandwidth for this scrape', 'info')
            self._proxies = None
            self._route_decided = True
            return html

        _emit('[mercari desc] direct item fetch was challenged — using the '
              'residential proxy for this scrape', 'info')
        self._proxies = configured
        self._route_decided = True
        return None

    def _ensure(self):
        if self._sess is not None:
            return self._sess
        if self._ctx is None:
            self._ctx = _MERCARI_API_CTX or _load_persisted_mercari_ctx()
        if not (self._ctx and self._ctx.get('headers')):
            return None
        try:
            from curl_cffi import requests as cffi
        except ImportError:
            return None
        sess = cffi.Session()
        try:
            sess.cookies.update(self._ctx.get('cookies') or {})
        except Exception:
            pass
        self._sess = sess
        return sess

    def fetch(self, url):
        if self._ensure() is None:
            _emit('[mercari desc] no captured context — cannot read item pages')
            return ''
        if not self._route_decided:
            # The probe IS a real fetch of this url, so a successful one is the
            # answer — never pay for the same page twice.
            probed = self._decide_route(url)
            if probed:
                return probed
        return self._get(url, self._proxies)

    def _get(self, url, proxies):
        sess = self._ensure()
        if sess is None:
            return ''
        try:
            r = sess.get(
                url, headers=self._ctx.get('headers') or {}, proxies=proxies,
                impersonate=(os.getenv('MERCARI_TLS_IMPERSONATE') or 'chrome').strip(),
                timeout=int(os.getenv('MERCARI_HTTP_TIMEOUT_SEC', '45')),
            )
        except Exception as e:
            _emit(f"[mercari desc] fetch failed: {type(e).__name__}: {e}")
            return ''
        _record_bytes('mercari', len(r.content or b''))
        if r.status_code != 200:
            _emit(f"[mercari desc] item page HTTP {r.status_code}")
            return ''
        return r.text or ''

    def close(self):
        if self._sess is not None:
            try:
                self._sess.close()
            except Exception:
                pass
        self._sess = None


def _mercari_fetch_description(session, link, log_callback=None, user_id=None, debug=False):
    """
    One item page, one request, no browser.

    Returns None both when the page was challenged and when the seller wrote
    nothing, so the two are logged distinctly — a scraper that comes back empty
    has to say which it was.

    Always a live request. The scan loop asks _desc_cache_get first; this
    stores the answer (body or blank) when the page carried the item's own
    record, and never a challenge or a page that did not.
    """
    item_id = _mercari_item_id_from_link(link)
    if not item_id:
        return None
    url = link if str(link).startswith('http') else f'https://www.mercari.com{link}'
    html = session.fetch(url)
    if not html:
        return None
    if 'Just a moment' in html:
        if debug and log_callback:
            log_callback(user_id,
                         f"Mercari description: item {item_id} hit a Cloudflare "
                         "challenge, so keyword filters matched its title only.",
                         'info')
        return None
    found, desc = _mercari_item_body(html, item_id)
    if not found:
        if debug and log_callback:
            log_callback(user_id,
                         f"Mercari description: item {item_id}'s page did not carry "
                         "its details (removed or redirected), so keyword filters "
                         "matched its title only.", 'info')
        return None
    _desc_cache_put('mercari', item_id, desc)
    if desc is None and debug and log_callback:
        log_callback(user_id,
                     f"Mercari description: item {item_id} has no body text "
                     "(page fetched fine, seller left it blank).", 'info')
    return desc


def scrape_mercari_for_user(user_id, zip_code, search_radius, search_terms, exclusions, ai_enabled, ai_strictness,
                            debug=False, log_callback=None, known_links=None,
                            scan_description=False):
    listings = []
    desc_fetched = 0        # bodies fetched this scan
    desc_missing = 0        # fetches with no body (challenged, or blank)
    desc_reused = 0         # bodies from _desc_cache_get: no request at all
    desc_reused_blank = 0   # ...of which the seller left blank
    skipped_desc = 0
    # Opened lazily and only if a description is actually needed, so a scan that
    # never wants one never builds a session.
    _own_desc_session = []

    def _desc_session():
        if not _own_desc_session:
            _own_desc_session.append(_MercariItemSession())
        return _own_desc_session[0]

    _set_active_log(user_id, log_callback)
    if log_callback:
        log_callback(user_id, "Waking up Mercari scraper...", "info")

    # If the API capture just failed, the browser cannot reach Mercari — and the
    # page-rendering fallback below uses that SAME browser, only far more slowly
    # (a 45s navigation timeout per URL variant per term). Falling back then
    # burns minutes to reach a conclusion we already have.
    #
    # That mattered far more than it looks: listings are saved once, AFTER every
    # platform finishes, so a Mercari stall discarded everything Craigslist,
    # OfferUp and Facebook had already found. Observed in production 2026-08-12
    # as a scan that "froze" and saved nothing. Skipping costs Mercari for one
    # cooldown; not skipping cost the entire scrape.
    cooling = _mercari_in_cooldown()
    if cooling:
        if log_callback:
            mins, secs = divmod(cooling, 60)
            log_callback(
                user_id,
                f"Mercari is unreachable from this server — skipping it for "
                f"{mins}m {secs:02d}s so it cannot delay your other marketplaces.",
                'info',
            )
        return listings

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
    }
    max_age_days = int(os.getenv('MAX_LISTING_AGE_DAYS', '7'))
    try:
        mercari_detail_delay = float(os.getenv('MERCARI_POSTED_PAGE_DELAY_SEC', '0.35'))
    except ValueError:
        mercari_detail_delay = 0.35
    try:
        mercari_max_rows = int(os.getenv('MERCARI_MAX_ROWS_PER_TERM', '30'))
    except ValueError:
        mercari_max_rows = 30

    # One browser session for every term, hitting the search API directly
    # instead of rendering a 4.2MB page per term. See _mercari_fetch_via_api.
    # Defaults ON. Any failure falls through to the page path below, so the
    # downside is bounded — and the page path is what returns 0 on Render today,
    # so this cannot regress production. Set MERCARI_USE_API=0 to force the old
    # path. (The cost of a FAILED api attempt is a capture render plus the
    # fallback, i.e. roughly double; the cost of a successful one is 4KB against
    # 963KB, which is the trade being made.)
    api_items_by_term = {}
    if _env_flag('MERCARI_USE_API', True):
        # Terms the scheduler already fetched this cycle for somebody — usually
        # everything, since it prefetches the union of all due users' terms.
        # A hit costs no browser at all.
        pending = []
        shared_hits = 0
        for t in search_terms.keys():
            cached = _mercari_cycle_items(t)
            if cached is not None:
                api_items_by_term[t] = cached
                shared_hits += 1
            else:
                pending.append(t)
        if shared_hits and debug and log_callback:
            log_callback(user_id,
                         f"Mercari: {shared_hits}/{len(search_terms)} terms served "
                         "from this cycle's shared fetch", 'info')

        api_err = None
        if pending:
            fetched, api_err = _mercari_fetch_via_api(pending, mercari_max_rows)
            api_items_by_term.update(fetched or {})
        if api_err:
            _emit(f"[mercari] search API unavailable ({api_err}) — "
                  "falling back to page rendering")
            if log_callback:
                # When this host cannot mint a token, the page-rendering fallback
                # cannot succeed either, so show the real reason as an ERROR rather
                # than implying a silent retry on "the slower page path" will fix
                # it. api_err already carries the precise cause (e.g. jwt expired).
                if not _env_flag('MERCARI_ALLOW_CAPTURE', True):
                    log_callback(user_id, api_err, 'error')
                elif debug:
                    log_callback(user_id,
                                 f"Mercari: search API unavailable ({api_err[:80]}) — "
                                 "using the slower page path.", 'info')
        elif debug and log_callback:
            total = sum(len(v) for v in api_items_by_term.values())
            log_callback(user_id,
                         f"Mercari: {total} rows across {len(api_items_by_term)} "
                         "terms via search API", 'info')

    for term in search_terms.keys():
        if not is_user_active(user_id):
            if debug and log_callback:
                log_callback(user_id, "Mercari stopped by user.", "info")
            return listings
        q = quote(term, safe='')
        urls = [
            f"https://www.mercari.com/search/?keyword={q}",
            f"https://www.mercari.com/search/?keyword={q}&sortBy=2",
        ]
        try:
            if term in api_items_by_term:
                raw_items, fetch_mode = api_items_by_term[term], 'search API'
            else:
                raw_items, fetch_mode = _mercari_collect_from_search_urls(
                    urls, headers, log_callback=log_callback, user_id=user_id, term=term, debug=debug,
                )
            if debug and log_callback:
                log_callback(
                    user_id,
                    f"Mercari '{term}': scanned {len(raw_items)} rows ({fetch_mode})",
                    'info',
                )

            for row in raw_items[:max(1, mercari_max_rows)]:
                try:
                    title = row['title']
                    price = row['price']
                    link = row['link']
                    image_url = row.get('image_url')

                    # Skip before any per-item network cost: the dedup pass would
                    # drop this later anyway, after we had paid for Vision.
                    if known_links and link in known_links:
                        continue

                    listed_at = row.get('listed_at')
                    if listed_at is None:
                        listed_at = _mercari_listed_at_from_item_page(
                            link, headers, mercari_detail_delay
                        )
                    listed_for_age = listed_at.isoformat() if isinstance(listed_at, datetime) else listed_at
                    if listed_for_age and not _is_recent_timestamp(listed_for_age, max_age_days):
                        continue
                    meets_threshold, matched_term, max_price = check_price_threshold(title, price, search_terms)
                    if not meets_threshold:
                        continue
                    # Pass 1. The INCLUDE half waits for the body when we are
                    # going to fetch one; the EXCLUDE half still runs now, since
                    # a title already excluded can never be rescued by its
                    # description. See is_excluded's check_includes.
                    want_desc = bool(scan_description) and _term_wants_description(
                        search_terms.get(matched_term))
                    if is_excluded(title, price, exclusions, search_terms, matched_term,
                                   check_includes=not want_desc):
                        continue

                    if not check_image_with_ai(
                        image_url, ai_enabled, ai_strictness, debug, log_callback, user_id, platform_name='mercari',
                        matched_term=matched_term,
                        term_exclusions=(search_terms.get(matched_term) or {}).get('exclusions')):
                        continue

                    # Pass 2, and the LAST filter: every cheaper test has run,
                    # so a ~234KB item page is only ever bought for a listing
                    # that would otherwise be reported.
                    if want_desc:
                        # Read on an earlier scan (anyone's): no request and no
                        # pause, judged below against today's keywords.
                        remembered = _desc_cache_get(
                            'mercari', _mercari_item_id_from_link(link))
                        if remembered is not None:
                            description = remembered or None
                            desc_reused += 1
                            if not description:
                                desc_reused_blank += 1
                        else:
                            # Pause between REQUESTS only: a remembered body
                            # costs nothing to space out.
                            if desc_fetched or desc_missing:
                                _d = _mercari_item_delay_sec()
                                if _d > 0:
                                    time.sleep(_d)
                            description = _mercari_fetch_description(
                                _desc_session(), link, log_callback, user_id, debug)
                            if description:
                                desc_fetched += 1
                            else:
                                desc_missing += 1
                        if is_excluded(title, price, exclusions, search_terms,
                                       matched_term, description=description):
                            skipped_desc += 1
                            continue

                    listings.append({
                        'title': title,
                        'price': price,
                        'link': link,
                        'platform': 'Mercari',
                        'console_type': matched_term,
                        'threshold': max_price,
                        'image_url': image_url,
                        'listed_at': listed_at,
                        'location': f'Mercari · {zip_code} ({search_radius} mi)'
                    })
                except Exception:
                    continue
            # Politeness pause — but only when this term actually went to the
            # network (the page-rendering fallback). Terms answered by the search
            # API were fetched in ONE batched call before this loop, usually by
            # the scheduler's shared prefetch, so pausing here was sleeping 1s per
            # term over data already in memory: 10s of a 10-term scan (measured).
            if fetch_mode != 'search API':
                time.sleep(1)
        except Exception:
            pass
    for _own in _own_desc_session:
        _own.close()
    # A remembered body counts as read and a remembered blank as missing, exactly
    # as when it was fetched, so this red line fires in the same cases as before.
    warn_descriptions_unavailable('Mercari', desc_fetched + desc_reused - desc_reused_blank,
                                  desc_missing + desc_reused_blank, log_callback, user_id)
    if debug and log_callback:
        desc_note = ''
        if desc_fetched or desc_missing or desc_reused or skipped_desc:
            desc_note = (f' (descriptions: {desc_fetched} read'
                         + (f', {desc_reused} reused from earlier scans' if desc_reused else '')
                         + (f', {desc_missing} unavailable' if desc_missing else '')
                         + (f', {skipped_desc} filtered out on body keywords' if skipped_desc else '')
                         + ')')
        log_callback(user_id,
                     f"Mercari complete: {len(listings)} candidate matches{desc_note}",
                     "info")
    return listings


def _tier_from_db_row(row):
    """
    The user's tier, resolving ambiguity DOWNWARD.

    See migration 017: a row with is_pro set and no plan_tier used to resolve to
    'pro', so any non-Stripe path that set is_pro gave away the top plan.
    """
    t = (row.get('plan_tier') or '').strip().lower()
    if t in ('basic', 'pro'):
        return t
    return 'basic' if row.get('is_pro') else 'inactive'


def _coerce_platforms_dict(raw):
    """user_settings.platforms is jsonb (dict) or occasionally a JSON string — always return a dict."""
    if raw is None:
        return {'craigslist': True}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {'craigslist': True}
    if not isinstance(raw, dict) or not raw:
        return {'craigslist': True}
    return raw


# Scan cadence is a plan feature, not a per-platform limit. Facebook used to
# carry its own hourly floor because scrapes were billed per API call; the
# no-login Playwright path costs nothing per scrape, so that floor is gone and
# Facebook now follows the same tier cadence as every other marketplace.
PLAN_INTERVAL_FLOOR_MINUTES = {'pro': 5, 'basic': 10}
PLAN_INTERVAL_OPTIONS = {
    'pro': [5, 10, 15, 30, 60],
    'basic': [10, 15, 30, 60],
}
DEFAULT_INTERVAL_FLOOR_MINUTES = 10


def interval_floor_for_tier(tier):
    return PLAN_INTERVAL_FLOOR_MINUTES.get(
        (tier or '').strip().lower(), DEFAULT_INTERVAL_FLOOR_MINUTES
    )


# Priority terms. Keep in sync with app.py and frontend/src/App.js.
#
# Cadence is per TERM now (user_search_terms.interval_minutes, migration 012),
# not one interval per user. A term runs at whatever rate the user picked for
# it, clamped up to the fastest rate their plan allows.
# PLAN_MAX_PRIORITY_TERMS is how many terms may sit at that fastest tier.
PLAN_MAX_PRIORITY_TERMS = {'pro': 3, 'basic': 0}

# Floor for a term that is NOT at the plan's fastest tier. 10 everywhere now: a
# Pro user's ordinary terms run at the same 10 minutes a Basic user's do, and
# the only thing priority buys is the right to put 5 on a few of them. This was
# 15 for Pro, which meant the paid plan's default cadence was SLOWER than the
# cheaper one's.
PLAN_STANDARD_FLOOR_MINUTES = {'pro': 10}

# What a term scans at when it carries no interval of its own: a row written
# before migration 012, or one saved by a client that does not send the field.
DEFAULT_TERM_INTERVAL_MINUTES = 10


def max_priority_for_tier(tier):
    return PLAN_MAX_PRIORITY_TERMS.get((tier or '').strip().lower(), 0)


def standard_floor_for_tier(tier):
    """
    Floor for a term that is not at the plan's fastest tier.

    Tiers with no priority feature fall through to their ordinary floor, which
    is the same 10 minutes — so this only ever differs for a tier that sells a
    faster rate than its own default.
    """
    t = (tier or '').strip().lower()
    return PLAN_STANDARD_FLOOR_MINUTES.get(t, interval_floor_for_tier(t))


def term_interval_minutes(term_cfg, user_cfg):
    """
    How often THIS term should scan, in minutes.

    Reads the term's own interval_minutes (migration 012). The user's choice
    wins whenever it is slower — someone who picked 30 wants 30, not 5. The
    floor only stops a term going FASTER than its plan allows.

    Only the tier floor is applied here. How MANY terms may sit at the fastest
    rate is capped on save in app.py, which is the one place that can see the
    whole term set and can keep the terms already at that rate rather than
    demoting an arbitrary one. This mirrors how is_priority worked: the scraper
    clamps by tier, the write path counts.
    """
    tier = (user_cfg.get('plan_tier') or _tier_from_db_row(user_cfg) or '').strip().lower()
    try:
        every = int((term_cfg or {}).get('interval_minutes')
                    or DEFAULT_TERM_INTERVAL_MINUTES)
    except (TypeError, ValueError):
        every = DEFAULT_TERM_INTERVAL_MINUTES
    # A tier that sells the fast rate may reach it; one that does not is held at
    # its standard floor, so a forged 5 on Basic still scans at 10.
    floor = (interval_floor_for_tier(tier) if max_priority_for_tier(tier) > 0
             else standard_floor_for_tier(tier))
    return max(every, floor)


def _container_memory_mb():
    """
    Memory available to THIS process, or None if it cannot be determined.

    cgroup first, /proc/meminfo last: inside a container /proc/meminfo reports
    the HOST's memory, which on a 512MB Render instance reads as tens of
    gigabytes and would justify a worker count that OOMs instantly.
    """
    for path in ('/sys/fs/cgroup/memory.max',                      # cgroup v2
                 '/sys/fs/cgroup/memory/memory.limit_in_bytes'):   # cgroup v1
        try:
            with open(path) as f:
                raw = (f.read() or '').strip()
            if raw and raw != 'max':
                v = int(raw)
                # v1 reports a huge sentinel rather than 'max' when unlimited.
                if 0 < v < (1 << 62):
                    return v / (1024 * 1024)
        except Exception:
            continue
    try:
        with open('/proc/meminfo') as f:
            for line in f:
                if line.startswith('MemTotal:'):
                    return int(line.split()[1]) / 1024
    except Exception:
        pass
    return None


def memory_detection_report():
    """
    One line describing how this box's memory limit was detected, and what it
    implies for concurrency.

    Exists because the safe-looking advice "delete SCRAPE_MAX_WORKERS and let
    memory decide" is only safe when the limit came from CGROUP. The fallback in
    _container_memory_mb reads /proc/meminfo, which inside a container reports
    the HOST's RAM — tens of gigabytes on a 512MB instance — and returns that
    instead of None, so the "unknown limit, operator setting stands" safety never
    engages and the computed cap is wildly too high. Printing the SOURCE at
    start-up is the difference between deciding that from evidence and guessing.
    """
    source = 'unknown'
    for path, name in (('/sys/fs/cgroup/memory.max', 'cgroup v2'),
                       ('/sys/fs/cgroup/memory/memory.limit_in_bytes', 'cgroup v1')):
        try:
            with open(path) as f:
                raw = (f.read() or '').strip()
            if raw and raw != 'max':
                v = int(raw)
                if 0 < v < (1 << 62):
                    source = name
                    break
        except Exception:
            continue
    else:
        try:
            with open('/proc/meminfo') as f:
                if any(line.startswith('MemTotal:') for line in f):
                    source = '/proc/meminfo (HOST RAM inside a container — NOT trustworthy)'
        except Exception:
            source = 'unknown'

    mb = _container_memory_mb()
    cap = memory_capped_workers()
    try:
        setting = int(os.getenv('SCRAPE_MAX_WORKERS', '3'))
    except ValueError:
        setting = 3
    lean = _env_flag('FB_LEAN_FETCH', False)
    effective = min(setting, cap) if cap is not None else setting
    return ("memory: %s via %s | FB_LEAN_FETCH=%s | browsers <= %d | "
            "browser-free peak %sMB/scrape | memory cap %s worker(s) | "
            "SCRAPE_MAX_WORKERS=%s | effective concurrency %s"
            % ('%.0fMB' % mb if mb else 'undetected', source,
               '1' if lean else '0', _browser_budget(),
               os.getenv('SCRAPE_BROWSERLESS_PEAK_MB', '40'),
               cap if cap is not None else 'unknown',
               setting, effective))


def memory_capped_workers():
    """
    The most concurrent scrapes this box's RAM can actually hold, or None when
    the limit is unknown (Windows dev machines) and the operator's setting stands.

    SCRAPE_MAX_WORKERS defaults to 3 while a 512MB instance fits exactly ONE
    scrape. That mismatch is invisible with a single user — workers is
    min(setting, len(due)), so it stays 1 — and becomes an OOM the first time two
    users come due together. Since an OOM kills Flask too, the dashboard goes
    down with the scraper, which is a spectacularly confusing way to learn you
    have a second user.

    BROWSER-FREE ACCOUNTING (2026-11-02). This used to be (RAM - reserve) /
    peak-per-scrape with a browser in EVERY scrape (206MB lean / 455MB DOM,
    measured 2026-08-11), so a 512MB box got exactly one worker. Two things
    changed: steady state launches no browser on any platform, and live browsers
    are now capped process-wide by _browser_slot (BROWSER_MAX_CONCURRENT,
    default 1). So the fallbacks are budgeted ONCE, and every concurrent scrape
    costs only its browser-free peak:

        (RAM - reserve - BROWSER_MAX_CONCURRENT x browser peak)
        -------------------------------------------------------
              browser-free peak per concurrent scrape

    SCRAPE_PEAK_MB_PER_WORKER keeps its meaning — what a browser-holding scrape
    costs. SCRAPE_BROWSERLESS_PEAK_MB (default 40) is the new per-scrape figure,
    and it is an ESTIMATE: replace it with the production "Memory after
    <platform>" lines (LOG_MEMORY_ALWAYS=1). The boot line prints every input.
    """
    ram = _container_memory_mb()
    if not ram:
        return None
    try:
        reserve = float(os.getenv('SCRAPE_MEMORY_RESERVE_MB', '200'))
    except ValueError:
        reserve = 200.0
    default_peak = 206.0 if _env_flag('FB_LEAN_FETCH', False) else 455.0
    try:
        browser_peak = float(os.getenv('SCRAPE_PEAK_MB_PER_WORKER', str(default_peak)))
    except ValueError:
        browser_peak = default_peak
    try:
        browserless_peak = float(os.getenv('SCRAPE_BROWSERLESS_PEAK_MB', '40'))
    except ValueError:
        browserless_peak = 40.0
    if browser_peak <= 0 or browserless_peak <= 0:
        return None
    budget = ram - reserve - _browser_budget() * browser_peak
    # Always at least 1: refusing to scrape at all is worse than risking the box,
    # and a single scrape is what the operator implicitly asked for by deploying.
    return max(1, int(budget // browserless_peak))


def coalesce_window_sec():
    """
    How far ahead a due scrape sweeps up terms that are nearly due.

    Default 120s because a scrape takes roughly that long: a term coming due
    inside the window would otherwise start a SECOND full run — another
    Craigslist wake-up, another Playwright launch for OfferUp, another Facebook
    session — for one extra term. Observed 2026-08-13: three terms on staggered
    clocks produced three separate scrapes, one of which spent two minutes of
    browser startup on a single term.
    """
    try:
        return max(0, int(os.getenv('SCRAPE_COALESCE_WINDOW_SEC', '120')))
    except ValueError:
        return 120


def due_terms_for_user(search_terms, user_cfg, now=None):
    """
    Split a user's terms into (due_now, next_due_epoch).

    A user is due when ANY term is. Once one term has triggered a scrape, terms
    coming due within coalesce_window_sec() ride along, because the browser
    startup they would otherwise pay for is already being paid.

    Coalescing also RE-PHASES terms. Adding a term mid-cooldown gives it a NULL
    last_scraped_at, so it fires immediately and lands permanently out of step
    with the rest; sweeping neighbours in gives them a shared stamp and they stay
    together afterwards.

    A term is never pulled in by more than the window, so the acceleration is
    bounded and small: a 60-minute term swept 2 minutes early settles at ~58
    minutes, while two 5-minute terms simply lock into the same phase and keep
    their 5 minutes. It can never scan anything faster than the window allows.

    Returns the terms to scrape and, when some are held back, the epoch of the
    soonest of THOSE, so the caller can report a real countdown.
    """
    now = now or time.time()
    ready_at = {}
    for term, cfg in (search_terms or {}).items():
        interval_s = term_interval_minutes(cfg, user_cfg) * 60
        last = float((cfg or {}).get('last_scraped_ts') or 0.0)
        ready_at[term] = last + interval_s
    if not ready_at:
        return {}, None

    due = {t: search_terms[t] for t, r in ready_at.items() if now >= r}
    if not due:
        # Nothing due: report the soonest so the console can count down to it.
        return {}, min(ready_at.values())

    horizon = now + coalesce_window_sec()
    for t, r in ready_at.items():
        if t not in due and r <= horizon:
            due[t] = search_terms[t]

    held = [r for t, r in ready_at.items() if t not in due]
    return due, (min(held) if held else None)


def stamp_terms_scraped(user_id, terms):
    """Mark these terms scanned. Best-effort: a failure must not fail the scrape."""
    if not user_id or not terms:
        return
    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE user_search_terms SET last_scraped_at = NOW() "
            "WHERE user_id = %s AND search_term = ANY(%s)",
            (user_id, list(terms)),
        )
        conn.commit()
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
        print(f"[terms] could not stamp last_scraped_at for {str(user_id)[:8]}: {e}", flush=True)
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if conn is not None:
            conn.close()


_FB_REGIONS = None
_FB_ZIP_CACHE = {}


def _fb_regions():
    """
    Facebook's valid marketplace region slugs with coordinates, built by
    scripts/build_fb_regions.py from Facebook's own directory + region pages.

    Slugs are irregular ('la', 'sac', 'philly', 'bowling-green-ky') and cannot
    be derived from a city name — a guessed slug silently redirects to whatever
    region Facebook infers from the exit IP, which is how scans ended up
    returning listings from the wrong state.
    """
    global _FB_REGIONS
    if _FB_REGIONS is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fb_regions.json')
        try:
            with open(path, 'r', encoding='utf-8') as f:
                _FB_REGIONS = [r for r in json.load(f) if r.get('lat') is not None]
        except Exception as e:
            print(f"[facebook] region table unavailable ({e}); "
                  "falling back to IP-inferred location", flush=True)
            _FB_REGIONS = []
    return _FB_REGIONS


def _zip_to_latlon(zip_code):
    """Zip -> (lat, lon) via zippopotam.us. Cached; None when unavailable."""
    z = re.sub(r'\D', '', str(zip_code or ''))[:5]
    if len(z) != 5:
        return None
    if z in _FB_ZIP_CACHE:
        return _FB_ZIP_CACHE[z]
    try:
        r = requests.get(f'http://api.zippopotam.us/us/{z}', timeout=12)
        if r.ok:
            p = r.json()['places'][0]
            _FB_ZIP_CACHE[z] = (float(p['latitude']), float(p['longitude']))
        else:
            _FB_ZIP_CACHE[z] = None
    except Exception:
        _FB_ZIP_CACHE[z] = None
    return _FB_ZIP_CACHE[z]


def _haversine_miles(lat1, lon1, lat2, lon2):
    import math
    R = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


_CITY_CACHE = {}
_CITY_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'city_coords_cache.json')
_CITY_CACHE_LOADED = False
# Guards both the dict and the file. Every concurrent scrape geocodes cities, so
# above one worker this is genuinely contended.
_CITY_CACHE_LOCK = threading.RLock()


def _load_city_cache():
    global _CITY_CACHE, _CITY_CACHE_LOADED
    with _CITY_CACHE_LOCK:
        if _CITY_CACHE_LOADED:
            return
        _CITY_CACHE_LOADED = True
        try:
            if os.path.isfile(_CITY_CACHE_PATH):
                with open(_CITY_CACHE_PATH, 'r', encoding='utf-8') as f:
                    _CITY_CACHE = {k: tuple(v) if v else None for k, v in json.load(f).items()}
        except Exception:
            _CITY_CACHE = {}


_CITY_CACHE_DIRTY = False
_CITY_CACHE_LAST_SAVE = 0.0


def _save_city_cache(force=False):
    """
    Persist the geocode cache. Safe to call from several scrapes at once.

    Debounced. This used to rewrite the whole file on EVERY cache miss, so a
    term returning 49 listings in unfamiliar cities did 49 full serialise +
    write + rename cycles on top of 49 Nominatim round trips. Now it writes at
    most once every CITY_CACHE_SAVE_INTERVAL_SEC, and the data is only a cache —
    losing the last few seconds of it costs one re-geocode, not correctness.

    Two separate hazards above one worker, both fixed here:
      * open(path,'w') truncates before writing, so a second writer starting
        mid-write leaves a half-file that _load_city_cache then discards — the
        cache silently empties and every city gets re-geocoded at 1.05s each.
      * json.dump iterates the dict; another thread inserting during that
        iteration raises "dictionary changed size during iteration".
    Snapshot under the lock, then write to a temp file and rename, so a reader
    only ever sees a complete file.
    """
    global _CITY_CACHE_DIRTY, _CITY_CACHE_LAST_SAVE
    with _CITY_CACHE_LOCK:
        _CITY_CACHE_DIRTY = True
        try:
            interval = float(os.getenv('CITY_CACHE_SAVE_INTERVAL_SEC', '20'))
        except ValueError:
            interval = 20.0
        if not force and (time.time() - _CITY_CACHE_LAST_SAVE) < interval:
            return
        _CITY_CACHE_LAST_SAVE = time.time()
        _CITY_CACHE_DIRTY = False

        snapshot = {k: list(v) if v else None for k, v in _CITY_CACHE.items()}
        tmp = f'{_CITY_CACHE_PATH}.{os.getpid()}.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(snapshot, f, indent=0)
            os.replace(tmp, _CITY_CACHE_PATH)      # atomic on POSIX and Windows
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass


_GEOCODE_LOCAL = threading.local()


def reset_geocode_budget():
    """Called at the start of each user's scrape."""
    _GEOCODE_LOCAL.spent = 0


def _geocode_budget_spent():
    """True once this scrape has used its allowance of new-city lookups."""
    try:
        budget = int(os.getenv('GEOCODE_MAX_PER_SCRAPE', '12'))
    except ValueError:
        budget = 12
    if budget <= 0:
        return False                      # 0 disables the cap
    spent = getattr(_GEOCODE_LOCAL, 'spent', 0)
    if spent >= budget:
        return True
    _GEOCODE_LOCAL.spent = spent + 1
    return False


def city_to_latlon(city_state):
    """
    'Sacramento, CA' -> (lat, lon), cached to disk.

    Cities repeat constantly inside one metro, so after the first scrape this is
    almost always a cache hit and costs nothing. A miss returns None and the
    caller keeps the listing — never drop a listing just because geocoding failed.
    """
    key = (city_state or '').strip().lower()
    if not key or ',' not in key:
        return None
    _load_city_cache()
    if key in _CITY_CACHE:
        return _CITY_CACHE[key]

    # Budget the misses. Nominatim's courtesy limit is 1 request/second, so each
    # unknown city costs ~1.05s of pure sleep — and a broad term like "iphone 14"
    # returns ~50 listings across ~40 unfamiliar cities. Measured in production
    # 2026-08-12: two such terms added 44s and 40s to a single OfferUp run,
    # making geocoding the largest cost on the platform.
    #
    # A miss returns None and the CALLER KEEPS THE LISTING (unknown city is
    # never a reason to drop one), so exhausting the budget degrades distance
    # filtering slightly for this scrape rather than losing results. The cache is
    # permanent, so each scrape resolves a few more and the budget stops binding
    # once a user's metro is covered.
    if _geocode_budget_spent():
        return None
    coords = None
    try:
        r = requests.get(
            'https://nominatim.openstreetmap.org/search',
            params={'q': f'{city_state}, USA', 'format': 'json', 'limit': 1, 'countrycodes': 'us'},
            headers={'User-Agent': 'PixelFlip/1.0 (support@pixelflip.app)'},
            timeout=15,
        )
        if r.ok:
            js = r.json()
            if js:
                coords = (float(js[0]['lat']), float(js[0]['lon']))
        time.sleep(1.05)   # Nominatim courtesy limit
    except Exception:
        coords = None
    _CITY_CACHE[key] = coords
    _save_city_cache()
    return coords


_FB_CARD_LOC = re.compile(r',\s*([A-Za-z][A-Za-z .\'\-]{1,28},\s?[A-Z]{2})\s*,\s*listing\b')
_FB_ALT_LOC = re.compile(r'\bin\s+([A-Za-z][A-Za-z .\'\-]{1,28},\s?[A-Z]{2})\s*$')


def _fb_location_from_card(anchor):
    """
    Pull 'City, ST' off a marketplace card.

    Facebook exposes it three ways and they don't always all appear:
      aria-label : 'Ds lite, $60, Sacramento, CA, listing 1944693606186398'
      img alt    : 'Ds lite in Sacramento, CA'
      card text  : '... | Ds lite | Sacramento, CA'
    """
    aria = (anchor.get('aria-label') or '').strip()
    m = _FB_CARD_LOC.search(aria)
    if m:
        return m.group(1).strip()
    img = anchor.find('img')
    alt = ((img.get('alt') if img else '') or '').strip()
    m = _FB_ALT_LOC.search(alt)
    if m:
        return m.group(1).strip()
    parts = [p.strip() for p in (anchor.get_text('|', strip=True) or '').split('|') if p.strip()]
    if parts and re.fullmatch(r"[A-Za-z][A-Za-z .'\-]{1,28},\s?[A-Z]{2}", parts[-1]):
        return parts[-1]
    return None


def fb_region_for_zip(zip_code):
    """Nearest Facebook marketplace region to a zip. Returns (slug, name, miles)."""
    regions = _fb_regions()
    if not regions:
        return None
    coords = _zip_to_latlon(zip_code)
    if not coords:
        return None
    lat, lon = coords
    best = min(regions, key=lambda r: _haversine_miles(lat, lon, r['lat'], r['lon']))
    return best['slug'], best.get('name', best['slug']), _haversine_miles(lat, lon, best['lat'], best['lon'])


# ===========================
# FACEBOOK MARKETPLACE (Playwright — free, proxy-supported)
#
# Optional env vars:
#   FB_COOKIES_FILE         — path to a JSON session file (see capture_fb_cookies.py)
#   FB_PROXY_URL            — single sticky proxy for FB only; NEVER the rotating pool
#   FB_NO_PROXY             — force the real egress IP, ignoring FB_PROXY_URL
#   FB_MAX_ROWS_PER_TERM    — listings to parse per keyword (default 40)
#   FB_MAX_LISTING_AGE_DAYS — age gate in days (default 45)
#   FB_PLAYWRIGHT_WAIT_MS   — selector wait after navigation (default 8000)
#   FB_SCROLL_COUNT         — scroll-to-load passes before parsing (default 4);
#                             ignored by the lean path, which loads no JS
#   FB_LEAN_FETCH           — 1 to block JS and parse the server-rendered JSON
#                             instead of the DOM. ~93% less proxy bandwidth for
#                             the same listings. Default off. See
#                             _fb_collect_from_json.
#   FB_LEAN_FALLBACK        — on a lean fetch that finds no listing JSON, spend
#                             one full render to distinguish a payload change
#                             from a genuinely empty result (default on)
#   FB_LEAN_SETTLE_MS       — pause after navigation before reading the document
#                             (default 0; measured unnecessary — see the function)
#
# No-login path: leave FB_COOKIES_FILE unset. Logged-out Marketplace shows a
# login modal over the results; the fetcher dismisses it and scrapes what
# renders behind. Works from a residential IP; server/datacenter IPs hit a
# harder wall, where FB_COOKIES_FILE (authenticated) becomes necessary.
# ===========================

_STICKY_SESSION_RE = re.compile(r'(_session-)([A-Za-z0-9]+)')


def _rotate_sticky_session(proxy_url):
    """
    Return `proxy_url` with a fresh sticky-session token, or None if it has none.

    IPRoyal pins the exit IP to a `_session-XXXX` token in the proxy username.
    Their US "residential" pool contains datacenter ASNs: draw AS11798 (Ace Data
    Centers) and Facebook serves a hard wall, draw AS6079 (RCN) and the same
    request succeeds. Identical code and credentials, different outcome purely
    by which exit you landed on — so a block is worth exactly one retry on a
    new session rather than being reported as a scraper failure.

    One retry, not a loop: if two independent exits both fail, the cause is
    almost certainly not the IP, and hammering the pool makes things worse.
    """
    if not proxy_url:
        return None
    import random  # imported locally, matching the proxy helpers above
    token = ''.join(random.choices('0123456789abcdef', k=8))
    rotated, replaced = _STICKY_SESSION_RE.subn(rf'\g<1>{token}', proxy_url)
    return rotated if replaced else None


def _fb_html_is_blocked(html, lean=False):
    # The presence of login text is NOT itself a block: logged-out Marketplace
    # renders listings behind a login modal, and _fb_fetch_with_playwright
    # dismisses it. Only the absence of actual item links means we got nothing
    # usable (hard wall, checkpoint, or empty result set).
    if not html or len(html) < 3000:
        _emit(f"[facebook debug] page size {len(html or '')} chars — too small, treating as blocked", "info")
        return True
    # A lean page has no rendered anchors by construction — React never ran — so
    # the marker is the JSON key the server streamed. Testing for item links here
    # would report every successful lean fetch as a block.
    marker = _FB_JSON_TITLE_KEY if lean else 'marketplace/item/'
    if marker.lower() not in html.lower():
        _emit(f"[facebook debug] page size {len(html):,} chars — no "
              f"{'listing JSON' if lean else 'item links'} found", "info")
        return True
    return False


def _fb_clean_title(blob, price):
    """
    FB Marketplace card text runs together as
    "{title}, ${price}, {city}, {state}, ...". Take the part before the price
    as the title; fall back to stripping the price token out of the blob.
    """
    blob = (blob or '').strip()
    if not blob:
        return ''
    # Everything up to the first '$' is the title in the observed card layout.
    idx = blob.find('$')
    candidate = blob[:idx] if idx > 0 else blob
    candidate = candidate.rstrip(' ,').strip()
    if candidate:
        return candidate
    # Fallback: drop the formatted price substring and any location tail.
    if price is not None:
        candidate = re.sub(r'\$\s*[\d,]+(?:\.\d{2})?', '', blob).strip(' ,')
    return candidate or blob


def _fb_collect_from_html(html_text):
    out = []
    if not html_text:
        return out
    try:
        soup = BeautifulSoup(html_text, 'html.parser')
        for a in soup.select("a[href*='/marketplace/item/']")[:200]:
            try:
                href = (a.get('href') or '').strip()
                if not href or '/marketplace/item/' not in href:
                    continue
                link = href if href.startswith('http') else f"https://www.facebook.com{href}"
                # Prefer explicit aria-label; else the concatenated card text.
                aria = (a.get('aria-label') or '').strip()
                text_blob = a.get_text(" ", strip=True) or ''
                price = extract_price(text_blob) or extract_price(aria)
                title = _fb_clean_title(aria or text_blob, price)
                if not (title and price):
                    continue
                img = a.find('img')
                image_url = (img.get('src') or img.get('data-src')) if img else None
                out.append({
                    'title': title, 'price': price, 'link': link, 'image_url': image_url,
                    'city': _fb_location_from_card(a),
                })
            except Exception:
                continue
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------
# Facebook lean path: parse the server-rendered JSON, don't render the page.
#
# Measured 2026-08-11 against zip 95210 / 10001, three terms:
#
#   scripts on, 4 scrolls   1,651KB   21 listings   (production today)
#   scripts blocked           111KB   21 listings   (this path)
#
# 93% less residential bandwidth for identical output. Facebook streams the
# search results into the HTML document as Relay JSON — every listing is a
# GroupCommerceProductItem object carrying marketplace_listing_title,
# listing_price, location.reverse_geocode, delivery_types and creation_time.
# The 1.9MB of JS exists to turn that JSON into a DOM, which _fb_collect_from_html
# then turns back into the same fields. Skipping the round trip is free.
#
# Checked first: the logged-out page issues NO /api/graphql POSTs at all and
# exposes no fb_dtsg token, so the OfferUp-style API replay this was originally
# scoped as is not available on the no-login path. This is the better answer
# anyway — no CSRF token to keep fresh and no doc_id to self-heal.
# ---------------------------------------------------------------------------

# The DOM path stores the anchor's href verbatim, tracking params and all, and
# `listings` is UNIQUE (user_id, link) with dedup on exact string match. The lean
# path must emit the SAME string or every listing a user already has reads as new
# on their first lean scan — one burst of duplicate alerts each. These params are
# constant across every card Facebook renders; if they ever change, the DOM path's
# links change with them, so the two stay in step.
_FB_ITEM_LINK_SUFFIX = '/?ref=search&referral_code=null&referral_story_type=post&__tn__=!%3AD'

_FB_JSON_TITLE_KEY = '"marketplace_listing_title"'


def _fb_json_object_at(text, key_idx):
    """
    Smallest balanced {...} containing the character at key_idx.

    Facebook ships these payloads as several streamed chunks whose envelopes
    differ between page loads, so anchoring on the enclosing object of a known
    key is far more durable than walking a fixed path from the document root.
    """
    start = key_idx
    depth = 0
    while start >= 0:
        c = text[start]
        if c == '}':
            depth += 1
        elif c == '{':
            if depth == 0:
                break
            depth -= 1
        start -= 1
    if start < 0:
        return None

    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return None


_FB_DESC_KEY = '"redacted_description"'
_FB_ITEM_ID_RE = re.compile(r'/marketplace/item/(\d+)')


def _fb_listing_id_from_link(link):
    """The numeric item id in a Marketplace URL, or None."""
    if not link:
        return None
    m = _FB_ITEM_ID_RE.search(str(link))
    return m.group(1) if m else None


def _fb_item_url(listing_id):
    """
    Canonical item URL. The `?ref=search&referral_code=...` tail the feed hands
    us is tracking noise; the bare path serves the same document.
    """
    return 'https://www.facebook.com/marketplace/item/%s/' % listing_id


def _fb_description_from_item_html(html, listing_id=None):
    """The seller's body text from an item page, or None. See _fb_item_body."""
    return _fb_item_body(html, listing_id)[1]


def _fb_item_body(html, listing_id=None):
    """
    (found, text) for an item page.

    found=True when the listing's OWN record carrying the description key was on
    the page. text is then its body, or None when the seller left it blank
    (`redacted_description: null`), which is still an answer and may be cached
    (_desc_cache_put). found=False means the page did not carry that record (a
    wall, a layout change, another listing): no answer. In the committed
    fixtures the key occurs exactly once, on the requested listing's full
    record; the related-items rail never carries it.

    Measured 2026-08-29 on live listings: Facebook SERVER-RENDERS the body into
    the inline Relay JSON as `redacted_description: {"text": ...}`, and it is
    there with scripts blocked. So an item page is one _FbLeanSession
    navigation with no script execution, exactly like the search feed — not the
    ~1.6MB DOM render the handoff feared. (That claim was unverified until now.)

    ANCHOR ON THE DESCRIPTION KEY, NOT THE TITLE KEY. An item page carries ~21
    listings: the one requested plus a rail of related items. The target's own
    id appears MORE THAN ONCE — on a compact card that has no description, and
    on the full PDP object that does. Walking out from
    `marketplace_listing_title` and taking the first id match returns the card,
    and the description then reads as missing. That is exactly what happened on
    the first probe of this feature; measured on two separate live pages.

    `listing_id` is an integrity check, not a lookup: the enclosing object's own
    id must match the item we asked for, so a layout change that relocated the
    key fails closed instead of attributing a stranger's text to a listing.
    """
    if not html:
        return False, None
    found = False
    for m in re.finditer(re.escape(_FB_DESC_KEY) + r'\s*:', html):
        blob = _fb_json_object_at(html, m.start())
        if not blob:
            continue
        try:
            obj = json.loads(blob)
        except (ValueError, TypeError):
            continue
        if not isinstance(obj, dict):
            continue
        if listing_id and str(obj.get('id') or '') != str(listing_id):
            continue
        found = True
        raw = obj.get('redacted_description')
        if isinstance(raw, dict):
            text = raw.get('text')
        elif isinstance(raw, str):
            text = raw
        else:
            # null — a seller who left the body blank. Not an error.
            text = None
        if text and str(text).strip():
            return True, str(text).strip()
    return found, None


def _term_wants_description(term_cfg):
    """
    True only when a description could actually change this term's outcome.

    Description scanning costs one item-page fetch per NEW listing, so paying it
    for a term with no include and no exclude keyword buys nothing — the body
    would be fetched, matched against an empty keyword set, and discarded.
    """
    cfg = term_cfg or {}
    return (any(k and str(k).strip() for k in (cfg.get('exclusions') or []))
            or any(k and str(k).strip() for k in (cfg.get('includes') or [])))


def _fb_item_delay_sec():
    """
    Pause between item-page fetches, mirroring FB_TERM_DELAY_SEC for terms.

    Description scanning is uncapped by Bryan's decision, so a first scan — when
    known_links is empty and everything is new — can queue every match at once.
    The largest first burst on record is 24 Facebook listings. Twenty-four
    back-to-back navigations is exactly the shape of request that got a login
    wall served last session, and Facebook runs on the residential proxy
    production shares, so the reputation cost is real rather than a test
    artifact. Coverage is unchanged either way; only the spacing differs.
    """
    try:
        return float(os.getenv('FB_ITEM_DELAY_SEC', '0.75'))
    except ValueError:
        return 0.75


def _fb_fetch_description(session, link, log_callback=None, user_id=None, debug=False):
    """
    One item page, one navigation, on an already-open lean browser.

    Measured 2026-08-29 against live listings: the marginal navigation costs
    3.9s and ~170KB once the session is up. The first one also pays the ~7s
    Chromium launch, which the term loop has already amortised.

    Only NEW listings reach here (the caller's known_links check runs first), and
    steady state is small: 47 of the last 67 Facebook scans found exactly one
    new listing, and 90% found three or fewer.

    Returns None both when the page was blocked and when the seller left the
    body blank, so the two are logged distinctly — a scraper returning nothing
    must say which it was.

    Always a live request. The scan loop asks _desc_cache_get first; this
    stores the answer (body or blank) when the page carried the listing's own
    record, and never a wall, a failed fetch or a page that did not.
    """
    listing_id = _fb_listing_id_from_link(link)
    if not listing_id:
        return None
    # Item pages serve the description over plain HTTP too (measured 2026-10-12:
    # HTTP 200, 1.2MB, redacted_description parsed), so descriptions drop the
    # browser as well. `session` stays as the fallback and is only touched —
    # and therefore only LAUNCHED — if the browserless fetch fails, so a healthy
    # scrape never starts Chromium at all.
    html = ''
    if _fb_browserless_enabled():
        html, ok = _fb_browserless_fetch(
            _fb_item_url(listing_id), listing_id, log_callback, user_id, debug)
        if not ok:
            html = ''
    if not html:
        try:
            html = session.fetch(_fb_item_url(listing_id))
        except _NoBrowserMemory as e:
            # No browser launched (see _fb_browser_ok). Same outcome as a
            # blocked page: this listing's keywords fall back to its title.
            if debug and log_callback:
                log_callback(user_id,
                             "Facebook description: item %s needed a web browser, and "
                             "this server is too short on memory to run one safely "
                             "(%s) — keyword filters fell back to the title for it."
                             % (listing_id, e), 'info')
            return None
        except Exception as e:
            _emit("[facebook desc] %s: fetch failed: %s: %s"
                  % (listing_id, type(e).__name__, str(e)[:120]))
            return None
    # _fb_html_is_blocked emits the page size and what was missing. The title
    # key it looks for on the lean path is present on item pages too (~22
    # occurrences), so it discriminates a wall from a real page here as well.
    if _fb_html_is_blocked(html, lean=True):
        if debug and log_callback:
            log_callback(user_id,
                         "Facebook description: item %s looks blocked, not empty "
                         "— keyword filters fell back to the title for it." % listing_id,
                         'info')
        return None
    found, desc = _fb_item_body(html, listing_id)
    if not found:
        if debug and log_callback:
            log_callback(user_id,
                         "Facebook description: item %s's page did not carry its "
                         "details (removed, or the page changed) — keyword filters "
                         "fell back to the title for it." % listing_id, 'info')
        return None
    _desc_cache_put('facebook', listing_id, desc)
    if desc is None and debug and log_callback:
        log_callback(user_id,
                     "Facebook description: item %s has no body text (page fetched "
                     "fine, seller left it blank)." % listing_id, 'info')
    return desc


def _fb_collect_from_json(html_text):
    """
    Listings from the inline Relay JSON, in the shape _fb_collect_from_html returns.

    Adds three fields the DOM has no way to provide:
      * creation_time  — makes FB_MAX_LISTING_AGE_DAYS actually enforceable
                         (it is currently read and then never used, because a
                         rendered card carries no timestamp).
      * delivery_types — authoritative local-vs-shipping, so Facebook stops
                         guessing from title phrases the way OfferUp used to.
      * is_sold / is_pending — drop dead listings before they reach Vision.
    """
    out = []
    if not html_text:
        return out
    seen = set()
    for m in re.finditer(re.escape(_FB_JSON_TITLE_KEY) + r'\s*:', html_text):
        try:
            blob = _fb_json_object_at(html_text, m.start())
            if not blob:
                continue
            obj = json.loads(blob)
            title = (obj.get('marketplace_listing_title') or '').strip()
            listing_id = str(obj.get('id') or '').strip()
            if not (title and listing_id.isdigit()):
                continue
            if listing_id in seen:
                continue

            # A sold or pending listing is not actionable, and alerting on one
            # is worse than missing it.
            if obj.get('is_sold') or obj.get('is_pending') or obj.get('is_hidden'):
                continue
            if obj.get('is_live') is False:
                continue

            # Bare numeric string, like OfferUp's — extract_price expects a
            # currency symbol and would return None for every row.
            try:
                price = float((obj.get('listing_price') or {}).get('amount'))
            except (TypeError, ValueError):
                continue
            # A free listing is kept at its real price of 0, not dropped and not
            # rewritten. The DOM path gets this wrong: Facebook renders a free
            # item as the WORD "Free" followed by the struck-through old price,
            # so extract_price takes the strikethrough and a free item is stored
            # at what it used to cost. Measured 2026-08-11 — "Egg case phone
            # iPhone 8", listing_price 0.00, strikethrough $1, recorded as $1.00.
            # check_price_threshold compares only against bounds the user
            # actually set, so 0 flows through correctly; anyone who does not
            # want free items sets a min price.
            if price < 0:
                continue

            geo = ((obj.get('location') or {}).get('reverse_geocode') or {})
            city, state = geo.get('city'), geo.get('state')
            photo = (obj.get('primary_listing_photo') or {}).get('image') or {}
            delivery = [str(d).upper() for d in (obj.get('delivery_types') or [])]

            seen.add(listing_id)
            out.append({
                'title': title,
                'price': price,
                'link': f'https://www.facebook.com/marketplace/item/{listing_id}{_FB_ITEM_LINK_SUFFIX}',
                'image_url': photo.get('uri'),
                'city': f'{city}, {state}' if (city and state) else (city or None),
                'creation_time': obj.get('creation_time'),
                'is_local': 'IN_PERSON' in delivery,
                'is_shipping': any('SHIPPING' in d for d in delivery),
            })
        except Exception:
            continue
    return out


def _fb_cookie_config():
    """
    (storage_state, plain_cookies) from FB_COOKIES_FILE, or (None, None).

    capture_fb_cookies.py writes storage_state (a dict with a 'cookies' key plus
    localStorage); a plain cookie array exported from a browser extension also
    works. One definition, used by both the DOM and lean paths — a duplicated
    copy of this is exactly how a previous session broke OfferUp.
    """
    cookies_file = os.getenv('FB_COOKIES_FILE', '').strip()
    if not (cookies_file and os.path.isfile(cookies_file)):
        return None, None
    try:
        with open(cookies_file, 'r') as f:
            raw = json.load(f)
        if isinstance(raw, dict) and 'cookies' in raw:
            return cookies_file, None
        return None, (raw if isinstance(raw, list) else raw.get('cookies') or [])
    except Exception:
        return None, None


def _fb_browserless_enabled():
    """
    Fetch Facebook over plain HTTP instead of launching Chromium.

    Measured 2026-10-09/12 against live Marketplace, through the same residential
    proxy the browser path uses:

        search page   HTTP 200, ~647KB, ~2s, 13-14 rows parsed   (3/3 terms)
        item page     HTTP 200, ~1.2MB, 4.4s, description parsed

    Both return the SAME server-rendered listing JSON the lean browser path
    already reads, so _fb_collect_from_json and _fb_description_from_item_html
    parse them unchanged — this adds no new parser, it removes a browser.

    Why it matters more than the bytes suggest: Facebook was the LAST platform
    still launching Chromium in steady state (Craigslist is plain HTTP, OfferUp
    is GraphQL, Mercari is a curl_cffi replay). Removing it means a scrape
    worker is Python and a document rather than Python and eleven Chrome
    processes, which is what sets SCRAPE_PEAK_MB_PER_WORKER at 206MB and
    therefore how many users a box can scan at once. On Render it also drops a
    15-20s browser launch from every scrape.

    ON by default because the browser path remains underneath as a fallback: if
    the browserless fetch is blocked on two exits, the original code runs
    exactly as before. Set FB_BROWSERLESS=0 to force the old behaviour.
    """
    return _env_flag('FB_BROWSERLESS', True)


def _fb_browserless_headers():
    """
    What a real navigation sends. Facebook serves the listing JSON to this; the
    bare User-Agent the first probes used also worked, but sending the full set
    costs nothing and removes an obvious tell.
    """
    return {
        'User-Agent': _patchright_clean_ua(),
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'none',
        'Upgrade-Insecure-Requests': '1',
    }


def _fb_browserless_get(url, proxy_override=None):
    """One Facebook page over HTTP. Returns '' on any failure — never raises."""
    try:
        from curl_cffi import requests as cffi
    except ImportError:
        return ''
    proxies = None
    px = proxy_override or _get_proxy('facebook')
    if px:
        n = _normalize_proxy(px)
        proxies = {'http': n, 'https': n}
    try:
        r = cffi.get(
            url, headers=_fb_browserless_headers(), proxies=proxies,
            impersonate=(os.getenv('FB_TLS_IMPERSONATE') or 'chrome').strip(),
            timeout=int(os.getenv('FB_HTTP_TIMEOUT_SEC', '45')),
        )
    except Exception as e:
        # IPRoyal's pool contains exits that cannot reach facebook.com at all —
        # measured: CONNECT tunnel 504 on three consecutive draws while the same
        # tunnel served other hosts fine. That is a rotation case, not an error
        # worth surfacing, so the caller retries on a fresh session.
        _emit("[facebook http] %s: %s" % (type(e).__name__, str(e)[:110]), 'info')
        return ''
    # NOTE: this is the DECODED body, while the Playwright counter measures what
    # actually crossed the wire. Facebook gzips heavily, so the browserless
    # figure reads several times larger than the browser's for the same page and
    # the two are not comparable. Recorded anyway because relative movement
    # within the browserless path is still useful.
    _record_bytes('facebook', len(r.content or b''))
    if r.status_code != 200:
        _emit("[facebook http] HTTP %s" % r.status_code, 'info')
        return ''
    return r.text or ''


def _fb_browserless_fetch(url, label='', log_callback=None, user_id=None, debug=False):
    """
    Browserless fetch with ONE rotation, mirroring the browser path's policy.

    Returns (html, ok). ok=False means the caller should fall back to the
    browser; two independent exits failing points at the request rather than
    the IP, and a third draw is unlikely to help.
    """
    html = _fb_browserless_get(url)
    if not _fb_html_is_blocked(html, lean=True):
        return html, True
    rotated = _rotate_sticky_session(os.getenv('FB_PROXY_URL'))
    if rotated:
        if debug and log_callback:
            log_callback(user_id,
                         "Facebook%s: no listing JSON on this exit — retrying "
                         "once on a fresh proxy session (still no browser)."
                         % (" '%s'" % label if label else ''), 'info')
        html = _fb_browserless_get(url, proxy_override=rotated)
        if not _fb_html_is_blocked(html, lean=True):
            return html, True
    return html, False


# ---------------------------------------------------------------------------
# Facebook's browser fallbacks need the memory first (2026-12-02).
#
# Facebook is browser-free in steady state, but when two exits return no
# listing JSON for a term the scrape falls back to Chromium: the lean session
# (scripts blocked; 206 MB peak, measured 2026-08-12), and if that is blocked
# too, ONE full page render (the old DOM path; 455 MB peak, same measurement).
# Item pages for description scanning fall back to the same lean session.
#
# Production, 2026-12-01 23:23 to 12-02 04:47 UTC, 512 MB free tier: the lean
# browser ran in 20 of 57 scans and rescued 20 terms; the full render ran twice
# and found nothing either time, and during the 04:46 one /health read 99 MB
# free of 512. Same failure class as the 2026-11-25 outage, when one OfferUp
# browser took the whole service, API included, down mid-scan.
#
# So every Facebook launch checks free memory first, like OfferUp's guard:
#   FB_BROWSER_MIN_FREE_MB      default 260: the lean session's 206 MB plus
#       ~50 MB for the app's own growth while it runs. A 512 MB box usually
#       passes (idle readings 273-393 MB free), so it can still rescue a term.
#   FB_FULL_RENDER_MIN_FREE_MB  default 500: the full render's 455 MB plus the
#       same margin. A 512 MB box never qualifies; a 2 GB one always does.
# 0 switches either off. A refused term is skipped for that scan with one red
# line and tried again next scan; a refused item page falls back to the title,
# like any other missing description.
# ---------------------------------------------------------------------------
class _NoBrowserMemory(RuntimeError):
    """Raised instead of launching a browser the container cannot afford."""


def _fb_browser_ok(full_render=False):
    """(ok, detail): may Facebook launch this kind of browser right now?"""
    if full_render:
        return _browser_memory_ok('FB_FULL_RENDER_MIN_FREE_MB', 500)
    return _browser_memory_ok('FB_BROWSER_MIN_FREE_MB', 260)


def facebook_browser_health():
    """Facebook's browser-fallback memory state for /health. Makes no request."""
    out = {}
    for key, full in (('browser_memory', False), ('full_render_memory', True)):
        try:
            ok, why = _fb_browser_ok(full_render=full)
            out[key] = 'ok' if ok else 'too little memory: ' + why
        except Exception as e:
            out[key] = 'unknown (%s)' % type(e).__name__
    return out


def _fb_no_browser_line(term, detail):
    """The one red line for a term Facebook would only answer in a browser."""
    return ("Facebook '%s' not scanned this time: it needed a web browser, and this "
            "server is too short on memory to run one safely (%s). It will be tried "
            "again next scan. Your other terms and marketplaces are unaffected."
            % (term, detail))


class _FbLeanSession:
    """
    One browser and one context, reused across every term in a user's scrape.

    The lean fetch made each term cheap in BYTES (111KB vs 2.1MB) but every term
    still paid a full Chromium launch. Measured 2026-08-11: 9.7s per term across
    10 terms, and the navigation itself is only a fraction of that — the rest is
    process startup. Ten terms meant ten launches.

    Only the lean path uses this. On the DOM path the page render dominates the
    time anyway, and holding a context open across ten full Marketplace renders
    is a memory risk on a 512MB box, which is the failure mode that actually
    takes the API down.

    Cold start still applies: the first navigation in a fresh process can come
    back empty, and the context is dead rather than slow, so recovery is a full
    relaunch (see _fb_fetch_with_playwright). Here that is amortised too — it
    happens once for the session rather than once per term.
    """

    def __init__(self, proxy_override=None):
        self._pw = None
        self._browser = None
        self._ctx = None
        self._slot = None
        self._proxy = proxy_override
        self._settle_ms = _fb_lean_settle_ms()

    def _open(self):
        from playwright.sync_api import sync_playwright
        # Hold a process-wide browser slot for as long as this browser is open
        # (released in close()), so this fallback can never run alongside
        # another browser on a small box.
        self._slot = _browser_slot()
        self._slot.__enter__()
        try:
            # Read with the slot held, so no other browser of ours is mid-launch.
            # A refusal goes through the except below, which gives the slot back.
            ok, why = _fb_browser_ok()
            if not ok:
                raise _NoBrowserMemory(why)
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(**_pw_launch_kwargs('facebook'))
            storage_state, plain_cookies = _fb_cookie_config()
            self._ctx = _pw_new_context(
                self._browser, stealth=True, platform='facebook',
                storage_state=storage_state, proxy_override=self._proxy,
                block_scripts=True,
            )
        except Exception:
            self.close()
            raise
        if plain_cookies:
            try:
                self._ctx.add_cookies(plain_cookies)
            except Exception:
                pass

    def _ensure(self):
        if self._browser is None:
            self._open()

    def rotate(self, proxy_override):
        """Rebuild on a different exit IP after a block."""
        self.close()
        self._proxy = proxy_override

    def fetch(self, url):
        """One term's HTML, relaunching once if the browser came back empty."""
        attempts = _fb_fetch_attempts()
        html = ''
        for attempt in range(1, attempts + 1):
            try:
                self._ensure()
                html = self._fetch_once(url)
            except _NoBrowserMemory:
                raise                         # a retry would only read the same memory
            except Exception as e:
                _emit(f"[facebook lean] fetch failed: {type(e).__name__}: {e}")
                html = ''
            if len(html or '') >= 3000:
                return html
            if attempt < attempts:
                _emit(f"[facebook lean] attempt {attempt}/{attempts} returned "
                      f"{len(html or '')} chars — relaunching browser")
                self.close()
        return html or ''

    def _fetch_once(self, url):
        page = self._ctx.new_page()
        _attach_byte_counter(page, 'facebook')
        try:
            try:
                page.goto(url, wait_until='domcontentloaded',
                          timeout=_fb_nav_timeout_ms())
            except Exception as e:
                _emit(f"[facebook nav warning] {e}")
            # No JS loaded, so there is no modal to dismiss, nothing to scroll
            # and no anchor to wait for. domcontentloaded already guarantees the
            # document (and the listings inline in it) arrived — see
            # _fb_lean_settle_ms, which defaults to no wait at all.
            if self._settle_ms:
                page.wait_for_timeout(self._settle_ms)
            return page.content() or ''
        finally:
            try:
                page.close()
            except Exception:
                pass

    def close(self):
        for obj in (self._ctx, self._browser):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass
        self._ctx = self._browser = self._pw = None
        slot, self._slot = self._slot, None
        if slot is not None:
            slot.__exit__(None, None, None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _fb_fetch_attempts():
    try:
        return max(1, int(os.getenv('FB_FETCH_ATTEMPTS', '2')))
    except ValueError:
        return 2


def _fb_nav_timeout_ms():
    try:
        return int(os.getenv('FB_NAV_TIMEOUT_MS', '30000'))
    except ValueError:
        return 30000


def _fb_lean_settle_ms():
    """
    Pause after navigation before reading the document. Default 0.

    It was 2500ms on the assumption that Facebook's Relay payload streams in
    after navigation. Measured 2026-08-11 across three terms, sampling at
    0/250/500/1000/2000/3000ms: the listing count is identical at every value,
    including 0. That follows from wait_until='domcontentloaded' — the event
    does not fire until the document has been fully parsed, and the listings are
    inline in that document, so there is nothing left to arrive.

    2.5s per term was the single largest cost on the lean path, ahead of the
    browser launch. Kept as an env var in case a slow exit ever needs it.
    """
    try:
        return max(0, int(os.getenv('FB_LEAN_SETTLE_MS', '0')))
    except ValueError:
        return 0


def _fb_fetch_with_playwright(url, proxy_override=None, lean=False):
    """
    Fetch a Facebook Marketplace search page, relaunching the browser if the
    first attempt comes back empty.

    The first browser context in a fresh process reliably fails to navigate:
    goto() times out and page.content() returns ~40 characters. Retrying the
    navigation on that same context fails again — measured, twice — but a
    brand-new browser succeeds immediately. So the retry has to happen here,
    around the whole launch, rather than around goto().

    Left unhandled this cost Facebook entirely on the first scrape after every
    backend restart, and reported it as a block, which sent debugging toward
    proxies and selectors instead of process startup.

    A _NoBrowserMemory from _fb_fetch_once is NOT retried here: it propagates,
    because no relaunch can make the memory appear.
    """
    try:
        attempts = max(1, int(os.getenv('FB_FETCH_ATTEMPTS', '2')))
    except ValueError:
        attempts = 2

    html = ''
    for attempt in range(1, attempts + 1):
        html = _fb_fetch_once(url, proxy_override=proxy_override, lean=lean)
        if len(html or '') >= 3000:
            return html
        if attempt < attempts:
            _emit(f"[facebook] attempt {attempt}/{attempts} returned "
                  f"{len(html or '')} chars — relaunching browser")
    return html or ''


@_uses_browser
def _fb_fetch_once(url, proxy_override=None, lean=False):
    """
    One Playwright fetch of a Facebook Marketplace search page.

    `proxy_override` forces one specific proxy for this fetch instead of the
    configured FB_PROXY_URL — used to retry a blocked page on a fresh sticky
    session (see _rotate_sticky_session).

    `lean` blocks JS and skips every step that only exists to drive it. See
    _fb_collect_from_json.

    Raises _NoBrowserMemory instead of launching when the container cannot
    afford this browser (a full render needs far more than a lean one).
    """
    ok, why = _fb_browser_ok(full_render=not lean)
    if not ok:
        raise _NoBrowserMemory(why)
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError as e:
        _emit(f"[facebook] Playwright not importable ({e}). "
              f"THIS BACKEND IS RUNNING: {sys.executable} — "
              "it must be <project>/.venv/Scripts/python.exe")
        return ''
    try:
        nav_wait_ms = int(os.getenv('FB_PLAYWRIGHT_WAIT_MS', '8000'))
    except ValueError:
        nav_wait_ms = 8000
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(**_pw_launch_kwargs('facebook'))
        except Exception as e:
            _emit(f"[facebook] chromium launch failed: {e}")
            return ''
        storage_state, plain_cookies = _fb_cookie_config()

        ctx = _pw_new_context(browser, stealth=True, platform='facebook', storage_state=storage_state,
                              proxy_override=proxy_override, block_scripts=lean)
        if plain_cookies:
            try:
                ctx.add_cookies(plain_cookies)
            except Exception:
                pass
        page = ctx.new_page()
        _attach_byte_counter(page, 'facebook')
        try:
            # Facebook keeps long-lived connections open, so 'networkidle' can
            # never fire and the whole navigation times out even though the page
            # rendered. Wait for the DOM, then for the listing anchors below.
            #
            # The FIRST navigation of a fresh process reliably blew the old 30s
            # budget — cold Chromium plus a first TLS handshake through the
            # residential proxy — and the timeout was only warned about, so the
            # code carried on and spent another ~14s dismissing modals and
            # scrolling a blank page before returning 63 characters. In practice
            # that meant the first scrape after every backend restart lost
            # Facebook entirely, and reported it as a block.
            try:
                nav_timeout_ms = int(os.getenv('FB_NAV_TIMEOUT_MS', '30000'))
            except ValueError:
                nav_timeout_ms = 30000

            # Only one attempt here on purpose. Measured: when the first
            # navigation of a process fails, retrying goto() on the SAME context
            # fails again every time — the context itself is dead, not merely
            # slow. Recovery happens a level up, in _fb_fetch_with_playwright,
            # which relaunches the browser.
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=nav_timeout_ms)
            except Exception as e:
                _emit(f"[facebook nav warning] {e}")

            # If nothing rendered, stop here. Scrolling and selector-waiting an
            # empty document just burns ~14s to reach the same conclusion.
            try:
                early = page.content() or ''
            except Exception:
                early = ''
            if len(early) < 3000:
                _emit(f"[facebook] navigation produced {len(early)} chars — giving up early")
                return early

            if lean:
                # Everything below this point exists to drive JS we did not load:
                # the login modal is inert, scrolling lazy-loads nothing, and
                # wait_for_selector on an anchor React never renders would burn
                # the full nav_wait_ms every single term.
                try:
                    settle = _fb_lean_settle_ms()
                    if settle:
                        page.wait_for_timeout(settle)
                    return page.content()
                except Exception:
                    return early

            # Logged-out Marketplace renders listings behind a dismissible login
            # modal. Closing it (rather than treating it as a block) is what makes
            # the no-login path work. Try a few selectors FB has used for the close
            # button / overlay; ignore if none present (e.g. authenticated session).
            for sel in (
                'div[aria-label="Close"]',
                'div[role="dialog"] div[aria-label="Close"]',
                '[aria-label="Close"]',
            ):
                try:
                    el = page.query_selector(sel)
                    if el:
                        el.click(timeout=2000)
                        page.wait_for_timeout(800)
                        break
                except Exception:
                    continue
            # Some variants lock body scroll behind the modal; pressing Escape and
            # clearing overflow lets the scroll-to-load below actually work.
            try:
                page.keyboard.press('Escape')
                page.evaluate("document.body.style.overflow = 'auto'")
            except Exception:
                pass

            # Scroll to lazy-load more results (mirrors the tutorial's 4 scrolls).
            try:
                scroll_count = int(os.getenv('FB_SCROLL_COUNT', '4'))
            except ValueError:
                scroll_count = 4
            for _ in range(max(0, scroll_count)):
                try:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(1500)
                except Exception:
                    break

            try:
                page.wait_for_selector("a[href*='/marketplace/item/']", timeout=nav_wait_ms)
            except PWTimeout:
                pass
            return page.content()
        except Exception as e:
            _emit(f"[facebook playwright error] {e}")
            return ''
        finally:
            browser.close()


def scrape_facebook_for_user(user_id, zip_code, search_radius, search_terms, exclusions,
                             ai_enabled, ai_strictness, debug=False, log_callback=None,
                             known_links=None, scan_description=False):
    listings = []
    _set_active_log(user_id, log_callback)
    if log_callback:
        log_callback(user_id, 'Waking up Facebook Marketplace...', 'info')

    try:
        max_age_days = int(os.getenv('FB_MAX_LISTING_AGE_DAYS', '45'))
    except ValueError:
        max_age_days = 45
    try:
        max_rows = int(os.getenv('FB_MAX_ROWS_PER_TERM', '40'))
    except ValueError:
        max_rows = 40

    # Resolve the user's zip to Facebook's nearest marketplace region once per
    # scrape, not per term.
    fb_region = None
    try:
        match = fb_region_for_zip(zip_code)
        if match:
            fb_region, region_name, miles = match
            if log_callback:
                log_callback(
                    user_id,
                    f"Facebook region: {region_name} ({miles:.0f} mi from {zip_code})",
                    'info',
                )
        elif log_callback:
            log_callback(
                user_id,
                f"Could not map {zip_code} to a Facebook region — results will follow "
                "the proxy's location, not yours.",
                'error',
            )
    except Exception as e:
        _emit(f"[facebook] region lookup failed: {e}")

    # Lean fetch: block JS and read the server-rendered JSON instead of the
    # rendered DOM. ~93% less residential bandwidth for identical listings —
    # see _fb_collect_from_json. Opt-in until it has production miles on it.
    lean = _env_flag('FB_LEAN_FETCH', False)
    lean_fallback = _env_flag('FB_LEAN_FALLBACK', True)
    if lean and debug and log_callback:
        log_callback(user_id, 'Facebook: lean fetch enabled (JSON, no page render)', 'info')

    # Needed to apply the distance slider ourselves — see the filter below.
    user_coords = _zip_to_latlon(zip_code)
    skipped_far = 0
    skipped_stale = 0
    desc_fetched = 0        # bodies fetched this scan
    desc_missing = 0        # fetches with no body (blocked, or blank)
    desc_reused = 0         # bodies from _desc_cache_get: no request at all
    desc_reused_blank = 0   # ...of which the seller left blank
    skipped_desc = 0
    if search_radius and not user_coords and log_callback:
        log_callback(
            user_id,
            f"Could not geocode {zip_code} — Facebook distance filtering is off for this scan.",
            'info',
        )

    # One browser for the whole term loop instead of one per term. Only the
    # lean path: it made each fetch cheap in bytes but every term still paid a
    # full Chromium launch, which then dominated the time. See _FbLeanSession.
    session = _FbLeanSession() if lean else None

    # An item page wants scripts blocked exactly like the search feed, so the
    # lean session is reused as-is: one more navigation on a browser that is
    # already open and already paid for. On the DOM path there is no such
    # session, so open one lazily — a scan that never needs a description never
    # launches it, and one extra browser for the whole scrape still beats the
    # browser-per-listing mistake OfferUp's posted-date path used to make.
    _own_desc_session = []

    def _desc_session():
        if session is not None:
            return session
        if not _own_desc_session:
            _own_desc_session.append(_FbLeanSession())
        return _own_desc_session[0]

    try:
        for term in search_terms.keys():
            if not is_user_active(user_id):
                if debug and log_callback:
                    log_callback(user_id, 'Facebook stopped by user.', 'info')
                return listings
            try:
                q = quote_plus(term)
                # Without a region slug Facebook redirects to whatever region it
                # infers from the exit IP, so results come from wherever the proxy
                # happens to be rather than near the user. Query params (latitude/
                # longitude/radius) and browser geolocation are both ignored — the
                # slug in the path is the only thing that works.
                if fb_region is None:
                    url = f'https://www.facebook.com/marketplace/search/?query={q}'
                else:
                    url = f'https://www.facebook.com/marketplace/{fb_region}/search/?query={q}'

                # Browserless first. This is the same listing JSON the lean
                # browser path reads, so everything downstream is unchanged —
                # see _fb_browserless_enabled for why this is the single
                # biggest lever on how many users a box can scan at once.
                html, browserless_ok = '', False
                # Shared scanning (SEARCH_CACHE_ENABLED, off by default). A
                # Facebook search is a function of (region slug, term) and nothing
                # per-user, so users in one metro tracking the same term share ONE
                # request through the single sticky exit — which the multi-user
                # load test showed is THE ceiling at ~100 users (one IP, one
                # request every ~2.75s). Parsed rows are cached (a few KB), never
                # the ~1MB page. Only with a known region: without the slug,
                # results follow the proxy's IP and are not shareable.
                fb_rows, fb_shared = None, False
                fb_key = (search_cache.key_for('facebook', term, region=fb_region)
                          if fb_region else None)
                if fb_key is not None:
                    fb_rows = search_cache.get(fb_key)
                    fb_shared = fb_rows is not None
                if fb_rows is None and _fb_browserless_enabled():
                    # Process-wide: one Facebook request at a time through the
                    # shared sticky exit, FB_TERM_DELAY_SEC apart (see _paced).
                    with _paced('facebook', cached=(
                            (lambda: search_cache.get(fb_key)) if fb_key is not None
                            else None)) as slot:
                        if slot['hit'] is not None:
                            fb_rows, fb_shared = slot['hit'], True
                        else:
                            html, browserless_ok = _fb_browserless_fetch(
                                url, term, log_callback, user_id, debug)
                    if browserless_ok:
                        parsed = _fb_collect_from_json(html)
                        if parsed:
                            fb_rows = parsed
                            if fb_key is not None:
                                search_cache.put(fb_key, parsed)   # no-op when disabled
                if fb_rows is not None:
                    browserless_ok = True

                if browserless_ok:
                    # Always the JSON payload, whatever FB_LEAN_FETCH says:
                    # an HTTP fetch never renders a DOM, so _fb_collect_from_html
                    # would find no anchors and silently return zero rows.
                    lean_this_term = True
                    if debug and log_callback:
                        log_callback(user_id,
                                     f"Facebook '{term}': "
                                     + ("served from a shared scan (no request)" if fb_shared
                                        else "fetched without a browser"),
                                     'info')
                else:
                    try:
                        html = session.fetch(url) if session else _fb_fetch_with_playwright(url)
                        rotated = None
                        if _fb_html_is_blocked(html, lean=lean):
                            # A block is usually the exit IP, not the page. Retry once on a
                            # fresh sticky session before calling it a failure — this is the
                            # difference between an intermittently broken platform and a
                            # reliable one.
                            rotated = _rotate_sticky_session(os.getenv('FB_PROXY_URL'))
                            if rotated:
                                if log_callback:
                                    log_callback(
                                        user_id,
                                        f"Facebook '{term}': nothing rendered on this exit IP — "
                                        "retrying once on a fresh proxy session.",
                                        'info',
                                    )
                                if session:
                                    # Rebuild the shared browser on the new exit IP. Every
                                    # later term in this scrape then reuses it, so a
                                    # rotation costs one relaunch, not one per term.
                                    session.rotate(rotated)
                                    html = session.fetch(url)
                                else:
                                    html = _fb_fetch_with_playwright(url, proxy_override=rotated)
                    except _NoBrowserMemory as e:
                        # Red, once per term: this term was NOT scanned on Facebook,
                        # and the user must be able to tell that from "nothing new".
                        # No browser was launched (see _fb_browser_ok).
                        if log_callback:
                            log_callback(user_id, _fb_no_browser_line(term, e), 'error')
                        continue

                    lean_this_term = lean
                    if lean and _fb_html_is_blocked(html, lean=True) and lean_fallback:
                        # Two exits produced no listing JSON. Before reporting a failure,
                        # spend one full render: it is the only way to tell "Facebook
                        # changed the payload" (fixable) from "this term genuinely has no
                        # results" (not). Costs ~1.6MB, so it must stay the exception —
                        # if this fires routinely, the lean parser needs updating, not
                        # more retries.
                        # Close the lean browser FIRST: the full render launches
                        # its own, and two on one box (~206MB + ~455MB) is the OOM
                        # this whole budget exists to prevent. The session reopens
                        # lazily if a later term needs it.
                        if session:
                            session.close()
                        # Only with the memory for it: this render is a diagnosis,
                        # and it found nothing both times it ran in production. The
                        # term is reported below either way.
                        ok, why = _fb_browser_ok(full_render=True)
                        if ok:
                            _emit("[facebook] lean fetch found no listing JSON — "
                                  "falling back to a full render once")
                            try:
                                html = _fb_fetch_with_playwright(url, proxy_override=rotated)
                                lean_this_term = False
                            except _NoBrowserMemory as e:   # memory went since the check
                                ok, why = False, str(e)
                        if not ok:
                            _emit("[facebook] lean fetch found no listing JSON — skipped "
                                  "the one-off full render (%s)" % why, 'info')

                if fb_rows is None and _fb_html_is_blocked(html, lean=lean_this_term):
                    if log_callback:
                        log_callback(
                            user_id,
                            f"Facebook '{term}': no listings returned"
                            + (" after retrying on a second proxy session" if rotated else "")
                            + ". Two independent exits failing points at the request, not the IP — "
                            "check the exit ASN with: curl.exe -x <FB_PROXY_URL> https://ipinfo.io/json "
                            "before touching selectors. If it persists, set FB_COOKIES_FILE "
                            "for authenticated access.",
                            'error',
                        )
                    continue

                # Rows already parsed (fresh browserless fetch or shared scan) are
                # used as-is; only the browser fallback still parses here.
                raw_items = (fb_rows if fb_rows is not None
                             else _fb_collect_from_json(html) if lean_this_term
                             else _fb_collect_from_html(html))
                if debug and log_callback:
                    how = 'lean JSON' if lean_this_term else 'Playwright'
                    log_callback(user_id, f"Facebook '{term}': scanned {len(raw_items)} rows ({how})", 'info')

                for item in raw_items[:max(1, max_rows)]:
                    if not is_user_active(user_id):
                        return listings
                    try:
                        title = item.get('title', '')
                        price = item.get('price')
                        link = item.get('link', '')
                        if not (title and price is not None and link):
                            continue
                        # Already have it — do not pay ~1.3s of Vision to rediscover.
                        if known_links and link in known_links:
                            continue
                        # FB_MAX_LISTING_AGE_DAYS has been read and then ignored for
                        # as long as this scraper has existed, because a rendered card
                        # carries no timestamp. The JSON does, so on the lean path the
                        # setting finally means something.
                        created = item.get('creation_time')
                        if created:
                            try:
                                if (time.time() - float(created)) > max_age_days * 86400:
                                    skipped_stale += 1
                                    continue
                            except (TypeError, ValueError):
                                pass
                        meets_threshold, matched_term, max_price = check_price_threshold(title, price, search_terms)
                        if not meets_threshold:
                            continue
                        # Pass 1. When this listing is going to have its body
                        # fetched, the INCLUDE half has to wait for it — a
                        # keyword the title lacks may well be in the description,
                        # which is the whole point of the feature. The EXCLUDE
                        # half still runs now: a title that is already excluded
                        # can never be rescued by a description, so it is dropped
                        # before anything pays for a navigation. See is_excluded's
                        # check_includes.
                        want_desc = bool(scan_description) and _term_wants_description(
                            search_terms.get(matched_term))
                        if is_excluded(title, price, exclusions, search_terms, matched_term,
                                       check_includes=not want_desc):
                            continue
                        if not check_image_with_ai(
                            item.get('image_url'), ai_enabled, ai_strictness,
                            debug, log_callback, user_id, platform_name='facebook',
                            matched_term=matched_term,
                            term_exclusions=(search_terms.get(matched_term) or {}).get('exclusions'),
                        ):
                            continue
                        # Facebook regions are metro-sized and FB ignores every
                        # radius parameter, so the user's distance slider has to be
                        # applied here. A listing whose city we can't geocode is
                        # kept — better an occasional far result than silently
                        # dropping good ones.
                        city = item.get('city')
                        distance_mi = None
                        if city and user_coords and search_radius:
                            cc = city_to_latlon(city)
                            if cc:
                                distance_mi = _haversine_miles(user_coords[0], user_coords[1], cc[0], cc[1])
                                if distance_mi > float(search_radius):
                                    skipped_far += 1
                                    continue

                        # Pass 2, and deliberately the LAST filter. Every
                        # cheaper test — price, title exclusions, Vision,
                        # distance — has already run, so a navigation is only
                        # ever bought for a listing that would otherwise be
                        # reported. Vision at ~1.3s ahead of this at ~3.9s is the
                        # cheaper order, not an oversight.
                        if want_desc:
                            # Read on an earlier scan (anyone's): no navigation
                            # and no pause, judged below against today's keywords.
                            # Without this, a listing its body filtered out was
                            # fetched again on every scan (it is never saved).
                            remembered = _desc_cache_get(
                                'facebook', _fb_listing_id_from_link(link))
                            if remembered is not None:
                                description = remembered or None
                                desc_reused += 1
                                if not description:
                                    desc_reused_blank += 1
                            else:
                                # Space out consecutive item pages, but never delay
                                # the first — a typical scan fetches exactly one
                                # (47 of the last 67 scans found a single new
                                # listing) and should pay nothing for pacing. Only
                                # requests count: a remembered body costs nothing.
                                if desc_fetched or desc_missing:
                                    _item_delay = _fb_item_delay_sec()
                                    if _item_delay > 0:
                                        time.sleep(_item_delay)
                                description = _fb_fetch_description(
                                    _desc_session(), link, log_callback, user_id, debug)
                                if description:
                                    desc_fetched += 1
                                else:
                                    # Blocked or genuinely blank — _fb_fetch_description
                                    # logs which. Filtering falls back to title-only for
                                    # this listing rather than dropping it outright.
                                    desc_missing += 1
                            if is_excluded(title, price, exclusions, search_terms,
                                           matched_term, description=description):
                                skipped_desc += 1
                                continue

                        listings.append({
                            'title': title,
                            'price': price,
                            'link': link,
                            'platform': 'Facebook',
                            'console_type': matched_term,
                            'threshold': max_price,
                            'image_url': item.get('image_url'),
                            # Epoch seconds on the lean path, None on the DOM path —
                            # _parse_source_datetime handles both.
                            'listed_at': _parse_source_datetime(item.get('creation_time')),
                            'location': (f'{city} · {distance_mi:.0f} mi' if (city and distance_mi is not None)
                                         else (city or f'Facebook · {zip_code}')),
                        })
                    except Exception:
                        continue
                # Politeness gap between terms. Browserless fetches are paced
                # PROCESS-WIDE inside _paced('facebook') — that is what keeps
                # concurrent scrapes from multiplying the rate through the one
                # sticky exit. A term that fell back to the browser was not, so
                # it keeps the original per-term gap.
                if not browserless_ok:
                    time.sleep(_pace_gap('facebook'))
            except Exception as e:
                if log_callback:
                    log_callback(
                        user_id,
                        f"Facebook (Playwright) error on '{term}': {e.__class__.__name__}: {str(e)[:220]}",
                        'error',
                    )

        # A remembered body counts as read and a remembered blank as missing,
        # exactly as when fetched, so this red line fires in the same cases.
        warn_descriptions_unavailable('Facebook', desc_fetched + desc_reused - desc_reused_blank,
                                      desc_missing + desc_reused_blank, log_callback, user_id)
        if debug and log_callback:
            far_note = f' ({skipped_far} beyond {search_radius} mi)' if skipped_far else ''
            stale_note = f' ({skipped_stale} older than {max_age_days}d)' if skipped_stale else ''
            desc_note = ''
            if desc_fetched or desc_missing or desc_reused or skipped_desc:
                desc_note = (f' (descriptions: {desc_fetched} read'
                             + (f', {desc_reused} reused from earlier scans' if desc_reused else '')
                             + (f', {desc_missing} unavailable' if desc_missing else '')
                             + (f', {skipped_desc} filtered out on body keywords' if skipped_desc else '')
                             + ')')
            log_callback(user_id,
                         f'Facebook complete: {len(listings)} candidate matches'
                         f'{far_note}{stale_note}{desc_note}',
                         'info')
        return listings
    finally:
        if session is not None:
            session.close()
        for _own in _own_desc_session:
            try:
                _own.close()
            except Exception:
                pass


# ===========================
# OFFERUP SCRAPER
# ===========================
def scrape_offerup_for_user(user_id, zip_code, search_radius, search_terms, exclusions, ai_enabled, ai_strictness,
                            debug=False, log_callback=None, known_links=None,
                            scan_description=False):
    listings = []
    _set_active_log(user_id, log_callback)

    if log_callback: log_callback(user_id, "Waking up OfferUp scraper (Playwright)...", "info")
    max_age_days = int(os.getenv('MAX_LISTING_AGE_DAYS', '7'))
    try:
        offerup_detail_delay = float(os.getenv('OFFERUP_ITEM_PAGE_DELAY_SEC', '0.45'))
    except ValueError:
        offerup_detail_delay = 0.45
    try:
        offerup_max_rows = int(os.getenv('OFFERUP_MAX_ROWS_PER_TERM', '30'))
    except ValueError:
        offerup_max_rows = 30

    # OfferUp throttles on request RATE, and it degrades gradually rather than
    # blocking outright: pages come back with progressively fewer listings
    # (~355KB/49 rows healthy → ~229KB/5 rows throttled → ~215KB/0 rows shell).
    # Rotating proxies does not avoid this, so space the terms out instead.
    # Coordinates drive both the GraphQL search location and the distance filter.
    user_coords = _zip_to_latlon(zip_code)
    skipped_far = 0
    desc_fetched = 0
    desc_missing = 0
    skipped_desc = 0
    deferred_desc = 0
    ou_lookups = 0
    ou_no_browser = None
    try:
        ou_lookup_cap = max(0, int(os.getenv('OFFERUP_DESC_LOOKUPS_PER_SCAN', '10')))
    except ValueError:
        ou_lookup_cap = 10
    if not user_coords and log_callback:
        log_callback(
            user_id,
            f"Could not geocode {zip_code} — OfferUp will fall back to IP-based "
            "location, which follows the proxy, not you.",
            'error',
        )

    # Politeness gap between OfferUp requests: OFFERUP_TERM_DELAY_SEC (3s). Was
    # 12s when every term was a full ~400KB render; a term is now one small
    # GraphQL call. It is now enforced PROCESS-WIDE by _paced('offerup') around
    # each fetch below, not slept per scrape — so N concurrent scrapes no longer
    # hit OfferUp N times as often (its antibot is rate-based). Raise it if
    # OfferUp starts returning the "turn off your proxy" page.

    try:
        for term in search_terms.keys():
            if not is_user_active(user_id):
                if debug and log_callback:
                    log_callback(user_id, "OfferUp stopped by user.", "info")
                return listings
            try:
                sort_param = (os.getenv('OFFERUP_SORT', '-posted') or '-posted').strip()
                url = 'https://offerup.com/search/?' + urlencode({
                    'q': term,
                    'radius': search_radius,
                    'sort': sort_param,
                    'postal_code': str(zip_code or ''),
                })
                if log_callback: log_callback(user_id, f"Scanning OfferUp for '{term}' (Playwright)...", "info")

                # Go straight to stealth: the plain fetch is reliably judged blocked,
                # so attempting it first only burns a page load and adds rate-limit
                # pressure. OfferUp still serves an occasional listing-less shell
                # (~215KB), so retry once with a generous backoff — retrying harder
                # than this makes results worse, not better.
                try:
                    stealth_tries = int(os.getenv('OFFERUP_STEALTH_RETRIES', '2'))
                except ValueError:
                    stealth_tries = 2
                # Two failure modes need opposite responses:
                #  * ~45KB "turn off your proxy" page — OfferUp flagged the exit
                #    IP. Retrying the same pool rarely helps (shared ASNs), so
                #    after a couple of tries fall back to a direct connection.
                #  * ~215KB listing-less shell — rate limiting. Back off slowly;
                #    retrying fast makes it worse.
                html = ''
                proxy_retries = 0
                max_proxy_retries = 3
                attempt = 0
                geo_blocked = False
                # Preferred path: GraphQL with the user's own coordinates. It is
                # the only way OfferUp respects the user's location (every URL
                # param and client-side override is ignored), and the payload is
                # ~30KB of JSON instead of ~400KB of HTML.
                gql_items = None
                gql_ok = False
                if user_coords and _env_flag('OFFERUP_USE_GRAPHQL', True):
                    # Default to a direct connection. Location now travels in
                    # the query, so the proxy buys nothing here — and it
                    # actively breaks the call: DataImpulse terminates TLS,
                    # which the API rejects (ERR_CERT_AUTHORITY_INVALID).
                    # Shared scanning (SEARCH_CACHE_ENABLED, off by default): the
                    # feed is a function of (term, ~11km of coordinates) and
                    # nothing per-user, so users tracking the same term nearby
                    # share one request. OfferUp's antibot is rate-based, so
                    # making fewer requests is the only headroom there is — at
                    # ~100 users this is the difference between keeping up and
                    # falling behind (multi-user load test, 2026-11-02).
                    ou_key = search_cache.key_for('offerup', term,
                                                  lat=user_coords[0], lon=user_coords[1])
                    ou_hit = search_cache.get(ou_key)
                    if ou_hit is not None:
                        gql_items, gql_err = ou_hit, None
                    else:
                        with _paced('offerup', cached=lambda: search_cache.get(ou_key)) as slot:
                            if slot['hit'] is not None:
                                gql_items, gql_err = slot['hit'], None
                            else:
                                gql_items, gql_err = _offerup_fetch_via_graphql(
                                    term, user_coords[0], user_coords[1],
                                    force_no_proxy=_env_flag('OFFERUP_GRAPHQL_NO_PROXY', True))
                                if not gql_err and gql_items:
                                    search_cache.put(ou_key, gql_items)
                    if gql_err and gql_err.startswith(_OU_NO_BROWSER):
                        # Browser-free was refused and the server cannot afford
                        # the browser OfferUp now insists on. The HTML fallback
                        # below is ALSO a browser, and nothing changes between
                        # terms, so stop OfferUp for this scan; said once below.
                        ou_no_browser = gql_err
                        break
                    if gql_err:
                        _emit(f"[offerup] graphql failed ({gql_err}) — falling back to HTML")
                        gql_items = None
                    else:
                        gql_ok = True
                        if debug and log_callback:
                            log_callback(
                                user_id,
                                f"OfferUp '{term}': {len(gql_items)} rows via GraphQL "
                                f"at {user_coords[0]:.3f},{user_coords[1]:.3f}",
                                'info',
                            )

                if gql_items:
                    items = gql_items
                    html = ''
                elif gql_ok:
                    # The browser-free call SUCCEEDED and returned nothing — a real
                    # empty result for this term, not a block. Launching a browser
                    # to "retry" would reintroduce the Chromium-per-term cost this
                    # path exists to remove, so stop here with no rows.
                    html = ''
                else:
                    _ok_mem, _why_mem = _ou_browser_ok()
                    if not _ok_mem:
                        ou_no_browser = '%s (%s)' % (_OU_NO_BROWSER, _why_mem)
                        break
                    while attempt < max(1, stealth_tries):
                        attempt += 1
                        with _paced('offerup'):
                            html = _offerup_fetch_with_playwright(url, stealth=True)
                        if not _offerup_html_is_blocked(html):
                            break
                        if _offerup_is_geo_blocked(html):
                            # OfferUp flagged the exit IP as a proxy. Other proxies
                            # in the pool share ASNs, so try a couple, then stop.
                            geo_blocked = True
                            if proxy_retries < max_proxy_retries:
                                proxy_retries += 1
                                attempt -= 1
                                if debug and log_callback:
                                    log_callback(
                                        user_id,
                                        f"OfferUp '{term}': proxy rejected as VPN/proxy, "
                                        f"trying another ({proxy_retries}/{max_proxy_retries})…",
                                        'info',
                                    )
                                time.sleep(1)
                                continue
                            break
                        if attempt < stealth_tries:
                            if debug and log_callback:
                                log_callback(
                                    user_id,
                                    f"OfferUp '{term}': listing-less shell, retry {attempt}/{stealth_tries - 1}…",
                                    'info',
                                )
                            time.sleep(8)

                # Whole datacenter pool rejected. Escalate rather than give up.
                #
                # Residential is a LAST resort on purpose: an OfferUp page runs
                # 350-700KB even with images blocked, so routing every scan
                # through metered residential would cost more per user than the
                # subscription. Cheap pool first, paid bandwidth only when the
                # cheap path is actually refused.
                if geo_blocked and _offerup_html_is_blocked(html):
                    # Escalate to a DIFFERENT provider, not a bigger dose of the
                    # same one: a rejection is about the IP range, so another
                    # address from the same pool usually gets refused too.
                    # Dropping OFFERUP_PROXY_URL makes _get_proxy fall through to
                    # OFFERUP_PROXY_LIST / _FILE, i.e. the secondary pool.
                    fallback = _normalize_proxy(os.getenv('OFFERUP_FALLBACK_PROXY_URL') or '')
                    secondary_pool = (os.getenv('OFFERUP_PROXY_LIST') or
                                      os.getenv('OFFERUP_PROXY_FILE') or '')
                    if fallback or secondary_pool:
                        if log_callback:
                            log_callback(
                                user_id,
                                f"OfferUp '{term}': proxy pool rejected as VPN — "
                                "trying the secondary pool.",
                                'info',
                            )
                        prev = os.environ.get('OFFERUP_PROXY_URL')
                        if fallback:
                            os.environ['OFFERUP_PROXY_URL'] = fallback
                        else:
                            os.environ.pop('OFFERUP_PROXY_URL', None)
                        try:
                            with _paced('offerup'):
                                alt_html = _offerup_fetch_with_playwright(url, stealth=True)
                        finally:
                            if prev is None:
                                os.environ.pop('OFFERUP_PROXY_URL', None)
                            else:
                                os.environ['OFFERUP_PROXY_URL'] = prev
                        if not _offerup_html_is_blocked(alt_html):
                            html = alt_html
                    elif _env_flag('OFFERUP_ALLOW_DIRECT_FALLBACK', True):
                        if log_callback:
                            log_callback(
                                user_id,
                                f"OfferUp '{term}': every proxy rejected as a VPN — "
                                "retrying on the direct connection.",
                                'info',
                            )
                        with _paced('offerup'):
                            direct_html = _offerup_fetch_with_playwright(url, stealth=True, force_no_proxy=True)
                        if not _offerup_html_is_blocked(direct_html):
                            html = direct_html
                        elif _offerup_is_geo_blocked(direct_html) and log_callback:
                            log_callback(
                                user_id,
                                "OfferUp rejected the direct connection too — set "
                                "OFFERUP_FALLBACK_PROXY_URL to a residential endpoint.",
                                'error',
                            )

                # Only parse HTML when the GraphQL path didn't already supply rows.
                if not gql_items:
                    items = _offerup_collect_from_html(html)
                    if debug and log_callback:
                        fetch_mode = 'stealth' if _offerup_html_is_blocked(html) else 'playwright'
                        log_callback(
                            user_id,
                            f"OfferUp '{term}': scanned {len(items[:50])} rows (via {fetch_mode}, html_len={len(html or '')})",
                            "info",
                        )

                for item in items[:max(1, offerup_max_rows)]:
                    if not is_user_active(user_id):
                        if debug and log_callback:
                            log_callback(user_id, "OfferUp stopped by user.", "info")
                        return listings
                    try:
                        link = item.get('link')
                        title = item.get('title')
                        price = item.get('price')

                        if not price or not link or not title: continue
                        # Already have it — do not pay ~1.3s of Vision to rediscover.
                        if known_links and link in known_links: continue
                        meets_threshold, matched_term, max_price = check_price_threshold(title, price, search_terms)
                        if not meets_threshold: continue
                        # Pass 1. As on Facebook, the INCLUDE half waits for the
                        # body when we are going to fetch one — is_excluded runs
                        # here, before the item page. The EXCLUDE half still runs
                        # now, because a title already excluded can never be
                        # rescued by its description.
                        want_desc = bool(scan_description) and _term_wants_description(
                            search_terms.get(matched_term))
                        if is_excluded(title, price, exclusions, search_terms, matched_term,
                                       check_includes=not want_desc):
                            continue

                        image_url = item.get('image_url')

                        if not check_image_with_ai(
                            image_url, ai_enabled, ai_strictness, debug, log_callback, user_id, platform_name='offerup',
                        matched_term=matched_term,
                        term_exclusions=(search_terms.get(matched_term) or {}).get('exclusions')):
                            continue

                        # OfferUp ignores its own radius param (5 vs 200 returns
                        # identical results), so the distance slider is applied
                        # here. Unknown cities are kept, as on Facebook. It runs
                        # BEFORE the detail lookup below so a listing that is too
                        # far away never costs one (since 2026-11-23; it used to
                        # run after).
                        city = item.get('city')
                        distance_mi = None
                        if city and user_coords and search_radius:
                            cc = city_to_latlon(city)
                            if cc:
                                distance_mi = _haversine_miles(
                                    user_coords[0], user_coords[1], cc[0], cc[1])
                                if distance_mi > float(search_radius):
                                    skipped_far += 1
                                    continue

                        # The feed carries no date (ModularFeedListing has no such
                        # field), so the listing's details are the only source
                        # for both of these — and they are ONE request.
                        # Deliberately after Vision and distance: each lookup
                        # takes a turn in OfferUp's process-wide pacing.
                        listed_at = item.get('listed_at')
                        description = None
                        want_posted = (listed_at is None
                                       and _env_flag('OFFERUP_FETCH_ITEM_POSTED', False))
                        if want_posted or want_desc:
                            # At most ou_lookup_cap LIVE lookups per scan. Each
                            # one holds OfferUp's process-wide lane for ~3s, so a
                            # new user's first scan (dozens of candidates) would
                            # otherwise stall every other user's OfferUp search
                            # for minutes. Past the cap the listing WAITS: it is
                            # not saved, so the next scan meets it again and
                            # looks it up then — no listing is ever decided
                            # without its body. Cache hits are free and never
                            # count; nor does anything when no lookup would be
                            # made (switched off / breaker open).
                            _lid = link.rstrip('/').rsplit('/', 1)[-1]
                            _live = (offerup_listing_api_enabled()
                                     and not _ou_item_wall_open(_OU_LISTING_WALL)
                                     and _ou_detail_cache_get(_lid) is None)
                            if _live:
                                if ou_lookup_cap and ou_lookups >= ou_lookup_cap:
                                    deferred_desc += 1
                                    continue
                                ou_lookups += 1
                            fetched_at, description = _offerup_item_details(
                                link, offerup_detail_delay,
                                want_posted=want_posted, want_description=want_desc)
                            if listed_at is None and fetched_at is not None:
                                # The real posting time came with the lookup at no
                                # extra cost — better than the first-seen stamp.
                                listed_at = fetched_at
                            if want_desc:
                                if description is not None:
                                    # Read — even when the seller wrote nothing
                                    # (''), which is not "unavailable".
                                    desc_fetched += 1
                                else:
                                    # No answer (refused, breaker open, or
                                    # switched off). Filtering falls back to
                                    # title-only for this listing rather than
                                    # dropping it.
                                    desc_missing += 1
                        if listed_at is None:
                            # OfferUp's search API carries no post date; only a
                            # detail lookup does, and most listings never need
                            # one. Stamp FIRST-SEEN so every OfferUp row still has
                            # a date element and the age filter and dashboard have
                            # something to show. It is the time we first scraped
                            # the listing, not when it was posted.
                            listed_at = datetime.now(timezone.utc)
                        listed_for_age = listed_at.isoformat() if isinstance(listed_at, datetime) else listed_at
                        if listed_for_age and not _is_recent_timestamp(listed_for_age, max_age_days):
                            continue

                        # Pass 2, now that the body is in hand.
                        if want_desc and is_excluded(title, price, exclusions, search_terms,
                                                     matched_term, description=description):
                            skipped_desc += 1
                            continue

                        listings.append({
                            'title': title, 'price': price, 'link': link, 'platform': 'OfferUp',
                            'console_type': matched_term, 'threshold': max_price,
                            'image_url': image_url,
                            'listed_at': listed_at,
                            'location': (f'{city} · {distance_mi:.0f} mi'
                                         if (city and distance_mi is not None)
                                         else (city or f'OfferUp · {zip_code}'))
                        })
                    except:
                        continue
                # (A hard-coded time.sleep(3) used to sit here, after EVERY term
                # including the last — on top of the 3s gap above. Measured in the
                # multi-user load test 2026-11-02: 30s of a 125s 10-term scan was
                # this sleep alone. Pacing is now process-wide in _paced.)
            except:
                pass
    except Exception as e:
        if log_callback:
            detail = (str(e) or '').replace('\n', ' ')[:220]
            log_callback(
                user_id,
                f"OfferUp unavailable: {e.__class__.__name__}: {detail}.",
                "error"
            )
    if ou_no_browser and log_callback:
        # Red on purpose: a whole marketplace was skipped, and the user must be
        # able to tell that apart from "nothing new on OfferUp".
        detail = ou_no_browser[len(_OU_NO_BROWSER):].strip(' ()') or 'not enough memory'
        log_callback(user_id,
                     "OfferUp not scanned: OfferUp now only answers a full web browser, and "
                     "this server is too short on memory to run one safely (%s). Your other "
                     "marketplaces are unaffected." % detail, 'error')
    if desc_missing and not (offerup_listing_api_enabled() or offerup_item_pages_enabled()):
        # Both routes switched off on purpose (OFFERUP_LISTING_API=0), so it is
        # said once per scan in plain words rather than in red as if it broke.
        # When a route is ON but refusing, the red line below is the right one:
        # the user must be able to tell their filters fell back to titles.
        if log_callback:
            log_callback(user_id,
                         "OfferUp: description filters use listing titles only (description "
                         "lookups are switched off). Your other marketplaces check "
                         "descriptions as usual.", 'info')
    else:
        warn_descriptions_unavailable('OfferUp', desc_fetched, desc_missing,
                                      log_callback, user_id)
    if deferred_desc and log_callback:
        log_callback(user_id,
                     "OfferUp: %d more listing%s need%s a description check — %s on your "
                     "next scan (OfferUp descriptions are checked %d per scan)."
                     % (deferred_desc, '' if deferred_desc == 1 else 's',
                        's' if deferred_desc == 1 else '',
                        'it will be checked' if deferred_desc == 1 else 'they will be checked',
                        ou_lookup_cap), 'info')
    if debug and log_callback:
        far_note = f' ({skipped_far} beyond {search_radius} mi)' if skipped_far else ''
        desc_note = ''
        if desc_fetched or desc_missing or skipped_desc or deferred_desc:
            desc_note = (f' (descriptions: {desc_fetched} read'
                         + (f', {desc_missing} unavailable' if desc_missing else '')
                         + (f', {deferred_desc} waiting for the next scan' if deferred_desc else '')
                         + (f', {skipped_desc} filtered out on body keywords' if skipped_desc else '')
                         + ')')
        log_callback(user_id,
                     f"OfferUp complete: {len(listings)} candidate matches{far_note}{desc_note}",
                     "info")
    return listings


# ===========================
# USER SCRAPER
# ===========================
def _clear_scrape_stamp_for_retry(user_id):
    """
    Undo the finish stamp after a failed scrape so the next cycle retries.

    scrape_for_user() stamps last_scraped_at in a finally block, which is right
    for a successful run but wrong for a crash: the countdown would start and
    the user would wait a full interval having received nothing. Clearing it
    means a failure costs one cycle (~1 min) instead of the whole interval.
    """
    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE user_settings SET last_scraped_at = NULL WHERE user_id = %s",
            (user_id,),
        )
        conn.commit()
    except Exception as e:
        print(f"[retry-stamp] could not reset last_scraped_at for {user_id}: {e}", flush=True)
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


def _stamp_user_scrape_complete(user_id, duration_ms):
    """Record scrape finish time before clearing in-progress flag (drives next-check countdown)."""
    conn = None
    cursor = None
    try:
        conn = get_db_connection()
        if not conn:
            return
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE user_settings
            SET last_scraped_at = NOW(),
                last_scrape_duration_ms = %s
            WHERE user_id = %s
            """,
            (duration_ms, user_id),
        )
        conn.commit()
    except Exception as e:
        if conn:
            conn.rollback()
        print(f"stamp last_scraped_at failed for {user_id[:8]}: {e}", flush=True)
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


def scrape_for_user(user_config, log_callback=None, debug=False):
    user_id = user_config['user_id']
    # Claim the user across EVERY instance before doing anything. Losing the
    # claim is not an error — another worker has them — so this returns quietly
    # rather than logging something the user would read as a failure.
    if not claim_user_for_scrape(user_id):
        print(f"  [lease] {str(user_id)[:8]} is being scraped elsewhere — skipping",
              flush=True)
        return 0
    set_user_scraping(user_id, True)
    started = time.time()
    _set_active_log(user_id, log_callback)

    # Log BEFORE anything can raise. _scrape_for_user_impl does several dict
    # lookups before its first log line, so an early KeyError produced a scrape
    # that stamped last_scraped_at, started the user's countdown, and printed
    # nothing — a "ghost scrape". One line here makes that impossible.
    if log_callback:
        log_callback(user_id, "Scan starting…", "info")

    try:
        return _scrape_for_user_impl(user_config, log_callback=log_callback, debug=debug)
    except Exception as e:
        # Report here too: the caller logs it, but only if the caller has a
        # callback. This guarantees the user sees the reason either way.
        if log_callback:
            log_callback(user_id, f"Scan aborted: {type(e).__name__}: {e}", "error")
        raise
    finally:
        duration_ms = int((time.time() - started) * 1000)
        # A run that ended because the user pressed STOP did no work, so it must
        # not consume their interval — otherwise stop/start costs a full cycle.
        aborted_by_stop = not is_user_active(user_id)
        if aborted_by_stop:
            _clear_scrape_stamp_for_retry(user_id)
        else:
            if log_callback and duration_ms < 1000:
                log_callback(
                    user_id,
                    f"Scan ended after {duration_ms}ms without scraping — "
                    "this usually means a configuration problem, not an empty result.",
                    "error",
                )
            _stamp_user_scrape_complete(user_id, duration_ms)
        set_user_scraping(user_id, False)
        release_user_scrape_claim(user_id)


def _scrape_for_user_impl(user_config, log_callback=None, debug=False):
    # Wall clock for THIS scrape, so the per-platform breakdown below can show
    # what is left over once the four marketplaces are accounted for.
    _impl_started = time.time()
    _platform_ms = {}
    _platform_status = {}
    user_id = user_config['user_id']
    zip_code = user_config['zip_code']
    # Per-scrape, so the figure reported at the end is this run's traffic.
    # NOTE: with SCRAPE_MAX_WORKERS > 1 the counter is shared across concurrent
    # scrapes, so the number is per-cycle rather than strictly per-user. Fine
    # for costing — it is the total that gets billed.
    _reset_bytes()
    user_config = {
        **user_config,
        'platforms': _coerce_platforms_dict(user_config.get('platforms')),
        'buyer_include_local': bool(user_config.get('buyer_include_local', True)),
        'buyer_include_shipping': bool(user_config.get('buyer_include_shipping', True)),
    }
    if not user_config['buyer_include_local'] and not user_config['buyer_include_shipping']:
        user_config['buyer_include_local'] = True

    # Entitlement follows the CURRENT plan, not whatever was stored when the
    # user last saved settings (see _ai_allowed_for_tier).
    if user_config.get('ai_enabled') and not _ai_allowed_for_tier(user_config.get('plan_tier')):
        user_config['ai_enabled'] = False

    if log_callback: log_callback(user_id, f"Target locked: Zip Code {zip_code} ({user_config['search_radius']}mi)",
                                  "info")

    plat = user_config['platforms']
    if log_callback:
        enabled = [name for name in ('craigslist', 'offerup', 'mercari', 'facebook') if plat.get(name)]
        log_callback(user_id, f"Scanning: {', '.join(enabled) or 'no platforms'}", 'info')

    all_terms = get_user_search_terms(user_id)
    if not all_terms:
        if log_callback: log_callback(user_id, "No search terms found. Scanner idle.", "error")
        return 0

    # Only scan the terms whose own interval has elapsed. A Pro user's 3 priority
    # terms come round every 5 minutes while the other 7 wait for 15, so scanning
    # the whole set whenever any one is due would throw the saving away.
    search_terms, next_term_due = due_terms_for_user(all_terms, user_config)
    if not search_terms:
        if log_callback and next_term_due:
            wait_s = max(0, int(next_term_due - time.time()))
            mins, secs = divmod(wait_s, 60)
            log_callback(user_id, f"No terms due yet — next in {mins}m {secs:02d}s.", 'info')
        return 0

    if len(search_terms) < len(all_terms) and log_callback:
        held = len(all_terms) - len(search_terms)
        log_callback(
            user_id,
            f"Scanning {len(search_terms)} of {len(all_terms)} terms "
            f"({held} not due yet — each term has its own rate).",
            'info',
        )

    if log_callback:
        parts = []
        # Cadence is per term now, so the console shows each term's own rate.
        # ⚡ still means "on the plan's fastest tier" — derived from the interval
        # rather than the is_priority flag, which is no longer authoritative.
        tier_for_log = (user_config.get('plan_tier')
                        or _tier_from_db_row(user_config) or '').strip().lower()
        standard_min = standard_floor_for_tier(tier_for_log)
        for t, rng in search_terms.items():
            lo = rng.get('min')
            hi = rng.get('max')
            # An unset bound is "any price", not $None.
            if lo is None and hi is None:
                bounds = 'any price'
            elif hi is None:
                bounds = f'${lo:g}+'
            elif lo is None:
                bounds = f'up to ${hi:g}'
            else:
                bounds = f'${lo:g}-${hi:g}'
            excl = rng.get('exclusions') or []
            suffix = f", excl: {', '.join(excl[:3])}" if excl else ''
            every = term_interval_minutes(rng, user_config)
            fast = ' ⚡' if every < standard_min else ''
            parts.append(f"{t!r}{fast} ({every}m, {bounds}{suffix})")
        preview = ", ".join(parts[:12])
        if len(parts) > 12:
            preview += f" … (+{len(parts) - 12} more)"
        log_callback(
            user_id,
            f"Active terms ({len(search_terms)}): {preview}",
            "info",
        )

    # Say when this scan reads descriptions, and for which terms. Nothing on the
    # console showed it before, so a scheduler that never passed the setting
    # (2026-11-20 to 2026-12-02, handoff §24) looked exactly like a scan that
    # simply had no new listings to fetch a description for.
    if log_callback and user_config.get('scan_description'):
        desc_terms = [t for t, cfg in search_terms.items() if _term_wants_description(cfg)]
        if desc_terms:
            shown = ", ".join(repr(t) for t in desc_terms[:12])
            if len(desc_terms) > 12:
                shown += f" … (+{len(desc_terms) - 12} more)"
            log_callback(
                user_id,
                f"Description scan: on for {shown} (terms with include or exclude "
                "words). New listings there are checked against the description "
                "too, not just the title.",
                "info",
            )

    exclusions = get_user_exclusions(user_id)
    notify_prefs = get_user_notification_prefs(user_id)
    seen_listings = get_seen_listings(user_id)
    blocked_links, blocked_fingerprints = get_blocked_links_and_fingerprints(user_id)
    # Links already alerted within the retention window — the dedup that outlives
    # the 7-day `listings` purge, so a still-live Facebook/OfferUp listing is not
    # re-alerted week after week. Treated exactly like an already-held link below.
    alerted_links = get_alerted_links(user_id)

    # Handed to every scraper so a listing we already hold is discarded on sight,
    # BEFORE the expensive per-item work: Vision runs ~1.3s per image and
    # Craigslist fetches a detail page plus a polite-delay sleep per tile.
    # These links were always going to be dropped by the dedup pass further
    # down; this just stops us paying to rediscover them first. It matters most
    # in steady state — on a 5-minute cadence nearly every candidate is one we
    # have already seen, so the old order paid nearly the full cost of a first
    # scrape to find almost nothing.
    known_links = seen_listings | blocked_links | alerted_links

    recent_sigs = get_recent_listing_signatures(user_id)
    recent_fp_to_prices = {}
    for row in recent_sigs:
        fp = row.get('title_fingerprint')
        if not fp:
            continue
        recent_fp_to_prices.setdefault(fp, []).append(float(row.get('price') or 0))


    # Skip platforms that cannot satisfy the buyer's delivery preference. A
    # shipping-only buyer gets nothing usable from Craigslist or OfferUp, so
    # scraping them wastes a run and proxy bandwidth on alerts they'd discard.
    want_local = user_config['buyer_include_local']
    want_shipping = user_config['buyer_include_shipping']

    def _delivery_allows(platform_name):
        if platform_matches_buyer_delivery_prefs(platform_name, want_local, want_shipping):
            return True
        if log_callback:
            mode = platform_delivery_mode(platform_name)
            wanted = 'local pickup' if want_local else 'shipping'
            log_callback(
                user_id,
                f"Skipping {platform_name.title()} — it's {mode}-only and you asked for {wanted}.",
                'info',
            )
        return False

    # Fresh allowance of new-city geocodes for this scrape — see city_to_latlon.
    reset_geocode_budget()

    stats = {'candidates': 0, 'saved': 0, 'seen_or_link': 0,
             'fingerprint': 0, 'recent_dupe': 0, 'delivery': 0}
    new_listings = []
    cycle_fp_to_prices = {}

    def _persist(batch):
        """
        Dedup and save ONE platform's results, immediately.

        This used to run once, after every platform had finished. That made the
        whole scrape all-or-nothing: when Mercari stalled, a scan that had
        already collected Craigslist and OfferUp listings saved none of them
        (observed in production 2026-08-12). Pressing STOP threw them away too.

        Saving per platform keeps whatever has been found. The cross-platform
        duplicate gate still works because cycle_fp_to_prices persists across
        calls — a listing found on both Craigslist and OfferUp in the same scan
        is still caught by the second call.
        """
        if not batch:
            return
        stats['candidates'] += len(batch)
        to_save = []
        for listing in batch:
            if not is_user_active(user_id):
                if log_callback:
                    log_callback(user_id, "Scrape stopped by user during result processing.", "info")
                break
            link = listing['link']
            fp = _title_fingerprint(listing.get('title'))
            listing['title_fingerprint'] = fp
            price = float(listing.get('price') or 0)

            if link in seen_listings or link in blocked_links or link in alerted_links:
                stats['seen_or_link'] += 1
                continue
            if fp and fp in blocked_fingerprints:
                stats['fingerprint'] += 1
                continue

            # Fuzzy-ish duplicate gate across marketplaces:
            # same normalized title fingerprint and close price (+/- $10)
            recent_prices = recent_fp_to_prices.get(fp, [])
            cycle_prices = cycle_fp_to_prices.get(fp, [])
            if fp and any(abs(price - p) <= 10 for p in recent_prices + cycle_prices):
                stats['recent_dupe'] += 1
                continue

            if not listing_matches_buyer_delivery_prefs(
                listing,
                user_config['buyer_include_local'],
                user_config['buyer_include_shipping'],
            ):
                stats['delivery'] += 1
                continue

            # Collected rather than written per row: one bulk insert replaces one
            # connection per listing. Reserve the fingerprint now so the in-cycle
            # duplicate gate above still sees it.
            to_save.append(listing)
            cycle_fp_to_prices.setdefault(fp, []).append(price)
            # Mark the link seen, so a later platform in this same scrape cannot
            # re-save it. seen_listings was previously only consulted, never
            # added to, which was safe only because this block ran exactly once.
            seen_listings.add(link)
            # known_links is the copy handed to the scrapers, and the later ones
            # have not started yet — adding here means they skip this listing
            # before paying for Vision or a detail page.
            known_links.add(link)

        if not to_save:
            return
        inserted_links = save_listings_bulk(user_id, to_save)
        newly_alerted = []
        for listing in to_save:
            if listing['link'] not in inserted_links:
                continue
            new_listings.append(listing)
            newly_alerted.append(listing)
            stats['saved'] += 1
            if log_callback:
                log_callback(
                    user_id,
                    f"New match: {listing['title'][:40]} — ${listing['price']}",
                    "success"
                )
        # Record what we just alerted on, and mirror it into the in-memory set so a
        # LATER platform in this same scrape cannot re-alert the identical link
        # before the next scrape reads the table back.
        if newly_alerted:
            record_alerted_listings(user_id, newly_alerted)
            alerted_links.update(l['link'] for l in newly_alerted)

    # Each platform is its own job so one failure cannot take the others with it.
    platform_jobs = []
    if user_config['platforms'].get('craigslist') and _delivery_allows('craigslist'):
        platform_jobs.append(('Craigslist', scrape_craigslist_for_user))
    if user_config['platforms'].get('offerup') and _delivery_allows('offerup'):
        platform_jobs.append(('OfferUp', scrape_offerup_for_user))
    if user_config['platforms'].get('mercari') and _delivery_allows('mercari'):
        platform_jobs.append(('Mercari', scrape_mercari_for_user))
    if user_config['platforms'].get('facebook') and _delivery_allows('facebook'):
        if (user_config.get('plan_tier') or '').strip().lower() == 'pro':
            platform_jobs.append(('Facebook', scrape_facebook_for_user))
        elif log_callback:
            log_callback(user_id, "Facebook Marketplace requires a Pro plan.", "info")

    _stopped_by_user = False
    for label, fn in platform_jobs:
        if not is_user_active(user_id):
            _stopped_by_user = True
            if log_callback:
                log_callback(user_id, f"Scrape stopped by user before {label}.", "info")
            break
        _plat_started = time.time()
        # Default to ok; the except branch downgrades it. Set BEFORE the try so
        # the finally can always read it.
        _plat_status = 'ok'
        try:
            batch = fn(user_id, zip_code, user_config['search_radius'], search_terms,
                       exclusions, user_config['ai_enabled'], user_config['ai_strictness'],
                       debug, log_callback, known_links=known_links,
                       # Already Pro-clamped and master-switched by
                       # _scan_description_allowed() when the scheduler built
                       # this config. A config without the key means OFF. Every
                       # platform takes the argument so this dispatch stays
                       # uniform.
                       scan_description=bool(user_config.get('scan_description')))
        except Exception as e:
            # One marketplace failing is not the scrape failing. Report it and
            # keep whatever the others found.
            _plat_status = 'failed: %s' % type(e).__name__
            print(f"  ❌ [{user_id[:8]}] {label} failed: {type(e).__name__}: {e}", flush=True)
            if log_callback:
                log_callback(user_id,
                             f"{label} failed ({type(e).__name__}) — continuing with "
                             "your other marketplaces.", 'error')
            batch = []
        finally:
            # Recorded in `finally` so a platform that FAILS still reports the
            # time it burned. A marketplace that takes 90s to time out is
            # exactly the kind of cost that needs to show up here, and only
            # timing the success path would hide it.
            _platform_ms[label] = _platform_ms.get(label, 0) + int(
                (time.time() - _plat_started) * 1000)
            _platform_status[label] = (_plat_status, len(batch or []))
        # Saved here, before the next platform runs, so a later stall cannot
        # discard it.
        _persist(batch)
        _log_memory(label, log_callback, user_id)

    # WHICH MARKETPLACES ACTUALLY RAN.
    #
    # "Scan complete. No new matches found." is ambiguous: it reads identically
    # whether all four were searched and found nothing, or one of them threw and
    # was never searched at all. With accounts being shared that ambiguity is the
    # difference between "no deals today" and "it is broken and nobody told me".
    # Enabled platforms that did NOT run are reported in red.
    # A STOP pressed during the last platform's results is only visible now.
    if not _stopped_by_user and platform_jobs and not is_user_active(user_id, force=True):
        _stopped_by_user = True
    if log_callback and platform_jobs:
        _ran, _failed, _skipped = [], [], []
        for _label, _ in platform_jobs:
            _st, _n = _platform_status.get(_label, ('did not run', 0))
            if _st == 'ok':
                _ran.append('%s %d' % (_label, _n))
            elif _st == 'did not run' and _stopped_by_user:
                # Skipped because the user pressed STOP — not a failure. This used
                # to print in red as "NOT scanned", which read like an outage.
                _skipped.append(_label)
            else:
                _failed.append('%s (%s)' % (_label, _st))
        if _ran:
            log_callback(user_id,
                         'Marketplaces scanned: ' + ', '.join(_ran) + ' ' + '—' +
                         ' counts are candidate matches before de-duplication.',
                         'info')
        if _skipped:
            log_callback(user_id,
                         'Scan stopped by you ' + '—' + ' skipped: ' + ', '.join(_skipped) + '.',
                         'info')
        if _failed:
            log_callback(user_id,
                         'Marketplaces NOT scanned: ' + ', '.join(_failed) + ' ' +
                         '—' + ' results below are missing these.',
                         'error')

    # WHERE THE TIME WENT.
    #
    # Production scrapes were measured at 184-247s for a SINGLE search term,
    # and nothing recorded which marketplace was responsible — so the only
    # lever anyone could reach for was "add workers", which needs RAM. The
    # arithmetic that matters is workers >= users * duration / interval, so
    # halving this number is worth exactly as much as doubling the box, and
    # far cheaper. This line is what makes that decomposable instead of
    # guessed at.
    #
    # Printed as well as logged: the dashboard console is per-user and
    # retained 48h, while the Render log is where you look after the fact.
    if _platform_ms:
        _total_ms = int((time.time() - _impl_started) * 1000)
        _accounted = sum(_platform_ms.values())
        _parts = sorted(_platform_ms.items(), key=lambda kv: kv[1], reverse=True)
        _fmt = ', '.join(
            '%s %.0fs (%.0f%%)' % (name, ms / 1000.0,
                                   (ms * 100.0 / _total_ms) if _total_ms else 0)
            for name, ms in _parts)
        _other = max(0, _total_ms - _accounted)
        _line = ("Scan timing: %.0fs total — %s, other %.0fs (%.0f%%)"
                 % (_total_ms / 1000.0, _fmt, _other / 1000.0,
                    (_other * 100.0 / _total_ms) if _total_ms else 0))
        # ASCII only: a Windows console is cp1252 and a non-encodable
        # character here raises UnicodeEncodeError from inside the scrape.
        print("  [timing] [%s] %s" % (user_id[:8], _line), flush=True)
        if debug and log_callback:
            log_callback(user_id, _line, 'info')

    if new_listings and not is_user_active(user_id, force=True):
        # STOP means stop alerting, too. The chaos test (tests/loadtest_startstop.py,
        # 2026-11-23) caught digests going out AFTER the user pressed Stop, for
        # whatever the scan had found before it noticed. Checked live (force=True,
        # not the 3s cache) right here, so a quick Stop+Start still gets its alerts.
        # The listings stay saved and in the feed; only the notification is skipped.
        if log_callback:
            log_callback(user_id,
                         f"Scanner stopped " + '—' + f" no alert sent for the {len(new_listings)} "
                         f"listing{'s' if len(new_listings) != 1 else ''} found before you pressed "
                         "Stop. They are in your feed.", 'info')
    elif new_listings:
        # An empty seen_listings means this user has never had a listing saved,
        # so every match here is new by definition rather than by discovery.
        # That is the 187-listing email, and it is worth SAYING rather than
        # silently capping and leaving the user to wonder.
        _notify_scrape_digest(user_id, new_listings, notify_prefs, log_callback,
                              first_scan=not seen_listings)

    if debug and log_callback:
        log_callback(
            user_id,
            (
                f"Filter summary: candidates={stats['candidates']} "
                f"saved={stats['saved']} "
                f"seen_or_link_blocked={stats['seen_or_link']} "
                f"fingerprint_blocked={stats['fingerprint']} "
                f"recent_dupe={stats['recent_dupe']} "
                f"buyer_local_shipping_prefs={stats['delivery']}"
            ),
            "info",
        )

    if log_callback and len(new_listings) == 0:
        log_callback(user_id, "Scan complete. No new matches found.", "info")

    # Stamp only the terms actually scanned. Doing this at the end rather than up
    # front means a crash mid-scrape leaves the terms due, matching how
    # _clear_scrape_stamp_for_retry gives the user their interval back instead of
    # burning it on a failed run.
    stamp_terms_scraped(user_id, list(search_terms.keys()))

    _log_bandwidth(log_callback, user_id)

    return len(new_listings)


# ===========================
# MAIN LOOP
# ===========================
# Continuous-dispatch state for main(). One persistent pool for the process; the
# in-flight map is what stops a user who is queued (not yet marked scraping) from
# being dispatched a second time on the next cycle.
_DISPATCH_POOL = None
_IN_FLIGHT = {}                  # user_id -> Future (queued or running)
_IN_FLIGHT_LOCK = threading.Lock()


def _dispatch_pool(size):
    global _DISPATCH_POOL
    if _DISPATCH_POOL is None:
        _DISPATCH_POOL = ThreadPoolExecutor(max_workers=max(1, size),
                                            thread_name_prefix='scrape')
    return _DISPATCH_POOL


def _in_flight_count():
    with _IN_FLIGHT_LOCK:
        return len(_IN_FLIGHT)


def _reap_finished_scrapes():
    """Forget finished scrapes; return how many new listings they found."""
    found = 0
    with _IN_FLIGHT_LOCK:
        for uid, fut in list(_IN_FLIGHT.items()):
            if not fut.done():
                continue
            del _IN_FLIGHT[uid]
            try:
                found += fut.result() or 0
            except Exception as e:
                # _run_one already handles per-user failures; this is only for
                # something raised outside it.
                print(f"  ❌ worker future failed: {e}", flush=True)
    return found


def _scrape_concurrency_cap():
    """
    How many scrapes may run at once: SCRAPE_MAX_WORKERS, clamped to what this
    box's RAM can hold (memory_capped_workers). Bounded by MEMORY, not CPU —
    queueing is survivable; an OOM kill takes the whole process, and with it the
    API, down. The clamp matters because the default of 3 only shows up as a
    problem once two users are due at the same moment.
    """
    try:
        max_workers = max(1, int(os.getenv('SCRAPE_MAX_WORKERS', '3')))
    except ValueError:
        max_workers = 3
    mem_cap = memory_capped_workers()
    if mem_cap is not None and max_workers > mem_cap:
        print(f"  ⚠ SCRAPE_MAX_WORKERS={max_workers} but this box holds "
              f"{mem_cap} concurrent scrape(s) — running {mem_cap}. "
              f"Users queue instead of the process being OOM-killed.", flush=True)
        return mem_cap
    return max_workers


def _pick_to_start(due, cap):
    """
    The most-overdue due users not already in flight, up to the free slots.
    Call _reap_finished_scrapes() first, or slots freed by scrapes that just
    finished are not reusable until the next cycle. Only main() dispatches, so
    picking and then starting cannot race.
    """
    with _IN_FLIGHT_LOCK:
        free = cap - len(_IN_FLIGHT)
        out = []
        for cfg in sorted(due, key=lambda c: c.get('_due_since') or 0.0):
            if len(out) >= free:
                break
            if cfg['user_id'] not in _IN_FLIGHT:
                out.append(cfg)
        return out


def _start_scrapes(cfgs, run_one, cap):
    """Hand these users to the persistent pool. Returns how many started."""
    pool = _dispatch_pool(cap)
    with _IN_FLIGHT_LOCK:
        for cfg in cfgs:
            _IN_FLIGHT[cfg['user_id']] = pool.submit(run_one, cfg)
    return len(cfgs)


def main(log_callback=None, health_callback=None):
    if log_callback is None:
        def default_log(uid, msg, ltype="info"):
            print(f"[{uid[:8]}] {msg}", flush=True)
        log_callback = default_log

    print("=" * 60, flush=True)
    print("PIXELFLIP MASTER CLOCK SCRAPER", flush=True)
    print("(Craigslist, OfferUp, Mercari via Playwright; Facebook Marketplace on Pro tier)", flush=True)
    print("=" * 60, flush=True)
    # Printed once per boot. Read this before changing SCRAPE_MAX_WORKERS: if the
    # source is not a cgroup, the memory cap is meaningless and the setting is
    # the only thing standing between this box and an OOM that takes Flask — and
    # therefore the dashboard — down with the scraper.
    print(memory_detection_report(), flush=True)
    sys.stdout.flush()

    # Warm the User-Agent probe ONCE, before any scrape (or pace lock) exists.
    # Browserless Facebook sends this UA on every request and the first call may
    # launch a browser to read it; doing it here keeps that launch off every
    # scrape's clock and out of every lock (see the lock-order note at _paced).
    try:
        _patchright_clean_ua()
    except Exception:
        pass

    cycle = 0

    while True:
        try:
            cycle += 1
            timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            print(f"\n[{timestamp}] 🔄 Master Cycle #{cycle}", flush=True)

            # Release the connection BEFORE scraping. It used to stay open for
            # the whole cycle — hours with several users — pinning a pooler slot
            # the entire time for a query that takes milliseconds.
            conn = get_db_connection()
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            try:
                # 1. Pull all active users AND their last scraped times!
                cursor.execute("""
                    SELECT user_id, zip_code, search_radius, platforms,
                           ai_enabled, ai_strictness, check_interval_minutes,
                           plan_tier, is_pro,
                           buyer_include_local, buyer_include_shipping,
                           scan_description,
                           EXTRACT(EPOCH FROM last_scraped_at) as last_scraped_ts
                    FROM user_settings
                    WHERE is_active = TRUE;
                """)
                active_users = cursor.fetchall()

                # Every active user's terms in ONE query. Asking per user inside
                # the loop below would be a round-trip per user per cycle — 60
                # users is 60 extra queries a minute purely to decide who to skip.
                cursor.execute("""
                    SELECT t.user_id, t.search_term, t.is_priority, t.interval_minutes,
                           EXTRACT(EPOCH FROM t.last_scraped_at) AS last_scraped_ts
                    FROM user_search_terms t
                    JOIN user_settings s ON s.user_id = t.user_id
                    WHERE s.is_active = TRUE;
                """)
                all_terms_by_user = {}
                for row in cursor.fetchall():
                    all_terms_by_user.setdefault(row['user_id'], {})[row['search_term']] = {
                        'is_priority': bool(row['is_priority']),
                        'interval_minutes': (int(row['interval_minutes'])
                                             if row['interval_minutes'] is not None
                                             else DEFAULT_TERM_INTERVAL_MINUTES),
                        'last_scraped_ts': (float(row['last_scraped_ts'])
                                            if row['last_scraped_ts'] is not None else 0.0),
                    }
            finally:
                cursor.close()
                conn.close()

            current_time = time.time()
            total_new = 0

            # 2. THE CLOCK: decide who is due before running anything, so the
            #    due users can be scraped concurrently instead of queueing
            #    behind each other. Sequentially, one 5-minute user delayed
            #    everyone after them — with 30 users a cycle took hours and the
            #    5-minute Pro promise was unmeetable.
            due = []
            for user in active_users:
                uid = user['user_id']
                if is_user_scraping(uid):
                    continue
                tier = _tier_from_db_row(user)
                if tier == 'inactive':
                    # Armed with no paid plan: never scan it for free.
                    _disarm_unpaid(uid)
                    continue
                user_cfg = {**dict(user), 'plan_tier': tier}
                user_cfg['buyer_include_local'] = bool(user.get('buyer_include_local', True))
                user_cfg['buyer_include_shipping'] = bool(user.get('buyer_include_shipping', True))
                # Raw toggle in, entitlement out: Pro and the master switch
                # are applied here, the same way get_active_users() does.
                user_cfg['scan_description'] = _scan_description_allowed(user, tier)

                # Cadence is per TERM on every tier now, so this is the whole
                # gate — a user is due as soon as ANY of their terms is. It used
                # to run only for tiers with priority terms and fall back to the
                # user-level interval otherwise, which after migration 012 meant
                # Basic users were scheduled by check_interval_minutes, the
                # column the per-term rates replaced.
                #
                # due_terms_for_user also hands back the soonest term's ready
                # time, which is what the idle message has to quote. Quoting the
                # user-level interval showed a Pro user "next scan in 25m" while
                # their terms were genuinely due in 10 — a countdown that
                # disagrees with reality reads as a broken scanner.
                terms_for_user = all_terms_by_user.get(uid)
                next_due_ts = None
                if terms_for_user:
                    due_now, next_due_ts = due_terms_for_user(
                        terms_for_user, user_cfg, now=current_time)
                    term_due = bool(due_now)
                    if due_now:
                        # Most-overdue-first ordering for continuous dispatch, so a
                        # small pool can never starve the users at the end of the
                        # list behind ones that keep coming due again.
                        user_cfg['_due_since'] = min(
                            float(terms_for_user[t].get('last_scraped_ts') or 0.0)
                            + term_interval_minutes(terms_for_user[t], user_cfg) * 60
                            for t in due_now)
                else:
                    # No terms is nothing to schedule. Waking the user anyway
                    # bought a full browser launch to discover there was no work.
                    term_due = False

                if term_due:
                    due.append(user_cfg)
                else:
                    # Waiting on a term's interval. Say so rather than going
                    # silent — an unexplained quiet dashboard is indistinguishable
                    # from a broken scraper.
                    if log_callback and next_due_ts and cycle % 5 == 1:
                        wait_s = int(next_due_ts - current_time)
                        if wait_s > 0:
                            mins, secs = divmod(wait_s, 60)
                            log_callback(
                                uid,
                                f"Idle — next scan in {mins}m {secs:02d}s.",
                                'info',
                            )

            def _run_one(cfg):
                """One user's scrape, with the per-user error handling intact."""
                uid = cfg['user_id']
                try:
                    return scrape_for_user(cfg, log_callback=log_callback, debug=True)
                except Exception as e:
                    # A crash here used to be invisible: it printed to server
                    # stdout only, while the finally-block stamp started the
                    # user's countdown. From the dashboard that looked like a
                    # scan that ran in 0s and found nothing. Surface it to the
                    # user AND give the interval back.
                    print(f"  ❌ [{uid}] Error: {e}", flush=True)
                    traceback.print_exc()
                    if log_callback:
                        log_callback(uid, f"Scan failed: {type(e).__name__}: {e}", 'error')
                        log_callback(
                            uid,
                            "This scan did not count against your interval — retrying shortly.",
                            'info',
                        )
                    _clear_scrape_stamp_for_retry(uid)
                    return 0

            # Free the slots of scrapes that finished since the last cycle BEFORE
            # dispatching, so they are reusable now rather than a cycle from now.
            total_new += _reap_finished_scrapes()

            if due:
                # The concurrency cap, then WHO starts this cycle (continuous
                # dispatch, below), so the Mercari prefetch covers exactly the
                # users starting now rather than everyone who is due.
                cap = _scrape_concurrency_cap()
                to_start = _pick_to_start(due, cap)

                # Mercari once for the users STARTING now, BEFORE they fan out.
                # The search API is user-independent, so N users sharing a term
                # is N identical requests — and each one would otherwise open its
                # own real-Chrome context at ~644MB. Terms fetched within the
                # cycle TTL are not fetched again (see mercari_prefetch_cycle).
                try:
                    shared_terms = set()
                    for cfg in to_start:
                        plats = _coerce_platforms_dict(cfg.get('platforms'))
                        if not plats.get('mercari'):
                            continue
                        if (cfg.get('plan_tier') or '').strip().lower() == 'inactive':
                            continue
                        user_terms = all_terms_by_user.get(cfg['user_id']) or {}
                        due_now, _ = due_terms_for_user(user_terms, cfg, now=current_time)
                        shared_terms.update(due_now.keys() if due_now else user_terms.keys())
                    if shared_terms:
                        n, mc_err = mercari_prefetch_cycle(shared_terms)
                        if mc_err:
                            print(f"  ⚠ Mercari shared fetch failed ({mc_err}) — "
                                  "users will fetch individually", flush=True)
                            # Also tell the affected users. This ran in the
                            # scheduler, so its only output was the server's
                            # stdout — which meant the dashboard showed the
                            # resulting cooldown but never the reason for it,
                            # and the actual failure was invisible without
                            # Render log access.
                            if log_callback:
                                for cfg in to_start:
                                    try:
                                        log_callback(cfg['user_id'],
                                                     f"Mercari unavailable: {mc_err[:160]}",
                                                     'error')
                                    except Exception:
                                        pass
                        elif n:
                            print(f"  🛒 Mercari: {n} unique term(s) fetched once for "
                                  f"{len(to_start)} user(s)", flush=True)
                except Exception as e:
                    # Never let the optimisation break the cycle; a failure here
                    # just means each user fetches for itself, as before.
                    print(f"  ⚠ Mercari prefetch skipped: {type(e).__name__}: {e}", flush=True)

                # CONTINUOUS DISPATCH (2026-11-02). This used to run the due users
                # as a BATCH and block until every one finished before looking
                # again, so a 5-minute term that came due mid-batch waited for the
                # slowest scan in it while finished workers sat idle. Measured in
                # the multi-user load test, 10 max-config Pro users: priority terms
                # ran a median 189s late at 2 workers, 36s (p95 334s) at 3. Now
                # each cycle hands newly-due users to a persistent pool and returns
                # at once: a user starts as soon as a worker frees (within one
                # cycle sleep), most-overdue first, never twice.
                started = _start_scrapes(to_start, _run_one, cap)
                print(f"  ▶ {len(due)} user(s) due — started {started}, "
                      f"{_in_flight_count()}/{cap} scrape(s) running", flush=True)

            # How long before we look for due users again. This is ALSO the
            # worst-case delay between a user pressing START and their console
            # showing anything: /api/start only flips is_active, and nothing
            # happens until the next cycle notices. At 60s that felt broken.
            # The cycle costs two indexed queries, so polling four times as often
            # is cheap next to the scraping it gates.
            try:
                cycle_sleep = max(5, int(os.getenv('SCRAPE_CYCLE_SLEEP_SEC', '15')))
            except ValueError:
                cycle_sleep = 15

            print(f"\n✅ Total new listings this cycle: {total_new}", flush=True)
            print(f"⏳ Cycle complete. Waiting {cycle_sleep}s...", flush=True)
            sys.stdout.flush()

            # Report health check timestamp
            if health_callback:
                try:
                    health_callback()
                except Exception:
                    pass

            time.sleep(cycle_sleep)

        except Exception as e:
            print(f"❌ Error: {e}", flush=True)
            time.sleep(60)

if __name__ == "__main__":
    main()