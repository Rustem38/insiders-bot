"""Onderzoek (27-12, vraag van Rus): hoe snel na de start van een coin begint een volumebot? Alleen lezen, niets kopen.

Leest data/walletdiep/<wallet>.json.gz (eerst taak=walletdiep draaien) en zoekt per coin de eerste transactie (start) en het
begin van de PumpSwap-pool op. Uitkomst: data/botstart/<wallet>.json, per coin [eerste koop, prijs in SOL, start, pool].
"""
import gzip
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

from .honderd import _dex

GEEN_COIN = {"So11111111111111111111111111111111111111112", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
             "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
MAX_COINS = 300


def eerste_kopen(txs):
    """{coin: (moment, SOL per token)} van de eerste koop van deze wallet binnen de gelezen geschiedenis."""
    out = {}
    for x in sorted((x for x in txs if x["t"] and not x["fout"]), key=lambda x: x["t"]):
        sol = -(x["sol"] + x["tok"].get("So11111111111111111111111111111111111111112", 0))
        for m, v in x["tok"].items():
            if m not in GEEN_COIN and v > 0 and sol > 0 and m not in out:
                out[m] = (x["t"], sol / v)
    return out


def start(h, mint):
    r = h._rpc("getTransactionsForAddress", [mint, {"transactionDetails": "signatures", "sortOrder": "asc", "limit": 1,
                                                    "filters": {"status": "succeeded"}}]) or {}
    return next((x.get("blockTime") for x in r.get("data", [])), None)


def run(helius, wallets, data_dir="data"):
    os.makedirs(f"{data_dir}/botstart", exist_ok=True)
    for w in wallets:
        with gzip.open(f"{data_dir}/walletdiep/{w}.json.gz", "rt") as f:
            txs = json.load(f)
        koop = dict(sorted(eerste_kopen(txs).items(), key=lambda k: -k[1][0])[:MAX_COINS])
        mints = list(koop)
        with ThreadPoolExecutor(6) as ex:
            t0 = dict(zip(mints, ex.map(lambda m: start(helius, m), mints)))
        pool = {}
        for i in range(0, len(mints), 30):
            for p in _dex(mints[i:i + 30]):
                m, t = (p.get("baseToken") or {}).get("address"), (p.get("pairCreatedAt") or 0) / 1000
                if p.get("dexId") == "pumpswap" and t and t < pool.get(m, 9e99):
                    pool[m] = t
        with open(f"{data_dir}/botstart/{w}.json", "w") as f:
            json.dump({"vanaf": min(x["t"] for x in txs if x["t"]), "coins": {m: [*koop[m], t0[m], pool.get(m)] for m in mints}}, f)
        print(f"{w[:6]}: {len(mints)} coins, start bekend {sum(bool(v) for v in t0.values())}, pool bekend {len(pool)}")


def grafiek(wallets, data_dir="data", budget_s=20 * 60):
    """1-minuutkoersen vanaf de eerste koop van de bot, voor coins die binnen de gelezen geschiedenis gemaakt zijn."""
    from .herbereken import candles_for, find_pools
    eind = time.time() + budget_s
    for w in wallets:
        with open(f"{data_dir}/botstart/{w}.json") as f:
            d = json.load(f)
        pad = f"{data_dir}/botstart/{w}.candles.json.gz"
        cache = {}
        if os.path.exists(pad):
            with gzip.open(pad, "rt") as f:
                cache = json.load(f)
        coins = {m: c[0] for m, c in d["coins"].items() if c[2] and c[2] >= d["vanaf"]}
        pools = find_pools([m for m in coins if m not in cache])
        for m, t in coins.items():
            if time.time() > eind:
                break
            try:
                candles_for(m, int(t), cache, pools.get(m))
            except Exception as e:
                print(f"[{m[:8]}: {type(e).__name__}: {e}]")
        with gzip.open(pad, "wt") as f:
            json.dump(cache, f)
        print(f"{w[:6]}: grafiek van {sum(bool(cache.get(m)) for m in coins)} van {len(coins)} coins")
