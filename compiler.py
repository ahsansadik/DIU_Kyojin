"""Turns the desk's English rule texts into exact compiled rules, using an LLM.

Configure with environment variables:
  LLM_PROVIDER  = gemini | openai | anthropic
  LLM_API_KEY   = your key
  LLM_MODEL     = optional model name override
"""
import asyncio
import json
import os
import re

import httpx

from engine import FEATURES, sort_rules

PROVIDER = os.environ.get("LLM_PROVIDER", "gemini").lower()
API_KEY = os.environ.get("LLM_API_KEY", "")
# Models are tried in this order; on an error (503 overloaded, 429 rate limit...) the next one is used.
DEFAULT_MODELS = {"gemini": ["gemini-3.5-flash-lite", "gemini-3.6-flash", "gemini-3.8-flash"],
                  "openai": ["gpt-4.1-mini"], "anthropic": ["claude-haiku-4-5"]}
MODELS = [m.strip() for m in os.environ.get("LLM_MODELS", "").split(",") if m.strip()] \
    or list(DEFAULT_MODELS.get(PROVIDER, []))
if os.environ.get("LLM_MODEL"):
    MODELS = [os.environ["LLM_MODEL"]] + [m for m in MODELS if m != os.environ["LLM_MODEL"]]
COMPILE_GIVE_UP_AFTER = 150.0   # seconds of retrying before a ruleset counts as failed

DECISIONS = {"APPROVE", "HOLD", "DECLINE"}
REASONS = {"ACCOUNT_TAKEOVER", "MULE_ACTIVITY", "SOCIAL_ENGINEERING_SCAM", "CARD_TESTING",
           "DORMANT_REACTIVATION", "NONE"}
OPS = {"eq", "neq", "gt", "gte", "lt", "lte", "in", "not_in", "contains_any", "is_missing"}

# ------------------------------------------------------------------ prompt
FEATURE_DOC = """
FEATURES (f.*). "Window N" = events whose time is in the N minutes before this event, both ends included.
"excl" = the current event does NOT count. "INCL" = the current event ALSO counts if it qualifies.
"Outgoing payments" always means transfers, MFS cash-outs, card payments and bill payments.
- f.agents_90m: number of different MFS agents (agent_id) among MFS cash-outs of the same account, window 90, INCL.
- f.bills_20m: number of earlier bill payments of the same account, window 20, excl.
- f.card_30m: number of earlier card payments of the same card, window 30, excl.
- f.card_cnt_5m: number of earlier card payments of the same card, window 5, excl.
- f.card_count_10m: number of earlier card payments of the same card, window 10, excl.
- f.card_txn_15m: number of earlier card payments of the same card, window 15, excl.
- f.card_max_120m: largest amount among card payments of the same card, window 120, INCL.
- f.card_max_30m: largest amount among earlier card payments of the same card, window 30, excl.
- f.cash_count_60m: number of earlier MFS cash-outs of the same CUSTOMER, window 60, excl.
- f.cash_max_45m: largest amount among earlier MFS cash-outs of the same account, window 45, excl.
- f.cashouts_10m: number of earlier MFS cash-outs of the same account, window 10, excl.
- f.cp_senders_30m: number of different sending accounts among transfers to the same payee account, window 30, INCL.
- f.senders_15m: number of different sending accounts among transfers to the same payee account, window 15, INCL.
- f.senders_to_cp_60m: number of different sending accounts among transfers to the same payee account, window 60, INCL.
- f.payers_60m: number of different sending accounts among earlier transfers to the same payee account, window 60, excl.
- f.cust_amt_60m: sum of amounts over earlier transfers or logins of the same customer, window 60, excl.
- f.dev_big_60m: number of earlier transfers or MFS cash-outs from the same device with amount at least 10000, window 60, excl.
- f.dev_fail_30m: number of earlier failed logins (success false) on the same device, window 30, excl.
- f.dev_people_60m: number of different customers among earlier logins or transfers on the same device, window 60, excl.
- f.devices_60m: number of different devices among earlier logins of the same customer, window 60, excl.
- f.failed_25m: number of earlier failed logins of the same customer, window 25, excl.
- f.failed_logins_20m / f.failed_logins_30m / f.failed_logins_45m / f.failed_logins_60m: number of earlier failed logins of the same customer, window 20/30/45/60, excl. (No other windows exist; for 25 use f.failed_25m.)
- f.last_memo: memo of the latest earlier transfer of the same account.
- f.last_out_memo: memo of the latest earlier transfer or MFS cash-out of the same account.
- f.last_reset_method: method of the latest earlier password reset of the same customer.
- f.mins_since_device_change: whole minutes since the latest earlier device change of the same customer.
- f.mins_since_fail: whole minutes since the latest earlier FAILED login of the same customer.
- f.mins_since_login: whole minutes since the latest earlier SUCCESSFUL login of the same customer.
- f.mins_since_out: whole minutes since the latest earlier outgoing payment of the same account.
- f.mins_since_reset: whole minutes since the latest earlier password reset of the same customer.
- f.mins_since_sim_swap: whole minutes since the latest earlier SIM swap of the same customer.
- f.new_device: the new device id of the latest earlier device change of the same customer.
- f.out_cnt_60m: number of earlier outgoing payments of the same account, window 60, excl.
- f.out_count_10m / f.out_count_15m / f.out_count_20m / f.out_count_25m / f.out_count_30m: number of earlier outgoing payments of the same account, window 10/15/20/25/30, excl. (For 60 use f.out_cnt_60m.)
- f.out_new_sum_90m: sum of amounts over earlier transfers of the same account to payees never paid before (first_seen null), window 90, excl.
- f.out_sum_15m / f.out_sum_30m / f.out_sum_60m / f.out_sum_90m: sum of amounts over earlier outgoing payments of the same account, window 15/30/60/90, excl.
- f.out_sum_30m_inc: sum of amounts over outgoing payments of the same account, window 30, INCL (the current one too).
- f.small_card_10m: number of earlier card payments of the same card with amount at most 100, window 10, excl.
- f.tr_max_60m: largest amount among earlier transfers of the same account, window 60, excl.
"""

