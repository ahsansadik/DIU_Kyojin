"""Night Watch - Byte City Bank real-time rule engine (RUET CSE Fest 2K27, Mission 01)."""
import asyncio
import json
import re
import time
from datetime import datetime, date

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import compiler
from engine import (MONEY_IN, MONEY_OUT, FactContext, get_path, parse_ts, run_rules)

app = FastAPI(title="Night Watch")

ACK = {"decision": "ACK", "reason_codes": ["NONE"], "matched_rules": [], "actions": []}
EVENT_TYPES = {"ANALYST_VERDICT", "BENEFICIARY_ADD", "BILL_PAY", "CARD_TXN", "DEVICE_CHANGE", "LOGIN",
               "MFS_CASHOUT", "PASSWORD_RESET", "REMITTANCE_IN", "RULES_UPDATE", "SALARY_CREDIT",
               "SESSION_END", "SESSION_START", "SIM_SWAP", "TRANSFER"}
RULES_WAIT = 7.0      # max seconds (from its arrival) an event waits for a ruleset that is still compiling
REQUEST_WAIT = 7.7    # never answer later than this (grader limit is 8 s)


def err(status, code):
    return JSONResponse(status_code=status, content={"error": code})


# ======================================================================= validation
class Invalid(Exception):
    def __init__(self, code):
        self.code = code


TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def v_str(v):
    if not isinstance(v, str):
        raise Invalid("INVALID_FIELD")


def v_int(minimum=None):
    def f(v):
        if not isinstance(v, int) or isinstance(v, bool):
            raise Invalid("INVALID_FIELD")
        if minimum is not None and v < minimum:
            raise Invalid("INVALID_FIELD")
    return f


def v_bool(v):
    if not isinstance(v, bool):
        raise Invalid("INVALID_FIELD")


def v_enum(*vals):
    def f(v):
        if not isinstance(v, str) or v not in vals:
            raise Invalid("INVALID_FIELD")
    return f


def v_ts(v):
    if not isinstance(v, str) or not TS_RE.match(v):
        raise Invalid("INVALID_FIELD")
    try:
        datetime.fromisoformat(v)
    except ValueError:
        raise Invalid("INVALID_FIELD")


def v_date_or_null(v):
    if v is None:
        return
    if not isinstance(v, str) or not DATE_RE.match(v):
        raise Invalid("INVALID_FIELD")
    try:
        date.fromisoformat(v)
    except ValueError:
        raise Invalid("INVALID_FIELD")


def v_obj(spec):
    def f(v):
        if not isinstance(v, dict):
            raise Invalid("INVALID_FIELD")
        check(v, spec)
    return f


def v_dict(v):
    if not isinstance(v, dict):
        raise Invalid("INVALID_FIELD")


def v_accounts(v):
    if not isinstance(v, list):
        raise Invalid("INVALID_FIELD")
    for a in v:
        if not isinstance(a, dict):
            raise Invalid("INVALID_FIELD")
        check(a, ACCOUNT_SPEC)


# spec entry: (field, validator, mode) mode: "req" | "opt" (may be absent/null) | "key" (key required, null ok)
def check(obj, spec):
    for field, fn, mode in spec:
        if field not in obj:
            if mode == "opt":
                continue
            raise Invalid("MISSING_FIELD")
        val = obj[field]
        if val is None:
            if mode in ("opt", "key"):
                continue
            raise Invalid("MISSING_FIELD")
        fn(val)


R, O, K = "req", "opt", "key"
CUSTOMER_SPEC = [("id", v_str, R),
                 ("segment", v_enum("STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"), R),
                 ("age_band", v_enum("18-25", "26-35", "36-45", "46-59", "60+"), R),
                 ("account_age_days", v_int(0), R), ("last_active_days", v_int(0), R),
                 ("avg_monthly_out", v_int(0), R), ("home_geo", v_str, R)]
