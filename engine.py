"""Night Watch engine: facts, features, rule evaluation and the bank ledger."""
import unicodedata
from datetime import datetime, date

MONEY_IN = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
OUT_TYPES = MONEY_OUT
SEVERITY = {"APPROVE": 0, "HOLD": 1, "DECLINE": 2}


# ---------------------------------------------------------------- helpers
def parse_ts(s):
    """'2026-12-10T23:20:00+06:00' -> epoch seconds."""
    return datetime.fromisoformat(s).timestamp()


def get_path(obj, path):
    """Dotted path lookup in nested dicts. Returns None when absent or null."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def same_type(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if is_num(a) and is_num(b):
        return True
    if isinstance(a, str) and isinstance(b, str):
        return True
    return False


def typed_key(v):
    """Values of different types differ (used for distinct counts)."""
    if isinstance(v, bool):
        return ("bool", v)
    if is_num(v):
        return ("num", v)
    if isinstance(v, str):
        return ("str", v)
    return ("other", repr(v))


def key_equal(a, b):
    return a is not None and b is not None and same_type(a, b) and a == b


# ---------------------------------------------------------------- features
# kind: count | distinct | sum | max | mins_since | last
def _feat(kind, types, key, window=None, inc=False, filt=None, field=None):
    return {"kind": kind, "types": set(types), "key": key, "window": window,
            "inc": inc, "filt": filt, "field": field}


OUT4 = ["TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"]
FEATURES = {
    "f.agents_90m": _feat("distinct", ["MFS_CASHOUT"], "account_id", 90, True, field="agent_id"),
    "f.bills_20m": _feat("count", ["BILL_PAY"], "account_id", 20),
    "f.card_30m": _feat("count", ["CARD_TXN"], "card_id", 30),
    "f.card_cnt_5m": _feat("count", ["CARD_TXN"], "card_id", 5),
    "f.card_count_10m": _feat("count", ["CARD_TXN"], "card_id", 10),
    "f.card_max_120m": _feat("max", ["CARD_TXN"], "card_id", 120, True, field="amount"),
    "f.card_max_30m": _feat("max", ["CARD_TXN"], "card_id", 30, field="amount"),
    "f.card_txn_15m": _feat("count", ["CARD_TXN"], "card_id", 15),
    "f.cash_count_60m": _feat("count", ["MFS_CASHOUT"], "customer.id", 60),
    "f.cash_max_45m": _feat("max", ["MFS_CASHOUT"], "account_id", 45, field="amount"),
    "f.cashouts_10m": _feat("count", ["MFS_CASHOUT"], "account_id", 10),
    "f.cp_senders_30m": _feat("distinct", ["TRANSFER"], "counterparty.account_id", 30, True, field="account_id"),
    "f.cust_amt_60m": _feat("sum", ["TRANSFER", "LOGIN"], "customer.id", 60, field="amount"),
    "f.dev_big_60m": _feat("count", ["TRANSFER", "MFS_CASHOUT"], "device_id", 60,
                           filt=lambda e: is_num(e.get("amount")) and e.get("amount") >= 10000),
    "f.dev_fail_30m": _feat("count", ["LOGIN"], "device_id", 30, filt=lambda e: e.get("success") is False),
    "f.dev_people_60m": _feat("distinct", ["LOGIN", "TRANSFER"], "device_id", 60, field="customer.id"),
    "f.devices_60m": _feat("distinct", ["LOGIN"], "customer.id", 60, field="device_id"),
    "f.failed_25m": _feat("count", ["LOGIN"], "customer.id", 25, filt=lambda e: e.get("success") is False),
    "f.last_memo": _feat("last", ["TRANSFER"], "account_id", field="memo"),
    "f.last_out_memo": _feat("last", ["TRANSFER", "MFS_CASHOUT"], "account_id", field="memo"),
    "f.last_reset_method": _feat("last", ["PASSWORD_RESET"], "customer.id", field="method"),
    "f.mins_since_device_change": _feat("mins_since", ["DEVICE_CHANGE"], "customer.id"),
    "f.mins_since_fail": _feat("mins_since", ["LOGIN"], "customer.id", filt=lambda e: e.get("success") is False),
    "f.mins_since_login": _feat("mins_since", ["LOGIN"], "customer.id", filt=lambda e: e.get("success") is True),
    "f.mins_since_out": _feat("mins_since", OUT4, "account_id"),
    "f.mins_since_reset": _feat("mins_since", ["PASSWORD_RESET"], "customer.id"),
    "f.mins_since_sim_swap": _feat("mins_since", ["SIM_SWAP"], "customer.id"),
    "f.new_device": _feat("last", ["DEVICE_CHANGE"], "customer.id", field="new_device_id"),
    "f.out_cnt_60m": _feat("count", OUT4, "account_id", 60),
    "f.out_new_sum_90m": _feat("sum", ["TRANSFER"], "account_id", 90, field="amount",
                               filt=lambda e: get_path(e, "counterparty.first_seen") is None),
    "f.out_sum_30m_inc": _feat("sum", OUT4, "account_id", 30, True, field="amount"),
    "f.payers_60m": _feat("distinct", ["TRANSFER"], "counterparty.account_id", 60, field="account_id"),
    "f.senders_15m": _feat("distinct", ["TRANSFER"], "counterparty.account_id", 15, True, field="account_id"),
    "f.senders_to_cp_60m": _feat("distinct", ["TRANSFER"], "counterparty.account_id", 60, True, field="account_id"),
    "f.small_card_10m": _feat("count", ["CARD_TXN"], "card_id", 10,
                              filt=lambda e: is_num(e.get("amount")) and e.get("amount") <= 100),
    "f.tr_max_60m": _feat("max", ["TRANSFER"], "account_id", 60, field="amount"),
}
for _n in (20, 30, 45, 60):
    FEATURES[f"f.failed_logins_{_n}m"] = _feat("count", ["LOGIN"], "customer.id", _n,
                                               filt=lambda e: e.get("success") is False)
for _n in (10, 15, 20, 25, 30):
    FEATURES[f"f.out_count_{_n}m"] = _feat("count", OUT4, "account_id", _n)
for _n in (15, 30, 60, 90):
    FEATURES[f"f.out_sum_{_n}m"] = _feat("sum", OUT4, "account_id", _n, field="amount")

BUILTINS = {"account.balance", "txn.hour", "txn.geo_is_home", "txn.amount_pct_of_monthly_avg",
            "counterparty.is_new", "counterparty.first_seen_days", "counterparty.confirmed_fraud",
            "counterparty.mins_since_beneficiary_add"}


def compute_feature(name, ev, history):
    spec = FEATURES[name]
    key = spec["key"]
    kv = get_path(ev, key)
    if kv is None:
        return None
    t = ev["_t"]
    w = spec["window"]
    filt = spec["filt"]

    def ok(e):
        if e["type"] not in spec["types"]:
            return False
        if not key_equal(get_path(e, key), kv):
            return False
        if w is not None and not (t - w * 60 <= e["_t"] <= t):
            return False
        if filt is not None and not filt(e):
            return False
        return True

    cands = [e for e in history if ok(e)]
    if spec["inc"] and ok(ev):
        cands.append(ev)
    kind = spec["kind"]
    field = spec["field"]
    if kind == "count":
        return len(cands)
    if kind == "distinct":
        return len({typed_key(get_path(e, field)) for e in cands if get_path(e, field) is not None})
    if kind == "sum":
        return sum(get_path(e, field) for e in cands if is_num(get_path(e, field)))
    if kind == "max":
        vals = [get_path(e, field) for e in cands if is_num(get_path(e, field))]
        return max(vals) if vals else None
    if kind == "mins_since":
        if not cands:
            return None
        return int((t - cands[-1]["_t"]) // 60)
    if kind == "last":
        if not cands:
            return None
        return get_path(cands[-1], field)
    return None


# ---------------------------------------------------------------- facts
class FactContext:
    def __init__(self, ev, sess):
        self.ev = ev
        self.sess = sess
        self.cache = {}

    def get(self, name):
        if name in self.cache:
            return self.cache[name]
        v = self._compute(name)
        self.cache[name] = v
        return v

    def _compute(self, name):
        ev, sess = self.ev, self.sess
        if not isinstance(name, str):
            return None
        if name.startswith("event."):
            v = get_path(ev, name[6:])
            if isinstance(v, list):
                return None
            return v
        if name in FEATURES:
            return compute_feature(name, ev, sess.history)
        t = ev["type"]
        out = t in MONEY_OUT
        if name == "account.balance":
            return sess.balances.get(ev.get("account_id")) if out else None
        if name == "txn.hour":
            return int(ev["ts"][11:13]) if out else None
        if name == "txn.geo_is_home":
            if not out or ev.get("geo") is None:
                return None
            return ev.get("geo") == get_path(ev, "customer.home_geo")
        if name == "txn.amount_pct_of_monthly_avg":
            if not out:
                return None
            avg = get_path(ev, "customer.avg_monthly_out") or 0
            return (ev["amount"] * 100) // max(1, avg)
        if t != "TRANSFER":
            return None
        cp = ev.get("counterparty") or {}
        if name == "counterparty.is_new":
            return cp.get("first_seen") is None
        if name == "counterparty.first_seen_days":
            fs = cp.get("first_seen")
            if fs is None:
                return None
            return (date.fromisoformat(ev["ts"][:10]) - date.fromisoformat(fs)).days
        if name == "counterparty.confirmed_fraud":
            return cp.get("account_id") in sess.fraud_payees
        if name == "counterparty.mins_since_beneficiary_add":
            cid = get_path(ev, "customer.id")
            acct = cp.get("account_id")
            last = None
            for e in sess.history:
                if (e["type"] == "BENEFICIARY_ADD" and key_equal(get_path(e, "customer.id"), cid)
                        and key_equal(get_path(e, "beneficiary.account_id"), acct)):
                    last = e
            if last is None:
                return None
            return int((ev["_t"] - last["_t"]) // 60)
        return None


def is_graded_fact(name):
    return isinstance(name, str) and (name in FEATURES or name in BUILTINS)


def facts_in(cond, out):
    if not isinstance(cond, dict):
        return
    if "all" in cond or "any" in cond:
        for c in cond.get("all", cond.get("any")) or []:
            facts_in(c, out)
    elif "not" in cond:
        facts_in(cond["not"], out)
    elif "fact" in cond:
        if cond["fact"] not in out:
            out.append(cond["fact"])


# ---------------------------------------------------------------- conditions
def _nfc_lower(s):
    return unicodedata.normalize("NFC", s).lower()


def eval_cond(cond, ctx):
    if not isinstance(cond, dict):
        return False
    if "all" in cond:
        return all(eval_cond(c, ctx) for c in (cond["all"] or []))
    if "any" in cond:
        return any(eval_cond(c, ctx) for c in (cond["any"] or []))
    if "not" in cond:
        return not eval_cond(cond["not"], ctx)
    v = ctx.get(cond.get("fact"))
    op = cond.get("op")
    val = cond.get("value")
    if op == "is_missing":
        return v is None
    if v is None:
        return False
    if op in ("eq", "neq"):
        if not same_type(v, val):
            return False
        return (v == val) if op == "eq" else (v != val)
    if op in ("gt", "gte", "lt", "lte"):
        if not (is_num(v) and is_num(val)):
            return False
        return {"gt": v > val, "gte": v >= val, "lt": v < val, "lte": v <= val}[op]
    if op in ("in", "not_in"):
        if not isinstance(val, list):
            return False
        hit = any(same_type(v, e) and v == e for e in val)
        return hit if op == "in" else not hit
    if op == "contains_any":
        if not isinstance(v, str) or not isinstance(val, list):
            return False
        hv = _nfc_lower(v)
        return any(isinstance(e, str) and _nfc_lower(e) in hv for e in val)
    return False


# ---------------------------------------------------------------- rule engine
def run_rules(ruleset, ctx):
    """ruleset: {'default': {...}, 'rules': [compiled rules sorted]}.
    Returns (decision, reason_codes, matched_rule_objs, facts)."""
    rules = [r for r in ruleset["rules"] if r.get("enabled", True)]
    # facts: every graded fact any enabled rule reads
    names = []
    for r in rules:
        facts_in(r.get("when"), names)
    facts = {n: ctx.get(n) for n in names if is_graded_fact(n)}

    matched = []
    for r in rules:
        if eval_cond(r.get("when"), ctx):
            matched.append(r)
            if r.get("stop"):
                break
    if not matched:
        d = ruleset["default"]
        return d.get("decision", "APPROVE"), [d.get("reason", "NONE")], [], facts
    # ASSUMPTION: the most severe matched decision wins (DECLINE > HOLD > APPROVE);
    # reason codes = reasons of the matched rules with that decision, in evaluation order.
    decision = max((r["then"]["decision"] for r in matched), key=lambda d: SEVERITY.get(d, 0))
    reasons = []
    for r in matched:
        if r["then"]["decision"] == decision:
            rc = r["then"].get("reason", "NONE")
            if rc not in reasons:
                reasons.append(rc)
    if len(reasons) > 1 and "NONE" in reasons:
        reasons.remove("NONE")
    return decision, reasons or ["NONE"], matched, facts


def sort_rules(rules):
    return sorted(rules, key=lambda r: (r.get("priority", 0), r.get("id", "")))
