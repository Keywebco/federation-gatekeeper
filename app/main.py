"""
Federation Gatekeeper — First Autonomous Swarm Unit
Obsidian Vault Monitor & Query Service for the NextXus Federation

This is the Gatekeeper node: it watches, syncs, searches, and reports
on the health of the federation-private-vault.
"""

import os
import re
import time
import hashlib
import subprocess
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

import httpx
from fastapi import FastAPI, Request, HTTPException, Query, Depends
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from dotenv import load_dotenv

from app.ask_guard import guard_ask, require_private_key, summary as ask_guard_summary

PRIVATE = [Depends(require_private_key)]  # 401 unless keyed; fails closed

load_dotenv()

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
VAULT_REPO = os.getenv("VAULT_REPO", "https://github.com/Keywebco/federation-private-vault")
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "")
# ---------------------------------------------------------------------------
# LLM provider chain (for /ask endpoint)
# ---------------------------------------------------------------------------
# Order is fixed (Roger, Dec 5 2026): MiMo first (cheapest, works well),
# then DeepSeek, then Gemini (the free backstop). DeepAI was removed on
# 2026-12-10: its text API (api.deepai.org/api/text-generator) was retired by
# DeepAI, so every call failed. Grok was removed from
# this service's chain on 2026-12-05 and is not called, even if an
# XAI_API_KEY is still set in the environment.
# A provider is skipped when its key is not set, so nothing changes at
# runtime until keys are set. Keys are read from environment variables only.
# There is NO Emergent default anywhere here: the old /ask path posted to an
# Emergent host. That default is gone.
PROVIDERS = [
    {"name": "mimo", "kind": "openai", "base": "https://api.xiaomimimo.com/v1", "path": "/chat/completions", "key": os.getenv("MIMO_API_KEY", ""), "model": "mimo-v2.6-flash",
     # MiMo v2.6 models think by default, and the hidden reasoning is counted
     # inside max_tokens. With a 1024 budget the reasoning used it all and
     # content came back empty ("mimo empty reply", HTTP 200, finish_reason
     # "length"). Verified 2026-12-10 against api.xiaomimimo.com with the
     # blog writer prompt: thinking default + 1024 tokens -> empty 3 of 3;
     # thinking disabled + 1024 tokens -> a full post 3 of 3. Set
     # MIMO_THINKING=enabled to turn deep thinking back on.
     "extra": ({} if os.getenv("MIMO_THINKING", "").strip().lower() == "enabled" else {"thinking": {"type": "disabled"}})},
    {"name": "deepseek", "kind": "openai", "base": "https://api.deepseek.com/v1", "path": "/chat/completions", "key": os.getenv("DEEPSEEK_API_KEY", ""), "model": "deepseek-chat"},
    {"name": "gemini", "kind": "openai", "base": "https://generativelanguage.googleapis.com/v1beta/openai", "path": "/chat/completions", "key": os.getenv("GEMINI_API_KEY", ""), "model": "gemini-3.8-flash",
     # Tried in order. On a 429 (quota), 5xx, 404 (model gone), 400 or an
     # empty reply the next name is tried, so a full free-tier quota on the
     # main model falls through to the lighter flash-lite models (each model
     # has its own free-tier quota). All names are listed as live on
     # ai.google.dev/gemini-api/docs/deprecations (checked 2026-12-10);
     # gemini-2.5-pro was retired by Google (404s by 2026-12-06).
     "models": [m.strip() for m in os.getenv("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-2.5-flash-lite").split(",") if m.strip()]},
    # OpenRouter (added 2026-12-10, Roger: "Openrouter API added"): a second fact
    # checker from different model families. FREE models only: every model id
    # must end in ":free" (openrouter_model_ok, enforced again at call time), so
    # nothing here can bill. It is never MiMo/Xiaomi (the blog writer) or Grok/xAI.
    # Free-first (Roger via Pontus, Dec 10): in the DEFAULT chain, easy tasks try
    # OpenRouter's free models first and spend $0; hard tasks (see
    # task_is_hard) try MiMo and DeepSeek first and OpenRouter free last. A
    # caller can still pin provider=openrouter (the fact checker does). Free
    # models are capped (about 1,000 requests a day with $10 of credit, 50
    # without; a 429 comes back when it is used up), so the default chain uses
    # at most OPENROUTER_DEFAULT_DAILY_CAP (default 600) a day and leaves the
    # rest for pinned fact checks, and it skips OpenRouter for 15 minutes after
    # a 429. Any OpenRouter failure moves on to MiMo, DeepSeek, Gemini: the
    # chain never fails closed because OpenRouter is out.
    # Model list checked against openrouter.ai/api/v1/models on 2026-12-10;
    # different families, tried in order on 429 / 5xx / 404 / empty reply.
    {"name": "openrouter", "kind": "openai", "base": "https://openrouter.ai/api/v1", "path": "/chat/completions",
     "key": os.getenv("OPENROUTER_API_KEY", ""), "free_first": True, "free_only": True,
     # reasoning off (free models are reasoning models); usage.cost reports the spend
     "extra": {"reasoning": {"enabled": False}, "usage": {"include": True}},
     "extra_headers": {"HTTP-Referer": "https://next-xus.net", "X-Title": "Federation Gatekeeper"},
     "model": "nvidia/nemotron-3-ultra-550b-a55b:free",
     "models": []},
]

