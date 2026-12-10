"""Replay a practice night against your service and compare every answer.

Usage:  py test_night.py http://127.0.0.1:8000 Night_Watch_Night_0.json
        py test_night.py https://your-app.up.railway.app Night_Watch_Night_0.json
"""
import asyncio
import json
import sys
import uuid

import httpx

GRADED = ["decision", "reason_codes", "matched_rules", "actions", "balance_after"]


def compare(exp_status, exp_body, status, body):
    problems = []
    if status != exp_status:
        problems.append(f"status {status} != expected {exp_status}")
    if not isinstance(body, dict):
        return problems + ["body is not JSON object"]
    if "error" in exp_body:
        if body.get("error") != exp_body["error"]:
            problems.append(f"error {body.get('error')} != expected {exp_body['error']}")
        return problems
    for f in GRADED:
        if f in exp_body and exp_body[f] is not None and body.get(f) != exp_body[f]:
            problems.append(f"{f}: got {body.get(f)!r} expected {exp_body[f]!r}")
    for k, v in (exp_body.get("facts") or {}).items():
        got = (body.get("facts") or {}).get(k, "<absent>")
        if got != v or type(got) is not type(v):
            problems.append(f"facts[{k}]: got {got!r} expected {v!r}")
    return problems


async def main(base, path):
    night = json.load(open(path, encoding="utf-8"))
    sid = "TEST-" + uuid.uuid4().hex[:8]       # fresh session every run
    waves = night.get("waves", [])
    deliveries = night["deliveries"]
    ok = bad = 0
    async with httpx.AsyncClient(base_url=base, timeout=10) as client:
        r = await client.get("/health")
        print("health:", r.status_code, r.text)

        async def send(d):
            ev = dict(d["event"])
            ev["session_id"] = sid
            r = await client.post("/decide", content=json.dumps(ev, ensure_ascii=False),
                                  headers={"content-type": "application/json"})
            try:
                body = r.json()
            except Exception:
                body = r.text
            return d, r.status_code, body

        i = 0
        while i < len(deliveries):
            d = deliveries[i]
            if d.get("wave", "seq") == "seq" or "block" not in d:
                batch = [d]
                i += 1
            else:
                blk = d["block"]
                batch = []
                while i < len(deliveries) and deliveries[i].get("block") == blk and deliveries[i].get("wave") == d["wave"]:
                    batch.append(deliveries[i])
                    i += 1
                order = waves[blk].get("order") if blk < len(waves) else None
                if order:
                    by_seq = {}
                    for x in batch:
                        by_seq.setdefault(x["event"]["seq"], []).append(x)
                    batch = [by_seq[s].pop(0) for s in order if by_seq.get(s)] + \
                            [x for lst in by_seq.values() for x in lst]

            async def staggered(k, x):
                await asyncio.sleep(0.03 * k)
                return await send(x)

            results = await asyncio.gather(*(staggered(k, x) for k, x in enumerate(batch)))
            for dd, status, body in sorted(results, key=lambda r: r[0]["event"].get("seq", 0)):
                probs = compare(dd["status"], dd["body"], status, body)
                seq = dd["event"].get("seq")
                if probs:
                    bad += 1
                    print(f"FAIL seq {seq} ({dd['event'].get('type')}):")
                    for p in probs:
                        print("    ", p)
                    print("     got:", json.dumps(body, ensure_ascii=False)[:600])
                else:
                    ok += 1
                    print(f"ok   seq {seq} ({dd['event'].get('type')})")
    print(f"\n{ok} passed, {bad} failed")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