CUST = ("customer", v_obj(CUSTOMER_SPEC), R)
ACCT = ("account_id", v_str, R)
AMOUNT = ("amount", v_int(1), R)
ACCOUNT_SPEC = [("account_id", v_str, R), ("customer_id", v_str, R), ("balance", v_int(), R)]
CONFIG_SPEC = [("night_start", v_ts, R), ("night_end", v_ts, R), ("hold_capacity_per_hour", v_int(0), R),
               ("gap_timeout_ms", v_int(0), R), ("accounts", v_accounts, R), ("rules", v_dict, R)]
TYPE_SPECS = {
    "ANALYST_VERDICT": [("ref_seq", v_int(1), R), ("verdict", v_enum("FRAUD", "LEGIT"), R)],
    "BENEFICIARY_ADD": [CUST, ("beneficiary", v_obj([("account_id", v_str, R), ("bank", v_str, R),
                                                     ("name", v_str, R)]), R)],
    "BILL_PAY": [CUST, ACCT, AMOUNT, ("biller_category", v_str, R)],
    "CARD_TXN": [CUST, ACCT, AMOUNT, ("card_id", v_str, R),
                 ("merchant", v_obj([("id", v_str, R), ("category", v_str, R), ("country", v_str, R)]), R),
                 ("entry_mode", v_enum("ONLINE", "POS"), R)],
    "DEVICE_CHANGE": [CUST, ("old_device_id", v_str, R), ("new_device_id", v_str, R)],
    "LOGIN": [CUST, ("device_id", v_str, R), ("geo", v_str, R), ("success", v_bool, R)],
    "MFS_CASHOUT": [CUST, ACCT, AMOUNT, ("agent_id", v_str, R), ("geo", v_str, R), ("memo", v_str, O)],
    "PASSWORD_RESET": [CUST, ("device_id", v_str, R), ("method", v_str, R)],
    "REMITTANCE_IN": [CUST, ACCT, AMOUNT, ("source_country", v_str, R)],
    "RULES_UPDATE": [("rules", v_dict, R)],
    "SALARY_CREDIT": [CUST, ACCT, AMOUNT, ("source", v_str, R)],
    "SESSION_END": [],
    "SESSION_START": [("config", v_obj(CONFIG_SPEC), R)],
    "SIM_SWAP": [CUST],
    "TRANSFER": [CUST, ACCT, AMOUNT, ("rail", v_enum("NPSB", "BEFTN", "RTGS", "INTERNAL"), R),
                 ("device_id", v_str, R), ("geo", v_str, R),
                 ("counterparty", v_obj([("account_id", v_str, R), ("bank", v_str, R), ("name", v_str, R),
                                         ("first_seen", v_date_or_null, K)]), R),
                 ("memo", v_str, O)],
}


def validate(ev):
    for f in ("session_id", "seq", "type", "ts", "received_at"):
        if f not in ev or ev[f] is None:
            raise Invalid("MISSING_FIELD")
    if not isinstance(ev["type"], str) or ev["type"] not in EVENT_TYPES:
        raise Invalid("UNKNOWN_TYPE")
    v_str(ev["session_id"])
    v_int(1)(ev["seq"])
    v_ts(ev["ts"])
    v_ts(ev["received_at"])
    check(ev, TYPE_SPECS[ev["type"]])


# ======================================================================= session state
class Session:
    def __init__(self, sid):
        self.sid = sid
        self.lock = asyncio.Lock()
        self.next_seq = 1
        self.done = {}        # seq -> (payload_key, status, body)
        self.pending = {}     # seq -> {"key", "event", "future", "arrived"}
        self.gap_task = None
        self.gap_seq = None
        self.compile_tasks = {}
        # bank state
        self.cfg = {}
        self.balances = {}
        self.frozen = set()
        self.holds = {}       # seq -> {"account", "amount", "to", "open"}
        self.fraud_payees = set()
        self.holds_per_hour = {}
        self.history = []
        self.decisions = {}   # seq -> final decision of money events
        self.events = {}      # seq -> processed event
        # rules: either a dict (compiled ruleset) or a pending {"task", "fallback"}
        self.live = {"default": {"decision": "APPROVE", "reason": "NONE"}, "rules": []}


SESSIONS = {}


def payload_key(ev):
    return json.dumps({k: v for k, v in ev.items() if k != "received_at"}, sort_keys=True, ensure_ascii=False)


