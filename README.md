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
| `compile_check.py` | Sends tricky rule texts to `/debug/compile` and scores each AI model's translations. |

State is kept in memory, per `session_id`, in a single process (one Uvicorn worker), so every event of a
night sees the same balances and history.

### Key design decisions

- **Ordering:** every event waits until all lower `seq` numbers are processed. A missing `seq` is given up after
  `config.gap_timeout_ms`; a copy that arrives later gets `409 STALE_SEQ`. Duplicates get the stored first
  answer; the same `seq` with a different payload gets `409 PAYLOAD_MISMATCH`.
- **Rule translation never blocks correctness:** `SESSION_START` / `RULES_UPDATE` always answer the ACK, translation
  runs in the background and is cached by text. Events wait (up to 7 s) for a ruleset still being translated.
- **Model fallback:** `gemini-3.5-flash-lite` → `gemini-3.6-flash` → `gemini-3.8-flash`. If a model errors (503/429) or
  is slow, the next one runs in parallel and the first valid answer wins; rules are sent 2 per request in parallel.
- **Outcome words are parsed deterministically** (decision, reason, freeze, stop) because their wording is fixed; the
  AI is only trusted with the condition.
- **Assumption:** when several rules match, the most severe decision wins (DECLINE > HOLD > APPROVE) and
  `reason_codes` lists the reasons of the matched rules with that decision, in evaluation order.

## Setup

```
pip install -r requirements.txt
$env:LLM_PROVIDER="gemini"    # or openai / anthropic
$env:LLM_API_KEY="your-key"
py -m uvicorn main:app --reload
py test_night.py http://127.0.0.1:8000 Night_Watch_Night_0.json
```

Deployment (Railway): start command `uvicorn main:app --host 0.0.0.0 --port $PORT`, with the
`LLM_PROVIDER` and `LLM_API_KEY` environment variables set (optionally `LLM_MODELS` as a comma-separated list).

## Tech stack

- Python, FastAPI, Uvicorn, httpx
- Google Gemini API (`gemini-3.5-flash-lite`, `gemini-3.6-flash`, `gemini-3.8-flash`) for rule translation
- Hosting: Railway

## AI tools used

- Claude (Anthropic) — AI coding assistant used to read the problem, design and write the code, and test it.
- Google Gemini models are called at runtime to translate the English rule texts into the rule language.

## Credits

FastAPI, Uvicorn, httpx (open-source libraries).
