"""Guard for the AI-spending endpoints (GET /ask and POST /ask).

Roger approved this lockdown on 2026-12-06 (11:06 AM CT). Before it, /ask was
open to anyone, so a stranger could spend the Federation's AI credit.

How a request is classified (first match wins):

1. KEYED  - sends header  X-Gatekeeper-Key  equal to the GATEKEEPER_ASK_KEY
            env var (constant-time compare). For servers and workflows that
            can hold a secret. Skips the per-IP limit.
2. ACTIONS - sends header X-GitHub-Actions-Token holding the job's own
            ${{ github.token }}. The gatekeeper asks GitHub whether that
            token belongs to a repository owned by the Keywebco org. No
            secret to store or rotate: the token is minted per job and dies
            when the job ends. Skips the per-IP limit.
3. BROWSER - carries an Origin or Referer header. Only the four Federation
            domains are allowed; any other site gets 403. Then the per-IP
            limit applies, because a web page cannot hold a secret.
4. ANONYMOUS - everything else. Per-IP limit applies.

Caps (all in memory, free, reset when the service restarts):
- per-IP:   ASK_IP_LIMIT requests per ASK_IP_WINDOW_S (default 20 per hour)
- global:   ASK_ANON_DAILY_CAP anonymous requests per UTC day (default 200)
- keyed:    ASK_KEYED_DAILY_CAP keyed requests per UTC day (default 1500)
A blocked request gets 429 with a Retry-After header. No secret is ever
logged or returned.
"""

import hashlib
import hmac
import os
import time
from collections import deque
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlparse

import httpx
from fastapi import HTTPException, Request

ALLOWED_HOSTS = {
    "next-xus.net", "www.next-xus.net",
    "next-xus.org", "www.next-xus.org",
    "next-xus.info", "www.next-xus.info",
    "next-xus.biz", "www.next-xus.biz",
}
GITHUB_OWNER = os.getenv("ASK_GITHUB_OWNER", "Keywebco").lower()


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


IP_LIMIT = _int_env("ASK_IP_LIMIT", 20)
IP_WINDOW_S = _int_env("ASK_IP_WINDOW_S", 3600)
ANON_DAILY_CAP = _int_env("ASK_ANON_DAILY_CAP", 200)
KEYED_DAILY_CAP = _int_env("ASK_KEYED_DAILY_CAP", 1500)
MAX_TRACKED_IPS = 5000
ACTIONS_CACHE_S = 300

_ip_hits: dict = {}          # ip -> deque of timestamps
_day = {"date": "", "anon": 0, "keyed": 0}
_actions_cache: dict = {}    # sha256(token) -> (expires_at, ok)


def _client_ip(request: Request) -> str:
    """Best guess at the real client address behind Render's proxy.

    Headers a proxy sets itself are preferred (CF-Connecting-IP, True-Client-IP).
    X-Forwarded-For is the fallback and its LAST entry is used, because a proxy
    appends to the list and the first entries can be forged by the caller.
    """
    h = request.headers
    for name in ("cf-connecting-ip", "true-client-ip"):
        v = (h.get(name) or "").strip()
        if v:
            return v
    xff = (h.get("x-forwarded-for") or "").split(",")
    xff = [x.strip() for x in xff if x.strip()]
    if xff:
        return xff[-1]
    return request.client.host if request.client else "unknown"


def _roll_day() -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _day["date"] != today:
        _day.update({"date": today, "anon": 0, "keyed": 0})


def _seconds_to_midnight_utc() -> int:
    now = datetime.now(timezone.utc)
    return max(60, 86400 - (now.hour * 3600 + now.minute * 60 + now.second))


def _too_many(detail: str, retry_after: int) -> HTTPException:
    return HTTPException(status_code=429, detail=detail, headers={"Retry-After": str(int(retry_after))})


def _origin_ok(request: Request) -> Optional[bool]:
    """None when no Origin/Referer is present; True/False when it is."""
    seen = False
    for name in ("origin", "referer"):
        v = request.headers.get(name)
        if not v:
            continue
        seen = True
        try:
            u = urlparse(v)
            host = (u.hostname or "").lower()
        except Exception:
            return False
        if u.scheme != "https" or host not in ALLOWED_HOSTS:
            return False
    return True if seen else None


def _key_ok(request: Request) -> bool:
    expected = os.getenv("GATEKEEPER_ASK_KEY", "")
    given = request.headers.get("x-gatekeeper-key", "")
    if not expected or not given:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