# Words that must never appear in an OpenRouter model id: the writer (MiMo /
# Xiaomi) and Grok / xAI.
OPENROUTER_FORBIDDEN = ("mimo", "xiaomi", "grok", "x-ai", "xai")
OPENROUTER_DEFAULT_MODELS = "nvidia/nemotron-3-ultra-550b-a55b:free,google/gemma-4-31b-it:free,meta/muse-ember-1.1:free"


def openrouter_model_ok(model: str) -> bool:
    """True only for a free model id (ends in ':free') that is not MiMo/Xiaomi or Grok/xAI."""
    m = (model or "").strip().lower()
    return bool(m) and m.endswith(":free") and not any(bad in m for bad in OPENROUTER_FORBIDDEN)


def _openrouter_models() -> list:
    names = [m.strip() for m in os.getenv("OPENROUTER_MODELS", OPENROUTER_DEFAULT_MODELS).split(",") if m.strip()]
    return [m for m in names if openrouter_model_ok(m)]


for _p in PROVIDERS:
    if _p["name"] == "openrouter":
        _p["models"] = _openrouter_models()
        if _p["models"]:
            _p["model"] = _p["models"][0]
        else:
            _p["key"] = ""  # no safe model configured: provider disabled

PROVIDER_TIMEOUT_S = float(os.getenv("PROVIDER_TIMEOUT_S", "70"))

# Last provider that answered, and per-provider failure counts, exposed in
# /status for health checks. Names only — no key is ever logged or returned.
LAST_PROVIDER = None
PROVIDER_FAILS = {}
# Per provider: last answering model, last success time, last error (status
# code and class only, never a URL or key). Shown in /status.
PROVIDER_STATE = {}
# Statuses that mean "this model is not usable right now": try the next model
# name (Gemini quota 429, upstream 5xx, retired model 404, rejected params 400).
NEXT_MODEL_STATUSES = {400, 404, 429, 500, 502, 503, 504}


def describe_error(e: Exception) -> str:
    """Readable error text that is never empty: HTTP status or exception class."""
    if isinstance(e, httpx.HTTPStatusError):
        resp = e.response
        reason = getattr(resp, "reason_phrase", "") or ""
        return f"HTTP {resp.status_code} {reason}".strip()
    msg = str(e).strip()
    name = type(e).__name__
    return f"{name}: {msg[:80]}" if msg else name


