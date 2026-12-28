"""Onderzoek (28-12, vraag van Rus): volumebot die al vóór de pool handelt, op de curve van Pump.fun. Alleen lezen.

Zo'n bot betaalt de kosten van heel veel transacties waarin andere wallets kopen en verkopen; zelf krijgt hij geen coins, dus
in zijn eigen geschiedenis zijn ze niet te zien. Daarom een gelijkmatige greep uit zijn transacties, gelezen uit de logs.
Uitkomst: data/curvebot/<wallet>.json.gz: {van, tot, aantal, greep, coins: {coin: {"r": [[tijd, koop, SOL in curve, coins in
curve]], "w": {wallet: aantal}, "curve": stand nu}}}
"""
import base64
import glob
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


def poolscore(h, bestand="kandidaten", uitkomst="score", paginas=3, data_dir="data"):
    """Welk deel van de coins waarin een wallet op de curve begon, haalde daarna de pool? Voor alle wallets uit
    curvebot/kandidaten.json. Uitkomst: curvebot/score.json: {wallet: [[eerste keer, coin, haalde pool, kopen, verkopen, SOL gekocht, SOL verkocht]]}"""
    from .connecties import history
    from .walletdiep import compact
    with open(f"{data_dir}/curvebot/{bestand}.json") as f:
        ws = json.load(f)

    def een(w):
        try:
            txs = [compact(t, w) for t in history(h, w, paginas)]
        except Exception as e:
            print(w[:6], type(e).__name__)
            return w, {}
        uit = {}
        for x in sorted((x for x in txs if x["t"] and not x["fout"]), key=lambda x: x["t"]):
            for m, v in x["tok"].items():
                if m.startswith("So111") or m.startswith("EPjF"):
                    continue
                if m not in uit:        # eerste keer: SOL per coin, en of het op de curve was (vóór de pool)
                    curve = pda([b"bonding-curve", b58decode(m)], PUMP)
                    uit[m] = [x["t"], m, None, 0, 0, 0.0, 0.0, x["bron"], abs(x["sol"] / v), any(curve in o[:2] for o in x["over"])]
                c = uit[m]
                c[3 if v > 0 else 4] += 1
                c[5 if v > 0 else 6] += abs(x["sol"])
        return w, uit
    with ThreadPoolExecutor(12) as ex:
        W = dict(ex.map(een, ws))
    ms, klaar = sorted({m for c in W.values() for m in c}), {}
    for i in range(0, len(ms), 100):
        r = h._rpc("getMultipleAccounts", [[pda([b"bonding-curve", b58decode(m)], PUMP) for m in ms[i:i + 100]],
                                           {"encoding": "base64", "dataSlice": {"offset": 0, "length": 49}}])["value"]
        for m, v in zip(ms[i:i + 100], r):
            d = base64.b64decode(v["data"][0]) if v else b""
            klaar[m] = d[48] if len(d) > 48 else None        # None = geen (leesbare) curve van Pump.fun
    with open(f"{data_dir}/curvebot/{uitkomst}.json", "w") as f:
        json.dump({w: [[*c[:2], klaar[m], *c[3:5], round(c[5], 3), round(c[6], 3), *c[7:]] for m, c in q.items()] for w, q in W.items()}, f)
    print(len(W), "wallets,", len(ms), "coins")


def kandidaten(coins, al=()):
    """Wallets die vóór de pool heen en weer handelen: 2+ rondes in minstens 2 coins, of 3+ rondes in één coin."""
    W = {}
    for v in coins.values():
        per = {}
        for _, soort, _, _, w in v["swaps"]:
            per.setdefault(w, []).append(soort)
        for w, q in per.items():
            W.setdefault(w, []).append((min(q.count("b"), q.count("s")), 1 + sum(a != b for a, b in zip(q, q[1:]))))
    return [w for w, q in W.items() if w not in al and (sum(a >= 2 and r >= 4 for a, r in q) >= 2 or any(a >= 3 and r >= 5 for a, r in q))]


def zoek(h, naam, aantal=100, data_dir="data"):
    """Nieuwste coins die de pool haalden -> hun trades van vóór de pool -> kandidaten -> welk deel van hun coins de pool haalt."""
    from .botstart import GEEN_COIN, OVERGANG, start, voorpool
    from .connecties import history
    over = {}
    for x in history(h, OVERGANG, 12):
        for k in x.get("tokenTransfers") or []:
            m = k.get("mint")
            if m and m not in GEEN_COIN and x.get("timestamp") and not x.get("transactionError"):
                over[m] = min(x["timestamp"], over.get(m, 9e99))
    gehad, al = set(), set()  # coins en wallets uit eerdere rondes niet nog eens
    for p in glob.glob(f"{data_dir}/botstart/ronde*.json"):
        with open(p) as f:
            gehad |= set(json.load(f)["coins"])
    for p in glob.glob(f"{data_dir}/curvebot/ronde*_kand.json"):
        with open(p) as f:
            al |= set(json.load(f))
    ms = sorted((m for m in over if m not in gehad), key=over.get)[-aantal:]
    with ThreadPoolExecutor(8) as ex:
        t0 = dict(zip(ms, ex.map(lambda m: start(h, m), ms)))
    with open(f"{data_dir}/botstart/{naam}.json", "w") as f:
        json.dump({"vanaf": 0, "coins": {m: [over[m], 0, t0[m], over[m]] for m in ms}}, f)
    voorpool(h, naam, data_dir)
    with gzip.open(f"{data_dir}/botstart/{naam}.voorpool.json.gz", "rt") as f:
        coins = json.load(f)
    for g in ("kandidaten", "uurwallets"):
        with open(f"{data_dir}/curvebot/{g}.json") as f:
            al |= set(json.load(f))
    ks = kandidaten(coins, al)
    with open(f"{data_dir}/curvebot/{naam}_kand.json", "w") as f:
        json.dump(ks, f)
    print(len(over), "overgangen,", len(coins), "coins gelezen,", len(ks), "kandidaten")
    poolscore(h, f"{naam}_kand", f"{naam}_score", data_dir=data_dir)