async def _actions_token_ok(request: Request) -> bool:
    token = (request.headers.get("x-github-actions-token") or "").strip()
    if not token or len(token) > 500:
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    hit = _actions_cache.get(digest)
    if hit and hit[0] > now:
        return hit[1]
    ok = False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://api.github.com/installation/repositories?per_page=5",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            )
        if r.status_code == 200:
            repos = (r.json() or {}).get("repositories") or []
            ok = bool(repos) and all(
                ((x.get("owner") or {}).get("login") or "").lower() == GITHUB_OWNER for x in repos
            )
    except Exception:
        ok = False
    if len(_actions_cache) > 500:
        _actions_cache.clear()
    _actions_cache[digest] = (now + ACTIONS_CACHE_S, ok)
    return ok


async def guard_ask(request: Request) -> str:
    """Raise 403/429 when the request must not spend AI credit. Returns the
    class that was let through: keyed, actions, browser or anonymous."""
    _roll_day()

    if _key_ok(request) or await _actions_token_ok(request):
        kind = "keyed" if _key_ok(request) else "actions"
        if _day["keyed"] >= KEYED_DAILY_CAP:
            raise _too_many("Daily limit for keyed callers reached. Try again after midnight UTC.", _seconds_to_midnight_utc())
        _day["keyed"] += 1
        return kind

    origin = _origin_ok(request)
    if origin is False:
        raise HTTPException(status_code=403, detail="Origin not allowed. /ask is limited to the Federation sites and keyed callers.")

    now = time.time()
    ip = _client_ip(request)
    hits = _ip_hits.get(ip)
    if hits is None:
        if len(_ip_hits) >= MAX_TRACKED_IPS:
            for k in [k for k, v in _ip_hits.items() if not v or v[-1] < now - IP_WINDOW_S]:
                _ip_hits.pop(k, None)
            if len(_ip_hits) >= MAX_TRACKED_IPS:
                raise _too_many("Busy. Try again later.", 300)
        hits = _ip_hits[ip] = deque()
    while hits and hits[0] <= now - IP_WINDOW_S:
        hits.popleft()
    if len(hits) >= IP_LIMIT:
        raise _too_many(f"Rate limit: {IP_LIMIT} requests per hour per address.", hits[0] + IP_WINDOW_S - now + 1)
    if _day["anon"] >= ANON_DAILY_CAP:
        raise _too_many("Daily limit for anonymous callers reached. Try again after midnight UTC.", _seconds_to_midnight_utc())
    hits.append(now)
    _day["anon"] += 1
    return "browser" if origin else "anonymous"


def summary() -> dict:
    """Safe-to-show settings for /status. Never includes a key."""
    _roll_day()
    return {
        "key_configured": bool(os.getenv("GATEKEEPER_ASK_KEY")),
        "ip_limit": f"{IP_LIMIT} per {IP_WINDOW_S}s",
        "anon_daily_cap": ANON_DAILY_CAP,
        "keyed_daily_cap": KEYED_DAILY_CAP,
        "anon_used_today": _day["anon"],
        "keyed_used_today": _day["keyed"],
    }


# ---------------------------------------------------------------------------
# Private routes (vault files, search, sync, workflows, logs)
# ---------------------------------------------------------------------------
# Roger, 2026-12-08: "lockdown after sample". Approved for deploy 2026-12-14,
# 6:55 PM CT ("Yes on all"). The public site keeps one free sample question
# (/ask, rate-limited above). Everything that exposes the private vault or
# runs automation needs a key:
#   header  X-Gatekeeper-Key: <GATEKEEPER_ASK_KEY>
#   or      Authorization: Bearer <GATEKEEPER_ASK_KEY>
# Constant-time compare. FAIL CLOSED: if GATEKEEPER_ASK_KEY is unset, every
# private request gets 401. GitHub Actions tokens are NOT accepted here,
# because a pull request from a fork can run its own workflow code with a
# token minted for a Keywebco repo; that is fine for spending capped AI
# credit, not for reading the private vault.

def private_key_ok(request: Request) -> bool:
    expected = os.getenv("GATEKEEPER_ASK_KEY", "")
    if not expected:
        return False
    given = (request.headers.get("x-gatekeeper-key") or "").strip()
    if not given:
        auth = (request.headers.get("authorization") or "").strip()
        if auth[:7].lower() == "bearer ":
            given = auth[7:].strip()
    if not given:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


async def require_private_key(request: Request) -> None:
    """FastAPI dependency: 401 unless the request carries the private key."""
    if not private_key_ok(request):
        raise HTTPException(
            status_code=401,
            detail="Key required. This route is private.",
            headers={"WWW-Authenticate": "Bearer"},
        )