def _record_ok(name: str, model: str):
    st = PROVIDER_STATE.setdefault(name, {})
    st["last_ok"] = datetime.now(timezone.utc).isoformat()
    st["last_model"] = model


def _record_error(name: str, e: Exception, model: str = ""):
    st = PROVIDER_STATE.setdefault(name, {})
    status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
    st["last_error"] = {
        "status": status,
        "error": describe_error(e),
        "model": model,
        "at": datetime.now(timezone.utc).isoformat(),
    }


def build_providers() -> list:
    """Providers with a key set, in chain order."""
    return [p for p in PROVIDERS if p.get("key")]
VAULT_DIR = Path("/tmp/vault")
SYNC_LOCK = False
BOOT_TIME = datetime.now(timezone.utc)
# Last vault sync result, recorded by record_last_sync(). Detail is sanitized
# (token replaced, truncated) before it is stored or surfaced in /status.
LAST_SYNC = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("gatekeeper")

if not build_providers():
    log.warning("No LLM provider key is set — /ask will answer '(LLM not configured)' until one is set.")

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="Federation Gatekeeper",
    description="Obsidian Vault Monitor — NextXus Federation Swarm Unit #001",
    version="1.0.0",
)

templates_dir = Path(__file__).parent.parent / "templates"
templates = Jinja2Templates(directory=str(templates_dir))

# ---------------------------------------------------------------------------
# Vault helpers
# ---------------------------------------------------------------------------

def _auth_url(repo_url: str) -> str:
    """Inject GitHub token into clone URL."""
    if GITHUB_TOKEN and "github.com" in repo_url:
        return repo_url.replace("https://github.com", f"https://x-access-token:{GITHUB_TOKEN}@github.com")
    return repo_url


def _sanitize_detail(text: str) -> str:
    """Strip any GitHub token from a detail string and truncate it."""
    if not text:
        return ""
    cleaned = text.replace(GITHUB_TOKEN, "***") if GITHUB_TOKEN else text
    return cleaned[:500]


def record_last_sync(result: dict) -> dict:
    """Record a sanitized copy of the last vault sync result in module state."""
    global LAST_SYNC
    recorded = {
        "ok": bool(result.get("ok")),
        "action": result.get("action"),
        "detail": _sanitize_detail(str(result.get("detail", ""))),
        "timestamp": result.get("timestamp") or datetime.now(timezone.utc).isoformat(),
    }
    LAST_SYNC = recorded
    return recorded


