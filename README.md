> Note added 2026-11-20. Per Roger 2026-11-20: Federation stack is GitHub + Google Drive + repositories + Immutable HumanCodex. Emergent is not used. Mentions of Emergent as a Federation platform or backend in the original text are legacy wording and were not erased. Sites that still appear to be served from Emergent infrastructure need a move to GitHub Pages.

> Note added 2026-12-02. The /ask path no longer posts to Emergent at all, and no Emergent host is referenced in the code or in render.yaml. The old API_KEY / API_BASE (Emergent) settings were removed.

> Note added 2026-12-10 (free-first). Per Roger via Pontus: the default /ask chain now routes by difficulty. Easy tasks (the default) try OpenRouter FREE models first (`:free` ids only, never MiMo/Xiaomi or Grok), then MiMo (thinking off), DeepSeek, Gemini. Hard tasks (`difficulty=hard`, a prompt over 12,000 characters, or max_tokens over 2,500) try MiMo, DeepSeek, Gemini, then OpenRouter free last. Any OpenRouter failure (429 daily free cap, 402, 403, 5xx, empty reply) moves straight on to the next provider and never fails closed; after a 429/402/403 the default chain skips OpenRouter for 15 minutes, and it uses at most `OPENROUTER_DEFAULT_DAILY_CAP` (default 600) free requests a day so pinned fact checks keep the rest of the 1,000. A caller that pins `provider=mimo` (the blog writer) or `provider=openrouter` (the fact checker) never falls back. `/ask` replies now include `model` and `cost_usd`. DeepSeek is unchanged.

> Note added 2026-12-10 (later). Per Roger, Dec 10 2026 ("Openrouter API added"): an `openrouter` provider was added as a second fact checker. It uses FREE OpenRouter models only (ids ending in `:free`; default nvidia/nemotron-3-ultra-550b-a55b:free, google/gemma-4-31b-it:free, meta/muse-ember-1.1:free), falls through them on 429, 5xx, 404 or an empty reply, and answers only when a caller pins `provider=openrouter`. It never uses MiMo/Xiaomi or Grok/xAI models.

> Note added 2026-12-10. Per Roger, Dec 10 2026: DeepAI was removed from the chain because its text API was retired, and Gemini now falls through its lighter flash-lite models on a 429, 5xx or empty reply. The chain is MiMo, DeepSeek, Gemini. Error messages now name the HTTP status or error class, and /status shows each provider's last error status.

> Note added 2026-12-05. Per Roger, Dec 5 2026: Grok was removed from the Gatekeeper chain. The /ask path now uses the four-provider chain MiMo, DeepSeek, Gemini, DeepAI only, in that order. XAI_API_KEY is no longer read or declared.

# Federation Gatekeeper v2.0

**Vault Monitor + Automation Hub — NextXus Federation Swarm Unit #001**

The Gatekeeper is the first autonomous agent unit in the NextXus Federation swarm network. It monitors, syncs, searches, and reports on the health of the federation-private-vault, and runs scheduled automation workflows.

## Architecture
- **Runtime**: Python 3.12 / FastAPI + Uvicorn
- **Memory footprint**: ~60MB (vs n8n's 600MB+)
- **Hosting**: Render free tier web service (Docker)
- **Scheduling**: Built-in thread-based cron (no external dependencies)

## Automated Workflows

### 1. Vault Heartbeat Monitor (every 6h)
- Checks vault health: file integrity, git status, commit freshness
- Alerts on dirty files, stale commits (>7 days), missing markdown

### 2. GitHub Vault Sync Alert (every 12h)
- Pulls latest changes and analyzes recent commits
- Flags unknown authors, mass deletions, suspicious commit messages

### 3. Federation Status (every 4h)
- Pings all known Federation Render services
- Aggregates health: operational / degraded / critical
- Tracks individual service HTTP status codes

## Vault Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/` | Dashboard with vault stats, workflows, and activity log |
| GET | `/status` | JSON vault health and service status |
| GET | `/health` | Simple health check |
| POST | `/sync` | Trigger vault pull from GitHub |
| GET | `/query?q=term` | Full-text search of vault markdown files |
| GET, POST | `/ask` | LLM-powered Q&A using vault context. Guarded, see "/ask lockdown" below |
| GET | `/files` | List all vault files |
| GET | `/file/{path}` | Read a specific vault file |

## Automation Endpoints

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/workflows` | List all workflows with status |
| GET | `/api/workflows/{id}/run` | Manually trigger a workflow |
| GET | `/api/workflows/{id}/logs` | View workflow execution logs |
| GET | `/api/logs` | View all execution logs |
| GET | `/api/federation` | Full federation overview |

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `PORT` | Yes | Server port (Render sets this) |
| `GITHUB_TOKEN` | Yes | GitHub PAT for vault access |
| `VAULT_REPO` | No | Vault clone URL (default: federation-private-vault) |
| `MIMO_API_KEY` | No | MiMo key for /ask (first in the chain; cheapest) |
| `DEEPSEEK_API_KEY` | No | DeepSeek key for /ask |
| `GEMINI_API_KEY` | No | Gemini key for /ask (the free backstop) |
| `GEMINI_MODELS` | No | Comma list of Gemini models, tried in order (default gemini-3.8-flash, gemini-3.5-flash-lite, gemini-3.1-flash-lite, gemini-2.5-flash-lite) |
| `OPENROUTER_API_KEY` | No | OpenRouter key for the pinned, free-models-only `openrouter` provider |
| `OPENROUTER_MODELS` | No | Comma list of OpenRouter model ids (free `:free` ids only; others are dropped) |
| `GATEKEEPER_ASK_KEY` | No | Shared key for server callers of /ask (header `X-Gatekeeper-Key`). Skips the per-IP limit |
| `ASK_IP_LIMIT` / `ASK_IP_WINDOW_S` | No | Per-IP /ask allowance (default 20 per 3600 s) |
| `ASK_ANON_DAILY_CAP` / `ASK_KEYED_DAILY_CAP` | No | Daily /ask caps per UTC day (default 200 anonymous, 1500 keyed) |
| `RENDER_API_KEY` | No | Render API key for federation status checks |

## /ask lockdown (2026-12-06)

Roger approved this on 2026-12-06 at 11:06 AM CT. `/ask` (GET and POST) used to be open to anyone, so a stranger could spend the Federation's AI credit. Now (code in `app/ask_guard.py`):

1. **Keyed**: header `X-Gatekeeper-Key` equal to `GATEKEEPER_ASK_KEY`. For servers. No per-IP limit.
2. **GitHub Actions**: header `X-GitHub-Actions-Token: ${{ github.token }}`. The gatekeeper asks GitHub if the token belongs to a Keywebco repository. No secret to store. No per-IP limit.
3. **Browser pages**: any request with an Origin or Referer must come from https://next-xus.net, .org, .info or .biz (with or without www). Anything else gets 403. A web page cannot hold a secret, so these calls get the per-IP limit.
4. **Anonymous**: per-IP limit of 20 per hour, plus a global cap of 200 per UTC day.

Over a limit gets 429 with Retry-After. `/status`, `/health` and the dashboard stay open. Limits live in memory and reset on restart. Not covered by this change: the vault-reading routes (`/query`, `/files`, `/file/...`) and `/sync`.

## Deployment

Auto-deployed on Render via Docker on push to `main` of `Keywebco/federation-gatekeeper`.

## Version History
- v2.0.0: Added workflow automation engine (heartbeat, sync-alert, federation-status)
- v1.0.0: Initial vault monitor with search, sync, and LLM Q&A
