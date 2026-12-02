from flask import Flask, jsonify, request, Response
from flask_cors import CORS
import threading
import time
import os
import sys
import shutil
import json
import secrets
import hashlib
import hmac
import psycopg2
from psycopg2 import errorcodes
from psycopg2.extras import RealDictCursor
from functools import wraps
import requests
import re
from datetime import datetime, timedelta, timezone
import stripe

from dotenv import load_dotenv
load_dotenv()

try:
    # Free-trial eligibility + repeat-trial guard. Optional on purpose: if the
    # file is missing the API still boots, and NO trial is offered (fail closed).
    import trial_guard
except Exception as _tge:
    trial_guard = None
    print(f"!! trial_guard unavailable ({_tge}) — free trials are OFF. "
          f"Was trial_guard.py committed?", flush=True)

try:
    # Deploy self-check (version, config presence, live Stripe resolution).
    # Optional on purpose: a missing file must never stop the API booting.
    import boot_check
except Exception as _bce:
    boot_check = None
    print(f"!! boot_check unavailable ({_bce}) — /health will not report version or config. "
          f"Was boot_check.py committed?", flush=True)

stripe.api_key = os.getenv('STRIPE_SECRET_KEY')

# Web Push VAPID configuration
VAPID_PUBLIC_KEY = (os.getenv('VAPID_PUBLIC_KEY') or '').strip()
VAPID_PRIVATE_KEY = (os.getenv('VAPID_PRIVATE_KEY') or '').strip()
VAPID_CLAIMS_EMAIL = (os.getenv('VAPID_CLAIMS_EMAIL') or 'admin@pixelflip.app').strip()

_dsns = (os.getenv('SENTRY_DSN') or '').strip()
if _dsns:
    try:
        import sentry_sdk
        from sentry_sdk.integrations.flask import FlaskIntegration

        sentry_sdk.init(
            dsn=_dsns,
            integrations=[FlaskIntegration()],
            traces_sample_rate=float(os.getenv('SENTRY_TRACES_SAMPLE_RATE', '0') or '0'),
            profiles_sample_rate=float(os.getenv('SENTRY_PROFILES_SAMPLE_RATE', '0') or '0'),
            enable_tracing=bool(float(os.getenv('SENTRY_TRACES_SAMPLE_RATE', '0') or '0')),
        )
    except Exception as _se:
        print(f"Sentry init skipped: {_se}", flush=True)

try:
    # is_user_scraping() applies the staleness guard; reading SCRAPING_USERS
    # directly would report a hung scrape as still running forever.
    from scraper_multi_user import is_user_scraping, set_user_scraping, coalesce_window_sec
except Exception:
    def is_user_scraping(_uid):
        return False
    def set_user_scraping(_uid, _active):
        pass
    def coalesce_window_sec():
        return 120

# Health check tracking (set by scraper thread)
_health_last_scraper_cycle = None

def set_health_scraper_cycle(ts=None):
    """Called by scraper to report last successful cycle."""
    global _health_last_scraper_cycle
    _health_last_scraper_cycle = ts or time.time()

app = Flask(__name__)


def _frontend_base_url(origin_header=None):
    """
    Stripe success/cancel URLs and billing portal return_url.

    Set FRONTEND_URL in production. For local dev, if unset, we accept the
    browser Origin (e.g. http://localhost:3001) so cancel links match the port
    you use.

    The final fallback is the PRODUCTION dashboard, not localhost. It used to be
    http://localhost:3000, which meant an unset FRONTEND_URL on the server sent
    real customers to a dead address — and because success_url and cancel_url
    share this base, a paying customer was charged, redirected nowhere, and
    never hit /api/complete-checkout. A forgotten env var must degrade to a
    working link, never to localhost.
    """
    explicit = (os.getenv('FRONTEND_URL') or '').strip().rstrip('/')
    if explicit:
        return explicit
    oh = (origin_header or '').strip().rstrip('/')
    if oh.startswith('http://localhost:') or oh.startswith('http://127.0.0.1:'):
        return oh
    return 'https://dashboard.pixelflip.app'


def _send_plain_email(to_email, subject, text_body):
    """One plain-text transactional email through Mailgun. Raises ValueError on failure."""
    mailgun_api_key = os.getenv('MAILGUN_API_KEY')
    mailgun_domain = os.getenv('MAILGUN_DOMAIN')
    mailgun_from = os.getenv('MAILGUN_FROM_EMAIL')
    mailgun_base_url = os.getenv('MAILGUN_BASE_URL', 'https://api.mailgun.net')

    if not all([mailgun_api_key, mailgun_domain, mailgun_from]):
        raise ValueError("Mailgun settings missing (MAILGUN_API_KEY/MAILGUN_DOMAIN/MAILGUN_FROM_EMAIL)")

    endpoint = f"{mailgun_base_url.rstrip('/')}/v3/{mailgun_domain}/messages"
    resp = requests.post(
        endpoint,
        auth=("api", mailgun_api_key),
        data={
            "from": mailgun_from,
            "to": [to_email],
            "subject": subject,
            "text": text_body,
        },
        timeout=20,
    )
    if resp.status_code >= 300:
        try:
            payload = resp.json()
            message = payload.get("message") or payload.get("error") or resp.text
        except Exception:
            message = resp.text
        raise ValueError(f"Mailgun send failed ({resp.status_code}): {message}")


def _send_email_changed_notice(old_email, new_email):
    """Tell the PREVIOUS address that the account email moved.

    If a session is hijacked, the attacker can verify a code sent to an address
    they own, so the code alone does not protect the account. This notice is the
    real owner's only signal that it happened.
    """
    _send_plain_email(
        old_email,
        "Your PixelFlip email address was changed",
        f"The email address on your PixelFlip account was changed to {new_email}.\n\n"
        "If you made this change, no action is needed.\n\n"
        "If you did NOT make this change, reply to this email or contact "
        "support@pixelflip.app right away so we can secure your account.",
    )


def _server_error(where, e, status=500,
                  message="Something went wrong on our side. Please try again."):
    """Log the real exception server-side and return a generic message.

    str(e) can carry SQL, hostnames or provider responses, none of which belong
    in a browser — least of all on unauthenticated endpoints.
    """
    print(f"[{where}] {type(e).__name__}: {e}", flush=True)
    return jsonify({"success": False, "error": message}), status


_EMAIL_SEND_FAILED_MSG = "We couldn't send the email right now. Please try again in a few minutes."


def _send_email_change_code_email(to_email, code):
    subject = "PixelFlip email change verification code"
    text_body = (
        f"Your PixelFlip verification code is: {code}\n\n"
        "This code expires in 10 minutes. If you did not request this, ignore this email."
    )
    _send_plain_email(to_email, subject, text_body)


def _send_password_reset_code_email(to_email, code):
    subject = "PixelFlip password reset code"
    text_body = (
        f"Your PixelFlip password reset code is: {code}\n\n"
        "This code expires in 10 minutes. If you did not request this, ignore this email."
    )
    _send_plain_email(to_email, subject, text_body)