# ======================================================================= ruleset handling
async def resolve_rules(sess, deadline):
    """Return the compiled live ruleset, waiting (bounded) for a compile in progress."""
    live = sess.live
    chain = []
    while isinstance(live, dict) and "task" in live:
        chain.append(live)
        live = live["fallback"]
    if not chain:
        return sess.live
    top = chain[0]
    try:
        timeout = max(0.05, deadline - time.monotonic())
        res = await asyncio.wait_for(asyncio.shield(top["task"]), timeout)
        sess.live = res
        return res
    except asyncio.TimeoutError:
        print(f"[{sess.sid}] ruleset still compiling; using previous rules for this event", flush=True)
    except Exception as e:
        print(f"[{sess.sid}] ruleset compile FAILED ({e!r}); previous rules stay in force", flush=True)
        sess.live = top["fallback"]
        return await resolve_rules(sess, deadline)
    # timed out: use the newest finished ruleset under it, without replacing
    for p in chain[1:]:
        if p["task"].done() and not p["task"].exception():
            return p["task"].result()
    return live


def start_compile(sess, seq, rules_json):
    if seq not in sess.compile_tasks:
        t = asyncio.ensure_future(compiler.compile_ruleset(rules_json))
        t.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
        sess.compile_tasks[seq] = t
    return sess.compile_tasks[seq]


# ======================================================================= processing one event (in seq order)
def explanation(decision, reasons, matched, facts):
    if matched:
        fx = ", ".join(f"{k}={json.dumps(v)}" for k, v in facts.items())
        ids = ", ".join(r["id"] for r in matched)
        return f"{decision} by {ids} ({', '.join(reasons)}); facts: {fx}."
    return f"{decision} ({', '.join(reasons)})"


async def wait_compile(task, deadline):
    """Give the compiler as much of this request's own time as possible (the answer is ACK anyway)."""
    try:
        await asyncio.wait_for(asyncio.shield(task), max(0.05, deadline - time.monotonic()))
    except Exception:
        pass


async def process(sess, ev, deadline):
    t = ev["type"]
    seq = ev["seq"]
    ev = dict(ev)
    ev["_t"] = parse_ts(ev["ts"])
    body = None
    status = 200

    if t == "SESSION_START":
        cfg = ev["config"]
        sess.cfg = cfg
        sess.balances = {a["account_id"]: a["balance"] for a in cfg["accounts"]}
        task = start_compile(sess, seq, cfg["rules"])
        await wait_compile(task, deadline)
        sess.live = {"task": task, "fallback": {"default": cfg["rules"].get("default")
                                                or {"decision": "APPROVE", "reason": "NONE"}, "rules": []}}
        body = dict(ACK)
    elif t == "RULES_UPDATE":
        task = start_compile(sess, seq, ev["rules"])
        await wait_compile(task, deadline)
        sess.live = {"task": task, "fallback": sess.live}
        body = dict(ACK)
    elif t == "ANALYST_VERDICT":
        ref = ev["ref_seq"]
        h = sess.holds.get(ref)
        if ref < seq and h and h["open"]:
            h["open"] = False
            if ev["verdict"] == "FRAUD":
                sess.balances[h["account"]] += h["amount"]
            elif h["to"]:
                sess.balances[h["to"]] = sess.balances.get(h["to"], 0) + h["amount"]
        refev = sess.events.get(ref)
        if ev["verdict"] == "FRAUD" and ref < seq and refev and refev["type"] == "TRANSFER":
            sess.fraud_payees.add(refev["counterparty"]["account_id"])
        body = dict(ACK)
    elif t in MONEY_IN:
        acct = ev["account_id"]
        sess.balances[acct] = sess.balances.get(acct, 0) + ev["amount"]
        body = {"decision": "APPROVE", "reason_codes": ["NONE"], "matched_rules": [], "actions": [],
                "balance_after": sess.balances[acct], "facts": {},
                "explanation": "Money coming in is always credited."}
    elif t in MONEY_OUT:
        body = await money_out(sess, ev, deadline)
    else:
        body = dict(ACK)

    sess.history.append(ev)
    sess.events[seq] = ev
    return status, body


