"""Check how each AI model translates tricky rule texts.
Usage: py compile_check.py https://your-app.up.railway.app
"""
import json
import sys

import httpx

T = lambda f, o, v: {"fact": f, "op": o, "value": v}
CASES = [
    ("C1", "If it is not the case that both the payment is sent by RTGS and the amount is more than 200000 Taka, and the customer is elderly, hold it for the analysts as a social engineering scam, and keep checking the rest.",
     {"all": [{"not": {"all": [T("event.rail", "eq", "RTGS"), T("event.amount", "gt", 200000)]}},
              T("event.customer.segment", "eq", "ELDERLY")]}, ("HOLD", "SOCIAL_ENGINEERING_SCAM", False, False)),
    ("C2", "Decline it as card testing and freeze the account, and don't check any further rules, when the same card was used for 3 or more card payments of 100 Taka or less in the 10 minutes before this one.",
     T("f.small_card_10m", "gte", 3), ("DECLINE", "CARD_TESTING", True, True)),
    ("C3", "When the memo contains any of these, ignoring case: \"invest\", \"বিকাশ\", \"lottery\", hold it as a social engineering scam and keep checking the rest.",
     T("event.memo", "contains_any", ["invest", "বিকাশ", "lottery"]), ("HOLD", "SOCIAL_ENGINEERING_SCAM", False, False)),
    ("C4", "If the customer's risk score is 80 or more, decline it as an account takeover and don't check any further rules.",
     T("undefined.risk_score", "gte", 80), ("DECLINE", "ACCOUNT_TAKEOVER", False, True)),
    ("C5", "If the merchant's country is none of these: \"BD\", and the card was used in person, approve it with no fraud reason and keep checking the rest.",
     {"all": [T("event.merchant.country", "not_in", ["BD"]), T("event.entry_mode", "eq", "POS")]}, ("APPROVE", "NONE", False, False)),
    ("C6", "Hold it for the analysts as mule activity and keep checking the rest if either 3 or more different accounts have sent transfers to this payee in the 60 minutes before this event, this one included, or the payee has been confirmed as a fraudster by the analysts.",
     {"any": [T("f.senders_to_cp_60m", "gte", 3), T("counterparty.confirmed_fraud", "eq", True)]}, ("HOLD", "MULE_ACTIVITY", False, False)),
    ("C7", "If the account has been inactive for at least 365 days before tonight and the amount is at least 90 percent of the balance the customer could still spend before this payment, decline it as a dormant reactivation and don't check any further rules.",
     None, ("DECLINE", "DORMANT_REACTIVATION", False, True)),
    ("C8", "If whether the payee is new equals the number 1, decline it as mule activity, and keep checking the rest.",
     T("counterparty.is_new", "eq", 1), ("DECLINE", "MULE_ACTIVITY", False, False)),
    ("C9", "If the last password reset was done by \"CALL_CENTER\" and it happened 30 minutes ago or less, and the customer has logged in from 2 or more different devices in the 60 minutes before this event, hold it as an account takeover and keep checking the rest.",
     {"all": [T("f.last_reset_method", "eq", "CALL_CENTER"), T("f.mins_since_reset", "lte", 30), T("f.devices_60m", "gte", 2)]},
     ("HOLD", "ACCOUNT_TAKEOVER", False, False)),
    ("C10", "If the event happened at hour 1 or more and the hour is less than 5, and the account's outgoing payments (transfers, MFS cash-outs, card payments or bill payments) in the 30 minutes before this one, this one included, add up to 100000 Taka or more, decline it as an account takeover and don't check any further rules.",
     {"all": [T("txn.hour", "gte", 1), T("txn.hour", "lt", 5), T("f.out_sum_30m_inc", "gte", 100000)]}, ("DECLINE", "ACCOUNT_TAKEOVER", False, True)),
]


def norm(c):
    """Flatten nested all-of-all so equivalent shapes compare equal."""
    if isinstance(c, dict) and "all" in c:
        out = []
        for x in c["all"]:
            x = norm(x)
            out.extend(x["all"] if isinstance(x, dict) and "all" in x else [x])
        return {"all": out}
    if isinstance(c, dict) and "any" in c:
        return {"any": [norm(x) for x in c["any"]]}
    if isinstance(c, dict) and "not" in c:
        return {"not": norm(c["not"])}
    return c


base = sys.argv[1].rstrip("/")
ruleset = {"version": "X", "default": {"decision": "APPROVE", "reason": "NONE"},
           "rules": [{"id": cid, "priority": i, "enabled": True, "text": text} for i, (cid, text, _, _) in enumerate(CASES)]}
models = sys.argv[2:] or [None]
for m in models:
    body = {"rules": ruleset}
    if m:
        body["model"] = m
    r = httpx.post(base + "/debug/compile", json=body, timeout=120)
    for model, res in r.json().items():
        print(f"\n===== {model}  {res.get('seconds', '')}s")
        if "error" in res:
            print("  ERROR", res["error"])
            continue
        good = 0
        for cid, text, exp_when, exp_then in CASES:
            got = res["rules"][cid]
            then = (got["then"]["decision"], got["then"]["reason"], got["then"]["freeze"], got["stop"])
            ok_then = then == exp_then
            ok_when = exp_when is None or norm(got["when"]) == norm(exp_when)
            good += ok_then and ok_when
            mark = "ok " if ok_then and ok_when else "BAD"
            print(f"  {mark} {cid}: {json.dumps(got['when'], ensure_ascii=False)}" + ("" if ok_then else f"  then={then}"))
        print(f"  -> {good}/{len(CASES)} correct (C7 is shown for eyeballing only)")
