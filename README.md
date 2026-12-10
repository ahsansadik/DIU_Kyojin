# Night Watch — Byte City Bank rule engine

RUET CSE Fest 2K27 · Byte City AI Hackathon · Mission 01 (online preliminary)

A real-time fraud rule engine exposed as an HTTP API:

- `GET /health` → `{"status":"ok"}`
- `POST /decide` → one event in, one decision out

## How it works

| File | What it does |
|---|---|
| `main.py` | HTTP endpoints, request validation (400 errors), per-session state, putting events back in `seq` order (out-of-order waves, duplicates, gap timeout, `STALE_SEQ`, `PAYLOAD_MISMATCH`), the decision pipeline (frozen → funds → rules → hold capacity → freeze → apply) and the ledger (balances, holds, analyst verdicts). |
| `engine.py` | Every built-in fact and feature from the keyword table (counts, sums, maxima, distinct counts, "minutes since", "last value" over the night's history) and the exact rule evaluator (`all`/`any`/`not`, strict types, missing-fact semantics, priority + id ordering, stop flags). |
| `compiler.py` | Turns each rule's spoken English text into the exact rule language using an LLM, with the keyword table and the desk's conventions in the prompt. The outcome (decision, reason, freeze, stop) is read deterministically from the fixed outcome words. Compiled rules are cached by text, and compilation starts as soon as a `RULES_UPDATE` arrives. |
| `test_night.py` | Replays a practice night file against a running service and compares every response. |

State is kept in memory, per `session_id`, in a single process.

## Setup

```
pip install -r requirements.txt
$env:LLM_PROVIDER="gemini"    # or openai / anthropic
$env:LLM_API_KEY="your-key"
py -m uvicorn main:app --reload
py test_night.py http://127.0.0.1:8000 Night_Watch_Night_0.json
```

Deployment (Railway): start command `uvicorn main:app --host 0.0.0.0 --port $PORT`, with the
`LLM_PROVIDER`, `LLM_API_KEY` (and optionally `LLM_MODEL`) environment variables set.

## Tech stack

- Python, FastAPI, Uvicorn, httpx
- LLM API for rule compilation (see `LLM_PROVIDER`)
- Hosting: Railway

## AI tools used

- Claude (Anthropic) — AI coding assistant used to read the problem, design and write the code, and test it.
- An LLM API (configured via `LLM_PROVIDER`) is called at runtime to translate the English rule texts.

## Credits

FastAPI, Uvicorn, httpx (open-source libraries).
