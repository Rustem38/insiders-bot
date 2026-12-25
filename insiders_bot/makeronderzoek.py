"""Onderzoek (24-12, Rus akkoord): één coin-maker uitpluizen. (`makeronderzoek <wallet>`) Alleen lezen, niets kopen.

Bewaart per coin die hij maakte de eerste trades en steekproeven later op de dag, zijn geldstromen, die van zijn financier,
en wie de vaste vroege kopers betaalde. Uitkomst: data/maker/<wallet>.json.gz; de conclusies trekken we met de hand.
"""
import gzip
import json
import os
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .connecties import history
from .sidewallets import counterparties

DAYS, PAGES, FIRST = 7, 60, 1000
LATER = (300, 900, 1800, 3600, 3 * 3600, 12 * 3600)      # steekproef van 100 trades vanaf zoveel seconden na de launch
EARLY = 5                                                 # 'mee in de eerste seconden'


def created(txs, w):
    """{mint: moment} van coins die deze wallet zelf maakte: in de maak-transactie komt de nieuwe coin voor het eerst voorbij."""
    out = {}
    for t in sorted(txs, key=lambda t: t.get("timestamp") or 0):
        if t.get("type") in ("CREATE", "TOKEN_MINT") and t.get("feePayer") == w and not t.get("transactionError"):
            for x in t.get("tokenTransfers") or []:
                if x.get("mint") and not x["mint"].startswith("So1111"):
                    out.setdefault(x["mint"], t["timestamp"])
    return out


def trades(h, mint, t0):
    def sigs(limit, gte=None):
        f = {"status": "succeeded", **({"blockTime": {"gte": gte}} if gte else {})}
        r = h._rpc("getTransactionsForAddress", [mint, {"transactionDetails": "signatures", "sortOrder": "asc", "limit": limit, "filters": f}])
        return [x["signature"] for x in (r or {}).get("data", [])]
    ss = dict.fromkeys(sigs(FIRST))
    n = len(ss)
    if n >= FIRST:                 # anders hebben we alles al
        for d in (d for d in LATER if t0 + d < time.time() - 60):      # jonge coin: later op de dag bestaat nog niet
            ss.update(dict.fromkeys(sigs(100, t0 + d)))
    sw = {s.signature + s.wallet: s for s in h.parse_signatures(list(ss), focus=mint)}.values()
    return n, [[s.timestamp - t0, s.wallet, s.side[0], round(s.sol_amount, 4), s.sol_amount / s.token_amount]
               for s in sorted(sw, key=lambda s: s.timestamp) if s.token_amount > 0]


def run(h, w, data_dir="data", now=None):
    now = now or time.time()
    txs = history(h, w, PAGES, now - DAYS * 86400)
    made = created(txs, w)
    print(f"{len(txs)} transacties, {len(made)} coins gemaakt")
    fin = h.funder(w)
    coins, fout = {}, []
    with ThreadPoolExecutor(8) as ex:
        jobs = {m: ex.submit(trades, h, m, t) for m, t in made.items()}
        for m, j in jobs.items():
            try:
                n, rows = j.result()
                coins[m] = {"t": made[m], "n": n, "trades": rows}
            except Exception as e:
                fout.append(f"{type(e).__name__} {str(e)[:90]}".replace(h.key, "***"))
        geld = {w: counterparties(txs, w)}
        if fin:
            geld[fin] = counterparties(history(h, fin, 10), fin)
        cnt = Counter(x for c in coins.values() for x in {r[1] for r in c["trades"] if r[0] <= EARLY and r[2] == "b"})
        ask = {x for x, n in cnt.most_common(40) if n >= 3} | {w, fin} | \
            {x for g in geld.values() for x, _ in sorted(g.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:15]}

        def funder(a):
            try:
                return a, h.funder(a)
            except Exception:
                return a, None
        funders = dict(ex.map(funder, sorted(a for a in ask if a)))
    os.makedirs(f"{data_dir}/maker", exist_ok=True)
    with gzip.open(f"{data_dir}/maker/{w}.json.gz", "wt") as f:
        json.dump({"t": int(now), "wallet": w, "coins": coins, "geld": geld, "financier": funders, "fouten": fout}, f)
    print(f"klaar in {time.time() - now:.0f} s, {len(fout)} mislukt {fout[:2]}")