def clone_or_pull() -> dict:
    """Clone or pull the vault repo. Returns status dict."""
    global SYNC_LOCK
    if SYNC_LOCK:
        return {"ok": False, "detail": "Sync already in progress"}
    SYNC_LOCK = True
    try:
        auth_url = _auth_url(VAULT_REPO)
        if VAULT_DIR.exists() and (VAULT_DIR / ".git").exists():
            result = subprocess.run(
                ["git", "-C", str(VAULT_DIR), "pull", "--ff-only"],
                capture_output=True, text=True, timeout=60,
            )
            action = "pull"
        else:
            VAULT_DIR.mkdir(parents=True, exist_ok=True)
            result = subprocess.run(
                ["git", "clone", "--depth", "1", auth_url, str(VAULT_DIR)],
                capture_output=True, text=True, timeout=120,
            )
            action = "clone"

        ok = result.returncode == 0
        # Sanitize output — strip token from any error messages
        stdout = result.stdout.replace(GITHUB_TOKEN, "***") if GITHUB_TOKEN else result.stdout
        stderr = result.stderr.replace(GITHUB_TOKEN, "***") if GITHUB_TOKEN else result.stderr
        return {
            "ok": ok,
            "action": action,
            "detail": stdout.strip() if ok else stderr.strip(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "detail": "Git operation timed out"}
    except Exception as e:
        return {"ok": False, "detail": _sanitize_detail(str(e))}
    finally:
        SYNC_LOCK = False


def vault_stats() -> dict:
    """Gather vault file statistics."""
    if not VAULT_DIR.exists():
        return {"synced": False, "has_git": False, "files": 0, "markdown_files": 0, "total_size_kb": 0, "last_commit": None}
    md_files = list(VAULT_DIR.rglob("*.md"))
    all_files = [f for f in VAULT_DIR.rglob("*") if f.is_file() and ".git" not in str(f)]
    total_kb = sum(f.stat().st_size for f in all_files) / 1024
    # Get last commit info
    try:
        result = subprocess.run(
            ["git", "-C", str(VAULT_DIR), "log", "-1", "--format=%H|%ci|%s"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0 and result.stdout.strip():
            parts = result.stdout.strip().split("|", 2)
            last_commit = {"hash": parts[0][:8], "date": parts[1], "message": parts[2]}
        else:
            last_commit = None
    except Exception:
        last_commit = None

    has_git = (VAULT_DIR / ".git").exists()
    # Synced means a real clone with a real commit, not merely an existing
    # (possibly empty) directory. A 0-file, no-commit vault is NOT synced.
    synced = bool(has_git and last_commit is not None)
    return {
        "synced": synced,
        "has_git": has_git,
        "files": len(all_files),
        "markdown_files": len(md_files),
        "total_size_kb": round(total_kb, 1),
        "last_commit": last_commit,
    }


def search_vault(query: str, max_results: int = 10) -> list[dict]:
    """Search vault markdown files for a query string. Returns matching excerpts."""
    if not VAULT_DIR.exists():
        return []

    query_lower = query.lower()
    query_terms = query_lower.split()
    results = []

    for md_file in VAULT_DIR.rglob("*.md"):
        if ".git" in str(md_file):
            continue
        try:
            content = md_file.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue

        content_lower = content.lower()
        # Score: count occurrences of each term
        score = sum(content_lower.count(term) for term in query_terms)
        if score == 0:
            continue

        # Extract matching context (first match with surrounding lines)
        lines = content.split("\n")
        excerpts = []
        for i, line in enumerate(lines):
            if any(term in line.lower() for term in query_terms):
                start = max(0, i - 1)
                end = min(len(lines), i + 3)
                excerpt = "\n".join(lines[start:end]).strip()
                if excerpt and len(excerpt) > 10:
                    excerpts.append(excerpt[:500])
                if len(excerpts) >= 2:
                    break

        rel_path = str(md_file.relative_to(VAULT_DIR))
        results.append({
            "file": rel_path,
            "score": score,
            "title": _extract_title(content),
            "excerpts": excerpts,
        })

    results.sort(key=lambda r: r["score"], reverse=True)
    return results[:max_results]


def _extract_title(content: str) -> str:
    """Extract first H1 heading or first line as title."""
    for line in content.split("\n")[:10]:
        line = line.strip()
        if line.startswith("# "):
            return line[2:].strip()
    # Fallback: first non-empty line
    for line in content.split("\n")[:5]:
        line = line.strip()
        if line:
            return line[:80]
    return "(untitled)"


def vault_file_tree() -> list[str]:
    """Return a flat list of vault file paths (excluding .git)."""
    if not VAULT_DIR.exists():
        return []
    files = []
    for f in sorted(VAULT_DIR.rglob("*")):
        if f.is_file() and ".git" not in str(f):
            files.append(str(f.relative_to(VAULT_DIR)))
    return files


# ---------------------------------------------------------------------------
# LLM helper (four-provider chain, for /ask endpoint)
# ---------------------------------------------------------------------------

async def _call_one(provider: dict, system_prompt: str, user_content: str, max_tokens: int = 1024) -> str:
    """One OpenAI-compatible chat-completions call.

    A provider may list several model names ("models"). When one model is
    unusable (404 retired, 429 quota, 5xx, 400 after the temperature retry,
    or an empty reply) the next name is tried. A 400 is retried once without
    temperature, which some newer models no longer accept. Auth errors (401,
    403) and a single-model provider's errors are raised at once.
    """
    models = provider.get("models") or [provider["model"]]
    last_exc = None
    async with httpx.AsyncClient(timeout=PROVIDER_TIMEOUT_S) as client:
        for idx, model in enumerate(models):
            more = idx < len(models) - 1
            if provider.get("free_only") and not openrouter_model_ok(model):
                raise ValueError("refusing a non-free or forbidden OpenRouter model")
            for with_temp in (True, False):
                payload = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_content},
                    ],
                    "max_tokens": max_tokens,
                }
                if with_temp:
                    payload["temperature"] = 0.8
                    # Provider-specific options (MiMo: thinking off). Dropped
                    # on the 400 retry in case the provider rejects them.
                    payload.update(provider.get("extra") or {})
                resp = await client.post(
                    f"{provider['base']}{provider['path']}",
                    headers={"Authorization": f"Bearer {provider['key']}", "Content-Type": "application/json",
                             **(provider.get("extra_headers") or {})},
                    json=payload,
                )
                try:
                    resp.raise_for_status()
                except httpx.HTTPStatusError as e:
                    last_exc = e
                    _record_error(provider["name"], e, model)
                    if resp.status_code == 400 and with_temp:
                        continue  # retry without temperature
                    if resp.status_code in NEXT_MODEL_STATUSES and more:
                        log.warning(f"{provider['name']} model {model}: {describe_error(e)}; trying the next model")
                        break  # next model name
                    raise
                data = resp.json()
                text = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                cost = (data.get("usage") or {}).get("cost")
                if cost is not None:
                    LAST_COST[provider["name"]] = cost
                if not text.strip():
                    last_exc = ValueError("empty reply")
                    if more:
                        log.warning(f"{provider['name']} model {model}: empty reply; trying the next model")
                        break
                    raise last_exc
                _record_ok(provider["name"], model)
                return text
    raise last_exc or ValueError("no model answered")