SYSTEM_PROMPT = """You compile a bank risk desk's fraud rules, written in English, into exact JSON. Accuracy is everything: follow the text literally, never add or drop a condition.

OUTPUT: one JSON object {"rules": [ {"id": <id>, "when": <condition>, "then": {"decision": D, "reason": R, "freeze": bool}, "stop": bool}, ... ]} with one entry per input rule, same ids.
condition := {"fact": <keyword>, "op": <op>, "value": <value>} | {"all": [condition,...]} | {"any": [condition,...]} | {"not": condition}
D: APPROVE | HOLD | DECLINE.  R: ACCOUNT_TAKEOVER | MULE_ACTIVITY | SOCIAL_ENGINEERING_SCAM | CARD_TESTING | DORMANT_REACTIVATION | NONE.

OPERATORS: eq, neq (same type), gt, gte, lt, lte (integers), in, not_in (array), contains_any (array of strings, case-insensitive substring), is_missing (value null).

HOW THE DESK SPEAKS (fixed conventions):
- "X or more" / "at least X" -> gte. "X or less" / "no more than X" -> lte. "more than X" -> gt. "less than X" -> lt.
- "N minutes ago or less" about a past event -> the matching f.mins_since_* feature lte N.
- "is not equal to" / "is something other than" -> neq. "it is not the case that ..." -> {"not": ...} over exactly the group it covers. "is missing or null" -> is_missing with value null.
- "is one of" -> in. "is none of" -> not_in (also for one-element lists). "contains any of these, ignoring case: ..." -> contains_any.
- "one of an empty list of values, which is never true" -> in []. "none of an empty list" -> not_in []. "all of an empty list of conditions are met, which is always true" -> {"all": []}. "any one of an empty list of conditions, which is never true" -> {"any": []}.
- Grouping: "both ... and ..." / "all of these" / "N things come together" -> all. "either ... or ..." / "any one of these" -> any. Several top-level conditions joined by "and" -> all. Keep the nesting exactly as said.
- Numbers are written in digits: copy them as JSON integers (keep negatives). "the number 1" -> 1 (integer). "the string "7000"" -> "7000" (string). true/false are JSON booleans; null is null.
- Quoted open text ("Cash", "GROCERY", Bangla words) -> copy exactly inside the quotes, same case and spacing.
- Plain words for enums map to the exact code: segments STUDENT, SALARIED, BUSINESS, ELDERLY, EXPAT_FAMILY, GENERAL ("elderly customers" -> "ELDERLY"); age bands "18-25","26-35","36-45","46-59","60+" ("aged 60 or more" -> "60+"); rails NPSB, BEFTN, RTGS, INTERNAL ("sent by RTGS"); entry modes ONLINE, POS; verdicts FRAUD, LEGIT; event types (see below) for event.type.
- "it's a transfer to a payee they have never paid before" -> just {"fact":"counterparty.is_new","op":"eq","value":true}.
- When the text names the kind of event ("it is a card payment", "an MFS cash-out"), use event.type with the code.
- Outcome: decision words approve/hold/decline; reason "as an account takeover" ACCOUNT_TAKEOVER, "as mule activity" MULE_ACTIVITY, "as a social engineering scam" SOCIAL_ENGINEERING_SCAM, "as card testing" CARD_TESTING, "as a dormant reactivation" DORMANT_REACTIVATION, "with no fraud reason" NONE; "freeze the account" -> freeze true (else false); "don't check any further rules" -> stop true; "keep checking the rest" -> stop false.
- A comparison's value is always a literal (number, string, boolean, null or list). If the text compares with something that is not a literal (for example "90 percent of the balance" or "more than the average"), and no single keyword below means exactly that, the leaf is undefined: use "undefined.<short_snake_name>".
- If the text mentions something NOT defined below (a risk score, a feature over a window that does not exist, an unknown field) use the fact name "undefined.<short_snake_name>" and keep the comparison as said. Never substitute a similar keyword with a different window or a different key.
- Pick features by EXACT meaning: what is counted, which event kinds, same account vs same customer vs same card vs same device vs same payee, the window in minutes, and whether the current event counts ("including this one" / "this one included" means INCL; "before this one", "earlier", "not counting this one" means excl).

EVENT TYPE CODES: LOGIN (login), DEVICE_CHANGE (device change), SIM_SWAP (SIM swap), PASSWORD_RESET (password reset), BENEFICIARY_ADD (beneficiary add), TRANSFER (transfer), MFS_CASHOUT (MFS cash-out), CARD_TXN (card payment), BILL_PAY (bill payment), SALARY_CREDIT (salary credit), REMITTANCE_IN (incoming remittance), ANALYST_VERDICT (analyst verdict).

EVENT FIELDS (read from the current event): event.type, event.amount, event.account_id, event.customer.id, event.customer.segment, event.customer.age_band, event.customer.account_age_days (days since the account was opened), event.customer.last_active_days (days since the customer was last active before tonight), event.customer.avg_monthly_out (average monthly outgoing amount), event.customer.home_geo (usual city/district), event.geo (where this event was made), event.device_id, event.rail, event.memo (free text the customer wrote), event.counterparty.account_id, event.counterparty.bank, event.counterparty.name, event.counterparty.first_seen, event.agent_id (MFS agent), event.card_id, event.merchant.id, event.merchant.category (what the merchant sells), event.merchant.country, event.entry_mode, event.biller_category, event.source (who paid the salary), event.source_country (remittance origin), event.success, event.old_device_id, event.new_device_id, event.method (password reset method), event.beneficiary.account_id, event.beneficiary.bank, event.beneficiary.name, event.ref_seq, event.verdict.

BUILT-IN FACTS:
- account.balance: what the customer could still spend from the account just before this event (available balance).
- txn.hour: the hour (0-23) a clock in Dhaka showed when the event happened.
- txn.geo_is_home: whether the event was made in the customer's usual city/district (boolean).
- txn.amount_pct_of_monthly_avg: the amount as a whole percentage of the customer's average monthly outgoing amount.
- counterparty.is_new: whether the payee has never been paid by this customer before (boolean).
- counterparty.first_seen_days: how many days ago the customer first paid this payee.
- counterparty.confirmed_fraud: whether the analysts have confirmed this payee as a fraudster (boolean).
- counterparty.mins_since_beneficiary_add: full minutes since this customer last added this payee as a beneficiary.
""" + FEATURE_DOC + """
EXAMPLE
Input rule R-ATO-02: "Decline it as an account takeover and freeze the account when three things come together: the customer's latest SIM swap was 60 minutes ago or less, it's a transfer to a payee this customer has never paid before, and either the amount is at least 50000 Taka or this account already made at least 1 outgoing payment (a transfer, MFS cash-out, card payment or bill payment) in the 10 minutes before this one. Once that matches, don't check any further rules."
Output: {"id":"R-ATO-02","when":{"all":[{"fact":"f.mins_since_sim_swap","op":"lte","value":60},{"fact":"counterparty.is_new","op":"eq","value":true},{"any":[{"fact":"event.amount","op":"gte","value":50000},{"fact":"f.out_count_10m","op":"gte","value":1}]}]},"then":{"decision":"DECLINE","reason":"ACCOUNT_TAKEOVER","freeze":true},"stop":true}
Input rule R-ATO-03: "If the customer has failed to log in 2 or more times in the 45 minutes before this event, and their SIM was swapped 60 minutes ago or less, hold it for the analysts as an account takeover, and keep checking the rest."
Output: {"id":"R-ATO-03","when":{"all":[{"fact":"f.failed_logins_45m","op":"gte","value":2},{"fact":"f.mins_since_sim_swap","op":"lte","value":60}]},"then":{"decision":"HOLD","reason":"ACCOUNT_TAKEOVER","freeze":false},"stop":false}

Return only the JSON object."""


