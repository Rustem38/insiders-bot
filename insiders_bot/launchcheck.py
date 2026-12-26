"""Hoe liep een coin in de eerste seconden en minuten na het aanmaken? (alleen onderzoek)

Per coin: de eerste FIRST transacties, plus steekproeven later op de dag. Bewaart elke swap als
[seconde na de eerste transactie, blok-volgorde, "b"/"s", SOL, koers in SOL, wallet] in data/launchcheck.json.gz.
"""
import gzip
import json
import os
import time

FIRST = 600
LATER = (90, 120, 180, 240, 300, 420, 600, 900, 1200, 1800, 3600)


def coin(h, mint):
    def sigs(limit, gte=None):
        f = {"status": "succeeded", **({"blockTime": {"gte": gte}} if gte else {})}
        r = h._rpc("getTransactionsForAddress", [mint, {"transactionDetails": "signatures", "sortOrder": "asc", "limit": limit, "filters": f}])
        if r is None:
            raise RuntimeError("geen antwoord")
        return [(x["signature"], x.get("blockTime"), x.get("slot")) for x in r.get("data", [])]
    first = sigs(FIRST)
    if not first:
        return None
    t0, info = first[0][1], {s: (t, sl) for s, t, sl in first}
    if len(first) == FIRST:
        for d in LATER:
            if t0 + d > first[-1][1] and t0 + d < time.time() - 60:
                info.update({s: (t, sl) for s, t, sl in sigs(60, t0 + d)})
    plek = {s: i for i, s in enumerate(info)}
    sw = h.parse_signatures(list(info), focus=mint)
    rows = [[s.timestamp - t0, info.get(s.signature, (0, 0))[1], plek.get(s.signature, 0), s.side[0], round(s.sol_amount, 4),
             s.sol_amount / s.token_amount, s.wallet[:6]] for s in sw if s.token_amount > 0 and s.sol_amount > 0]
    return {"t0": t0, "slot0": first[0][2], "n": len(info), "wie": {s.wallet[:6]: s.wallet for s in sw}, "swaps": sorted(rows, key=lambda r: (r[0], r[1] or 0, r[2]))}


def begin(h, mint):
    """De eerste 4 transacties: [blok, seconde, wie tekent, welke opdrachten (uit de logs)]. Zit er tijd tussen pool en eerste koop?"""
    r = h._rpc("getTransactionsForAddress", [mint, {"transactionDetails": "signatures", "sortOrder": "asc", "limit": 4,
                                                    "filters": {"status": "succeeded"}}]) or {}
    out = []
    for x in r.get("data", []):
        tx = h._rpc("getTransaction", [x["signature"], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}]) or {}
        keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or [{}]
        logs = (tx.get("meta") or {}).get("logMessages") or []
        out.append([x.get("slot"), x.get("blockTime"), (keys[0].get("pubkey") or "?")[:6],
                    [y.split("Instruction: ")[1] for y in logs if "Instruction: " in y][:14]])
    return out


def run(h, mints, data_dir="data", budget_s=12 * 60):
    p = f"{data_dir}/launchcheck.json.gz"
    out = json.load(gzip.open(p, "rt")) if os.path.exists(p) else {}
    start = time.time()
    for m in mints:
        if m in out and "begin" not in out[m]:
            try:
                out[m]["begin"] = begin(h, m)
            except Exception as e:
                print(f"{m[:8]} begin fout: {type(e).__name__}")
        if m in out or time.time() - start > budget_s:
            continue
        try:
            c = coin(h, m)
            if c:
                out[m] = c
                print(m[:8], c["n"], "tx", len(c["swaps"]), "swaps")
        except Exception as e:
            print(f"{m[:8]} fout: {type(e).__name__}: {str(e)[:80].replace(h.key or '~', '***')}")
    with gzip.open(p, "wt") as f:
        json.dump(out, f)