async def money_out(sess, ev, deadline):
    acct = ev["account_id"]
    amount = ev["amount"]
    bal = sess.balances.get(acct, 0)
    if acct in sess.frozen:
        return {"decision": "DECLINE", "reason_codes": ["ACCOUNT_FROZEN"], "matched_rules": [], "actions": [],
                "balance_after": bal, "facts": {}, "explanation": "The source account is frozen."}
    if bal < amount:
        return {"decision": "DECLINE", "reason_codes": ["INSUFFICIENT_FUNDS"], "matched_rules": [],
                "actions": [], "balance_after": bal, "facts": {},
                "explanation": f"Available balance {bal} is lower than the amount {amount}."}
    ruleset = await resolve_rules(sess, deadline)
    ctx = FactContext(ev, sess)
    decision, reasons, matched, facts = run_rules(ruleset, ctx)
    matched_ids = [r["id"] for r in matched]
    expl = explanation(decision, reasons, matched, facts)

    if decision == "HOLD":
        hour = ev["ts"][:13]
        cap = sess.cfg.get("hold_capacity_per_hour", 0)
        if sess.holds_per_hour.get(hour, 0) >= cap:
            decision = "APPROVE"
            reasons = ["HOLD_CAPACITY_EXCEEDED"]
            expl += " Analyst hold capacity for this hour is used up, so it is approved."
        else:
            sess.holds_per_hour[hour] = sess.holds_per_hour.get(hour, 0) + 1

    actions = []
    if decision == "DECLINE" and any(r["then"]["decision"] == "DECLINE" and r["then"].get("freeze")
                                     for r in matched):
        actions = [{"type": "FREEZE", "account_id": acct}]
        sess.frozen.add(acct)

    internal_to = None
    if ev["type"] == "TRANSFER" and ev.get("rail") == "INTERNAL":
        internal_to = ev["counterparty"]["account_id"]
    if decision == "APPROVE":
        sess.balances[acct] = bal - amount
        if internal_to:
            sess.balances[internal_to] = sess.balances.get(internal_to, 0) + amount
    elif decision == "HOLD":
        sess.balances[acct] = bal - amount
        sess.holds[ev["seq"]] = {"account": acct, "amount": amount, "to": internal_to, "open": True}

    return {"decision": decision, "reason_codes": reasons, "matched_rules": matched_ids, "actions": actions,
            "balance_after": sess.balances[acct], "facts": facts, "explanation": expl}


# ======================================================================= ordering (out-of-order, gaps, duplicates)
async def drain(sess):
    """Process every pending event whose turn has come. Caller holds sess.lock."""
    while sess.next_seq in sess.pending:
        item = sess.pending.pop(sess.next_seq)
        seq = sess.next_seq
        try:
            status, body = await process(sess, item["event"], item["arrived"] + RULES_WAIT)
        except Exception as e:  # never let one bad event kill the night
            print(f"[{sess.sid}] seq {seq} crashed: {e!r}", flush=True)
            status, body = 200, dict(ACK)
        sess.done[seq] = (item["key"], status, body)
        sess.next_seq += 1
        if not item["future"].done():
            item["future"].set_result((status, body))
        for extra in item.get("dups", []):
            if not extra.done():
                extra.set_result((status, body))
    ensure_gap_timer(sess)


def ensure_gap_timer(sess):
    if sess.pending and sess.next_seq not in sess.pending:
        if sess.gap_seq != sess.next_seq or sess.gap_task is None or sess.gap_task.done():
            if sess.gap_task and not sess.gap_task.done():
                sess.gap_task.cancel()
            sess.gap_seq = sess.next_seq
            sess.gap_task = asyncio.ensure_future(gap_timeout(sess, sess.next_seq))
    elif sess.gap_task and not sess.gap_task.done():
        sess.gap_task.cancel()
        sess.gap_task = None
        sess.gap_seq = None