# ------------------------------------------------------------------ LLM call
async def call_llm(user_text, model, timeout=30.0):
    MODEL = model
    if not API_KEY:
        raise RuntimeError("LLM_API_KEY is not set")
    async with httpx.AsyncClient(timeout=timeout) as client:
        if PROVIDER == "gemini":
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
            body = {"systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                    "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                    "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
            r = await client.post(url, json=body, headers={"x-goog-api-key": API_KEY})
            r.raise_for_status()
            parts = r.json()["candidates"][0]["content"]["parts"]
            return "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if PROVIDER == "openai":
            body = {"model": MODEL, "response_format": {"type": "json_object"},
                    "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                                 {"role": "user", "content": user_text}]}
            r = await client.post("https://api.openai.com/v1/chat/completions", json=body,
                                  headers={"Authorization": f"Bearer {API_KEY}"})
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
        if PROVIDER == "anthropic":
            body = {"model": MODEL, "max_tokens": 4000, "temperature": 0, "system": SYSTEM_PROMPT,
                    "messages": [{"role": "user", "content": user_text}]}
            r = await client.post("https://api.anthropic.com/v1/messages", json=body,
                                  headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01"})
            r.raise_for_status()
            return "".join(b.get("text", "") for b in r.json()["content"])
    raise RuntimeError(f"unknown LLM_PROVIDER {PROVIDER}")


def extract_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    start = text.find("{")
    end = text.rfind("}")
    return json.loads(text[start:end + 1])


# ------------------------------------------------------------------ deterministic outcome parsing
REASON_PHRASES = [
    (r"account takeover", "ACCOUNT_TAKEOVER"), (r"mule activity", "MULE_ACTIVITY"),
    (r"social engineering scam", "SOCIAL_ENGINEERING_SCAM"), (r"card testing", "CARD_TESTING"),
    (r"dormant reactivation", "DORMANT_REACTIVATION"), (r"no fraud reason", "NONE"),
]


def parse_outcome(text):
    """The outcome words are fixed by the conventions, so read them without the LLM."""
    t = re.sub(r'"[^"]*"|“[^”]*”', '""', text).lower().replace("’", "'")
    out = {}
    decs = set()
    for word, d in (("approve", "APPROVE"), ("hold", "HOLD"), ("decline", "DECLINE")):
        if re.search(rf"\b{word}\b", t):
            decs.add(d)
    if len(decs) == 1:
        out["decision"] = decs.pop()
    reasons = {code for pat, code in REASON_PHRASES if re.search(pat, t)}
    if len(reasons) == 1:
        out["reason"] = reasons.pop()
    out["freeze"] = bool(re.search(r"\bfreeze\b", t))
    stop_t = bool(re.search(r"(don't|do not|dont) check any further", t))
    stop_f = bool(re.search(r"keep checking", t))
    if stop_t != stop_f:
        out["stop"] = stop_t
    return out


# ------------------------------------------------------------------ validation / normalisation
def clean_cond(c, depth=0):
    if not isinstance(c, dict) or depth > 8:
        raise ValueError("bad condition")
    if "all" in c:
        return {"all": [clean_cond(x, depth + 1) for x in (c["all"] or [])]}
    if "any" in c:
        return {"any": [clean_cond(x, depth + 1) for x in (c["any"] or [])]}
    if "not" in c:
        return {"not": clean_cond(c["not"], depth + 1)}
    fact, op = c.get("fact"), c.get("op")
    if not isinstance(fact, str) or op not in OPS:
        raise ValueError(f"bad leaf {c}")
    if fact.startswith("f.") and fact not in FEATURES:
        fact = "undefined." + fact[2:]
    return {"fact": fact, "op": op, "value": c.get("value")}


def finish_rule(src, compiled):
    then = dict(compiled.get("then") or {})
    det = parse_outcome(src["text"])
    for k in ("decision", "reason"):
        if k in det:
            then[k] = det[k]
    then["freeze"] = det["freeze"] and then.get("decision") == "DECLINE"
    stop = det.get("stop", bool(compiled.get("stop")))
    if then.get("decision") not in DECISIONS or then.get("reason") not in REASONS:
        raise ValueError("bad outcome")
    return {"id": src["id"], "priority": src.get("priority", 0), "enabled": src.get("enabled", True),
            "when": clean_cond(compiled.get("when")), "then": then, "stop": stop, "text": src["text"]}


# ------------------------------------------------------------------ public API
_cache = {}        # rule text -> compiled (without id/priority/enabled)
_inflight = {}     # frozenset(texts) -> task


HEDGE_AFTER = 5.0   # seconds before a second model is started in parallel


async def _one_attempt(user, items, model):
    raw = await call_llm(user, model)
    data = extract_json(raw)
    out_rules = data.get("rules") if isinstance(data, dict) else data
    by_id = {r.get("id"): r for r in out_rules if isinstance(r, dict)}
    result = {}
    for it in items:
        r = by_id.get(it["id"])
        if r is None:
            raise ValueError(f"missing rule {it['id']}")
        result[it["text"]] = finish_rule(it, r)
    return result


async def _compile_texts(items):
    """items: list of {id, text}. Returns dict text -> compiled rule body.
    Starts the first model; if it fails, or is slow, the next model is started in parallel.
    The first valid answer wins. Keeps retrying for COMPILE_GIVE_UP_AFTER seconds."""
    user = "Compile these rules:\n" + json.dumps(
        [{"id": i["id"], "text": i["text"]} for i in items], ensure_ascii=False, indent=1)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    give_up = t0 + COMPILE_GIVE_UP_AFTER
    attempt = 0
    running = set()
    last_err = None

    def launch():
        nonlocal attempt
        model = MODELS[attempt % len(MODELS)]
        attempt += 1
        task = asyncio.ensure_future(_one_attempt(user, items, model))
        task.model = model
        running.add(task)

    launch()
    try:
        while True:
            done, _ = await asyncio.wait(running, timeout=HEDGE_AFTER, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                running.discard(task)
                if task.exception() is None:
                    print(f"[compile] {len(items)} rule(s) by {task.model} in {loop.time() - t0:.1f}s", flush=True)
                    return task.result()
                last_err = task.exception()
                print(f"[compile] {task.model} failed: {last_err!r}", flush=True)
            if loop.time() > give_up:
                raise RuntimeError(f"compile failed: {last_err!r}")
            if done and not running and attempt % len(MODELS) == 0:
                await asyncio.sleep(min(3.0, 0.3 * attempt))   # every model failed once: brief back-off
            if len(running) < 2:
                launch()
    finally:
        for task in running:
            task.cancel()


CHUNK = 2   # rules per AI request


async def _compile_chunk(chunk):
    key = frozenset(r["text"] for r in chunk)
    task = _inflight.get(key)
    if task is None:
        task = asyncio.ensure_future(_compile_texts(chunk))
        _inflight[key] = task
        task.add_done_callback(lambda _t: _inflight.pop(key, None))
    return await asyncio.shield(task)


async def compile_ruleset(ruleset):
    """ruleset JSON from the grader -> {'version','default','rules':[compiled, sorted]}"""
    default = ruleset.get("default") or {"decision": "APPROVE", "reason": "NONE"}
    rules = [r for r in (ruleset.get("rules") or []) if r.get("enabled", True)]
    todo = [r for r in rules if r["text"] not in _cache]
    if todo:
        # small chunks compiled in parallel: much faster than one big request
        chunks = [todo[i:i + CHUNK] for i in range(0, len(todo), CHUNK)]
        results = await asyncio.gather(*(_compile_chunk(ch) for ch in chunks))
        for res in results:
            for text, body in res.items():
                _cache[text] = body
    compiled = []
    for r in rules:
        body = dict(_cache[r["text"]])
        body.update({"id": r["id"], "priority": r.get("priority", 0), "enabled": True})
        compiled.append(body)
        print(f"[compile] {r['id']}: {json.dumps({k: body[k] for k in ('when', 'then', 'stop')})}", flush=True)
    return {"version": ruleset.get("version"), "default": default, "rules": sort_rules(compiled)}
