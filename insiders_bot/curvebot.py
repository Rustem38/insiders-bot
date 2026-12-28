"""Onderzoek (28-12, vraag van Rus): volumebot die al vóór de pool handelt, op de curve van Pump.fun. Alleen lezen.

Zo'n bot betaalt de kosten van heel veel transacties waarin andere wallets kopen en verkopen; zelf krijgt hij geen coins, dus
in zijn eigen geschiedenis zijn ze niet te zien. Daarom een gelijkmatige greep uit zijn transacties, gelezen uit de logs.
Uitkomst: data/curvebot/<wallet>.json.gz: {van, tot, aantal, greep, coins: {coin: {"r": [[tijd, koop, SOL in curve, coins in
curve]], "w": {wallet: aantal}, "curve": stand nu}}}
"""
import base64
import gzip
import json
import os
from concurrent.futures import ThreadPoolExecutor

from .chainprice import PUMP, b58decode, pda
from .vroegebots import curve_trades, lees_curve


def handtekeningen(h, w, sinds):
    uit, voor = [], None
    while True:
        r = h._rpc("getSignaturesForAddress", [w, {"limit": 1000, **({"before": voor} if voor else {})}]) or []
        uit += [(x["blockTime"], x["signature"]) for x in r if not x.get("err") and x.get("blockTime")]
        if len(r) < 1000 or (r[-1].get("blockTime") or 0) < sinds:
            return [x for x in uit if x[0] >= sinds]
        voor = r[-1]["signature"]


def run(h, w, uren=6.0, greep=9000, data_dir="data"):
    import time
    sig = handtekeningen(h, w, time.time() - uren * 3600)[::-1]
    proef = sig[::max(1, len(sig) // greep)]

    def haal(x):
        try:
            tx = h._rpc("getTransaction", [x[1], {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}])
            return x[0], curve_trades((tx.get("meta") or {}).get("logMessages"))
        except Exception:
            return x[0], None
    coins, mis = {}, 0
    with ThreadPoolExecutor(40) as ex:
        for t, tr in ex.map(haal, proef):
            mis += tr is None
            for j in tr or []:
                c = coins.setdefault(j["mint"], {"r": [], "w": {}})
                c["r"].append([t, int(j["koop"]), round(j["pool"]["n_sol"], 3), round(j["pool"]["n_coin"])])
                c["w"][j["wallet"]] = c["w"].get(j["wallet"], 0) + 1
    ms = list(coins)
    for i in range(0, len(ms), 100):
        r = h._rpc("getMultipleAccounts", [[pda([b"bonding-curve", b58decode(m)], PUMP) for m in ms[i:i + 100]], {"encoding": "base64"}])["value"]
        for m, v in zip(ms[i:i + 100], r):
            coins[m]["curve"] = lees_curve(base64.b64decode(v["data"][0])) if v else None
    os.makedirs(f"{data_dir}/curvebot", exist_ok=True)
    with gzip.open(f"{data_dir}/curvebot/{w}.json.gz", "wt") as f:
        json.dump({"van": sig[0][0] if sig else None, "tot": sig[-1][0] if sig else None, "aantal": len(sig), "greep": len(proef), "mis": mis, "coins": coins}, f)
    print(f"{w[:6]}: {len(sig)} transacties, greep {len(proef)}, {mis} mislukt, {len(coins)} coins")