async def gap_timeout(sess, waiting_for):
    await asyncio.sleep(sess.cfg.get("gap_timeout_ms", 1500) / 1000.0)
    async with sess.lock:
        if sess.next_seq == waiting_for and waiting_for not in sess.pending and sess.pending:
            low = min(sess.pending)
            print(f"[{sess.sid}] giving up seq {waiting_for}..{low - 1}", flush=True)
            sess.next_seq = low
            sess.gap_task = None
            sess.gap_seq = None
            await drain(sess)


async def handle(ev, started):
    sid, seq = ev["session_id"], ev["seq"]
    sess = SESSIONS.get(sid)
    if ev["type"] == "SESSION_START" and sess is None:
        sess = Session(sid)
        SESSIONS[sid] = sess
    if sess is None:
        return err(400, "UNKNOWN_SESSION")
    if ev["type"] in MONEY_IN | MONEY_OUT and sess.balances and ev["account_id"] not in sess.balances:
        return err(400, "UNKNOWN_ACCOUNT")
    if (ev["type"] == "TRANSFER" and ev["rail"] == "INTERNAL" and sess.balances
            and ev["counterparty"]["account_id"] not in sess.balances):
        return err(400, "UNKNOWN_ACCOUNT")

    key = payload_key(ev)
    loop = asyncio.get_running_loop()
    async with sess.lock:
        if seq in sess.done:
            k, status, body = sess.done[seq]
            if k != key:
                return err(409, "PAYLOAD_MISMATCH")
            return JSONResponse(status_code=status, content=body)
        if seq in sess.pending:
            item = sess.pending[seq]
            if item["key"] != key:
                return err(409, "PAYLOAD_MISMATCH")
            fut = loop.create_future()
            item.setdefault("dups", []).append(fut)
        elif seq < sess.next_seq:
            return err(409, "STALE_SEQ")
        else:
            fut = loop.create_future()
            sess.pending[seq] = {"key": key, "event": ev, "future": fut, "arrived": started}
            # start compiling early so the rules are ready when their turn comes
            if ev["type"] == "RULES_UPDATE":
                start_compile(sess, seq, ev["rules"])
            elif ev["type"] == "SESSION_START":
                start_compile(sess, seq, ev["config"]["rules"])
            await drain(sess)
    try:
        remaining = max(0.05, started + REQUEST_WAIT - time.monotonic())
        status, body = await asyncio.wait_for(asyncio.shield(fut), remaining)
    except asyncio.TimeoutError:
        print(f"[{sid}] seq {seq} not answered in time", flush=True)
        return JSONResponse(status_code=200, content=dict(ACK))
    return JSONResponse(status_code=status, content=body)


# ======================================================================= HTTP
@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/decide")
async def decide(request: Request):
    started = time.monotonic()
    raw = await request.body()
    try:
        ev = json.loads(raw)
    except Exception:
        return err(400, "MALFORMED_JSON")
    if not isinstance(ev, dict):
        return err(400, "MALFORMED_JSON")
    try:
        validate(ev)
    except Invalid as e:
        return err(400, e.code)
    # SESSION_START needs a session to exist only after it is valid; other events need one already
    if ev["type"] != "SESSION_START" and ev["session_id"] not in SESSIONS:
        return err(400, "UNKNOWN_SESSION")
    return await handle(ev, started)


# ======================================================================= debugging aid (not used by the grader)
@app.post("/debug/compile")
async def debug_compile(request: Request):
    """Compile a ruleset and show the result, so we can check the AI's translations.
    Body: {"rules": <ruleset>, "model": optional model name}"""
    body = await request.json()
    items = [r for r in body["rules"]["rules"] if r.get("enabled", True)]
    models = [body["model"]] if body.get("model") else compiler.MODELS
    out = {}
    for m in models:
        t0 = time.monotonic()
        try:
            res = await compiler._one_attempt(
                "Compile these rules:\n" + json.dumps([{"id": i["id"], "text": i["text"]} for i in items],
                                                      ensure_ascii=False, indent=1), items, m)
            out[m] = {"seconds": round(time.monotonic() - t0, 1),
                      "rules": {i["id"]: {k: res[i["text"]][k] for k in ("when", "then", "stop")} for i in items}}
        except Exception as e:
            out[m] = {"error": repr(e)}
    return out
