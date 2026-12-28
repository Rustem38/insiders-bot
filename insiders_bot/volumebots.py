"""Volumebots opsporen (Rus 28-12 05:53): wallets die in trendcoins steeds dezelfde coin kopen én weer verkopen.

zoek() leest de laatste transacties van de coins die nu in de trend staan en schrijft per coin elke wallet die daar minstens
MIN_RONDES keer kocht én verkocht naar data/volumebots_zoek.json.gz: {coin: {tx, van, tot, wie: {wallet: [koop, verkoop,
SOL gekocht, SOL verkocht, eerste, laatste]}}}. Alleen lezen.
"""
import gzip
import json
import time
from concurrent.futures import ThreadPoolExecutor

MIN_RONDES = 2


def rondes(swaps):
    """{wallet: [koop, verkoop, SOL gekocht, SOL verkocht, eerste, laatste]} van wallets die heen en weer handelen."""
    w = {}
    for s in swaps:
        r = w.setdefault(s.wallet, [0, 0, 0.0, 0.0, s.timestamp, s.timestamp])
        i = s.side != "buy"
        r[i] += 1
        r[2 + i] = round(r[2 + i] + s.sol_amount, 4)
        r[4], r[5] = min(r[4], s.timestamp), max(r[5], s.timestamp)
    return {a: r for a, r in w.items() if min(r[:2]) >= MIN_RONDES}


def zoek(h, data_dir="data", paginas=3, extra=40):
    from .connecties import history
    from .sources import parse_batch
    from .top10 import Top10
    t10, coins = Top10(h), {}
    haal = t10.g
    for duur in ("5m", "1h", "6h", "24h"):
        t10.g = lambda pad, duur=duur: haal(pad.replace("duration=24h", f"duration={duur}"))
        try:
            for c in t10.top():
                coins.setdefault(c[0], duur)
        except Exception as e:
            print(f"[trend {duur} mislukt: {type(e).__name__} {str(e)[:80]}]")
        time.sleep(3)
    with gzip.open(f"{data_dir}/server/data.json.gz", "rt") as f:
        gezien = json.load(f)["hunt"]["seen"]
    for m in sorted(gezien, key=lambda m: -gezien[m])[:extra]:
        coins.setdefault(m, "jacht")

    def een(m):
        try:
            txs = history(h, m, paginas)
            t = [x["timestamp"] for x in txs if x.get("timestamp")]
            return m, {"soort": coins[m], "tx": len(txs), "van": min(t, default=None), "tot": max(t, default=None),
                       "wie": rondes(parse_batch(txs, focus=m))}
        except Exception as e:
            print(f"[{m[:8]}: {type(e).__name__} {str(e)[:60]}]".replace(h.key, "***"))
            return m, None
    with ThreadPoolExecutor(6) as ex:
        uit = {m: v for m, v in ex.map(een, coins) if v}
    with gzip.open(f"{data_dir}/volumebots_zoek.json.gz", "wt") as f:
        json.dump(uit, f)
    print(len(uit), "coins,", len({a for v in uit.values() for a in v["wie"]}), "wallets die heen en weer handelen")
