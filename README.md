# Night Watch — Real-Time Fraud Rule Engine

Byte City Bank's real-time transaction decisioning service (`GET /health`, `POST /decide`) built with Python 3.11+, FastAPI, and single-worker `uvicorn`.

## Architecture

- `app.py`: FastAPI endpoints (`GET /health`, `POST /decide`), JSON parsing, lifespan management.
- `validation.py`: Strict 8-step request validation (`400` / `409` error responses) before buffering or mutating state.
- `session.py`: Per-session `asyncio.Lock` isolation, out-of-order buffering, `gap_timeout_ms` expiry (`STALE_SEQ`), and idempotent duplicate replay (`PAYLOAD_MISMATCH` / exact stored response).
- `ledger.py`: Money-in/money-out pipeline, account freezes, available balance ledger, per-Dhaka-hour hold capacity, `INTERNAL` transfers, and `ANALYST_VERDICT` handling.
- `features.py`: Built-in facts and all 39 history-based `f.*` features with exact inclusive `[t - W, t]` windows and type-strict matching.
- `engine.py`: Type-strict operator evaluation, condition AST evaluator, rule priority sorting, `facts` reporting, and `resolve()`.
- `compiler.py`: Parallel per-rule LLM compiler (`temperature=0`, SHA-256 text cache, AST structural validation, `422 COMPILATION_FAILED` handling).
- `fallback_parser.py`: Deterministic grammar/regex parser for the desk's published conventions (`Rule Language §1.7` & `§2`), used automatically if the LLM fails, times out, or no `LLM_API_KEY` is set.

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `LLM_API_KEY` | Recommended | API key for Gemini (`AIza...` / `AQ...`), OpenAI, or Anthropic (or any OpenAI-compatible provider). If omitted, the deterministic fallback parser handles desk-convention rules. |
| `LLM_MODEL` | Optional | Model name (defaults to `gemini-3.5-flash-lite` for Gemini keys, else `gpt-4o-mini`; supports `gemini-*`, `claude-*`, `gpt-*`). |
| `LLM_BASE_URL` | Optional | Custom OpenAI-compatible base URL (e.g. Groq, Together, OpenRouter). |
| `PORT` | Optional | HTTP port (default `8080`). |

## Run Locally

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt

export LLM_API_KEY="your-key"
export LLM_MODEL="gemini-2.5-flash"
uvicorn app:app --host 0.0.0.0 --port 8080 --workers 1
```

> **Important:** Always run with `--workers 1` (single process) because all session state is stored in memory.

## Run Tests

```bash
pytest tests/ -v
pytest tests/replay_night0.py -v
```

## Docker Build & Run

```bash
docker build -t night-watch .
docker run -p 8080:8080 -e LLM_API_KEY="your-key" -e LLM_MODEL="gemini-2.5-flash" night-watch
```

## Deploy (Always-On, No Sleep)

### Option A: Fly.io (`fly.toml` included — `auto_stop_machines = "off"`, `min_machines_running = 1`)

```bash
fly launch --no-deploy --copy-config
fly secrets set LLM_API_KEY="your-key" LLM_MODEL="gemini-2.5-flash"
fly deploy
fly status
```

### Option B: Railway

```bash
railway login
railway init
railway variables set LLM_API_KEY="your-key" LLM_MODEL="gemini-2.5-flash"
railway up
```

Ensure Railway's **App Sleeping** is disabled in Service Settings (or attach an external 5-minute uptime ping on `GET /health` if using a tier that sleeps).