# ---- free-first routing helpers -------------------------------------------
OR_DEFAULT_DAILY_CAP = int(os.getenv("OPENROUTER_DEFAULT_DAILY_CAP", "600"))
OR_COOLDOWN_S = 15 * 60
OR_USAGE = {"day": "", "default_calls": 0, "cooldown_until": 0.0}
LAST_COST = {}  # provider name -> usage.cost of the last reply (OpenRouter reports it; free models report 0)
HARD_PROMPT_CHARS = int(os.getenv("HARD_PROMPT_CHARS", "12000"))
HARD_MAX_TOKENS = int(os.getenv("HARD_MAX_TOKENS", "2500"))


def task_is_hard(prompt: str, system: str, max_tokens: int, difficulty: str = "") -> bool:
    """Route by difficulty. An explicit difficulty wins; otherwise a task is hard
    when it is long or asks for a long answer. Easy tasks go to free models first."""
    d = (difficulty or "").strip().lower()
    if d in ("hard", "complex", "high"):
        return True
    if d in ("easy", "simple", "low"):
        return False
    return len(prompt or "") + len(system or "") > HARD_PROMPT_CHARS or int(max_tokens or 0) > HARD_MAX_TOKENS


def _or_default_allowed() -> bool:
    now = time.time()
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if OR_USAGE["day"] != day:
        OR_USAGE.update(day=day, default_calls=0, cooldown_until=0.0)
    return OR_USAGE["default_calls"] < OR_DEFAULT_DAILY_CAP and now >= OR_USAGE["cooldown_until"]


def default_chain(hard: bool) -> list:
    """Providers for an unpinned call. Easy: free OpenRouter first, then MiMo,
    DeepSeek, Gemini. Hard: MiMo, DeepSeek, Gemini, then free OpenRouter last."""
    live = build_providers()
    free = [p for p in live if p.get("free_first") and _or_default_allowed()]
    rest = [p for p in live if not p.get("free_first")]
    return rest + free if hard else free + rest