def _ensure_email_change_table(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS email_change_requests (
          user_id TEXT PRIMARY KEY,
          new_email TEXT NOT NULL,
          code_hash TEXT NOT NULL,
          expires_at TIMESTAMPTZ NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    # Same brute-force controls as password_reset_requests (added after the
    # table shipped, hence ALTER ... IF NOT EXISTS; idempotent on the live table).
    cursor.execute(
        "ALTER TABLE email_change_requests "
        "ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0"
    )
    cursor.execute(
        "ALTER TABLE email_change_requests "
        "ADD COLUMN IF NOT EXISTS locked_until TIMESTAMPTZ"
    )


# Wrong current-password tries allowed per user on /api/update-password before a
# cool-off. In-process only (single gunicorn worker), which is enough to stop a
# hijacked session from guessing; Supabase also rate-limits the sign-in call.
PW_CHANGE_MAX_ATTEMPTS = 5
PW_CHANGE_WINDOW_SEC = 15 * 60
_pw_change_failures = {}          # user_id -> [monotonic timestamps of wrong tries]
_pw_change_lock = threading.Lock()


class _RateLimiter(object):
    """In-process token bucket per key.

    Enough for this deployment: gunicorn runs ONE worker (-w 1, see render.yaml),
    so every request sees the same buckets. If that ever becomes several workers
    or instances, each gets its own buckets and the effective limit multiplies —
    still a ceiling, just a looser one.
    """

    def __init__(self, capacity, refill_per_sec, max_keys=5000):
        self.capacity = float(capacity)
        self.refill = float(refill_per_sec)
        self.max_keys = max_keys
        self._buckets = {}            # key -> [tokens, last_monotonic]
        self._lock = threading.Lock()

    def allow(self, key, now=None):
        """(allowed, retry_after_seconds). A non-positive capacity disables it."""
        if self.capacity <= 0:
            return True, 0
        now = time.monotonic() if now is None else now
        with self._lock:
            b = self._buckets.get(key)
            if b is None:
                if len(self._buckets) >= self.max_keys:
                    # Bounded: drop the oldest-inserted half rather than grow forever.
                    for k in list(self._buckets)[: self.max_keys // 2]:
                        del self._buckets[k]
                b = self._buckets[key] = [self.capacity, now]
            tokens = min(self.capacity, b[0] + (now - b[1]) * self.refill)
            b[1] = now
            if tokens >= 1:
                b[0] = tokens - 1
                return True, 0
            b[0] = tokens
            wait = (1 - tokens) / self.refill if self.refill > 0 else 60
            return False, max(1, int(wait + 0.999))


def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


# /api/status is polled every 2s per VISIBLE dashboard tab (hidden tabs pause)
# and costs a pooled DB connection plus ~5 queries each time, from the same
# 15-client pool the scraper needs. Refill 2/s per user covers four visible tabs
# at 0.5/s each; burst 10 absorbs page loads. A runaway script is held to 2/s
# and its excess gets 429s that never touch the database.
_status_limiter = _RateLimiter(_env_float('STATUS_RATE_BURST', 10),
                               _env_float('STATUS_RATE_PER_SEC', 2.0))
# The reset-code request is unauthenticated and sends an email. The per-email 60s
# throttle stops one inbox being flooded, but not one caller spraying many
# addresses (Mailgun quota and sender reputation). 5 per 10 minutes per IP.
_reset_request_limiter = _RateLimiter(_env_float('RESET_REQUEST_RATE_BURST', 5),
                                      _env_float('RESET_REQUEST_RATE_PER_SEC', 5 / 600.0))


def _client_ip():
    """
    Best-effort caller IP. Used only as a rate-limit key.

    Render's onrender.com edge is Cloudflare (responses carry `Server:
    cloudflare` and `CF-RAY`, checked 2026-11-12), and Cloudflare sets
    CF-Connecting-IP itself, overwriting any value a client sends. True-Client-IP
    is deliberately NOT read: outside Cloudflare Enterprise a client can supply
    it. X-Forwarded-For is only a fallback for running without Cloudflare.
    """
    v = (request.headers.get('CF-Connecting-IP') or '').strip()
    if v:
        return v
    xff = request.headers.get('X-Forwarded-For') or ''
    first = xff.split(',')[0].strip()
    return first or (request.remote_addr or 'unknown')


def _rate_limited_response(retry_after, message="Too many requests. Please slow down."):
    resp = jsonify({"success": False, "error": message, "rate_limited": True})
    resp.status_code = 429
    resp.headers['Retry-After'] = str(int(retry_after))
    return resp


def _pw_change_recent(user_id, now=None):
    now = time.monotonic() if now is None else now
    hits = [t for t in _pw_change_failures.get(user_id, ()) if now - t < PW_CHANGE_WINDOW_SEC]
    if hits:
        _pw_change_failures[user_id] = hits
    else:
        _pw_change_failures.pop(user_id, None)
    return hits


def _pw_change_locked(user_id):
    with _pw_change_lock:
        return len(_pw_change_recent(user_id)) >= PW_CHANGE_MAX_ATTEMPTS


def _pw_change_record_failure(user_id):
    with _pw_change_lock:
        _pw_change_recent(user_id)
        _pw_change_failures.setdefault(user_id, []).append(time.monotonic())


def _pw_change_clear(user_id):
    with _pw_change_lock:
        _pw_change_failures.pop(user_id, None)


def _current_user_email(auth_header):
    """The signed-in user's current email, from Supabase. None if unavailable."""
    resp = requests.get(
        f"{SUPABASE_URL}/auth/v1/user",
        headers={"Authorization": auth_header, "apikey": SUPABASE_ANON_KEY},
        timeout=10,
    )
    if resp.status_code != 200:
        return None
    return ((resp.json() or {}).get('email') or '').strip().lower() or None


def _verify_current_password(auth_header, password):
    """Check `password` against the signed-in account.

    Returns 'ok', 'wrong', 'rate_limited' or 'error'. Uses Supabase's own
    password sign-in, then revokes the session that sign-in created so the check
    leaves no extra login behind.
    """
    email = _current_user_email(auth_header)
    if not email:
        return 'error'
    resp = requests.post(
        f"{SUPABASE_URL}/auth/v1/token?grant_type=password",
        headers={"apikey": SUPABASE_ANON_KEY, "Content-Type": "application/json"},
        json={"email": email, "password": password},
        timeout=15,
    )
    if resp.status_code == 200:
        try:
            probe_token = (resp.json() or {}).get('access_token')
            if probe_token:
                requests.post(
                    f"{SUPABASE_URL}/auth/v1/logout?scope=local",
                    headers={"Authorization": f"Bearer {probe_token}",
                             "apikey": SUPABASE_ANON_KEY},
                    timeout=10,
                )
        except Exception as e:
            print(f"[update_password] could not revoke probe session: {e}", flush=True)
        return 'ok'
    if resp.status_code == 429:
        return 'rate_limited'
    if resp.status_code in (400, 401):
        return 'wrong'
    print(f"[update_password] password check returned HTTP {resp.status_code}", flush=True)
    return 'error'


# Password-reset abuse controls (see request_password_reset_code / reset_password_with_code):
PW_RESET_EMAIL_THROTTLE_SEC = 60   # no second code email within this window
PW_RESET_MAX_ATTEMPTS = 3          # wrong-code tries before the code dies + a lock
PW_RESET_LOCK_MINUTES = 15         # how long the email is locked after that


def _ensure_password_reset_table(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS password_reset_requests (
          email TEXT PRIMARY KEY,
          code_hash TEXT NOT NULL,
          expires_at TIMESTAMPTZ NOT NULL,
          created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    # Added after the table shipped, so ALTER rather than only CREATE: a 6-digit
    # code is trivial to brute-force without a cap, and the send path had no
    # rate limit. attempts counts wrong tries; locked_until freezes the email
    # after too many. Both IF NOT EXISTS so this is idempotent on the live table.
    cursor.execute(
        "ALTER TABLE password_reset_requests "
        "ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0"
    )
    cursor.execute(
        "ALTER TABLE password_reset_requests "
        "ADD COLUMN IF NOT EXISTS locked_until TIMESTAMPTZ"
    )


def _admin_lookup_supabase_user_by_email(email):
    if not SUPABASE_SERVICE_ROLE_KEY:
        raise ValueError("SUPABASE_SERVICE_ROLE_KEY is required for password reset")
    url = f"{SUPABASE_URL}/auth/v1/admin/users"
    headers = {
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
    }
    page = 1
    per_page = 200
    while page <= 5:
        resp = requests.get(
            url,
            headers=headers,
            params={"page": page, "per_page": per_page},
            timeout=20,
        )
        if resp.status_code != 200:
            raise ValueError(f"Supabase admin users lookup failed ({resp.status_code})")
        data = resp.json() or {}
        users = data.get('users') or []
        if not users:
            break
        target = (email or '').strip().lower()
        for u in users:
            u_email = (u.get('email') or '').strip().lower()
            if u_email == target:
                return u
        if len(users) < per_page:
            break
        page += 1
    return None


def _epoch_from_last_scraped(value):
    """Normalize last_scraped_at / timestamp to unix seconds for countdown."""
    if value is None:
        return 0
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return int(value.timestamp())
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _subscription_is_entitled(status):
    return status in ('active', 'trialing')


def _first_stripe_price_id_from_env(*keys):
    """First non-empty Stripe Price id from env (supports comma-separated lists)."""
    for key in keys:
        raw = (os.getenv(key) or '').strip()
        for part in raw.split(','):
            p = part.strip()
            if p:
                return p
    return None


def _stripe_price_to_tier(price_id):
    """
    Map a Stripe Price id to 'basic' | 'pro'. Fails CLOSED, to Basic.

    It used to fall back to Pro for any price it did not recognise — a missing
    id, a price added in the Stripe dashboard but not to the env, a typo — so a
    misconfiguration silently handed the dearest plan to Basic payers, and
    nobody would ever complain. Now the unrecognised price grants Basic and
    says so in the log; a Pro payer short-changed by it notices at once, which
    is the failure that gets fixed. Fix: add the id to STRIPE_PRICE_PRO_ID or
    STRIPE_PRICE_BASIC_ID (both take a comma-separated list, so an old and a new
    price can coexist while subscribers migrate).

    Basic is checked first, so an id listed under BOTH resolves down, too.
    STRIPE_PRICE_ID is the single-plan-era price, which was Pro; checkout now
    falls back to it for Pro only, so mapping it to Pro is unambiguous.
    """
    pid = str(price_id or '').strip()
    basic_ids = {x.strip() for x in os.getenv('STRIPE_PRICE_BASIC_ID', '').split(',') if x.strip()}
    pro_ids = {x.strip() for x in os.getenv('STRIPE_PRICE_PRO_ID', '').split(',') if x.strip()}
    legacy = os.getenv('STRIPE_PRICE_ID', '').strip()
    if pid and pid in basic_ids:
        return 'basic'
    if pid and pid in pro_ids:
        return 'pro'
    if pid and legacy and pid == legacy:
        return 'pro'
    print(f"[Stripe] UNRECOGNISED price id {pid or '(none)'!r} — granted BASIC. "
          "If this is a Pro price, add it to STRIPE_PRICE_PRO_ID on Render.", flush=True)
    return 'basic'


def _effective_plan_tier(us):
    """
    The tier the API should enforce, resolving ambiguity DOWNWARD.

    is_pro with no plan_tier means they paid for something the record does not
    name. Returning 'pro' there handed the most expensive plan to any row
    written by a path other than Stripe. Migration 017 made every legacy row
    explicit; this governs new ambiguity only. 'inactive' would be the opposite
    mistake — locking out someone who is actually paying.
    """
    if not us:
        return 'inactive'
    pt = (us.get('plan_tier') or '').strip().lower()
    if pt in ('basic', 'pro'):
        return pt
    if us.get('is_pro'):
        return 'basic'
    return 'inactive'


def _description_scan_enabled():
    """
    Master switch for the description-scanning feature as a whole.

    OFF until ALL FOUR platforms can supply a description. Bryan's explicit
    call: all-or-nothing, because a toggle that silently works on Craigslist and
    does nothing on Facebook is worse than no toggle — the user cannot tell
    whether their filter is being applied.

    As of 2026-08-14 the plumbing, the Pro gate and the UI exist, but NOTHING
    populates `description` yet, so this stays off and the control renders
    locked. Flip DESCRIPTION_SCAN_ENABLED=1 once Facebook, Craigslist, OfferUp
    and Mercari all feed it.

    2026-11-23: all four now can. OfferUp was the last, through its
    listing-details lookup (_offerup_listing_via_graphql), which is proven
    against OfferUp's own page but not yet from Render. Switching this on is
    Bryan's call.

    2026-12-01: ON by default. Bryan's "switch it on" (2026-11-23) only went
    into render.yaml, whose values never reach the live service because the
    Blueprint has never been applied, so his own Pro account still saw the
    toggle locked. DESCRIPTION_SCAN_ENABLED=0 on Render now switches it off;
    /health -> checks.description_scan shows which way it is.
    """
    raw = (os.getenv('DESCRIPTION_SCAN_ENABLED') or '').strip().lower()
    return raw in ('1', 'true', 'yes', 'on') if raw else True


def _plan_limits(tier):
    t = (tier or 'inactive').lower()
    if t == 'pro':
        return {'max_search_terms': 10, 'ai_image_allowed': True, 'max_priority_terms': 3,
                # Pro AND the feature switched on globally — see above.
                'description_scan_allowed': _description_scan_enabled()}
    if t == 'basic':
        return {'max_search_terms': 3, 'ai_image_allowed': False, 'max_priority_terms': 0,
                'description_scan_allowed': False}
    try:
        # Pre-beta / trial: allow a few terms before checkout; set to 0 in production if you require payment first.
        inactive_cap = int(os.getenv('MAX_SEARCH_TERMS_INACTIVE', '3'))
    except ValueError:
        inactive_cap = 3
    return {'max_search_terms': max(0, inactive_cap), 'ai_image_allowed': False,
            'max_priority_terms': 0, 'description_scan_allowed': False}


def _effective_limits(us):
    """Tier defaults, with optional per-row overrides from Supabase (set manually or via admin)."""
    tier = _effective_plan_tier(us)
    lim = dict(_plan_limits(tier))
    if not us:
        return lim
    o = us.get('max_search_terms_override')
    if o is not None:
        try:
            lim['max_search_terms'] = max(0, int(o))
        except (TypeError, ValueError):
            pass
    oa = us.get('ai_image_allowed_override')
    if oa is not None:
        lim['ai_image_allowed'] = bool(oa)
    op = us.get('max_priority_terms_override')
    if op is not None:
        try:
            lim['max_priority_terms'] = max(0, int(op))
        except (TypeError, ValueError):
            pass
    return lim


# Scan cadence is a plan feature. Facebook no longer carries its own floor —
# the no-login Playwright path has no per-scrape cost, so it follows the same
# tier cadence as the other marketplaces. Keep in sync with the identical
# tables in scraper_multi_user.py.
PLAN_INTERVAL_FLOOR_MINUTES = {'pro': 5, 'basic': 10}
PLAN_INTERVAL_OPTIONS = {
    'pro': [5, 10, 15, 30, 60],
    'basic': [10, 15, 30, 60],
}
DEFAULT_INTERVAL_FLOOR_MINUTES = 10

# Priority terms: a Pro user picks up to 3 terms that may run at the 5-minute
# floor. Every other term, on every tier, sits at 10. Basic sees the control as
# an upsell but cannot enable it, so PLAN_MAX_PRIORITY_TERMS is 0 there.
#
# PLAN_STANDARD_FLOOR_MINUTES was 15 for Pro, which made the paid plan's default
# cadence SLOWER than Basic's 10. It is 10 everywhere now, and the only thing
# priority buys is the right to put 5 on up to three terms.
#
# Still a bandwidth lever, though a weaker one than at 15: 7 of 10 terms at 144
# scans/day instead of 288 is 1,872 rather than 2,880 scans/day per Pro account.
# Against the 2026-08-11 measurement of 110.6KB/term and $9.11/mo at full rate,
# that is ~$5.92/mo — derived from that measurement by arithmetic, not
# re-measured. It was $4.86 when the standard floor was 15.
#
# Keep in sync with the identical tables in scraper_multi_user.py AND with
# frontend/src/App.js.
PLAN_MAX_PRIORITY_TERMS = {'pro': 3, 'basic': 0}
PLAN_STANDARD_FLOOR_MINUTES = {'pro': 10}
DEFAULT_MAX_PRIORITY_TERMS = 0

# Cadence is per TERM now (user_search_terms.interval_minutes, migration 012).
# PLAN_INTERVAL_OPTIONS above is the per-term allowlist, and this is what a term
# gets when the client sends nothing.
DEFAULT_TERM_INTERVAL_MINUTES = 10

# Include keywords per term. Bounded because they are free user text checked
# against every title on every platform, and because a runaway paste should not
# become a permanent per-listing cost for everyone.
try:
    MAX_TERM_INCLUDES = max(1, int(os.getenv('MAX_TERM_INCLUDES', '20')))
except ValueError:
    MAX_TERM_INCLUDES = 20


def _term_interval_options_for_tier(tier):
    """The rates a single term may be set to on this tier."""
    return PLAN_INTERVAL_OPTIONS.get((tier or '').strip().lower(),
                                     PLAN_INTERVAL_OPTIONS['basic'])


def _sanitize_term_interval(value, tier):
    """
    Coerce a client-supplied per-term interval onto the tier's allowlist.

    Anything off-menu — junk, a missing field, or a crafted 5 on a tier that
    does not sell it — falls back to the default rather than erroring, so a
    stale or hostile client cannot lock a user out of saving their settings.
    Whether the user may have this MANY fast terms is a separate question,
    counted by the caller.
    """
    allowed = _term_interval_options_for_tier(tier)
    try:
        v = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TERM_INTERVAL_MINUTES
    return v if v in allowed else DEFAULT_TERM_INTERVAL_MINUTES


def _term_due_map(conn, user_id, tier):
    """
    When each of this user's terms next comes due, as {term: epoch}.

    Shared by /api/status (the countdown) and /api/start (the armed message), so
    the two can never disagree about when the next scan is. They did once: START
    promised "shortly" while the countdown showed 25 minutes, and the resulting
    "the scanner is broken" hunt cost most of a session.

    Owns its cursor because callers hold different kinds — /api/start uses tuple
    rows, /api/status dict rows — and this needs names.

    Mirrors term_interval_minutes() in scraper_multi_user.py: the user's chosen
    rate, floored by what their plan allows. A countdown that promises a rate the
    scheduler will not honour is worse than no countdown.
    """
    has_fast = _max_priority_terms_for_tier(tier) > 0
    floor_min = (_interval_floor_for_tier(tier) if has_fast
                 else _standard_floor_for_tier(tier))
    cur = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cur.execute(
            "SELECT search_term, interval_minutes, "
            "EXTRACT(EPOCH FROM last_scraped_at) AS last_ts "
            "FROM user_search_terms WHERE user_id = %s;", (user_id,))
        out = {}
        for row in cur.fetchall():
            every = (int(row['interval_minutes'])
                     if row['interval_minutes'] is not None
                     else DEFAULT_TERM_INTERVAL_MINUTES)
            every = max(every, floor_min)
            # NULL last_scraped_at means never scanned, which is due now.
            last = float(row['last_ts']) if row['last_ts'] is not None else 0.0
            out[row['search_term']] = last + every * 60
        return out
    finally:
        cur.close()


def _resolve_term_intervals(thresholds_in, tier, max_priority, prev_interval=None):
    """
    Decide every term's stored interval_minutes for a settings save.

    Returns (intervals, demoted_count). Enforces both halves of the rule
    server-side, because the UI cannot be trusted to: which rates this tier may
    use at all, and how many terms may sit at its fastest one. Going over the
    cap demotes to the default rather than erroring, so a stale or hostile
    client cannot lock a user out of saving their settings.

    Terms ALREADY at the fastest rate outrank newly-raised ones, so setting a
    fourth term to 5 simply does not take — it never silently demotes a term the
    user chose earlier, which picking by name would.
    """
    prev_interval = prev_interval or {}
    max_priority = max(0, int(max_priority or 0))
    fastest_rate = _interval_floor_for_tier(tier)
    tier_has_fast = max_priority > 0

    out = {}
    for term, prices in (thresholds_in or {}).items():
        prices = prices or {}
        if 'interval' in prices:
            out[term] = _sanitize_term_interval(prices.get('interval'), tier)
        else:
            # A client still sending only the old boolean. Map it, so a
            # half-deployed frontend keeps working instead of silently resetting
            # every term to the default.
            out[term] = (fastest_rate
                         if (tier_has_fast and bool(prices.get('priority')))
                         else DEFAULT_TERM_INTERVAL_MINUTES)

    demoted = 0
    if tier_has_fast:
        wants_fast = sorted(t for t, v in out.items() if v <= fastest_rate)
        if len(wants_fast) > max_priority:
            already = [t for t in wants_fast if prev_interval.get(t) == fastest_rate]
            newly = [t for t in wants_fast if t not in already]
            granted = set((already + newly)[:max_priority])
            for t in wants_fast:
                if t not in granted:
                    out[t] = DEFAULT_TERM_INTERVAL_MINUTES
                    demoted += 1
    return out, demoted


def _max_priority_terms_for_tier(tier):
    return PLAN_MAX_PRIORITY_TERMS.get(
        (tier or '').strip().lower(), DEFAULT_MAX_PRIORITY_TERMS
    )


def _standard_floor_for_tier(tier):
    """
    Floor for a NON-priority term.

    Tiers with no priority feature fall back to their normal floor, so nothing
    changes for them — a Basic user's terms are all 'standard' but must not
    silently slow to 15 minutes.
    """
    t = (tier or '').strip().lower()
    return PLAN_STANDARD_FLOOR_MINUTES.get(t, _interval_floor_for_tier(t))


def _interval_floor_for_tier(tier):
    return PLAN_INTERVAL_FLOOR_MINUTES.get(
        (tier or '').strip().lower(), DEFAULT_INTERVAL_FLOOR_MINUTES
    )


def _effective_check_interval_minutes(us):
    """Clamp the user's chosen interval up to their plan's floor."""
    if not us:
        return DEFAULT_INTERVAL_FLOOR_MINUTES
    try:
        stored = int(us.get('check_interval_minutes') or DEFAULT_INTERVAL_FLOOR_MINUTES)
    except (TypeError, ValueError):
        stored = DEFAULT_INTERVAL_FLOOR_MINUTES
    return max(stored, _interval_floor_for_tier(_effective_plan_tier(us)))


def _plan_display_name(tier):
    t = (tier or 'inactive').lower()
    if t == 'basic':
        return 'Basic Scanner'
    if t == 'pro':
        return 'Pro Scanner'
    return None


# Email categories a recipient can opt out of individually. Transactional mail
# (receipts, password resets, billing failures) is deliberately NOT here: it is
# exempt from unsubscribe rules and must keep sending, or users miss things like
# a failed payment that costs them their account.
EMAIL_CATEGORIES = {
    'listing_alerts': True,    # the new-match digest — the core product
    'product_updates': True,   # new features, changed behaviour
    'marketing': True,         # tips, offers, promotions
}


def _normalize_notification_channels(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}
    out = {
        'email': bool(raw.get('email', True)),
        'sms': bool(raw.get('sms', False)),
        'push': bool(raw.get('push', False)),
    }
    for key, default in EMAIL_CATEGORIES.items():
        out[key] = bool(raw.get(key, default))
    return out


def _sanitize_contact_phone(raw):
    """Return None for cleared field; digits-only or +E.164-ish string; raises ValueError if invalid."""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    digits = re.sub(r'\D', '', s)
    if len(digits) < 10:
        raise ValueError('Phone number must include at least 10 digits')
    if s.startswith('+'):
        return '+' + digits[:15]
    return digits[:15]


def _billing_config_response():
    def _f(key, default):
        try:
            return float(os.getenv(key, str(default)))
        except ValueError:
            return float(default)

    prebeta = os.getenv('PREBETA_ACTIVE', '').lower() in ('1', 'true', 'yes')
    return {
        'prebeta_active': prebeta,
        'price_basic_standard': _f('DISPLAY_PRICE_BASIC_STANDARD', 9.99),
        'price_pro_standard': _f('DISPLAY_PRICE_PRO_STANDARD', 19.99),
        'price_basic_prebeta': _f('DISPLAY_PRICE_BASIC_PREBETA', 4.99),
        'price_pro_prebeta': _f('DISPLAY_PRICE_PRO_PREBETA', 9.99),
        # Free-trial length shown on the plan cards; 0 = no trial offered.
        'trial_days': trial_guard.TRIAL_DAYS if trial_guard is not None else 0,
    }


def _upsert_pro_subscription(cursor, user_id, customer_id, sub_id, period_end, cancel_at_end, plan_tier='basic'):
    """
    Upsert subscription after Checkout or webhook.
    plan_tier: basic | pro — controls AI image access and search-term limits.
    """
    platforms = json.dumps({"craigslist": True, "offerup": True, "mercari": True, "facebook": False})
    plan_tier = (plan_tier or 'basic').lower()
    if plan_tier not in ('basic', 'pro'):
        # Fail closed, as _stripe_price_to_tier does: never guess the dearer plan.
        plan_tier = 'basic'
    is_pro = plan_tier == 'pro'
    # Image filtering is unlocked for Pro but defaults OFF — the user opts in from
    # the dashboard. A new Pro subscriber therefore starts with it off, and the
    # ON CONFLICT path below deliberately does NOT touch ai_enabled, so a renewal
    # or re-subscribe never overrides a choice the user already made.
    ai_on = False
    cursor.execute(
        """
        INSERT INTO user_settings (
            user_id, zip_code, search_radius, platforms, ai_enabled,
            check_interval_minutes, ai_strictness,
            is_pro, subscription_status, plan_tier,
            stripe_customer_id, stripe_subscription_id,
            subscription_current_period_end, subscription_cancel_at_period_end
        )
        VALUES (
            %s, '95212', 25, %s::jsonb, %s, 10, 'balanced',
            %s, 'active', %s, %s, %s, %s, %s
        )
        ON CONFLICT (user_id) DO UPDATE SET
            is_pro = EXCLUDED.is_pro,
            subscription_status = 'active',
            plan_tier = EXCLUDED.plan_tier,
            stripe_customer_id = EXCLUDED.stripe_customer_id,
            stripe_subscription_id = EXCLUDED.stripe_subscription_id,
            subscription_current_period_end = EXCLUDED.subscription_current_period_end,
            subscription_cancel_at_period_end = EXCLUDED.subscription_cancel_at_period_end
        """,
        (user_id, platforms, ai_on, is_pro, plan_tier, customer_id, sub_id, period_end, cancel_at_end),
    )

_ALLOWED_PLATFORMS = frozenset(('craigslist', 'offerup', 'mercari', 'facebook'))


def _parse_platform_filters(req):
    """Single `platform` or comma-separated `platforms` → normalized list (empty = no filter)."""
    multi = (req.args.get('platforms') or '').strip().lower()
    single = (req.args.get('platform') or '').strip().lower()
    raw = multi or single
    if not raw:
        return []
    out = [p for p in re.split(r'[\s,]+', raw) if p]
    bad = [p for p in out if p not in _ALLOWED_PLATFORMS]
    if bad:
        raise ValueError(f"invalid platform: {bad}")
    return out


def _user_settings_buyer_prefs(us):
    if not us:
        return True, True
    return bool(us.get('buyer_include_local', True)), bool(us.get('buyer_include_shipping', True))


def _coerce_buyer_prefs_from_post(data, prev_row):
    pl, ps = _user_settings_buyer_prefs(prev_row)
    if 'buyer_include_local' in data:
        pl = bool(data.get('buyer_include_local'))
    if 'buyer_include_shipping' in data:
        ps = bool(data.get('buyer_include_shipping'))
    if not pl and not ps:
        raise ValueError('Select at least one: local or shipping.')
    return pl, ps


# Wildcard origin + supports_credentials=True is invalid per CORS; browsers drop Allow-Origin on preflight.
# List explicit origins (comma-separated in CORS_ORIGINS on Render) or default to Vercel + local dev.
_default_origins = (
    "https://pixelflipdashboard.vercel.app,"
    "http://localhost:3000,http://127.0.0.1:3000,"
    "http://localhost:3001,http://127.0.0.1:3001,"
    "http://localhost:3002,http://127.0.0.1:3002"
)
_cors_origins = [
    "https://pixelflip.app",           # Landing Page
    "https://dashboard.pixelflip.app", # The New Dashboard Subdomain
    "https://api.pixelflip.app",       # The API itself
    "http://localhost:3000",           # Local Dev (React default)
    "http://localhost:3001",           # Local Dev (Your current port)
    "http://127.0.0.1:3001",           # Local Dev (Alternative)
    # Private LAN origins, so the dashboard can be opened on a phone during
    # development (http://192.168.x.x:3000). Without these the browser blocks
    # every API response and the app hangs on "verifying clearance".
    # Safe to leave enabled: auth is a bearer token, not a cookie, and
    # supports_credentials is False — CORS is not the security boundary here.
    # These addresses are unroutable from the public internet anyway.
    re.compile(r"^http://192\.168\.\d{1,3}\.\d{1,3}:\d+$"),
    re.compile(r"^http://10\.\d{1,3}\.\d{1,3}\.\d{1,3}:\d+$"),
    re.compile(r"^http://172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}:\d+$"),
]
for _o in (os.getenv("CORS_ORIGINS") or "").split(","):
    _o = _o.strip()
    if _o and _o not in _cors_origins:
        _cors_origins.append(_o)

CORS(
    app,
    resources={r"/*": {"origins": _cors_origins}},
    allow_headers=["Content-Type", "Authorization"],
    methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    supports_credentials=False,
)

# ==========================================
# DATABASE & AUTH SETUP
# ==========================================
DATABASE_URL = os.getenv('DATABASE_URL')
SUPABASE_URL = os.getenv('SUPABASE_URL')
SUPABASE_ANON_KEY = os.getenv('SUPABASE_ANON_KEY')
SUPABASE_SERVICE_ROLE_KEY = os.getenv('SUPABASE_SERVICE_ROLE_KEY')

def get_db_connection():
    try:
        # Pooled: /api/status is polled every 2s per open dashboard, and a fresh
        # TLS handshake per poll both wasted ~287ms and burned a pooler slot.
        # The returned object proxies a real connection; .close() hands it back.
        from db_pool import get_pooled_connection
        conn = get_pooled_connection()
        from db_schema import schema_ensure_enabled
        if not schema_ensure_enabled():
            return conn          # SCHEMA_ENSURE=0: tests never migrate a real database
        try:
            from db_schema import (
                ensure_buyer_delivery_columns,
                ensure_push_subscription_column,
                ensure_per_term_exclusion_columns,
                ensure_tour_column,
                ensure_listing_uniqueness_per_user,
                ensure_priority_term_columns,
                ensure_term_interval_column,
                ensure_scraper_state_table,
                ensure_term_include_table,
                ensure_scan_description_column,
                ensure_scrape_lease_column,
                ensure_alerted_listings_table,
                ensure_trial_tracking,
            )
            ensure_buyer_delivery_columns(conn)
            ensure_push_subscription_column(conn)
            ensure_per_term_exclusion_columns(conn)
            ensure_tour_column(conn)
            ensure_listing_uniqueness_per_user(conn)
            ensure_priority_term_columns(conn)
            ensure_term_interval_column(conn)
            ensure_scraper_state_table(conn)
            ensure_term_include_table(conn)
            ensure_scan_description_column(conn)
            ensure_scrape_lease_column(conn)
            ensure_alerted_listings_table(conn)
            ensure_trial_tracking(conn)
        except Exception as schema_err:
            print(f"Schema ensure warning: {schema_err}", flush=True)
        return conn
    except Exception as e:
        print(f"Database connection error: {e}", flush=True)
        return None



# Verified-token cache.
#
# require_auth asked Supabase to verify on EVERY request, and /api/status polls
# every 2 seconds per open dashboard — 30 auth round-trips a minute per user
# before any real work happens. Each adds its own latency to the request and
# counts against Supabase's auth rate limits, so N friends with the dashboard
# open is N x 30/min spent purely re-answering the same question.
#
# The cost is that a signed-out token keeps working for up to the TTL. A minute
# is the usual trade and is far shorter than the token's own lifetime.
#
# The proper fix is verifying the JWT locally with SUPABASE_JWT_SECRET, which
# needs no network at all — deliberately not done here because it means adding a
# JWT library and getting algorithm/audience checks right, which is a bigger
# change than this problem warrants today.
_AUTH_CACHE = {}
_AUTH_CACHE_LOCK = threading.Lock()


def _auth_cache_ttl():
    try:
        return max(0, int(os.getenv('AUTH_CACHE_TTL_SEC', '60')))
    except ValueError:
        return 60


def _auth_cache_key(token):
    """Hashed, so a memory dump or log of this dict is not a pile of credentials."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _auth_cache_get(token):
    if _auth_cache_ttl() <= 0:
        return None
    key = _auth_cache_key(token)
    now = time.time()
    with _AUTH_CACHE_LOCK:
        hit = _AUTH_CACHE.get(key)
        if hit and hit[1] > now:
            return hit[0]
        if hit:
            _AUTH_CACHE.pop(key, None)
    return None


def _auth_cache_put(token, user_id):
    ttl = _auth_cache_ttl()
    if ttl <= 0:
        return
    now = time.time()
    with _AUTH_CACHE_LOCK:
        # Bounded. An unbounded dict keyed on tokens is a slow memory leak, and
        # anyone can mint new tokens by logging in repeatedly.
        if len(_AUTH_CACHE) >= 500:
            for k, v in list(_AUTH_CACHE.items()):
                if v[1] <= now:
                    _AUTH_CACHE.pop(k, None)
            if len(_AUTH_CACHE) >= 1000:
                _AUTH_CACHE.clear()
        _AUTH_CACHE[_auth_cache_key(token)] = (user_id, now + ttl)


def _invalidate_auth_cache(token):
    with _AUTH_CACHE_LOCK:
        _AUTH_CACHE.pop(_auth_cache_key(token), None)


def require_auth(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        # Allow browser preflight checks to pass without a token
        if request.method == 'OPTIONS':
            return '', 200

        auth_header = request.headers.get('Authorization')
        if not auth_header or not auth_header.startswith('Bearer '):
            return jsonify({"error": "Missing token"}), 401

        # split(" ")[1] raised IndexError on a bare "Bearer", which the handler
        # below turned into a 500. A malformed header is a 401.
        token = auth_header.split(" ", 1)[1].strip()
        if not token:
            return jsonify({"error": "Missing token"}), 401

        cached_user = _auth_cache_get(token)
        if cached_user:
            return f(cached_user, *args, **kwargs)

        try:
            # Ask Supabase directly if the token is valid
            verify_url = f"{SUPABASE_URL}/auth/v1/user"
            response = requests.get(
                verify_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "apikey": SUPABASE_ANON_KEY
                },
                # Without this a hung Supabase connection pins the request
                # forever. Flask's threaded server has a finite worker pool, so
                # enough of them takes the whole API down — including /health,
                # which is what a monitor would be watching.
                timeout=float(os.getenv('AUTH_VERIFY_TIMEOUT_SEC', '10')),
            )

            if response.status_code != 200:
                print(f"🔒 Supabase Auth Rejected: {response.text}", flush=True)
                return jsonify({"error": "Invalid or expired token"}), 401

            user_data = response.json()
            user_id = user_data.get('id')

            if not user_id:
                return jsonify({"error": "User ID not found in token"}), 401

            _auth_cache_put(token, user_id)

        except requests.RequestException as e:
            # Supabase unreachable is OUR problem, not a bad token. Returning
            # 401 here would sign every user out on a network blip, because the
            # dashboard treats 401 as "session expired".
            print(f"🔒 Auth verification unreachable: {type(e).__name__}: {e}", flush=True)
            return jsonify({"error": "Auth service unavailable, retrying"}), 503
        except Exception as e:
            # Do not echo the exception to the client; it can carry internals.
            print(f"🔒 Auth Server Error: {type(e).__name__}: {e}", flush=True)
            return jsonify({"error": "Server auth error"}), 500

        return f(user_id, *args, **kwargs)

    return decorated


# ==========================================
# IN-MEMORY LOG BUFFER (User-Specific)
# ==========================================
# Looks like: { "user_id_123": [{"ts": 1712345678.9, "time": "…", "message": "…", "type": "info"}] }
user_logs = {}


try:
    # 50 was far too small: one scan that matches 30 listings logs a line each,
    # which evicts the platform errors printed earlier in the same scan — the
    # single most useful thing in the console. At ~150 bytes a line, 500 entries
    # is well under a megabyte per active user. /api/status serves this
    # incrementally (see `since`), so a bigger buffer costs no extra bandwidth.
    MAX_USER_LOGS = max(50, int(os.getenv('MAX_USER_LOGS', '500')))
except ValueError:
    MAX_USER_LOGS = 500


def add_log(user_id, message, log_type="info"):
    """
    Record a console line for this user.

    Writes go to the scrape_logs table, not a process dict, so the API can serve
    logs produced by a scraper running in a DIFFERENT process. That is what
    makes the worker/API split possible — and it also removes the failure mode
    where two backend processes each kept their own buffer and the dashboard
    read whichever one happened to win the port.

    Batched by scrape_logs, so this stays cheap despite being per-line.
    """
    import scrape_logs
    scrape_logs.add_log(user_id, message, log_type)


def cleanup_old_listings():
    """Delete old listings on a loop to keep DB size bounded."""
    while True:
        conn = None
        cursor = None
        try:
            conn = get_db_connection()
            if conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM listings WHERE created_at < NOW() - INTERVAL '7 days'")
                deleted = cursor.rowcount
                conn.commit()
                if deleted > 0:
                    print(f"🧹 Cleanup removed {deleted} old listings", flush=True)
                # The persistent alert-dedup log outlives the 7-day listings purge
                # on purpose (so a still-live listing is not re-alerted), but needs
                # its own, longer bound — default 60 days, past Facebook's 45-day
                # max. Its own try/commit so a failure here cannot undo the purge
                # above or the log purge below.
                try:
                    try:
                        retention = int(os.getenv('ALERTED_RETENTION_DAYS', '60'))
                    except ValueError:
                        retention = 60
                    cursor.execute(
                        "DELETE FROM alerted_listings "
                        "WHERE first_alerted_at < NOW() - (%s * INTERVAL '1 day')",
                        (retention,),
                    )
                    a_deleted = cursor.rowcount
                    conn.commit()
                    if a_deleted > 0:
                        print(f"🧹 Cleanup removed {a_deleted} old alert records", flush=True)
                except Exception as alert_err:
                    conn.rollback()
                    print(f"alerted_listings purge warning: {alert_err}", flush=True)
                # Console lines are now rows, so they need retention too or the
                # table grows without bound.
                try:
                    import scrape_logs
                    purged = scrape_logs.purge_old()
                    if purged:
                        print(f"🧹 Cleanup removed {purged} old log lines", flush=True)
                except Exception as log_err:
                    print(f"log purge warning: {log_err}", flush=True)
        except Exception as e:
            print(f"cleanup_old_listings error: {e}", flush=True)
        finally:
            if cursor:
                cursor.close()
            if conn:
                conn.close()
        # Run every 6 hours
        time.sleep(6 * 60 * 60)


# ==========================================
# BACKGROUND SCRAPER STATUS
# ==========================================
scraper_status = {
    'running': False,
    'error': None,
}


def start_background_scraper():
    global scraper_status
    try:
        print("🚀 Starting multi-user scraper...", flush=True)
        from scraper_multi_user import main as run_scraper
        scraper_status['running'] = True

        # THE BRIDGE: This specific wrapper ensures the logs
        # go into the user_logs dictionary that get_status() reads from.
        def log_bridge(user_id, message, log_type="info"):
            add_log(user_id, message, log_type)

        # Pass the bridge and health callback into the scraper
        run_scraper(log_callback=log_bridge, health_callback=set_health_scraper_cycle)

    except Exception as e:
        scraper_status['running'] = False
        scraper_status['error'] = str(e)
        print(f"❌ Scraper error: {e}", flush=True)

_scraper_thread = None
_scraper_thread_started = False
_cleanup_thread = None
_cleanup_thread_started = False
_threads_lock = threading.Lock()

# The pid that imported this module. Under gunicorn --preload that is the MASTER
# and requests are served by a forked worker with another pid; /health reports
# the comparison so a preloaded deploy is visible instead of silent.
_IMPORT_PID = os.getpid()

# gunicorn imports the app itself, so its package is loaded in the master and in
# every worker. Nothing else in this project imports it (and it cannot even be
# imported on Windows), so this is a reliable "am I being served by gunicorn".
_UNDER_GUNICORN = 'gunicorn' in sys.modules
_deferred_threads_checked = False


def _env_flag_true(name):
    return (os.getenv(name, '') or '').strip().lower() in ('1', 'true', 'yes', 'on')


def _start_scraper_thread():
    """Start the scrape loop in THIS process (caller holds _threads_lock)."""
    global _scraper_thread, _scraper_thread_started
    _scraper_thread = threading.Thread(target=start_background_scraper, daemon=True,
                                       name='scraper-loop')
    _scraper_thread.start()
    _scraper_thread_started = True


def ensure_scraper_thread_started():
    """
    Start the background scraper loop if ENABLE_SCRAPER_THREAD=1.

    That flag is the switch for gunicorn, where __main__ never runs; `python
    app.py` has its own switch in __main__. Idempotent and thread-safe.
    """
    with _threads_lock:
        if _scraper_thread_started:
            return
        if os.getenv("ENABLE_SCRAPER_THREAD", "0") != "1":
            return
        _start_scraper_thread()


def ensure_cleanup_thread_started():
    global _cleanup_thread, _cleanup_thread_started
    with _threads_lock:
        if _cleanup_thread_started:
            return
        if os.getenv("ENABLE_CLEANUP_THREAD", "1") != "1":
            return
        _cleanup_thread = threading.Thread(target=cleanup_old_listings, daemon=True,
                                           name='listings-cleanup')
        _cleanup_thread.start()
        _cleanup_thread_started = True


def _start_background_work():
    ensure_scraper_thread_started()
    ensure_cleanup_thread_started()
    if boot_check is not None:
        try:
            boot_check.start()
        except Exception as e:
            print(f"[boot] self-check failed to start: {e}", flush=True)


if _UNDER_GUNICORN:
    # NOT at import. Render sets GUNICORN_CMD_ARGS="--preload ..." on every
    # Python service by default, and gunicorn applies that env var even when
    # the start command never says --preload (a command-line flag can add
    # preload but not remove it; verified in gunicorn 23.0.0's load_config).
    # Preloaded, this import runs in the MASTER: threads started here would
    # scan from the master, invisible to the worker that serves /api/status,
    # and would open pooled DB connections that the forked worker inherits.
    # The first request — Render's own health check, seconds after boot — is
    # always handled by a worker, preloaded or not, so start them there.
    print(f"[boot] gunicorn detected (pid {_IMPORT_PID}): background threads start "
          f"on the first request, inside the worker.", flush=True)
else:
    _start_background_work()


@app.before_request
def _start_deferred_background_work():
    global _deferred_threads_checked
    if not _UNDER_GUNICORN or _deferred_threads_checked:
        return None
    _deferred_threads_checked = True
    _start_background_work()
    if os.getpid() != _IMPORT_PID:
        print(f"[boot] WARNING gunicorn preload is ON (imported in pid {_IMPORT_PID}, serving "
              f"from pid {os.getpid()}). Threads were started in the worker, so scanning is "
              f"fine, but preload doubles memory — set GUNICORN_CMD_ARGS without --preload.",
              flush=True)
    return None


# ==========================================
# API ENDPOINTS
# ==========================================
@app.route('/')
def root_status():
    return jsonify({"status": "running", "scraper_active": scraper_status['running']})


def _detect_local_browser_binary():
    windows_candidates = [
        os.path.join(os.getenv("PROGRAMFILES", r"C:\Program Files"), r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.getenv("LOCALAPPDATA", r"C:\Users\Default\AppData\Local"), r"Google\Chrome\Application\chrome.exe"),
        os.path.join(os.getenv("PROGRAMFILES", r"C:\Program Files"), r"Microsoft\Edge\Application\msedge.exe"),
    ]
    linux_candidates = [
        '/usr/bin/google-chrome',
        '/usr/bin/google-chrome-stable',
        '/usr/bin/chromium',
        '/usr/bin/chromium-browser',
        '/opt/google/chrome/chrome',
    ]
    for p in [*windows_candidates, *linux_candidates]:
        if os.path.exists(p):
            return p
    return (
        shutil.which("google-chrome")
        or shutil.which("chrome")
        or shutil.which("chromium")
        or shutil.which("msedge")
    )


@app.route('/api/scraper-health', methods=['GET', 'OPTIONS'])
@app.route('/scraper-health', methods=['GET', 'OPTIONS'])
@require_auth
def scraper_health(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    return jsonify({
        "ok": True,
        "scraper_running": bool(scraper_status.get('running')),
        "scraper_error": scraper_status.get('error'),
        "scraper_thread_started": bool(_scraper_thread_started),
        "cleanup_thread_started": bool(_cleanup_thread_started),
        "scrape_provider": "playwright",
        "timestamp": int(time.time()),
    })


@app.route('/api/status', methods=['GET', 'OPTIONS'])
@app.route('/api/status/', methods=['GET', 'OPTIONS'])
@app.route('/status', methods=['GET', 'OPTIONS'])
@app.route('/status/', methods=['GET', 'OPTIONS'])
@require_auth
def get_status(user_id):
    if request.method == 'OPTIONS':
        return '', 200

    allowed, retry_after = _status_limiter.allow(user_id)
    if not allowed:
        return _rate_limited_response(retry_after)

    conn = get_db_connection()
    if not conn: return jsonify({"error": "DB error"}), 500

    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute("SELECT * FROM user_settings WHERE user_id = %s", (user_id,))
        us = cursor.fetchone()

        if not us:
            return jsonify({
                "running": False,
                "subscription_status": "inactive",
                "next_check_timestamp": 0,
                "listings_count": 0,
                "scraping_in_progress": False,
                "recent_activity": []
            })

        # 1. Permission & State (Basic tier is is_pro=False but subscription_status may still be 'active')
        is_pro = bool(us.get('is_pro'))
        ss_raw = (us.get('subscription_status') or '').strip().lower()
        subscription_entitled = ss_raw in ('active', 'trialing') or is_pro
        is_running = us.get('is_active', False)

        # 2. Timer Logic (Always active)
        interval_min = _effective_check_interval_minutes(us)
        interval_secs = int(interval_min) * 60

        last_raw = us.get('last_scraped_at')
        last_scraped = _epoch_from_last_scraped(last_raw)

        # Calculate when the next check SHOULD be (countdown starts after last scrape *finished*)
        next_check_timestamp = last_scraped + interval_secs

        # Every term carries its own cadence now, so a single user-level
        # countdown would tick to zero and then sit there while nothing
        # happened. The scan the user is waiting for is the SOONEST term, so the
        # countdown targets that — and `next_check_terms` says how many terms
        # that scan will actually cover, which is what makes one timer honest
        # instead of ambiguous. This runs for every tier, not just the ones with
        # a fast tier, because mixed cadences are now the normal case.
        next_check_terms = None
        next_check_scope = None
        try:
            due_at = _term_due_map(conn, user_id, _effective_plan_tier(us))
            if due_at:
                soonest = min(due_at.values())
                next_check_timestamp = soonest
                # Terms due within the coalescing window ride along in the same
                # scan. Imported rather than re-guessed: this used to assume a
                # 5-second window while the scheduler used none, so the UI
                # promised groupings that never happened.
                next_check_terms = sum(1 for r in due_at.values()
                                       if r <= soonest + coalesce_window_sec())
                next_check_scope = ('all terms'
                                    if next_check_terms >= len(due_at)
                                    else f'{next_check_terms} of {len(due_at)} terms')
        except Exception as e:
            # A countdown is not worth failing /api/status over.
            print(f"[status] per-term countdown failed for {user_id[:8]}: {e}", flush=True)

        current_now = time.time()
        scraping_in_progress = is_user_scraping(user_id)

        # While a scrape is running, do not advance the countdown target — the UI pauses until the run completes.
        if scraping_in_progress:
            next_check_timestamp_out = None
        else:
            next_check_timestamp_out = next_check_timestamp
            # If we are overdue, keep showing "SCANNING..." until a run finishes and stamps last_scraped_at.
            # This avoids countdown flicker (e.g., 0:01 -> SCANNING) during long/active cycles.
            if current_now > next_check_timestamp_out:
                next_check_timestamp_out = None

        # 3. Stats
        cursor.execute("SELECT COUNT(*) AS c FROM listings WHERE user_id = %s", (user_id,))
        listings_count = cursor.fetchone()['c']

        # Console log delivery. This endpoint is polled every 2s, so shipping the
        # whole buffer each time would waste real bandwidth now that it holds
        # hundreds of lines. A client that passes `since` (the newest ts it
        # already has) gets only what is new; omitting it returns a full
        # snapshot, which is what a fresh page load wants.
        import scrape_logs
        activity_partial = False
        since_ts = None
        since_raw = request.args.get('since')
        if since_raw:
            try:
                since_ts = float(since_raw)
                activity_partial = True
            except (TypeError, ValueError):
                since_ts = None  # malformed cursor: fall back to a full snapshot
        activity = scrape_logs.get_logs(user_id, since_ts=since_ts, limit=MAX_USER_LOGS)

        return jsonify({
            "status": "running" if is_running else "stopped",
            "running": is_running,
            "subscription_status": "active" if subscription_entitled else "inactive",
            "listings_count": listings_count,
            "last_scrape_duration_ms": us.get('last_scrape_duration_ms') or 0,
            "items_scanned_today": 0,
            "matches_found_today": 0,
            "next_check_timestamp": next_check_timestamp_out,
            # What the next scan will cover, so one timer can say "3 priority"
            # vs "all terms" instead of leaving the user guessing. None for tiers
            # without priority terms, where every scan covers everything.
            "next_check_terms": next_check_terms,
            "next_check_scope": next_check_scope,
            "scraping_in_progress": scraping_in_progress,
            "recent_activity": activity,
            # True when `activity` is a delta the client should APPEND. False
            # means it is a full snapshot to replace with.
            "activity_partial": activity_partial,
        })
    finally:
        cursor.close()
        conn.close()


@app.route('/api/settings', methods=['GET', 'POST', 'OPTIONS'])
@app.route('/api/settings/', methods=['GET', 'POST', 'OPTIONS'])
@app.route('/settings', methods=['GET', 'POST', 'OPTIONS'])
@app.route('/settings/', methods=['GET', 'POST', 'OPTIONS'])
@require_auth
def handle_settings(user_id):
    """Fetch or update settings directly from Supabase PostgreSQL"""
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database connection failed"}), 500

    cursor = conn.cursor(cursor_factory=RealDictCursor)

    try:
        if request.method == 'GET':
            cursor.execute("SELECT * FROM user_settings WHERE user_id = %s;", (user_id,))
            us = cursor.fetchone()

            # NULL min/max means "any price" — an unset bound, not zero. Keep it
            # as None all the way to the client so the input renders empty.
            cursor.execute("SELECT search_term, max_price, min_price, is_priority, "
                           "interval_minutes "
                           "FROM user_search_terms WHERE user_id = %s;",
                           (user_id,))
            terms = {}
            for row in cursor.fetchall():
                every = (int(row['interval_minutes'])
                         if row.get('interval_minutes') is not None
                         else DEFAULT_TERM_INTERVAL_MINUTES)
                terms[row['search_term']] = {
                    'max': float(row['max_price']) if row['max_price'] is not None else None,
                    'min': float(row['min_price']) if row['min_price'] is not None else None,
                    'exclusions': [],
                    # OR'd positive filter. Empty means "no filter".
                    'includes': [],
                    'interval': every,
                    # Derived from the interval rather than read from the column,
                    # so a frontend still on the boolean renders correctly
                    # against the new backend.
                    'priority': every == 5,
                }

            # Exclusions are per search term. Rows with a NULL search_term are
            # pre-migration leftovers and are ignored (and cleared on next save).
            cursor.execute(
                "SELECT keyword, search_term FROM user_exclusions "
                "WHERE user_id = %s AND search_term IS NOT NULL;", (user_id,)
            )
            exclusions = []
            for row in cursor.fetchall():
                term = row.get('search_term')
                if term in terms:
                    terms[term]['exclusions'].append(row['keyword'])

            # Include keywords (migration 014). Tolerated missing so a partially
            # migrated database still serves settings instead of 500-ing.
            try:
                cursor.execute(
                    "SELECT keyword, search_term FROM user_includes "
                    "WHERE user_id = %s AND search_term IS NOT NULL;", (user_id,)
                )
                for row in cursor.fetchall():
                    term = row.get('search_term')
                    if term in terms:
                        terms[term]['includes'].append(row['keyword'])
            except Exception as e:
                conn.rollback()
                print(f"[settings] include keywords unavailable: {e}", flush=True)

            if not us:
                return jsonify({
                    "platforms": {"craigslist": True, "offerup": True, "mercari": True, "facebook": False},
                    "zip_code": "95212",
                    "distance": 25,
                    "check_interval": 10,
                    "thresholds": terms,
                    "excluded_keywords": exclusions,
                    "ai_detection": False,
                    "strictness": 3,
                    "subscription_status": "inactive",
                    "is_pro": False,
                    "plan_tier": "inactive",
                    "plan_name": None,
                    "max_search_terms": _plan_limits('inactive')['max_search_terms'],
                    "max_priority_terms": _plan_limits('inactive')['max_priority_terms'],
                    # Served rather than duplicated client-side: the option table
                    # lived in three files and drifting one silently broke the
                    # others. The frontend keeps a fallback for an offline load.
                    "term_interval_options": _term_interval_options_for_tier('inactive'),
                    "fastest_term_interval": _interval_floor_for_tier('inactive'),
                    "default_term_interval": DEFAULT_TERM_INTERVAL_MINUTES,
                    "ai_image_allowed": False,
                    "scan_description": False,
                    "description_scan_allowed": False,
                    "subscription_current_period_end": None,
                    "subscription_cancel_at_period_end": False,
                    "notifications": _normalize_notification_channels(None),
                    "contact_phone": "",
                    "buyer_include_local": True,
                    "buyer_include_shipping": True,
                    "billing": _billing_config_response(),
                    "trial_available": trial_guard is not None and trial_guard.account_eligible(None),
                    "subscription_trial_end": None,
                })

            strict_map = {'lenient': 1, 'balanced': 2, 'strict': 3}
            is_pro = bool(us.get('is_pro'))
            sub_display = 'active' if is_pro else (us.get('subscription_status') or 'inactive')
            if is_pro:
                sub_display = 'active'
            pt = _effective_plan_tier(us)
            limits = _effective_limits(us)
            ai_allowed = limits['ai_image_allowed']
            ai_show = bool(us.get('ai_enabled')) and ai_allowed
            return jsonify({
                "platforms": us['platforms'] if us['platforms'] else {"craigslist": True, "offerup": True,
                                                                      "mercari": True, "facebook": False},
                "zip_code": us['zip_code'],
                "distance": us['search_radius'],
                "check_interval": us['check_interval_minutes'],
                "thresholds": terms,
                "excluded_keywords": exclusions,
                "ai_detection": ai_show,
                "strictness": strict_map.get(us['ai_strictness'], 2),
                "subscription_status": sub_display,
                "is_pro": is_pro,
                "plan_tier": pt,
                "plan_name": _plan_display_name(pt),
                "max_search_terms": limits['max_search_terms'],
                "max_priority_terms": limits['max_priority_terms'],
                # Served rather than duplicated client-side: the option table
                # lived in three files and drifting one silently broke the
                # others. The frontend keeps a fallback for an offline load.
                "term_interval_options": _term_interval_options_for_tier(pt),
                "fastest_term_interval": _interval_floor_for_tier(pt),
                "default_term_interval": DEFAULT_TERM_INTERVAL_MINUTES,
                "ai_image_allowed": ai_allowed,
                # Reported as OFF for a tier that cannot use it, whatever the
                # column says, so a downgraded account does not show a feature
                # enabled that the scraper is ignoring.
                "scan_description": bool(us.get('scan_description')) and limits['description_scan_allowed'],
                "description_scan_allowed": limits['description_scan_allowed'],
                "subscription_current_period_end": us.get('subscription_current_period_end'),
                "subscription_cancel_at_period_end": bool(us.get('subscription_cancel_at_period_end')),
                "notifications": _normalize_notification_channels(us.get('notification_channels')),
                "contact_phone": str(us.get('contact_phone') or ''),
                "buyer_include_local": _user_settings_buyer_prefs(us)[0],
                "buyer_include_shipping": _user_settings_buyer_prefs(us)[1],
                "billing": _billing_config_response(),
                # Account-level only: the email / IP / device checks run at
                # checkout, and card / address after it (trial_guard).
                "trial_available": trial_guard is not None and trial_guard.account_eligible(us),
                "subscription_trial_end": us.get('subscription_trial_end'),
            })

        elif request.method == 'POST':
            data = request.json
            cursor.execute("SELECT * FROM user_settings WHERE user_id = %s;", (user_id,))
            us_row = cursor.fetchone()
            limits = _effective_limits(us_row)
            thresholds_in = data.get('thresholds') or {}
            if len(thresholds_in) > limits['max_search_terms']:
                return jsonify({
                    "error": f"Your plan allows up to {limits['max_search_terms']} search terms.",
                }), 400

            strict_map = {1: 'lenient', 2: 'balanced', 3: 'strict'}
            strict_text = strict_map.get(data.get('strictness', 2), 'balanced')

            want_ai = bool(data.get('ai_detection', False))
            if not limits['ai_image_allowed']:
                want_ai = False

            # Description scanning is Pro-only and clamped HERE, the same shape
            # as ai_detection above: the UI disables the control, but a crafted
            # POST must not be able to buy a Basic account an extra HTTP fetch
            # per listing on three marketplaces.
            want_desc = bool(data.get('scan_description', False))
            if not limits.get('description_scan_allowed'):
                want_desc = False

            prev_nc = None
            prev_phone = None
            if us_row:
                prev_nc = us_row.get('notification_channels')
                prev_phone = us_row.get('contact_phone')
            if 'notifications' in data:
                nc_json = _normalize_notification_channels(data.get('notifications'))
            else:
                nc_json = _normalize_notification_channels(prev_nc)
            try:
                if 'contact_phone' in data:
                    phone = _sanitize_contact_phone(data.get('contact_phone'))
                else:
                    phone = prev_phone
            except ValueError as e:
                return jsonify({"error": str(e)}), 400

            plat = dict(data.get('platforms') or {})
            tier_eff = _effective_plan_tier(us_row) if us_row else 'inactive'
            if tier_eff != 'pro':
                plat['facebook'] = False
            try:
                check_iv = int(data.get('check_interval', DEFAULT_INTERVAL_FLOOR_MINUTES))
            except (TypeError, ValueError):
                check_iv = DEFAULT_INTERVAL_FLOOR_MINUTES
            # Enforce the plan floor server-side: the dropdown already limits the
            # options, but the API must not trust the client to respect them.
            check_iv = max(check_iv, _interval_floor_for_tier(tier_eff))

            try:
                bl_buy, bs_buy = _coerce_buyer_prefs_from_post(data, us_row)
            except ValueError as e:
                return jsonify({"error": str(e)}), 400

            # UPSERT Core Settings (buyer prefs require migration 006)
            cursor.execute("""
                INSERT INTO user_settings (
                    user_id, zip_code, search_radius, platforms, ai_enabled,
                    check_interval_minutes, ai_strictness, notification_channels, contact_phone,
                    buyer_include_local, buyer_include_shipping, scan_description
                )
                VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET
                    zip_code = EXCLUDED.zip_code, search_radius = EXCLUDED.search_radius, platforms = EXCLUDED.platforms,
                    ai_enabled = EXCLUDED.ai_enabled, check_interval_minutes = EXCLUDED.check_interval_minutes, ai_strictness = EXCLUDED.ai_strictness,
                    notification_channels = EXCLUDED.notification_channels, contact_phone = EXCLUDED.contact_phone,
                    buyer_include_local = EXCLUDED.buyer_include_local, buyer_include_shipping = EXCLUDED.buyer_include_shipping,
                    scan_description = EXCLUDED.scan_description;
            """, (
            user_id, data.get('zip_code', '95212'), data.get('distance', 25), json.dumps(plat),
            want_ai, check_iv, strict_text,
            json.dumps(nc_json), phone, bl_buy, bs_buy, want_desc))

            # REPLACE Search Terms
            # POST: Save both max and min to the database
            #
            # The rows are deleted and rewritten, which would also discard each
            # term's last_scraped_at and restart every countdown on any settings
            # save. Capture them first and carry them across for terms that
            # survive — otherwise a user editing a price re-triggers a full scan
            # of all their terms, and an autosaving dashboard makes that
            # constant.
            cursor.execute(
                "SELECT search_term, last_scraped_at, interval_minutes "
                "FROM user_search_terms WHERE user_id = %s;",
                (user_id,),
            )
            prev_scraped = {}
            prev_interval = {}
            for r in cursor.fetchall():
                prev_scraped[r['search_term']] = r['last_scraped_at']
                prev_interval[r['search_term']] = r['interval_minutes']

            cursor.execute("DELETE FROM user_search_terms WHERE user_id = %s;", (user_id,))

            def _price_or_none(v):
                """'' / None / non-numeric all mean 'no bound', stored as NULL."""
                if v is None or v == '':
                    return None
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None

            # Cadence is per term now, and BOTH halves of the rule are enforced
            # HERE rather than in the UI: which rates a term may use, and how
            # many terms may sit at the plan's fastest one. A crafted POST would
            # otherwise buy a Basic account ten 5-minute terms. Going over the
            # cap demotes rather than erroring, so a stale client cannot lock a
            # user out of saving their settings.
            max_priority = max(0, int(limits.get('max_priority_terms', 0)))
            fastest_rate = _interval_floor_for_tier(tier_eff)
            tier_has_fast = max_priority > 0
            requested_interval, demoted = _resolve_term_intervals(
                thresholds_in, tier_eff, max_priority, prev_interval)
            if demoted:
                print(f"[settings] {user_id[:8]} asked for {demoted} term(s) over the "
                      f"{fastest_rate}m cap of {max_priority} — demoted to "
                      f"{DEFAULT_TERM_INTERVAL_MINUTES}m", flush=True)

            # A brand-new term has no last_scraped_at, which makes it due at once:
            # it fires its own scrape seconds after being added and then sits
            # permanently out of phase with everything else, so each term ends up
            # paying its own full browser startup. Give a new term a synthetic
            # stamp that lands it on the user's NEXT group scan instead.
            #
            # A user with no existing terms still scans immediately, which is the
            # right first-run behaviour — there is no group to join yet.
            soonest_due = None
            for t, stamped in prev_scraped.items():
                if stamped is None:
                    continue
                mins = int(prev_interval.get(t) or DEFAULT_TERM_INTERVAL_MINUTES)
                ready = stamped + timedelta(minutes=mins)
                if soonest_due is None or ready < soonest_due:
                    soonest_due = ready

            for term, prices in thresholds_in.items():
                prices = prices or {}
                every = requested_interval[term]
                stamp = prev_scraped.get(term)
                if term not in prev_scraped and soonest_due is not None:
                    # Due exactly when the rest of the group is.
                    stamp = soonest_due - timedelta(minutes=every)
                cursor.execute(
                    "INSERT INTO user_search_terms "
                    "(user_id, search_term, max_price, min_price, is_priority, "
                    "interval_minutes, last_scraped_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s);",
                    (user_id, term, _price_or_none(prices.get('max')),
                     _price_or_none(prices.get('min')),
                     # Derived from the interval, and still written so a rollback
                     # to the boolean-reading scheduler marks the right terms.
                     bool(tier_has_fast and every <= fastest_rate),
                     every, stamp)
                )

            # REPLACE Exclusions — all per-term. The DELETE also clears any
            # pre-migration global rows, so saving settings once cleans them out.
            cursor.execute("DELETE FROM user_exclusions WHERE user_id = %s;", (user_id,))
            for term, prices in thresholds_in.items():
                for keyword in ((prices or {}).get('exclusions') or []):
                    kw = str(keyword).strip()
                    if kw:
                        cursor.execute(
                            "INSERT INTO user_exclusions (user_id, keyword, search_term) VALUES (%s, %s, %s);",
                            (user_id, kw, term),
                        )

            # REPLACE Includes, same shape as exclusions above. Capped per term
            # because these are unbounded user text and every one of them is
            # checked against every title on every platform.
            cursor.execute("DELETE FROM user_includes WHERE user_id = %s;", (user_id,))
            for term, prices in thresholds_in.items():
                seen_inc = set()
                for keyword in ((prices or {}).get('includes') or [])[:MAX_TERM_INCLUDES]:
                    kw = str(keyword).strip()
                    # Case-insensitive de-dupe: 'Blue' and 'blue' filter
                    # identically, so storing both is pure waste.
                    if kw and kw.lower() not in seen_inc:
                        seen_inc.add(kw.lower())
                        cursor.execute(
                            "INSERT INTO user_includes (user_id, keyword, search_term) VALUES (%s, %s, %s);",
                            (user_id, kw, term),
                        )

            conn.commit()
            out = dict(data)
            out['platforms'] = plat
            out['check_interval'] = check_iv
            out['ai_detection'] = want_ai
            # Echo what was actually stored, not what was asked for — a Basic
            # client that sent true needs its toggle to snap back off.
            out['scan_description'] = want_desc
            out['notifications'] = nc_json
            out['contact_phone'] = phone or ''
            out['buyer_include_local'] = bl_buy
            out['buyer_include_shipping'] = bs_buy
            return jsonify({"success": True, "settings": out})

    except Exception as e:
        conn.rollback()
        return _server_error('handle_settings', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/account-contact', methods=['POST', 'OPTIONS'])
@app.route('/account-contact', methods=['POST', 'OPTIONS'])
@require_auth
def update_account_contact(user_id):
    """Update only contact_phone (optional SMS number) without posting full scanner settings."""
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    try:
        phone = _sanitize_contact_phone(data.get('contact_phone'))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database connection failed"}), 500
    cursor = conn.cursor()
    try:
        default_platforms = json.dumps({"craigslist": True, "offerup": True, "mercari": True, "facebook": False})
        cursor.execute(
            """
            INSERT INTO user_settings (
                user_id, zip_code, search_radius, platforms, ai_enabled,
                check_interval_minutes, ai_strictness, contact_phone
            )
            VALUES (%s, '95212', 25, %s::jsonb, FALSE, 10, 'balanced', %s)
            ON CONFLICT (user_id) DO UPDATE SET contact_phone = EXCLUDED.contact_phone
            """,
            (user_id, default_platforms, phone),
        )
        conn.commit()
        return jsonify({"success": True, "contact_phone": phone or ""})
    except Exception as e:
        conn.rollback()
        return _server_error('update_account_contact', e)
    finally:
        cursor.close()
        conn.close()


_UNSUB_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{title} · PixelFlip</title></head>
<body style="margin:0;background:#F7FAFC;font-family:'SF Mono',SFMono-Regular,Consolas,Menlo,monospace;">
  <div style="max-width:520px;margin:64px auto;padding:0 16px;">
    <div style="background:linear-gradient(135deg,#667eea 0%,#764ba2 100%);background-color:#764ba2;
                border-radius:12px 12px 0 0;padding:24px;">
      <div style="font-size:21px;font-weight:700;color:#fff;letter-spacing:-0.4px;">PixelFlip</div>
    </div>
    <div style="background:#fff;border:1px solid #E2E8F0;border-top:none;border-radius:0 0 12px 12px;
                padding:32px 24px;text-align:center;">
      <h1 style="font-size:18px;color:#2D3748;margin:0 0 12px;">{title}</h1>
      <p style="font-size:14px;line-height:1.6;color:#718096;margin:0 0 24px;">{body}</p>
      <a href="{app_url}/settings" style="display:inline-block;background:#764ba2;color:#fff;
         font-size:14px;font-weight:600;text-decoration:none;padding:12px 26px;border-radius:8px;">
        Manage alert preferences
      </a>
    </div>
  </div>
</body></html>"""


_UNSUB_PAGE_RAW = """<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{title} · PixelFlip</title></head>
<body style="margin:0;background:#F7FAFC;font-family:'SF Mono',SFMono-Regular,Consolas,Menlo,monospace;">
  <div style="max-width:520px;margin:56px auto;padding:0 16px;">
    <div style="background:linear-gradient(135deg,#667eea 0%,#764ba2 100%);background-color:#764ba2;
                border-radius:12px 12px 0 0;padding:24px;">
      <div style="font-size:21px;font-weight:700;color:#fff;letter-spacing:-0.4px;">PixelFlip</div>
    </div>
    <div style="background:#fff;border:1px solid #E2E8F0;border-top:none;border-radius:0 0 12px 12px;
                padding:28px 24px;text-align:center;">
      <h1 style="font-size:18px;color:#2D3748;margin:0 0 16px;">{title}</h1>
      {body}
    </div>
  </div>
</body></html>"""


def _unsub_response(title, body, status=200, raw_body=False):
    """`raw_body=True` passes HTML through instead of wrapping it as a paragraph."""
    # dashboard., not app. — that is the subdomain that actually resolves.
    app_url = (os.getenv('FRONTEND_URL') or 'https://dashboard.pixelflip.app').rstrip('/')
    if raw_body:
        html = _UNSUB_PAGE_RAW.format(title=title, body=body)
    else:
        html = _UNSUB_PAGE.format(title=title, body=body, app_url=app_url)
    return Response(html, status=status, mimetype='text/html')


def _get_notification_channels(user_id):
    """Current channel/category prefs for a user, or None on DB failure."""
    conn = get_db_connection()
    if not conn:
        return None
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT notification_channels FROM user_settings WHERE user_id = %s", (user_id,)
        )
        row = cursor.fetchone()
        if not row:
            return {}
        current = row[0] if not isinstance(row, dict) else row.get('notification_channels')
        return _normalize_notification_channels(current)
    except Exception as e:
        print(f'[unsubscribe] read error: {e}', flush=True)
        return None
    finally:
        cursor.close()
        conn.close()


def _update_notification_channels(user_id, updates):
    """Merge `updates` into the user's stored prefs. Returns True on success."""
    conn = get_db_connection()
    if not conn:
        return None
    cursor = conn.cursor()
    try:
        cursor.execute(
            "SELECT notification_channels FROM user_settings WHERE user_id = %s", (user_id,)
        )
        row = cursor.fetchone()
        if not row:
            return False
        current = row[0] if not isinstance(row, dict) else row.get('notification_channels')
        channels = _normalize_notification_channels(current)
        channels.update(updates)
        cursor.execute(
            "UPDATE user_settings SET notification_channels = %s::jsonb WHERE user_id = %s",
            (json.dumps(channels), user_id),
        )
        conn.commit()
        return True
    except Exception as e:
        conn.rollback()
        print(f'[unsubscribe] write error: {e}', flush=True)
        return None
    finally:
        cursor.close()
        conn.close()


_PREF_LABELS = [
    ('listing_alerts', 'Listing alerts',
     'New marketplace matches from your saved searches. This is the core PixelFlip alert.'),
    ('product_updates', 'Product updates',
     'New features and meaningful changes to how PixelFlip works.'),
    ('marketing', 'Tips & offers',
     'Reselling tips, occasional promotions and product news.'),
]


def _pref_form(user_id, token, channels, saved=False):
    """Preference centre: choose which email types to receive."""
    rows = []
    for key, label, desc in _PREF_LABELS:
        checked = 'checked' if channels.get(key, True) else ''
        rows.append(f'''
        <label style="display:block;text-align:left;border:1px solid #E2E8F0;border-radius:8px;
                      padding:14px 16px;margin-bottom:10px;cursor:pointer;">
          <input type="checkbox" name="cat" value="{key}" {checked}
                 style="margin-right:10px;vertical-align:top;margin-top:3px;" />
          <span style="font-weight:600;color:#2D3748;font-size:14px;">{label}</span>
          <div style="margin-left:24px;font-size:12px;color:#718096;line-height:1.5;">{desc}</div>
        </label>''')

    banner = ''
    if saved:
        banner = ('<div style="background:#F0FFF4;border:1px solid #9AE6B4;color:#22543D;'
                  'border-radius:8px;padding:11px;margin-bottom:18px;font-size:13px;">'
                  'Your preferences have been saved.</div>')

    # dashboard., not app. — that is the subdomain that actually resolves.
    app_url = (os.getenv('FRONTEND_URL') or 'https://dashboard.pixelflip.app').rstrip('/')
    body = f'''
      {banner}
      <p style="font-size:13px;line-height:1.6;color:#718096;margin:0 0 18px;text-align:left;">
        Choose which emails you'd like to receive. Unchecking everything stops all
        marketing and alert email. Account and billing notices are always sent.
      </p>
      <form method="POST" action="/unsubscribe">
        <input type="hidden" name="uid" value="{_esc_attr(user_id)}" />
        <input type="hidden" name="token" value="{_esc_attr(token)}" />
        <input type="hidden" name="form" value="1" />
        {''.join(rows)}
        <button type="submit"
                style="width:100%;background:#764ba2;color:#fff;border:none;border-radius:8px;
                       padding:13px;font-size:14px;font-weight:600;cursor:pointer;
                       font-family:inherit;margin-top:6px;">
          Save preferences
        </button>
      </form>
      <form method="POST" action="/unsubscribe" style="margin-top:10px;">
        <input type="hidden" name="uid" value="{_esc_attr(user_id)}" />
        <input type="hidden" name="token" value="{_esc_attr(token)}" />
        <input type="hidden" name="form" value="1" />
        <button type="submit"
                style="width:100%;background:transparent;color:#718096;border:1px solid #CBD5E0;
                       border-radius:8px;padding:11px;font-size:13px;cursor:pointer;
                       font-family:inherit;">
          Unsubscribe from all
        </button>
      </form>
      <div style="margin-top:16px;font-size:12px;">
        <a href="{app_url}/settings" style="color:#667eea;">Open full settings</a>
      </div>'''
    return _unsub_response('Email preferences', body, raw_body=True)


def _esc_attr(v):
    return (str(v or '').replace('&', '&amp;').replace('"', '&quot;')
            .replace('<', '&lt;').replace('>', '&gt;'))


@app.route('/unsubscribe', methods=['GET', 'POST'])
@app.route('/api/unsubscribe', methods=['GET', 'POST'])
def unsubscribe():
    """
    Email preference centre + one-click unsubscribe. Deliberately
    unauthenticated: a recipient must be able to opt out straight from the
    email, and CAN-SPAM plus the Gmail/Yahoo bulk-sender rules require it to
    work in one step. A signed token stands in for a login.

    Three cases:
      * POST with List-Unsubscribe=One-Click — Gmail's native control. Must opt
        the user out immediately, with no page and no confirmation step.
      * GET  — a human clicked the footer link: show the preference centre.
      * POST from that form — save the chosen categories.
    """
    form = request.form if request.form else {}
    user_id = (request.args.get('uid') or form.get('uid') or '').strip()
    token = (request.args.get('token') or form.get('token') or '').strip()

    if not user_id or not token:
        return _unsub_response('Invalid link', 'This unsubscribe link is missing information.', 400)

    try:
        from email_templates import make_unsubscribe_token
        expected = make_unsubscribe_token(user_id)
    except Exception as e:
        print(f'[unsubscribe] token build failed: {e}', flush=True)
        return _unsub_response('Something went wrong',
                               'We could not process this request. Please try again.', 500)

    # Constant-time compare so the token can't be guessed byte by byte.
    if not hmac.compare_digest(token, expected):
        return _unsub_response('Invalid link',
                               'This unsubscribe link is not valid or has expired.', 400)

    # Gmail/Yahoo one-click: opt out of everything opt-out-able, immediately.
    if request.method == 'POST' and not form.get('form'):
        updates = {k: False for k in EMAIL_CATEGORIES}
        updates['email'] = False
        if _update_notification_channels(user_id, updates) is None:
            return _unsub_response('Something went wrong',
                                   'We could not update your preferences.', 500)
        return _unsub_response(
            'Unsubscribed',
            'You will no longer receive alert or marketing email from PixelFlip. '
            'Your searches keep running, and you can turn email back on any time.',
        )

    if request.method == 'POST':
        selected = set(request.form.getlist('cat'))
        updates = {k: (k in selected) for k in EMAIL_CATEGORIES}
        # The email channel stays on only while at least one category is wanted.
        updates['email'] = bool(selected)
        if _update_notification_channels(user_id, updates) is None:
            return _unsub_response('Something went wrong',
                                   'We could not update your preferences.', 500)
        channels = _get_notification_channels(user_id) or updates
        return _pref_form(user_id, token, channels, saved=True)

    channels = _get_notification_channels(user_id)
    if channels is None:
        return _unsub_response('Something went wrong',
                               'We could not load your preferences.', 500)
    return _pref_form(user_id, token, channels or dict(EMAIL_CATEGORIES))


# ---------------------------------------------------------------------------
# Capacity cap: how many accounts may have their scanner ON at once.
#
# The ceiling is the marketplaces, not this server. OfferUp is paced to one
# search every ~3s for the whole process, and about a dozen maxed-out Pro
# accounts fill that, whatever the instance size. The cap stops a burst of
# sign-ups from making every existing customer's scans late.
#
# Change it with the MAX_ACTIVE_USERS env var (Render -> Environment; the
# service restarts and the new value applies). 0 = no cap. Lowering it below
# the number already scanning stops nobody: running scanners keep running, and
# new STARTs wait until a spot frees up.
# ---------------------------------------------------------------------------
DEFAULT_MAX_ACTIVE_USERS = 10
# Who holds one of the MAX_ACTIVE_USERS spots: every account with a Stripe
# subscription that is paid up or in its free trial (2026-11-20, Bryan's call).
# It used to count scanners switched ON, so a subscriber who paused freed a spot
# a newcomer could buy, and then got "full" when pressing Start again while
# still paying. Now 10 spots = 10 subscriptions: pausing never costs a spot,
# and the only gate is checkout, which pauses for newcomers once all are taken.
# Accounts given a plan by hand (no Stripe subscription: test and comp
# accounts) neither hold nor need a spot.
_SQL_COUNT_SUBSCRIBED = """
    SELECT COUNT(*) FROM user_settings
    WHERE user_id <> %s
      AND COALESCE(TRIM(stripe_subscription_id), '') <> ''
      AND (LOWER(TRIM(COALESCE(plan_tier, ''))) IN ('basic', 'pro')
           OR COALESCE(is_pro, FALSE))
"""


def _max_active_users():
    raw = (os.getenv('MAX_ACTIVE_USERS') or '').strip()
    if not raw:
        return DEFAULT_MAX_ACTIVE_USERS
    try:
        return max(0, int(raw))
    except ValueError:
        print(f"MAX_ACTIVE_USERS={raw!r} is not a whole number; using "
              f"{DEFAULT_MAX_ACTIVE_USERS}", flush=True)
        return DEFAULT_MAX_ACTIVE_USERS


def _checkout_capacity_block(user_id):
    """
    The at-capacity answer for a checkout, or None to let it proceed.

    The cap counts subscriptions (_SQL_COUNT_SUBSCRIBED), so this is its only
    gate: a NEW subscriber is stopped here, before Stripe, and every subscriber
    can always START. An account already on a plan is never blocked. Fails OPEN
    on a database error: losing a sale to a hiccup is worse than one account
    over the cap.
    """
    cap = _max_active_users()
    if not cap:
        return None
    conn = get_db_connection()
    if not conn:
        return None
    try:
        cur = conn.cursor()
        cur.execute("SELECT plan_tier, is_pro FROM user_settings WHERE user_id = %s;",
                    (user_id,))
        row = cur.fetchone()
        if row and _effective_plan_tier({'plan_tier': row[0], 'is_pro': row[1]}) != 'inactive':
            return None
        cur.execute(_SQL_COUNT_SUBSCRIBED, (user_id,))
        running = cur.fetchone()[0]
        if running < cap:
            return None
        print(f"[capacity] checkout paused for {str(user_id)[:8]}: "
              f"{running}/{cap} spots subscribed", flush=True)
        return {
            # No waitlist any more (removed from the landing site 2026-12-01),
            # so point at a person rather than a form that no longer exists.
            "error": (f"PixelFlip is full right now: all {cap} spots are taken, so new "
                      "subscriptions are paused. Email support@pixelflip.app and "
                      "we'll tell you when a spot opens."),
            "code": "at_capacity", "active": running, "cap": cap,
        }
    except Exception as e:
        print(f"[capacity] checkout check failed ({e}); allowing checkout", flush=True)
        return None
    finally:
        conn.close()


@app.route('/api/start', methods=['POST', 'OPTIONS'])
@app.route('/api/start/', methods=['POST', 'OPTIONS'])
@app.route('/start', methods=['POST', 'OPTIONS'])
@app.route('/start/', methods=['POST', 'OPTIONS'])
@require_auth
def start_scraper(user_id):
    """Enable the scraper for this specific user"""
    if request.method == 'OPTIONS':
        return '', 200

    conn = get_db_connection()
    if not conn: return jsonify({"error": "DB error"}), 500
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM user_settings WHERE user_id = %s;", (user_id,))
        found = cursor.fetchone()
        us_row = dict(zip([d[0] for d in cursor.description], found)) if found else None
        # Scanning IS the paid product. Without this, any account could arm with
        # the MAX_SEARCH_TERMS_INACTIVE terms it may save before checkout. The
        # scheduler also switches off armed rows with no plan (a subscription
        # that lapsed while running); this is the half the user sees.
        if _effective_plan_tier(us_row) == 'inactive':
            conn.rollback()
            return jsonify({"error": "Choose the Basic or Pro plan to start scanning.",
                            "code": "plan_required"}), 402
        # No capacity check here: the cap counts SUBSCRIPTIONS, so anyone who got
        # past the plan gate above already holds a spot (see _SQL_COUNT_SUBSCRIBED).
        # Conditional, so rowcount tells us whether this was a real OFF->ON
        # arming or a START pressed on a scanner that was already running.
        cursor.execute("UPDATE user_settings SET is_active = TRUE "
                       "WHERE user_id = %s AND is_active IS DISTINCT FROM TRUE;",
                       (user_id,))
        armed_now = cursor.rowcount > 0
        conn.commit()

        # Do NOT clear last_scraped_at here.
        #
        # An earlier version did, so arming always forced an immediate scan. That
        # made STOP/START reset every countdown: stopping with 4:20 left and
        # starting again 15 seconds later began a fresh interval instead of
        # resuming at 4:05 — and it handed anyone a "re-scan every marketplace on
        # demand" button, which is how we get rate-limited.
        #
        # Time passes whether or not the scanner is on. The schedule is simply
        # last_scraped_at + the term's interval, and STOP is not an event in it.
        # A user who has never scanned still starts at once: their terms carry a
        # NULL last_scraped_at, which is already due.
        #
        # The complaint that produced the clearing was really about the message
        # below lying — it said "shortly" while the real wait was minutes away.
        # Telling the truth fixes that without touching the schedule.

        # Immediate console feedback. Starting is only a flag flip — the scraper
        # picks it up on its next cycle, so without this the console stayed
        # completely silent for up to SCRAPE_CYCLE_SLEEP_SEC and START read as
        # broken. Also drop the is_user_active cache so a scrape already in
        # flight for this user notices the change at its next checkpoint rather
        # than up to the TTL later.
        try:
            import scrape_logs
            message = "Scanner is already running."
            if armed_now:
                message = "Scanner armed — your first scan begins shortly."
                try:
                    cursor.execute("SELECT * FROM user_settings WHERE user_id = %s;",
                                   (user_id,))
                    cols = [d[0] for d in cursor.description]
                    us_row = dict(zip(cols, cursor.fetchone() or ()))
                    due_at = _term_due_map(conn, user_id, _effective_plan_tier(us_row))
                    if due_at:
                        wait = int(min(due_at.values()) - time.time())
                        if wait > 0:
                            mins, secs = divmod(wait, 60)
                            message = (f"Scanner armed — next scan in {mins}m {secs:02d}s, "
                                       "picking up where the countdown left off.")
                except Exception as e:
                    # A countdown is not worth failing START over; the generic
                    # message is still true, just vaguer.
                    print(f"[start] could not compute next-due for {user_id[:8]}: {e}",
                          flush=True)
            scrape_logs.add_log(user_id, message, "info")
        except Exception:
            pass
        try:
            from scraper_multi_user import _invalidate_active_cache
            _invalidate_active_cache(user_id)
        except Exception:
            pass
        return jsonify({"success": True, "status": "running"})
    except Exception as e:
        return _server_error('start_scraper', e)
    finally:
        conn.close()


@app.route('/api/stop', methods=['POST', 'OPTIONS'])
@app.route('/api/stop/', methods=['POST', 'OPTIONS'])
@app.route('/stop', methods=['POST', 'OPTIONS'])
@app.route('/stop/', methods=['POST', 'OPTIONS'])
@require_auth
def stop_scraper(user_id):
    """Disable the scraper for this specific user"""
    if request.method == 'OPTIONS':
        return '', 200

    conn = get_db_connection()
    if not conn: return jsonify({"error": "DB error"}), 500
    try:
        cursor = conn.cursor()
        # Do NOT touch last_scraped_at here. Stopping is not scraping, and
        # stamping it started the countdown from the moment the user hit STOP —
        # so pressing START again meant waiting a full interval for a scan that
        # had never run. That produced "ghost scrapes": a fresh timestamp, a
        # ticking timer, no listings and no logs.
        cursor.execute(
            "UPDATE user_settings SET is_active = FALSE WHERE user_id = %s;",
            (user_id,)
        )
        conn.commit()
        # is_user_active() caches for a few seconds so the per-listing check in
        # the result loop is not 295 fresh TLS connections. Drop that entry now
        # or STOP could take the whole TTL to be noticed.
        try:
            from scraper_multi_user import _invalidate_active_cache
            _invalidate_active_cache(user_id)
        except Exception:
            pass
        # An in-flight scrape only notices is_active between platforms, so the
        # dashboard could sit on "SCRAPING..." long after Stop was pressed.
        # Clearing the flag here makes the UI reflect the user's intent
        # immediately; the running scrape still exits at its next checkpoint.
        try:
            set_user_scraping(user_id, False)
        except Exception:
            pass
        return jsonify({"success": True, "status": "stopped"})
    except Exception as e:
        return _server_error('stop_scraper', e)
    finally:
        conn.close()


@app.route('/api/webhook', methods=['POST'])
@app.route('/webhook', methods=['POST'])
def stripe_webhook():
    payload = request.get_data(as_text=False)
    sig_header = request.headers.get('Stripe-Signature') or request.environ.get('HTTP_STRIPE_SIGNATURE')
    secret = os.getenv('STRIPE_WEBHOOK_SECRET')
    if not secret:
        print("STRIPE_WEBHOOK_SECRET missing", flush=True)
        return jsonify(success=False, error="webhook not configured"), 500

    try:
        event = stripe.Webhook.construct_event(payload, sig_header, secret)
    except Exception as e:
        print(f"Stripe webhook verify failed: {e}", flush=True)
        return jsonify(success=False), 400

    conn = get_db_connection()
    if not conn:
        return jsonify(success=False, error="db"), 500

    cursor = None
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        etype = event['type']

        if etype == 'checkout.session.completed':
            sess = event['data']['object']
            mode = sess.get('mode')
            if mode != 'subscription':
                conn.commit()
                return jsonify(success=True)
            user_id = sess.get('client_reference_id') or (sess.get('metadata') or {}).get('user_id')
            customer_id = sess.get('customer')
            sub_id = sess.get('subscription')
            if user_id and customer_id and sub_id:
                sub = stripe.Subscription.retrieve(
                    sub_id, expand=['items.data.price', 'default_payment_method'])
                pe = sub.get('current_period_end')
                ca = bool(sub.get('cancel_at_period_end'))
                items = sub.get('items', {}).get('data') or []
                price_id = items[0].get('price', {}).get('id') if items else None
                tier = _stripe_price_to_tier(price_id)
                _upsert_pro_subscription(cursor, user_id, customer_id, sub_id, pe, ca, plan_tier=tier)
                # Repeat-trial guard: card, prepaid, billing address. Same
                # transaction, so an unverifiable trial rolls the whole event
                # back and Stripe redelivers it.
                _settle_trial(cursor, user_id, sub, sess)
            conn.commit()

        elif etype == 'customer.subscription.updated':
            sub = event['data']['object']
            customer_id = sub.get('customer')
            status = sub.get('status') or ''
            pe = sub.get('current_period_end')
            ca = bool(sub.get('cancel_at_period_end'))
            entitled = _subscription_is_entitled(status)
            items = sub.get('items', {}).get('data') or []
            price_id = items[0].get('price', {}).get('id') if items else None
            tier = _stripe_price_to_tier(price_id) if entitled else 'inactive'
            is_pro = tier == 'pro'
            cursor.execute(
                "SELECT user_id FROM user_settings WHERE stripe_customer_id = %s LIMIT 1",
                (customer_id,)
            )
            row = cursor.fetchone()
            if row:
                cursor.execute(
                    """
                    UPDATE user_settings SET
                        is_pro = %s,
                        subscription_status = %s,
                        plan_tier = %s,
                        ai_enabled = (ai_enabled AND %s),
                        subscription_current_period_end = %s,
                        subscription_cancel_at_period_end = %s,
                        stripe_subscription_id = COALESCE(%s, stripe_subscription_id),
                        subscription_trial_end = %s
                    WHERE user_id = %s
                    """,
                    (
                        is_pro,
                        'active' if entitled else 'inactive',
                        tier,
                        # Preserve the user's image-filter choice while entitled
                        # (AND TRUE = unchanged); revoke it on downgrade/cancel
                        # (AND FALSE = off), since it is a Pro-only feature. This
                        # replaces forcing it ON for every Pro, which overrode the
                        # user every renewal.
                        entitled,
                        pe,
                        ca,
                        sub.get('id'),
                        # 'trialing' is entitled (subscription_status stays
                        # 'active' for the dashboard); the end date is what lets
                        # it say "free trial ends ...". Cleared once billing starts.
                        sub.get('trial_end') if status == 'trialing' else None,
                        row['user_id'],
                    ),
                )
            conn.commit()

        elif etype == 'customer.subscription.deleted':
            sub = event['data']['object']
            customer_id = sub.get('customer')
            cursor.execute(
                "SELECT user_id FROM user_settings WHERE stripe_customer_id = %s LIMIT 1",
                (customer_id,)
            )
            row = cursor.fetchone()
            if row:
                cursor.execute(
                    """
                    UPDATE user_settings SET
                        is_pro = FALSE,
                        subscription_status = 'inactive',
                        plan_tier = 'inactive',
                        ai_enabled = FALSE,
                        stripe_subscription_id = NULL,
                        subscription_current_period_end = NULL,
                        subscription_cancel_at_period_end = FALSE,
                        subscription_trial_end = NULL
                    WHERE user_id = %s
                    """,
                    (row['user_id'],)
                )
            conn.commit()

        else:
            conn.commit()
    except Exception as e:
        conn.rollback()
        print(f"Stripe webhook handler error: {e}", flush=True)
        return jsonify(success=False), 500
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()

    return jsonify(success=True)


@app.route('/api/update-password', methods=['POST', 'OPTIONS'])
@app.route('/update-password', methods=['POST', 'OPTIONS'])
@require_auth
def update_password(user_id):
    if request.method == 'OPTIONS':
        return '', 200

    data = request.get_json(silent=True) or {}
    old_password = data.get('old_password') or ''
    new_password = data.get('new_password') or ''
    if not old_password or not new_password:
        return jsonify({"success": False, "error": "Current and new password are required"}), 400
    if len(new_password) < 8:
        return jsonify({"success": False, "error": "Password must be at least 8 characters"}), 400

    # We MUST get the token from the request to tell Supabase WHO is changing the password
    auth_header = request.headers.get('Authorization')

    # Supabase Auth endpoint for updating the current user
    update_url = f"{SUPABASE_URL}/auth/v1/user"

    headers = {
        "Authorization": auth_header,
        "apikey": SUPABASE_ANON_KEY,
        "Content-Type": "application/json"
    }

    try:
        # The dashboard always sent old_password, but nothing checked it: anyone
        # holding a session (an unlocked laptop, a leaked token) could set a new
        # password and lock the owner out. Verify it before changing anything.
        if _pw_change_locked(user_id):
            return jsonify({"success": False,
                            "error": "Too many incorrect attempts. Try again in 15 minutes."}), 429
        verdict = _verify_current_password(auth_header, old_password)
        if verdict == 'wrong':
            _pw_change_record_failure(user_id)
            return jsonify({"success": False, "error": "Current password is incorrect"}), 400
        if verdict == 'rate_limited':
            return jsonify({"success": False,
                            "error": "Too many attempts. Please wait a few minutes and try again."}), 429
        if verdict != 'ok':
            return jsonify({"success": False,
                            "error": "Could not verify your current password. Please try again."}), 502

        print(f"🔑 Attempting password update for user: {user_id}")

        # Supabase API expects the password inside a JSON body
        response = requests.put(
            update_url,
            headers=headers,
            json={"password": new_password},
            # Every other outbound call here is bounded; this one was not, and a
            # hung Supabase connection would pin the worker indefinitely.
            timeout=20,
        )

        print(f"📡 Supabase Response Code: {response.status_code}")

        if response.status_code == 200:
            _pw_change_clear(user_id)
            return jsonify({"success": True})
        else:
            try:
                error_data = response.json()
            except Exception:
                error_data = {}
            print(f"❌ Supabase Rejected: {error_data}")
            return jsonify({
                "success": False,
                "error": error_data.get('msg') or error_data.get('error_description') or "Update failed"
            }), response.status_code

    except Exception as e:
        return _server_error('update_password', e)


@app.route('/api/update-email', methods=['POST', 'OPTIONS'])
@app.route('/update-email', methods=['POST', 'OPTIONS'])
@require_auth
def update_email(user_id):
    if request.method == 'OPTIONS':
        return '', 200

    data = request.json or {}
    new_email = (data.get('new_email') or '').strip().lower()
    code = (data.get('code') or '').strip()
    if not new_email or not code:
        return jsonify({"success": False, "error": "Email and code are required"}), 400
    if '@' not in new_email or '.' not in new_email.split('@')[-1]:
        return jsonify({"success": False, "error": "Email format is invalid"}), 400

    code_hash = hashlib.sha256(code.encode('utf-8')).hexdigest()
    try:
        conn = get_db_connection()
        if not conn:
            return jsonify({"success": False, "error": "Database error"}), 500
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        _ensure_email_change_table(cursor)
        cursor.execute(
            """
            SELECT new_email, code_hash, expires_at, attempts,
                   (expires_at > NOW()) AS is_valid,
                   (locked_until IS NOT NULL AND locked_until > NOW()) AS is_locked
            FROM email_change_requests
            WHERE user_id = %s
            LIMIT 1
            """,
            (user_id,)
        )
        row = cursor.fetchone()
        if not row:
            return jsonify({"success": False, "error": "No verification request found"}), 400
        if row.get('is_locked'):
            conn.commit()
            return jsonify({"success": False,
                            "error": "Too many incorrect attempts. Request a new code and try again shortly."}), 429
        if row['new_email'] != new_email:
            return jsonify({"success": False, "error": "Email does not match requested address"}), 400
        if not row.get('is_valid'):
            return jsonify({"success": False, "error": "Verification code expired"}), 400
        if row['code_hash'] != code_hash:
            # Same rule as password reset: at the cap, kill the code and lock, so
            # the 6-digit space cannot be walked within the 10-minute window.
            new_attempts = int(row.get('attempts') or 0) + 1
            if new_attempts >= PW_RESET_MAX_ATTEMPTS:
                cursor.execute(
                    """
                    UPDATE email_change_requests
                    SET attempts = %s,
                        locked_until = NOW() + (%s * INTERVAL '1 minute'),
                        expires_at = NOW()
                    WHERE user_id = %s
                    """,
                    (new_attempts, PW_RESET_LOCK_MINUTES, user_id),
                )
                conn.commit()
                return jsonify({"success": False,
                                "error": "Too many incorrect attempts. This code is no longer valid — request a new one."}), 429
            cursor.execute(
                "UPDATE email_change_requests SET attempts = %s WHERE user_id = %s",
                (new_attempts, user_id),
            )
            conn.commit()
            left = PW_RESET_MAX_ATTEMPTS - new_attempts
            return jsonify({"success": False,
                            "error": f"Invalid verification code. {left} attempt(s) left."}), 400

        # Remember the address being replaced so its owner can be told.
        try:
            old_email = _current_user_email(request.headers.get('Authorization'))
        except Exception as e:
            print(f"[update_email] could not read current email: {e}", flush=True)
            old_email = None

        # Prefer admin API (backend service role) for reliability.
        response = None
        if SUPABASE_SERVICE_ROLE_KEY:
            admin_url = f"{SUPABASE_URL}/auth/v1/admin/users/{user_id}"
            admin_headers = {
                "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                "apikey": SUPABASE_SERVICE_ROLE_KEY,
                "Content-Type": "application/json"
            }
            response = requests.put(
                admin_url,
                headers=admin_headers,
                json={"email": new_email, "email_confirm": True},
                timeout=20,
            )
        else:
            auth_header = request.headers.get('Authorization')
            update_url = f"{SUPABASE_URL}/auth/v1/user"
            headers = {
                "Authorization": auth_header,
                "apikey": SUPABASE_ANON_KEY,
                "Content-Type": "application/json"
            }
            response = requests.put(
                update_url,
                headers=headers,
                json={"email": new_email},
                timeout=20,
            )

        if response.status_code not in (200, 201):
            try:
                error_data = response.json()
            except Exception:
                error_data = {}
            source = "supabase-admin" if SUPABASE_SERVICE_ROLE_KEY else "supabase-user"
            return jsonify({
                "success": False,
                "error": (
                    error_data.get('msg')
                    or error_data.get('error_description')
                    or error_data.get('message')
                    or f"Email update failed via {source}"
                )
            }), response.status_code

        cursor.execute("DELETE FROM email_change_requests WHERE user_id = %s", (user_id,))
        conn.commit()
        if old_email and old_email != new_email:
            try:
                _send_email_changed_notice(old_email, new_email)
            except Exception as e:
                # The change itself succeeded; a failed notice must not undo it.
                print(f"[update_email] change notice to previous address failed: {e}", flush=True)
        return jsonify({"success": True, "email": new_email})
    except Exception as e:
        return _server_error('update_email', e)
    finally:
        try:
            cursor.close()
            conn.close()
        except Exception:
            pass


@app.route('/api/request-email-change', methods=['POST', 'OPTIONS'])
@app.route('/request-email-change', methods=['POST', 'OPTIONS'])
@require_auth
def request_email_change(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    data = request.json or {}
    new_email = (data.get('new_email') or '').strip().lower()
    if not new_email:
        return jsonify({"success": False, "error": "Email is required"}), 400
    if '@' not in new_email or '.' not in new_email.split('@')[-1]:
        return jsonify({"success": False, "error": "Email format is invalid"}), 400
    code = f"{secrets.randbelow(1000000):06d}"
    code_hash = hashlib.sha256(code.encode('utf-8')).hexdigest()
    expires_at = datetime.utcnow() + timedelta(minutes=10)
    conn = get_db_connection()
    if not conn:
        return jsonify({"success": False, "error": "Database error"}), 500
    cursor = None
    try:
        cursor = conn.cursor()
        _ensure_email_change_table(cursor)

        # Throttle + lockout before issuing anything. Without the throttle a
        # signed-in account could use this to mail any address, repeatedly.
        # The caller is authenticated and asking about their own account, so
        # (unlike password reset) these refusals can say what happened.
        cursor.execute(
            """
            SELECT (locked_until IS NOT NULL AND locked_until > NOW()) AS is_locked,
                   (created_at > NOW() - (%s * INTERVAL '1 second'))    AS too_soon
            FROM email_change_requests WHERE user_id = %s
            """,
            (PW_RESET_EMAIL_THROTTLE_SEC, user_id),
        )
        existing = cursor.fetchone()
        if existing and existing[0]:
            conn.commit()
            return jsonify({"success": False,
                            "error": "Too many incorrect attempts. Try again in 15 minutes."}), 429
        if existing and existing[1]:
            conn.commit()
            return jsonify({"success": False,
                            "error": "A code was just sent. Please wait a minute before requesting another."}), 429

        cursor.execute(
            """
            INSERT INTO email_change_requests
                (user_id, new_email, code_hash, expires_at, created_at, attempts, locked_until)
            VALUES (%s, %s, %s, %s, NOW(), 0, NULL)
            ON CONFLICT (user_id) DO UPDATE SET
                new_email = EXCLUDED.new_email,
                code_hash = EXCLUDED.code_hash,
                expires_at = EXCLUDED.expires_at,
                created_at = NOW(),
                attempts = 0,
                locked_until = NULL
            """,
            (user_id, new_email, code_hash, expires_at)
        )
        _send_email_change_code_email(new_email, code)
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        conn.rollback()
        if "Mailgun send failed" in str(e):
            return _server_error('request_email_change', e, 502, _EMAIL_SEND_FAILED_MSG)
        return _server_error('request_email_change', e)
    finally:
        if cursor:
            cursor.close()
        conn.close()


@app.route('/api/billing/config', methods=['GET', 'OPTIONS'])
@app.route('/billing/config', methods=['GET', 'OPTIONS'])
def billing_config():
    """Display prices + pre-beta flag for the dashboard (no auth)."""
    if request.method == 'OPTIONS':
        return '', 200
    return jsonify(_billing_config_response())


@app.route('/api/create-checkout-session', methods=['POST', 'OPTIONS'])
@app.route('/create-checkout-session', methods=['POST', 'OPTIONS'])
@require_auth
def create_checkout(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    plan = (data.get('plan') or 'pro').lower()
    if plan == 'basic':
        # No legacy fallback for Basic. STRIPE_PRICE_ID is the old single-plan
        # price, which was Pro, and _stripe_price_to_tier maps it back to Pro —
        # so charging it for a Basic checkout was exactly the Basic-payer-gets-
        # Pro mismatch. A missing Basic price is now a visible error instead.
        price_id = _first_stripe_price_id_from_env('STRIPE_PRICE_BASIC_ID')
    else:
        price_id = _first_stripe_price_id_from_env('STRIPE_PRICE_PRO_ID', 'STRIPE_PRICE_ID')
    basic_direct = _first_stripe_price_id_from_env('STRIPE_PRICE_BASIC_ID')
    pro_direct = _first_stripe_price_id_from_env('STRIPE_PRICE_PRO_ID')
    legacy = _first_stripe_price_id_from_env('STRIPE_PRICE_ID')
    if not price_id:
        env_key = 'STRIPE_PRICE_BASIC_ID' if plan == 'basic' else 'STRIPE_PRICE_PRO_ID'
        print(f"[Stripe checkout] no price for plan={plan!r}: set {env_key}", flush=True)
        return jsonify({"error": f"Stripe price not configured. Set {env_key}."}), 500
    if not stripe.api_key:
        return jsonify({"error": "STRIPE_SECRET_KEY not configured"}), 500
    account = _checkout_account(user_id)
    if account and (account.get('stripe_subscription_id') or '').strip() \
            and _effective_plan_tier(account) != 'inactive':
        # Checkout always creates a NEW Stripe subscription, so a second one for
        # a paying account would bill both. Plan changes go through the billing
        # portal, which modifies the existing subscription.
        return jsonify({"error": "You already have a subscription. Use Manage Billing to "
                                 "change or cancel it.", "code": "already_subscribed"}), 409
    full = _checkout_capacity_block(user_id)
    if full:
        return jsonify(full), 409
    offer, trial_kwargs, trial_note = _checkout_trial_decision(user_id, account, data)
    print(
        "[Stripe checkout] "
        f"plan={plan!r} resolved_price_id={price_id!r} "
        f"basic_explicit={basic_direct!r} pro_explicit={pro_direct!r} legacy_fallback={legacy!r}",
        flush=True,
    )
    base = _frontend_base_url(request.headers.get('Origin'))

    # Stripe never auto-applies a coupon to an API-created Checkout Session.
    # Restricting a coupon to specific products only limits where it is VALID —
    # it does not attach it to anything. A session gets a discount exactly two
    # ways, and they are mutually exclusive:
    #   discounts=[...]            -> applied for the customer, no code to type
    #   allow_promotion_codes=True -> customer types a promotion code
    # Set STRIPE_PREBETA_COUPON_ID to the coupon id (looks like 'AbC123xY', not
    # the name) for silent pre-beta pricing; unset it when pre-beta ends and
    # checkout falls back to the manual promotion-code field.
    prebeta_coupon = (os.getenv('STRIPE_PREBETA_COUPON_ID') or '').strip()
    discount_kwargs = (
        {'discounts': [{'coupon': prebeta_coupon}]}
        if prebeta_coupon
        else {'allow_promotion_codes': True}
    )
    print(f"[Stripe checkout] discount={'coupon ' + prebeta_coupon if prebeta_coupon else 'promo-code field'}",
          flush=True)

    metadata = {'user_id': user_id, 'plan': plan}
    metadata.update(trial_kwargs.pop('metadata', {}))
    email_kwargs = {'customer_email': account['email']} if (account or {}).get('email') else {}
    try:
        checkout_session = stripe.checkout.Session.create(
            mode='subscription',
            line_items=[{'price': price_id, 'quantity': 1}],
            client_reference_id=user_id,
            metadata=metadata,
            success_url=f"{base}/?checkout=success&session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{base}/?checkout=canceled",
            **discount_kwargs,
            **email_kwargs,
            **trial_kwargs,
        )
        return jsonify({'url': checkout_session.url, 'trial_offered': offer,
                        'trial_days': trial_guard.TRIAL_DAYS if offer else 0,
                        'trial_note': trial_note})
    except Exception as e:
        print(f"create_checkout: {e}", flush=True)
        return _server_error('create_checkout', e)


def _checkout_account(user_id):
    """
    What checkout needs to know about the account: plan, Stripe ids, whether a
    trial was used, and the sign-in email. {} for an account with no settings
    row yet; None when the database cannot be read (no trial is offered then).
    """
    conn = get_db_connection()
    if not conn:
        return None
    cur = None
    try:
        cur = conn.cursor()
        cur.execute("SELECT plan_tier, is_pro, stripe_customer_id, stripe_subscription_id, "
                    "trial_used_at FROM user_settings WHERE user_id = %s", (user_id,))
        row = cur.fetchone()
        keys = ('plan_tier', 'is_pro', 'stripe_customer_id', 'stripe_subscription_id', 'trial_used_at')
        account = dict(zip(keys, row)) if row else {}
        try:
            cur.execute("SELECT email FROM auth.users WHERE id = %s::uuid", (user_id,))
            er = cur.fetchone()
            account['email'] = (er[0] or '').strip() if er else None
        except Exception:
            conn.rollback()
            account['email'] = None
        return account
    except Exception as e:
        print(f"[checkout] account read failed ({type(e).__name__}); no trial offered", flush=True)
        return None
    finally:
        if cur is not None:
            cur.close()
        conn.close()


def _checkout_trial_decision(user_id, account, data):
    """
    (offer, extra Session.create kwargs, note) for this checkout.

    The signals known before Stripe (account, email, IP, device) are checked
    here; card and billing address are checked after (_settle_trial). Any
    failure means NO trial — never a blocked checkout.
    """
    if trial_guard is None or trial_guard.TRIAL_DAYS <= 0:
        return False, {}, None
    try:
        signals = trial_guard.pre_checkout_signals(
            email=(account or {}).get('email'), ip=_client_ip(),
            device_id=(data or {}).get('device_id'))
        eligible = account is not None and trial_guard.account_eligible(account)
        hit = None
        if eligible:
            conn = get_db_connection()
            if not conn:
                raise RuntimeError('database unavailable')
            cur = conn.cursor()
            try:
                hit = trial_guard.prior_match(cur, signals)
                conn.rollback()
            finally:
                cur.close()
                conn.close()
        offer = eligible and hit is None
        note = None
        if account is not None and not offer:
            note = "A free trial isn't available for this account, so billing starts today."
            print(f"[trial] {str(user_id)[:8]}: no trial offered "
                  f"({'matched ' + hit if hit else 'account already used one or was a customer'}; "
                  f"signals {trial_guard.dumps_for_log(signals)})", flush=True)
        return offer, trial_guard.checkout_kwargs(offer, signals), note
    except Exception as e:
        print(f"[trial] eligibility check failed ({type(e).__name__}); no trial offered", flush=True)
        return False, {}, None


def _settle_trial(cursor, user_id, sub, session):
    """
    Run the after-checkout trial checks (card, prepaid, billing address, and a
    re-check of every earlier signal). A TRIAL that cannot be verified raises,
    so the caller fails and Stripe retries; recording a paid, no-trial checkout
    never blocks the customer.
    """
    if trial_guard is None:
        return None
    if (sub.get('status') or '') == 'trialing':
        return trial_guard.settle_after_checkout(cursor, user_id, sub, session)
    try:
        cursor.execute('SAVEPOINT trial_record')
        outcome = trial_guard.settle_after_checkout(cursor, user_id, sub, session)
        cursor.execute('RELEASE SAVEPOINT trial_record')
        return outcome
    except Exception as e:
        cursor.execute('ROLLBACK TO SAVEPOINT trial_record')
        print(f"[trial] could not record checkout signals for {str(user_id)[:8]} "
              f"({type(e).__name__}); customer unaffected", flush=True)
        return None


@app.route('/api/complete-checkout', methods=['POST', 'OPTIONS'])
@app.route('/complete-checkout', methods=['POST', 'OPTIONS'])
@require_auth
def complete_checkout(user_id):
    """
    Called when the user returns from Stripe Checkout with ?session_id=...
    Verifies the session server-side and upserts Pro status (works without webhooks in dev).
    """
    if request.method == 'OPTIONS':
        return '', 200
    if not stripe.api_key:
        return jsonify({"error": "STRIPE_SECRET_KEY not configured"}), 500
    data = request.get_json(silent=True) or {}
    session_id = data.get('session_id')
    if not session_id or not isinstance(session_id, str) or not session_id.startswith('cs_'):
        return jsonify({"error": "Invalid or missing session_id"}), 400
    try:
        sess = stripe.checkout.Session.retrieve(
            session_id,
            expand=['subscription'],
        )
    except Exception as e:
        print(f"complete_checkout retrieve: {e}", flush=True)
        return jsonify({"error": "Could not verify checkout session"}), 400

    ref = sess.get('client_reference_id') or (sess.get('metadata') or {}).get('user_id')
    if not ref or str(ref) != str(user_id):
        return jsonify({"error": "Session does not match signed-in user"}), 403

    if sess.get('mode') != 'subscription':
        return jsonify({"error": "Not a subscription checkout"}), 400

    pay_status = sess.get('payment_status') or ''
    if pay_status not in ('paid', 'no_payment_required'):
        return jsonify({"error": f"Payment not complete ({pay_status})"}), 400

    customer_id = sess.get('customer')
    sub_raw = sess.get('subscription')
    if not sub_raw:
        return jsonify({"error": "No subscription on session"}), 400
    sub_id = sub_raw if isinstance(sub_raw, str) else sub_raw.get('id')

    if not customer_id or not sub_id:
        return jsonify({"error": "Missing customer or subscription"}), 400

    sub = stripe.Subscription.retrieve(sub_id, expand=['items.data.price', 'default_payment_method'])
    pe = sub.get('current_period_end')
    ca = bool(sub.get('cancel_at_period_end'))
    items = sub.get('items', {}).get('data') or []
    price_id = items[0].get('price', {}).get('id') if items else None
    tier = _stripe_price_to_tier(price_id)

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    cursor = None
    try:
        cursor = conn.cursor()
        _upsert_pro_subscription(cursor, user_id, customer_id, sub_id, pe, ca, plan_tier=tier)
        # Same checks as the webhook; whichever arrives second gets the stored
        # outcome back (settle_after_checkout is idempotent per subscription).
        outcome = _settle_trial(cursor, user_id, sub, sess)
        conn.commit()
        return jsonify({
            "success": True, "subscription_status": "active",
            "trial_outcome": outcome,
            "trial_end": sub.get('trial_end') if outcome == 'granted' else None,
            "trial_message": trial_guard.describe(outcome) if trial_guard is not None else None,
        })
    except Exception as e:
        conn.rollback()
        print(f"complete_checkout db: {e}", flush=True)
        return _server_error('complete_checkout', e)
    finally:
        if cursor is not None:
            cursor.close()
        conn.close()


@app.route('/api/create-portal-session', methods=['POST', 'OPTIONS'])
@app.route('/create-portal-session', methods=['POST', 'OPTIONS'])
@require_auth
def create_portal_session(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    if not stripe.api_key:
        return jsonify({"error": "STRIPE_SECRET_KEY not configured"}), 500
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            "SELECT stripe_customer_id FROM user_settings WHERE user_id = %s",
            (user_id,)
        )
        row = cursor.fetchone()
        customer_id = row['stripe_customer_id'] if row else None
        if not customer_id:
            return jsonify({
                "error": "no_customer",
                "message": "Subscribe once from Upgrade so we can link your billing account."
            }), 400
        base = _frontend_base_url(request.headers.get('Origin'))
        portal = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=f"{base}/",
        )
        return jsonify({"url": portal.url})
    except Exception as e:
        print(f"create_portal_session: {e}", flush=True)
        return _server_error('create_portal_session', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/cancel-subscription', methods=['POST', 'OPTIONS'])
@app.route('/cancel-subscription', methods=['POST', 'OPTIONS'])
@require_auth
def cancel_subscription_at_period_end(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    if not stripe.api_key:
        return jsonify({"error": "STRIPE_SECRET_KEY not configured"}), 500
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            "SELECT stripe_subscription_id FROM user_settings WHERE user_id = %s",
            (user_id,)
        )
        row = cursor.fetchone()
        sub_id = row['stripe_subscription_id'] if row else None
        if not sub_id:
            return jsonify({"error": "No active subscription on file"}), 400
        stripe.Subscription.modify(sub_id, cancel_at_period_end=True)
        sub = stripe.Subscription.retrieve(sub_id)
        # Only the cancel flag and the end date change here. This used to go
        # through _apply_subscription_row, whose third argument is is_pro — so
        # cancelling a BASIC plan wrote is_pro = TRUE. plan_tier still ruled,
        # but the dashboard was told the account was Pro.
        cursor.execute(
            "UPDATE user_settings SET subscription_cancel_at_period_end = TRUE, "
            "subscription_current_period_end = COALESCE(%s, subscription_current_period_end) "
            "WHERE user_id = %s",
            (sub.get('current_period_end'), user_id),
        )
        conn.commit()
        return jsonify({"success": True, "cancel_at_period_end": True})
    except Exception as e:
        conn.rollback()
        print(f"cancel_subscription: {e}", flush=True)
        return _server_error('cancel_subscription_at_period_end', e)
    finally:
        cursor.close()
        conn.close()


def _iso_utc(value):
    """
    Serialize a datetime with an explicit UTC offset.

    `listings.created_at` is `timestamp WITHOUT time zone`, so psycopg2 hands
    back a naive datetime and a bare .isoformat() emits no offset at all:

        2026-08-04T19:11:26.704634

    ECMA-262 parses an offsetless date-TIME string as LOCAL time (only
    date-only forms default to UTC). So `new Date(...)` in the browser read
    every UTC timestamp as though it were the viewer's wall clock and shifted
    each listing into the future by their whole UTC offset — "Found just now"
    on an hour-old listing, "6h ago" on one from the night before.

    Note this is NOT what Flask's default datetime serializer does; jsonify
    would emit an RFC-822 string ending in GMT, which parses correctly. The bug
    only existed because this endpoint stringified the value first.

    The column holds UTC (NOW() with the DB on UTC), so stamping UTC on a naive
    value is correct. Already-aware values like listed_at (TIMESTAMPTZ) keep
    their own offset.
    """
    if value is None or not hasattr(value, 'isoformat'):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


@app.route('/api/listings', methods=['GET', 'OPTIONS'])
@app.route('/listings', methods=['GET', 'OPTIONS'])
@require_auth
def list_scraped_listings(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    try:
        limit = min(max(int(request.args.get('limit', 40)), 1), 100)
        offset = max(int(request.args.get('offset', 0)), 0)
    except ValueError:
        return jsonify({"error": "invalid pagination"}), 400
    q = (request.args.get('q') or '').strip()
    try:
        platform_list = _parse_platform_filters(request)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    sort = (request.args.get('sort') or 'newest').strip().lower()
    if sort not in ('newest', 'oldest', 'saved_newest', 'saved_oldest'):
        return jsonify({"error": "invalid sort"}), 400
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        try:
            where_clauses = ["user_id = %s"]
            params = [user_id]
            if q:
                where_clauses.append("LOWER(title) LIKE %s")
                params.append(f"%{q.lower()}%")
            if platform_list:
                where_clauses.append("LOWER(TRIM(platform)) = ANY(%s)")
                params.append(platform_list)
            where_sql = " AND ".join(where_clauses)
            if sort == 'oldest':
                order_sql = "listed_at ASC NULLS LAST, created_at ASC"
            elif sort == 'saved_newest':
                order_sql = "created_at DESC"
            elif sort == 'saved_oldest':
                order_sql = "created_at ASC"
            else:
                order_sql = "listed_at DESC NULLS LAST, created_at DESC"
            cursor.execute(
                f"""
                SELECT title, price, link, platform, image_url, location, created_at, listed_at
                FROM listings
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT %s OFFSET %s
                """,
                tuple(params + [limit, offset]),
            )
        except psycopg2.ProgrammingError as e:
            conn.rollback()
            if e.pgcode != errorcodes.UNDEFINED_COLUMN and 'listed_at' not in str(e):
                raise
            where_clauses = ["user_id = %s"]
            params = [user_id]
            if q:
                where_clauses.append("LOWER(title) LIKE %s")
                params.append(f"%{q.lower()}%")
            if platform_list:
                where_clauses.append("LOWER(TRIM(platform)) = ANY(%s)")
                params.append(platform_list)
            where_sql = " AND ".join(where_clauses)
            if sort in ('oldest', 'saved_oldest'):
                order_sql = "created_at ASC NULLS LAST"
            else:
                order_sql = "created_at DESC NULLS LAST"
            cursor.execute(
                f"""
                SELECT title, price, link, platform, image_url, location, created_at
                FROM listings
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT %s OFFSET %s
                """,
                tuple(params + [limit, offset]),
            )
        rows = cursor.fetchall()
        where_clauses = ["user_id = %s"]
        count_params = [user_id]
        if q:
            where_clauses.append("LOWER(title) LIKE %s")
            count_params.append(f"%{q.lower()}%")
        if platform_list:
            where_clauses.append("LOWER(TRIM(platform)) = ANY(%s)")
            count_params.append(platform_list)
        cursor.execute(
            f"SELECT COUNT(*) AS c FROM listings WHERE {' AND '.join(where_clauses)}",
            tuple(count_params),
        )
        total = cursor.fetchone()['c']
        out = []
        for r in rows:
            created = _iso_utc(r['created_at'])
            listed = _iso_utc(r.get('listed_at'))
            price = r['price']
            if price is not None:
                try:
                    price = float(price)
                except (TypeError, ValueError):
                    pass
            out.append({
                "title": r['title'],
                "price": price,
                "link": r['link'],
                "platform": r['platform'],
                "image_url": r.get('image_url'),
                "location": r.get('location'),
                "created_at": created,
                "listed_at": listed,
                # Craigslist and Facebook report a real post time. Mercari's
                # search payload has none at all (probed 2026-08-13), so its
                # date is inferred from the listing photo's upload stamp — close,
                # but not the same thing. Flagged so the UI can show it as
                # approximate rather than quietly overstating precision.
                "listed_at_approx": bool(listed) and (r.get('platform') == 'Mercari'),
            })
        return jsonify({"listings": out, "total": total, "limit": limit, "offset": offset})
    except Exception as e:
        print(f"listings: {e}", flush=True)
        return _server_error('list_scraped_listings', e)
    finally:
        cursor.close()
        conn.close()


SUPPORT_INBOX_EMAIL = os.getenv('SUPPORT_INBOX_EMAIL', 'support@pixelflip.app')
_SUPPORT_COOLDOWN_SECONDS = 60
_support_last_sent = {}


@app.route('/api/support/message', methods=['POST', 'OPTIONS'])
@app.route('/support/message', methods=['POST', 'OPTIONS'])
@require_auth
def submit_support_message(user_id):
    """
    Where Flip's help chat hands off when it has no canned answer.

    Authenticated deliberately. This endpoint sends mail, so leaving it open
    would make it a spam relay pointed at our own inbox — and since the caller
    is logged in we can read their address from auth.users instead of trusting
    a field in the request body that anyone could forge.
    """
    data = request.get_json(silent=True) or {}
    message = (data.get('message') or '').strip()
    if len(message) < 5:
        return jsonify({"success": False, "error": "Add a little more detail so we can help."}), 400
    if len(message) > 4000:
        message = message[:4000] + '\n\n[truncated]'

    # Per-user cooldown: auth stops strangers, not an impatient user clicking
    # send five times because the first one appeared to do nothing.
    now = time.time()
    elapsed = now - _support_last_sent.get(user_id, 0)
    if elapsed < _SUPPORT_COOLDOWN_SECONDS:
        wait = int(_SUPPORT_COOLDOWN_SECONDS - elapsed) or 1
        return jsonify({
            "success": False,
            "error": f"Message already sent — you can send another in {wait}s.",
        }), 429

    try:
        from scraper_multi_user import get_user_auth_email
        sender = get_user_auth_email(user_id) or '(address unavailable)'
    except Exception:
        sender = '(address unavailable)'

    subject = f'[PixelFlip help] {message.splitlines()[0][:60]}'
    body = (
        f'From:    {sender}\n'
        f'User ID: {user_id}\n'
        f'Sent:    {datetime.now(timezone.utc).isoformat()}\n'
        f'{"-" * 52}\n\n'
        f'{message}\n'
    )

    # Log before sending: if Mailgun is down, the message still exists
    # somewhere rather than disappearing with the user's only copy of it.
    print(f"📮 support message from {sender} ({len(message)} chars)", flush=True)

    try:
        from listing_notifications import send_mailgun_email
        ok, err = send_mailgun_email(SUPPORT_INBOX_EMAIL, subject, body)
    except Exception as e:
        ok, err = False, str(e)

    if not ok:
        print(f"❌ support message send failed: {err}\n{body}", flush=True)
        return jsonify({
            "success": False,
            "error": f"Could not send that. Email us directly at {SUPPORT_INBOX_EMAIL}.",
        }), 502

    _support_last_sent[user_id] = now
    return jsonify({"success": True})


@app.route('/api/request-password-reset-code', methods=['POST', 'OPTIONS'])
@app.route('/request-password-reset-code', methods=['POST', 'OPTIONS'])
def request_password_reset_code():
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    if not email or '@' not in email:
        return jsonify({"success": False, "error": "Valid email is required"}), 400
    allowed, retry_after = _reset_request_limiter.allow(_client_ip())
    if not allowed:
        return _rate_limited_response(
            retry_after, "Too many reset requests from this network. Please try again later.")
    code = f"{secrets.randbelow(1000000):06d}"
    code_hash = hashlib.sha256(code.encode('utf-8')).hexdigest()
    expires_at = datetime.utcnow() + timedelta(minutes=10)
    conn = get_db_connection()
    if not conn:
        return jsonify({"success": False, "error": "Database error"}), 500
    cursor = None
    try:
        cursor = conn.cursor()
        _ensure_password_reset_table(cursor)

        # Rate limit + lockout BEFORE issuing or sending anything. Every branch
        # returns the same success-shaped body as the normal path, so none of
        # this reveals whether the email exists or is currently locked.
        cursor.execute(
            """
            SELECT (locked_until IS NOT NULL AND locked_until > NOW()) AS is_locked,
                   (created_at > NOW() - (%s * INTERVAL '1 second'))    AS too_soon
            FROM password_reset_requests WHERE email = %s
            """,
            (PW_RESET_EMAIL_THROTTLE_SEC, email),
        )
        existing = cursor.fetchone()
        if existing and existing[0]:
            # Temporarily locked after too many wrong codes — do not send a new
            # one or reset the lock; let it expire on its own.
            conn.commit()
            return jsonify({"success": True})
        if existing and existing[1]:
            # A code was emailed within the throttle window — refuse to send a
            # second so the endpoint can't be used to flood an inbox or Mailgun.
            conn.commit()
            return jsonify({"success": True})

        # Fresh code: reset the attempt counter and clear any stale lock.
        cursor.execute(
            """
            INSERT INTO password_reset_requests
                (email, code_hash, expires_at, created_at, attempts, locked_until)
            VALUES (%s, %s, %s, NOW(), 0, NULL)
            ON CONFLICT (email) DO UPDATE SET
                code_hash = EXCLUDED.code_hash,
                expires_at = EXCLUDED.expires_at,
                created_at = NOW(),
                attempts = 0,
                locked_until = NULL
            """,
            (email, code_hash, expires_at)
        )
        _send_password_reset_code_email(email, code)
        conn.commit()
        # Always return success-like response to avoid user enumeration.
        return jsonify({"success": True})
    except Exception as e:
        conn.rollback()
        # Unauthenticated endpoint: never echo exception text (it can name the
        # DB host, SQL or Mailgun's response) to whoever is calling.
        if "Mailgun send failed" in str(e):
            return _server_error('request_password_reset_code', e, 502, _EMAIL_SEND_FAILED_MSG)
        return _server_error('request_password_reset_code', e)
    finally:
        if cursor:
            cursor.close()
        conn.close()


@app.route('/api/reset-password-with-code', methods=['POST', 'OPTIONS'])
@app.route('/reset-password-with-code', methods=['POST', 'OPTIONS'])
def reset_password_with_code():
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    code = (data.get('code') or '').strip()
    new_password = (data.get('new_password') or '').strip()
    if not email or not code or not new_password:
        return jsonify({"success": False, "error": "Email, code, and new password are required"}), 400
    if len(new_password) < 8:
        return jsonify({"success": False, "error": "Password must be at least 8 characters"}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"success": False, "error": "Database error"}), 500
    cursor = None
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        _ensure_password_reset_table(cursor)
        cursor.execute(
            """
            SELECT email, code_hash, attempts,
                   (expires_at > NOW()) AS is_valid,
                   (locked_until IS NOT NULL AND locked_until > NOW()) AS is_locked
            FROM password_reset_requests
            WHERE email = %s
            LIMIT 1
            """,
            (email,)
        )
        row = cursor.fetchone()
        if not row:
            return jsonify({"success": False, "error": "No reset request found"}), 400
        if row.get('is_locked'):
            # Too many wrong tries already — the code is dead and the email is in
            # its cool-off. Make them request a new one.
            conn.commit()
            return jsonify({"success": False,
                            "error": "Too many incorrect attempts. Request a new code and try again shortly."}), 429
        if not row.get('is_valid'):
            return jsonify({"success": False, "error": "Verification code expired"}), 400
        code_hash = hashlib.sha256(code.encode('utf-8')).hexdigest()
        if row['code_hash'] != code_hash:
            # Count the miss. At the cap, lock the email AND kill the code (expire
            # it now) so even a later correct guess cannot use it — a 6-digit code
            # is otherwise brute-forceable.
            new_attempts = int(row.get('attempts') or 0) + 1
            if new_attempts >= PW_RESET_MAX_ATTEMPTS:
                cursor.execute(
                    """
                    UPDATE password_reset_requests
                    SET attempts = %s,
                        locked_until = NOW() + (%s * INTERVAL '1 minute'),
                        expires_at = NOW()
                    WHERE email = %s
                    """,
                    (new_attempts, PW_RESET_LOCK_MINUTES, email),
                )
                conn.commit()
                return jsonify({"success": False,
                                "error": "Too many incorrect attempts. This code is no longer valid — request a new one."}), 429
            cursor.execute(
                "UPDATE password_reset_requests SET attempts = %s WHERE email = %s",
                (new_attempts, email),
            )
            conn.commit()
            left = PW_RESET_MAX_ATTEMPTS - new_attempts
            return jsonify({"success": False,
                            "error": f"Invalid verification code. {left} attempt(s) left."}), 400

        user = _admin_lookup_supabase_user_by_email(email)
        if not user:
            # Avoid account enumeration.
            cursor.execute("DELETE FROM password_reset_requests WHERE email = %s", (email,))
            conn.commit()
            return jsonify({"success": True})

        admin_url = f"{SUPABASE_URL}/auth/v1/admin/users/{user.get('id')}"
        admin_headers = {
            "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
            "apikey": SUPABASE_SERVICE_ROLE_KEY,
            "Content-Type": "application/json"
        }
        resp = requests.put(
            admin_url,
            headers=admin_headers,
            json={"password": new_password},
            timeout=20,
        )
        if resp.status_code not in (200, 201):
            try:
                payload = resp.json()
            except Exception:
                payload = {}
            msg = payload.get('msg') or payload.get('error_description') or payload.get('message') or 'Password reset failed'
            return jsonify({"success": False, "error": msg}), resp.status_code

        cursor.execute("DELETE FROM password_reset_requests WHERE email = %s", (email,))
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        conn.rollback()
        return _server_error('reset_password_with_code', e)
    finally:
        if cursor:
            cursor.close()
        conn.close()


@app.route('/api/listings/feedback', methods=['POST', 'OPTIONS'])
@app.route('/listings/feedback', methods=['POST', 'OPTIONS'])
@require_auth
def mark_listing_feedback(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    data = request.get_json(silent=True) or {}
    link = (data.get('link') or '').strip()
    reason = (data.get('reason') or '').strip().lower()
    if not link:
        return jsonify({"error": "Missing listing link"}), 400
    if reason not in ('sold', 'not_a_deal', 'false_positive', 'just_remove'):
        return jsonify({"error": "Invalid feedback reason"}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    try:
        cursor = conn.cursor(cursor_factory=RealDictCursor)
        cursor.execute(
            """
            SELECT title, price, link, platform, location, image_url, title_fingerprint
            FROM listings
            WHERE user_id = %s AND link = %s
            LIMIT 1
            """,
            (user_id, link)
        )
        row = cursor.fetchone()
        title = row['title'] if row else None
        price = row['price'] if row else None
        title_fp = row.get('title_fingerprint') if row else None
        if not title_fp and title:
            norm = ''.join(ch.lower() if ch.isalnum() else ' ' for ch in title)
            parts = [p for p in norm.split() if len(p) > 1][:10]
            title_fp = ' '.join(parts) if parts else None

        cursor.execute(
            """
            INSERT INTO listings_feedback (user_id, link, title, price, title_fingerprint, reason, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (user_id, link) DO UPDATE SET
                title = EXCLUDED.title,
                price = EXCLUDED.price,
                title_fingerprint = EXCLUDED.title_fingerprint,
                reason = EXCLUDED.reason
            """,
            (user_id, link, title, price, title_fp, reason)
        )
        cursor.execute(
            "DELETE FROM listings WHERE user_id = %s AND link = %s",
            (user_id, link)
        )
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        conn.rollback()
        return _server_error('mark_listing_feedback', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/listings/clear-all', methods=['POST', 'OPTIONS'])
@app.route('/listings/clear-all', methods=['POST', 'OPTIONS'])
@require_auth
def clear_all_scraped_listings(user_id):
    if request.method == 'OPTIONS':
        return '', 200
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM listings WHERE user_id = %s", (user_id,))
        n = cursor.rowcount
        conn.commit()
        return jsonify({"success": True, "deleted": int(n)})
    except Exception as e:
        conn.rollback()
        return _server_error('clear_all_scraped_listings', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/push/vapid-public-key', methods=['GET', 'OPTIONS'])
@app.route('/push/vapid-public-key', methods=['GET', 'OPTIONS'])
def push_vapid_public_key():
    """Return VAPID public key for frontend to subscribe to push notifications."""
    if request.method == 'OPTIONS':
        return '', 200
    if not VAPID_PUBLIC_KEY:
        return jsonify({"error": "Push notifications not configured"}), 503
    return jsonify({"publicKey": VAPID_PUBLIC_KEY})


@app.route('/api/push/subscribe', methods=['POST', 'OPTIONS'])
@app.route('/push/subscribe', methods=['POST', 'OPTIONS'])
@require_auth
def push_subscribe(user_id):
    """Save push subscription for the authenticated user."""
    if request.method == 'OPTIONS':
        return '', 200
    data = request.json
    subscription = data.get('subscription')
    if not subscription:
        return jsonify({"error": "No subscription provided"}), 400

    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE user_settings
            SET push_subscription = %s::jsonb
            WHERE user_id = %s
            """,
            (json.dumps(subscription), user_id)
        )
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        conn.rollback()
        return _server_error('push_subscribe', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/push/unsubscribe', methods=['POST', 'OPTIONS'])
@app.route('/push/unsubscribe', methods=['POST', 'OPTIONS'])
@require_auth
def push_unsubscribe(user_id):
    """Remove push subscription for the authenticated user."""
    if request.method == 'OPTIONS':
        return '', 200
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database error"}), 500
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE user_settings
            SET push_subscription = NULL
            WHERE user_id = %s
            """,
            (user_id,)
        )
        conn.commit()
        return jsonify({"success": True})
    except Exception as e:
        conn.rollback()
        return _server_error('push_unsubscribe', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/push/test', methods=['POST', 'OPTIONS'])
@app.route('/push/test', methods=['POST', 'OPTIONS'])
@require_auth
def push_test(user_id):
    """
    Fire a test notification at the caller's stored subscription.

    Push can't be verified from an automated browser (Playwright-launched
    Chrome can't register with FCM), so this gives the user a one-click way to
    confirm the whole chain — subscription stored, VAPID signing, delivery,
    service worker display — from a real browser.
    """
    if request.method == 'OPTIONS':
        return '', 200
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database connection failed"}), 500
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        cursor.execute("SELECT push_subscription FROM user_settings WHERE user_id = %s", (user_id,))
        row = cursor.fetchone()
        sub = row.get('push_subscription') if row else None
        if isinstance(sub, str):
            try:
                sub = json.loads(sub)
            except Exception:
                sub = None
        if not sub or not sub.get('endpoint'):
            return jsonify({
                "success": False,
                "error": "No push subscription saved. Enable push notifications first."
            }), 400

        from listing_notifications import send_web_push
        ok, err = send_web_push(
            sub,
            'PixelFlip test',
            'Push notifications are working — real alerts will look like this.',
            '/',
        )
        if not ok:
            return jsonify({"success": False, "error": err or 'send failed'}), 502
        return jsonify({"success": True})
    except Exception as e:
        return _server_error('push_test', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/tour', methods=['GET', 'POST', 'OPTIONS'])
@app.route('/tour', methods=['GET', 'POST', 'OPTIONS'])
@require_auth
def tour_progress(user_id):
    """
    Which tour sections this user has completed.

    Stored server-side rather than in localStorage so a user who onboards on
    their phone doesn't get the tour again on desktop. Shape is
    {"intro": true, "first_scan": false} — a dict, so new sections can be
    added later and shown only to people who haven't seen that one.
    """
    if request.method == 'OPTIONS':
        return '', 200
    conn = get_db_connection()
    if not conn:
        return jsonify({"error": "Database connection failed"}), 500
    cursor = conn.cursor(cursor_factory=RealDictCursor)
    try:
        if request.method == 'GET':
            cursor.execute("SELECT has_seen_tour FROM user_settings WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            seen = (row or {}).get('has_seen_tour') or {}
            if isinstance(seen, str):
                try:
                    seen = json.loads(seen)
                except Exception:
                    seen = {}
            return jsonify({"seen": seen})

        data = request.get_json(silent=True) or {}
        section = (data.get('section') or '').strip()
        if not section:
            return jsonify({"error": "section required"}), 400

        # Merge rather than replace, so completing one section can't wipe the
        # record of another.
        cursor.execute(
            """
            UPDATE user_settings
            SET has_seen_tour = COALESCE(has_seen_tour, '{}'::jsonb) || %s::jsonb
            WHERE user_id = %s
            RETURNING has_seen_tour
            """,
            (json.dumps({section: bool(data.get('done', True))}), user_id),
        )
        row = cursor.fetchone()
        conn.commit()
        return jsonify({"success": True, "seen": (row or {}).get('has_seen_tour') or {}})
    except Exception as e:
        conn.rollback()
        return _server_error('tour_progress', e)
    finally:
        cursor.close()
        conn.close()


@app.route('/api/health', methods=['GET', 'OPTIONS'])
@app.route('/health', methods=['GET', 'OPTIONS'])
def health_check():
    """
    Health check endpoint for Render/downtime monitoring.
    Returns DB connectivity and scraper cycle timestamp (if available).
    """
    if request.method == 'OPTIONS':
        return '', 200

    status = {"status": "ok", "checks": {}}
    code = 200

    # DB check
    conn = get_db_connection()
    if conn:
        try:
            cur = conn.cursor()
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.close()
            status["checks"]["database"] = "ok"
        except Exception as e:
            # Public endpoint: the exception text can carry the DB host. Log it,
            # expose only its type.
            print(f"[health] database check failed: {e}", flush=True)
            status["checks"]["database"] = f"error: {type(e).__name__}"
            status["status"] = "degraded"
            code = 503
        finally:
            conn.close()
    else:
        status["checks"]["database"] = "unreachable"
        status["status"] = "error"
        code = 503

    # Scraper cycle check
    global _health_last_scraper_cycle
    if _health_last_scraper_cycle:
        age_sec = time.time() - _health_last_scraper_cycle
        status["checks"]["scraper_last_cycle_age_seconds"] = round(age_sec, 1)
        status["checks"]["scraper_last_cycle_at"] = datetime.fromtimestamp(
            _health_last_scraper_cycle, tz=timezone.utc
        ).isoformat()
    else:
        status["checks"]["scraper_last_cycle"] = "not yet recorded"

    # Deploy facts, so "is the new code live and actually scanning?" can be
    # answered from outside (tools/launch_check.py) — the free tier has no
    # shell. Informational only: none of this changes the status code, which
    # Render's health check and UptimeRobot key on.
    try:
        status["version"] = (boot_check.version_info() if boot_check is not None
                             else {"commit": None})
        status["version"]["server"] = ((request.environ.get('SERVER_SOFTWARE') or '')
                                       .split('/')[0].lower() or 'unknown')
        thread = _scraper_thread
        status["checks"]["scraper_thread"] = ('running' if thread is not None and thread.is_alive()
                                              else 'dead' if thread is not None
                                              else 'not started')
        status["checks"]["gunicorn_preload"] = bool(_UNDER_GUNICORN and os.getpid() != _IMPORT_PID)
        if boot_check is not None:
            status["checks"].update(boot_check.health_summary())
        # Only with a working database: the token lives there, and a DB that is
        # down must not also make the health check slow (Render times it out).
        if status["checks"].get("database") == "ok":
            status["checks"]["mercari_token"] = _cached_mercari_token_health()
        # The Pro description toggle's master switch, as THIS process sees it.
        # Added 2026-12-01: the switch lived only in render.yaml, which never
        # reached the live service, and nothing outside could tell.
        status["checks"]["description_scan"] = 'on' if _description_scan_enabled() else 'off'
        # Which OfferUp route is carrying the searches (browser-free, or the
        # shared browser page), read from memory — no request is made. Added
        # 2026-11-24 so a deploy can be checked from outside: the free tier
        # has no shell, and the Live Console only shows one user's scans.
        try:
            from scraper_multi_user import offerup_route_health
            status["checks"]["offerup"] = offerup_route_health()
        except Exception as e:
            status["checks"]["offerup"] = {'error': type(e).__name__}
        # Whether Facebook's browser fallbacks (lean session / one-off full
        # render) could launch right now. Added 2026-12-02, when a full render
        # took the 512 MB box down to 99 MB free mid-scan.
        try:
            from scraper_multi_user import facebook_browser_health
            status["checks"]["facebook"] = facebook_browser_health()
        except Exception as e:
            status["checks"]["facebook"] = {'error': type(e).__name__}
    except Exception as e:
        status["checks"]["version_error"] = type(e).__name__

    return jsonify(status), code


_MERCARI_HEALTH_TTL_SEC = 300
_mercari_health_cache = {'at': 0.0, 'value': None}


def _cached_mercari_token_health():
    """
    Mercari token state for /health, read at most every 5 minutes.

    /health is hit by Render every few seconds; the token changes every few
    days. Exposing it lets an uptime monitor alert on "expired" — the failure
    that went unnoticed for weeks in October.
    """
    now = time.time()
    if (_mercari_health_cache['value'] is not None
            and now - _mercari_health_cache['at'] < _MERCARI_HEALTH_TTL_SEC):
        return _mercari_health_cache['value']
    try:
        from scraper_multi_user import _mercari_token_state
        state, exp = _mercari_token_state()
        value = {"state": state}
        if exp:
            value["expires_at"] = datetime.fromtimestamp(exp, tz=timezone.utc).isoformat(timespec='minutes')
            value["hours_left"] = round((exp - now) / 3600.0, 1)
    except Exception as e:
        value = {"state": "unknown", "error": type(e).__name__}
    _mercari_health_cache.update(at=now, value=value)
    return value


def _main_scraper_decision():
    """
    What `python app.py` does about the scrape loop: 'disabled', 'explicit-off',
    'already' or 'start'.

    An explicit ENABLE_SCRAPER_THREAD=0 used to be ignored here, so a local run
    "with the scraper off" quietly scanned the PRODUCTION database (the local
    .env points at it) and emailed real users. Unset still means start, because
    production ran `python app.py` with nothing set until render.yaml moved it
    to gunicorn — changing that default would silently stop its scanner.
    """
    if _env_flag_true('DISABLE_SCRAPER_THREAD'):
        return 'disabled'
    if _scraper_thread_started:
        return 'already'
    if (os.getenv('ENABLE_SCRAPER_THREAD') or '').strip().lower() in ('0', 'false', 'no', 'off'):
        return 'explicit-off'
    return 'start'


def _preflight_or_die(port):
    """
    Refuse to start if this process would be a broken or duplicate backend.

    Both checks exist because their failure modes are silent and expensive.

    1. Duplicate instance. A second app.py still starts its own scraper thread.
       Both processes then scrape the same users, both stamp last_scraped_at,
       and console logs live in per-process memory — so the dashboard shows the
       console of whichever process won the port while the other one does the
       actual scraping. The symptom is a "ghost scrape": no output, no results
       on screen, and a burned interval, with rows quietly landing in the DB.
       Exiting here is far better than running invisibly.

    2. Wrong interpreter. System Python has no Playwright/patchright, so every
       browser scraper returns an empty string instantly while Craigslist keeps
       working (it only needs requests). That reads exactly like the
       marketplaces blocking you, and it has burned several debugging sessions.
    """
    import socket
    import sys

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(('0.0.0.0', port))
    except OSError:
        print(
            f"\n{'=' * 68}\n"
            f"  REFUSING TO START — port {port} is already in use.\n\n"
            f"  Another app.py is almost certainly running. A second one would\n"
            f"  start its own scraper thread, burn scan intervals, and log to a\n"
            f"  console the dashboard never reads.\n\n"
            f"  Find it:  Get-CimInstance Win32_Process -Filter \"Name LIKE '%python%'\"\n"
            f"{'=' * 68}\n",
            flush=True,
        )
        sys.exit(1)
    finally:
        probe.close()

    missing = [
        name for name in ('playwright', 'patchright')
        if __import__('importlib.util', fromlist=['util']).find_spec(name) is None
    ]
    if missing:
        print(
            f"\n{'=' * 68}\n"
            f"  REFUSING TO START — missing: {', '.join(missing)}\n\n"
            f"  Running interpreter:\n    {sys.executable}\n\n"
            f"  Every browser scraper would return nothing instantly while\n"
            f"  Craigslist kept working, which looks like an anti-bot block.\n\n"
            f"  Start it with the venv interpreter instead:\n"
            f"    .\\.venv\\Scripts\\python.exe app.py\n"
            f"{'=' * 68}\n",
            flush=True,
        )
        sys.exit(1)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))

    # Must run BEFORE the scraper thread starts — the thread is what does the
    # damage when a second instance slips through.
    _preflight_or_die(port)

    # DISABLE_SCRAPER_THREAD=1 makes this process API-only. Set it on the Render
    # WEB service once worker.py runs as its own Background Worker — otherwise
    # both processes run the scrape loop, every user gets scraped twice, and
    # each interval is burned twice. That is the ghost-scrape failure again, now
    # split across two services where no in-process guard can detect it.
    decision = _main_scraper_decision()
    if decision == 'disabled':
        print("Scraper thread disabled (DISABLE_SCRAPER_THREAD=1) — API only. "
              "The scrape loop is expected to run in a separate worker service.",
              flush=True)
    elif decision == 'explicit-off':
        print("Scraper thread disabled (ENABLE_SCRAPER_THREAD=0) — API only.", flush=True)
    elif decision == 'already':
        # ensure_scraper_thread_started() already runs at import time and starts
        # the loop when ENABLE_SCRAPER_THREAD=1. Starting another here would give
        # this single process TWO scraper threads competing over the same users.
        # ENABLE_SCRAPER_THREAD exists for gunicorn, where __main__ never runs.
        print("Scraper thread already started via ENABLE_SCRAPER_THREAD "
              "(that flag is for gunicorn; it is not needed with `python app.py`).",
              flush=True)
    else:
        with _threads_lock:
            if not _scraper_thread_started:
                _start_scraper_thread()

    app.run(host='0.0.0.0', port=port, debug=False)