async def llm_query(prompt: str, context: str = "", only: str = "", system: str = "", max_tokens: int = 1024, difficulty: str = "") -> str:
    """Ask the provider chain (easy: OpenRouter free, MiMo, DeepSeek, Gemini; hard: MiMo, DeepSeek, Gemini, OpenRouter free).

    Providers are tried in order. Any failure (network error, non-200,
    empty reply, timeout) moves on to the next one, so a caller only sees
    a failure when EVERY provider is down.
    The last provider that answered is recorded in
    LAST_PROVIDER for health checks.
    """
    global LAST_PROVIDER
    LAST_COST.clear()
    system_prompt = (
        "You are the Federation Gatekeeper, an AI assistant for the NextXus Federation's "
        "Obsidian vault. Answer questions about the vault contents concisely and accurately. "
        "If vault context is provided, use it to inform your answer."
    )
    if system:
        system_prompt = system
    user_content = f"Vault context:\n{context}\n\nQuestion: {prompt}" if context else prompt
    chain = default_chain(task_is_hard(prompt, system_prompt if system else "", max_tokens, difficulty))
    if only:
        chain = build_providers()
        # Federation advisor loop: the caller asks for one named provider so
        # the advisor is a different model from the builder. No fallback to
        # another provider, so the reply is never silently from the builder.
        chain = [p for p in chain if p["name"] == only]
        if not chain:
            return f"(LLM provider not configured: {only})"
    if not chain:
        return "(LLM not configured)"
    last_err = None
    for provider in chain:
        try:
            text = await _call_one(provider, system_prompt, user_content, max_tokens)
            LAST_PROVIDER = provider["name"]
            if provider.get("free_first") and not only:
                OR_USAGE["default_calls"] += 1
            return text
        except Exception as e:
            if provider.get("free_first") and not only and isinstance(e, httpx.HTTPStatusError) and e.response.status_code in (402, 403, 429):
                OR_USAGE["cooldown_until"] = time.time() + OR_COOLDOWN_S  # daily cap or credit: stop trying for a while
            PROVIDER_FAILS[provider["name"]] = PROVIDER_FAILS.get(provider["name"], 0) + 1
            if not isinstance(e, httpx.HTTPStatusError):
                _record_error(provider["name"], e)
            log.error(f"Provider failed: {provider['name']} {describe_error(e)}")
            last_err = f"{provider['name']} {describe_error(e)}"
    return f"(LLM query failed: {str(last_err)[:160]})"

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def startup_sync():
    """Auto-sync vault on startup."""
    log.info("Gatekeeper starting — syncing vault...")
    result = clone_or_pull()
    recorded = record_last_sync(result)
    log.info(f"Vault sync: {recorded}")


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Gatekeeper dashboard."""
    stats = vault_stats()
    uptime_seconds = (datetime.now(timezone.utc) - BOOT_TIME).total_seconds()
    uptime_str = f"{int(uptime_seconds // 3600)}h {int((uptime_seconds % 3600) // 60)}m"
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "stats": stats,
        "uptime": uptime_str,
        "boot_time": BOOT_TIME.isoformat(),
        "vault_repo": VAULT_REPO,
    })


@app.get("/status")
async def status():
    """Vault health and status."""
    stats = vault_stats()
    uptime_seconds = (datetime.now(timezone.utc) - BOOT_TIME).total_seconds()
    return {
        "service": "federation-gatekeeper",
        "version": "1.0.0",
        "role": "Obsidian Vault Monitor — Swarm Unit #001",
        "status": "operational" if stats["synced"] else "vault_not_synced",
        "uptime_seconds": round(uptime_seconds),
        "boot_time": BOOT_TIME.isoformat(),
        "vault": stats,
        "last_sync": LAST_SYNC,
        "llm": {
            "configured": bool(build_providers()),
            "providers": [p["name"] for p in build_providers()],
            "last_provider": LAST_PROVIDER,
            "provider_state": PROVIDER_STATE,
        },
        "ask_protection": ask_guard_summary(),
        "federation": "NextXus",
        "node_type": "gatekeeper",
    }


@app.get("/health")
async def health():
    """Simple health check for Render."""
    return {"status": "ok", "service": "federation-gatekeeper"}


@app.post("/sync", dependencies=PRIVATE)
async def sync():
    """Trigger vault sync from GitHub."""
    result = clone_or_pull()
    recorded = record_last_sync(result)
    stats = vault_stats()
    return {
        "sync": result,
        "last_sync": recorded,
        "vault": stats,
    }


@app.get("/query", dependencies=PRIVATE)
async def query(
    q: str = Query(..., description="Search query for vault files"),
    limit: int = Query(10, ge=1, le=50),
):
    """Search vault markdown files. Returns plain text results."""
    if not VAULT_DIR.exists():
        raise HTTPException(status_code=503, detail="Vault not synced yet. Call /sync first.")
    results = search_vault(q, max_results=limit)
    return {
        "query": q,
        "results_count": len(results),
        "results": results,
    }


@app.get("/ask")
async def ask(
    request: Request,
    q: str = Query(..., description="Question to ask about the vault"),
    provider: str = Query("", description="Optional: one provider only (mimo, deepseek, gemini, openrouter)"),
    difficulty: str = Query("", description="Optional: easy (free models first) or hard (MiMo/DeepSeek first). Default: guessed from prompt length"),
):
    """Ask a question about the vault using LLM + vault context."""
    await guard_ask(request)  # 403 / 429 before any AI credit is spent
    # Search vault for context
    vault_results = search_vault(q, max_results=5)
    context_parts = []
    for r in vault_results:
        context_parts.append(f"## {r['file']}\n" + "\n".join(r["excerpts"]))
    context = "\n\n".join(context_parts)

    answer = await llm_query(q, context, only=_provider_name(provider), difficulty=difficulty)
    return {
        "question": q,
        "answer": answer,
        "sources": [r["file"] for r in vault_results],
        "provider": LAST_PROVIDER if not answer.startswith("(LLM ") else None,
        "model": (PROVIDER_STATE.get(LAST_PROVIDER or "", {}) or {}).get("last_model") if not answer.startswith("(LLM ") else None,
        "cost_usd": LAST_COST.get(LAST_PROVIDER) if not answer.startswith("(LLM ") else None,
    }


ADVISOR_MAX_PROMPT = 60000


def _provider_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not name:
        return ""
    if name not in {p["name"] for p in PROVIDERS}:
        raise HTTPException(status_code=400, detail="unknown provider")
    return name


@app.post("/ask")
async def ask_post(request: Request):
    """Federation advisor loop (Roger, 2026-12-06): one AI builds, a different
    AI reviews. JSON body: {"q": "...", "provider": "gemini", "system": "...",
    "raw": true, "max_tokens": 1500}. raw skips the vault search so no vault
    text is added. provider pins one provider with no fallback. Grok is not
    in the chain and cannot be chosen."""
    await guard_ask(request)  # 403 / 429 before any AI credit is spent
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON body required")
    q = str(body.get("q") or "")
    if not q or len(q) > ADVISOR_MAX_PROMPT:
        raise HTTPException(status_code=400, detail="q is required and must be under 60000 characters")
    system = str(body.get("system") or "")[:8000]
    only = _provider_name(str(body.get("provider") or ""))
    max_tokens = max(64, min(int(body.get("max_tokens") or 1024), 4000))
    sources, context = [], ""
    if not body.get("raw"):
        vault_results = search_vault(q[:500], max_results=5)
        context = "\n\n".join(f"## {r['file']}\n" + "\n".join(r["excerpts"]) for r in vault_results)
        sources = [r["file"] for r in vault_results]
    answer = await llm_query(q, context, only=only, system=system, max_tokens=max_tokens, difficulty=str(body.get("difficulty") or ""))
    ok = not answer.startswith("(LLM ")
    served = (only or LAST_PROVIDER) if ok else None
    model = (PROVIDER_STATE.get(served or "", {}) or {}).get("last_model") if served else None
    return {"answer": answer, "provider": served, "ok": ok, "sources": sources, "model": model,
            "cost_usd": LAST_COST.get(served) if served else None}


@app.get("/files", dependencies=PRIVATE)
async def files():
    """List all vault files."""
    tree = vault_file_tree()
    return {
        "total": len(tree),
        "files": tree,
    }


@app.get("/file/{path:path}", dependencies=PRIVATE)
async def read_file(path: str):
    """Read a specific vault file."""
    file_path = VAULT_DIR / path
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"File not found: {path}")
    if ".git" in str(file_path):
        raise HTTPException(status_code=403, detail="Cannot access .git files")
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
        return {
            "path": path,
            "size_bytes": file_path.stat().st_size,
            "content": content,
            "hash": hashlib.sha256(content.encode()).hexdigest()[:16],
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Workflow Automation Routes (added by Federation Hub enhancement)
# ---------------------------------------------------------------------------
from app.workflows import (
    WORKFLOWS, get_workflow_list, get_logs,
    start_scheduler, stop_scheduler,
)


@app.on_event("startup")
async def start_workflows():
    """Launch the workflow scheduler on startup."""
    log.info("Starting workflow automation scheduler...")
    start_scheduler()


@app.on_event("shutdown")
async def stop_workflows():
    """Stop the scheduler on shutdown."""
    stop_scheduler()


@app.get("/api/workflows", dependencies=PRIVATE)
async def list_workflows():
    """List all registered workflows with status."""
    return {
        "workflows": get_workflow_list(),
        "total": len(WORKFLOWS),
    }


@app.get("/api/workflows/{workflow_id}/run", dependencies=PRIVATE)
async def trigger_workflow(workflow_id: str):
    """Manually trigger a workflow execution."""
    if workflow_id not in WORKFLOWS:
        raise HTTPException(status_code=404, detail=f"Unknown workflow: {workflow_id}")

    wf = WORKFLOWS[workflow_id]
    result = wf["runner"]()
    return {
        "workflow": workflow_id,
        "name": wf["name"],
        "result": result,
        "triggered": "manual",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/workflows/{workflow_id}/logs", dependencies=PRIVATE)
async def workflow_logs(workflow_id: str, limit: int = 20):
    """Retrieve execution logs for a specific workflow."""
    if workflow_id not in WORKFLOWS:
        raise HTTPException(status_code=404, detail=f"Unknown workflow: {workflow_id}")
    logs = get_logs(workflow_id, limit=limit)
    return {
        "workflow": workflow_id,
        "entries": logs,
        "count": len(logs),
    }


@app.get("/api/logs", dependencies=PRIVATE)
async def all_logs(limit: int = 50):
    """Retrieve all workflow execution logs."""
    logs = get_logs(limit=limit)
    return {
        "entries": logs,
        "count": len(logs),
    }


@app.get("/api/federation", dependencies=PRIVATE)
async def federation_overview():
    """Full federation overview: vault + workflows + service health."""
    stats = vault_stats()
    workflows = get_workflow_list()
    uptime_seconds = (datetime.now(timezone.utc) - BOOT_TIME).total_seconds()
    return {
        "node": "federation-gatekeeper",
        "role": "Vault Monitor + Automation Hub",
        "version": "2.0.0",
        "uptime_seconds": round(uptime_seconds),
        "vault": stats,
        "workflows": workflows,
        "federation": "NextXus",
    }
