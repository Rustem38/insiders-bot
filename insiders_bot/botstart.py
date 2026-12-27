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


def makers(h, wallets, data_dir="data"):
    """Wie maakte de coins waar de bot in handelt, wie betaalde die makers (twee stappen terug), en wie betaalde de bot zelf?"""
    from .sources import _get

    def eerste(a, n=1):
        r = h._rpc("getTransactionsForAddress", [a, {"transactionDetails": "signatures", "sortOrder": "asc", "limit": n,
                                                     "filters": {"status": "succeeded"}}]) or {}
        return [x["signature"] for x in r.get("data", [])]

    def lees(sigs):
        return _get(f"{h.BASE}/transactions?api-key={h.key}", body={"transactions": sigs}) or []

    def veilig(f, a):
        try:
            return f(a)
        except Exception as e:
            print(f"[{a[:8]}: {type(e).__name__} {str(e)[:60]}]".replace(h.key, "***"))
            return None

    for w in wallets:
        with open(f"{data_dir}/botstart/{w}.json") as f:
            mints = list(json.load(f)["coins"])
        with ThreadPoolExecutor(6) as ex:
            sig = {s[0]: m for m, s in zip(mints, ex.map(lambda m: veilig(eerste, m), mints)) if s}
            ss = list(sig)
            maker = {}
            for got in ex.map(lambda c: veilig(lees, c) or [], [ss[i:i + 100] for i in range(0, len(ss), 100)]):
                for x in got:
                    if x.get("signature") in sig and x.get("feePayer"):
                        maker[sig[x["signature"]]] = x["feePayer"]
            betaler, vraag = {}, sorted(set(maker.values()))
            for _ in range(2):
                vraag = [a for a in vraag if a and a not in betaler]
                betaler.update(zip(vraag, ex.map(lambda a: veilig(h.funder, a), vraag)))
                vraag = sorted({betaler[a] for a in vraag if betaler[a]})
        begin = lees(eerste(w, 20))
        zelf = [[x.get("timestamp"), x.get("type"), x.get("feePayer"), n.get("fromUserAccount"), n.get("toUserAccount"), n["amount"] / 1e9]
                for x in begin for n in x.get("nativeTransfers") or [] if w in (n.get("fromUserAccount"), n.get("toUserAccount"))]
        with open(f"{data_dir}/botstart/{w}.makers.json", "w") as f:
            json.dump({"maker": maker, "betaler": betaler, "bot_begin": zelf}, f)
        print(f"{w[:6]}: {len(maker)} makers, {sum(bool(v) for v in betaler.values())} betalers bekend, begin van de bot {len(zelf)} regels")


def zoek(h, eindes=("wct", "uvy"), data_dir="data", paginas=6, extra=12):
    """Welke wallets met zo'n einde handelen in de top 10 van de trend? Leest de laatste transacties van de coins die nu in
    de top 10 staan (5 min, 1, 6 en 24 uur), plus de laatste coins uit de top 10-lijst van de server. Uitkomst: data/botstart/zoek.json."""
    from .connecties import history
    from .top10 import Top10

    t10, coins = Top10(h), {}
    haal = t10.g
    for duur in ("5m", "1h", "6h", "24h"):
        t10.g = lambda pad, duur=duur: haal(pad.replace("duration=24h", f"duration={duur}"))
        try:
            for c in t10.top():
                coins.setdefault(c[0], duur)
        except Exception as e:
            print(f"[top 10 van {duur} mislukt: {type(e).__name__} {str(e)[:80]}]")
        time.sleep(3)
    with gzip.open(f"{data_dir}/server/data.json.gz", "rt") as f:
        oud = json.load(f)["top10"]["coins"]
    for m in sorted(oud, key=lambda m: -oud[m]["t"])[:extra]:
        coins.setdefault(m, "eerder")

    def een(m):
        try:
            txs = history(h, m, paginas)
        except Exception as e:
            print(f"[{m[:8]}: {type(e).__name__} {str(e)[:60]}]".replace(h.key, "***"))
            return m, None
        wie = {}
        for x in txs:
            adressen = {a.get("account") for a in x.get("accountData") or []} | {x.get("feePayer")}
            adressen |= {t.get("userAccount") for a in x.get("accountData") or [] for t in a.get("tokenBalanceChanges") or []}
            for a in adressen:
                if a and a.lower().endswith(tuple(eindes)):
                    n = wie.setdefault(a, [0, 0, x.get("timestamp"), x.get("timestamp")])
                    n[0] += 1
                    n[1] += x.get("feePayer") == a
                    n[2], n[3] = min(n[2], x.get("timestamp")), max(n[3], x.get("timestamp"))
        tijden = [x["timestamp"] for x in txs if x.get("timestamp")]
        return m, {"soort": coins[m], "tx": len(txs), "van": min(tijden, default=None), "tot": max(tijden, default=None), "wie": wie}
    with ThreadPoolExecutor(6) as ex:
        uit = dict(ex.map(een, coins))
    os.makedirs(f"{data_dir}/botstart", exist_ok=True)
    with open(f"{data_dir}/botstart/zoek.json", "w") as f:
        json.dump(uit, f)
    print(len(uit), "coins,", len({a for v in uit.values() if v for a in v["wie"]}), "wallets met zo'n einde")


def voorpool(h, w, data_dir="data", eerste=600, laatste=300, budget_s=15 * 60, max_coins=300):
    """Wie handelt er vóór de PumpSwap-pool in de coins van deze volumebot? Per coin de eerste en de laatste transacties van
    vóór de pool. Uitkomst: data/botstart/<w>.voorpool.json.gz: {coin: {t0, pool, n, swaps: [[sec, b/s, SOL, koers, wallet]],
    overig: {betaler: [aantal, soort, aantal met deze coin erin]}}}; overig = transacties zonder herkende koop of verkoop, zoals
    een bot die in één transactie koopt en verkoopt."""
    from .sources import _get, parse_batch
    with open(f"{data_dir}/botstart/{w}.json") as f:
        d = json.load(f)
    pad, uit, eind = f"{data_dir}/botstart/{w}.voorpool.json.gz", {}, time.time() + budget_s
    if os.path.exists(pad):
        with gzip.open(pad, "rt") as f:
            uit = json.load(f)
    todo = {m: c for m, c in d["coins"].items() if c[2] and c[3] and c[3] > c[2] and c[2] >= d["vanaf"] - 86400 and "overig" not in uit.get(m, {})}
    todo = dict(list(todo.items())[:max_coins])

    def een(m):
        _, _, t0, pool = todo[m]
        if time.time() > eind:
            return m, None

        def sigs(volgorde, n):
            r = h._rpc("getTransactionsForAddress", [m, {"transactionDetails": "signatures", "sortOrder": volgorde, "limit": n, "filters": {
                "status": "succeeded", "blockTime": {"lte": int(pool)}}}]) or {}
            return [x["signature"] for x in r.get("data", [])]
        try:
            alle = list(dict.fromkeys(sigs("asc", eerste) + sigs("desc", laatste)))
            sw, overig = [], {}
            for i in range(0, len(alle), 100):
                txs = _get(f"{h.BASE}/transactions?api-key={h.key}", body={"transactions": alle[i:i + 100]}) or []
                deel = parse_batch(txs, focus=m)
                sw += deel
                klaar = {x.signature for x in deel}
                for x in txs:
                    if x.get("signature") not in klaar:
                        o = overig.setdefault(x.get("feePayer") or "?", [0, f"{x.get('type')}/{x.get('source')}", 0])
                        o[0] += 1
                        o[2] += any(t.get("mint") == m for t in x.get("tokenTransfers") or [])
        except Exception as e:
            print(f"[{m[:8]}: {type(e).__name__} {str(e)[:80]}]".replace(h.key, "***"))
            return m, None
        rij = [[s.timestamp - t0, s.side[0], round(s.sol_amount, 4), s.sol_amount / s.token_amount, s.wallet]
               for s in sw if s.token_amount > 0 and s.sol_amount > 0]
        return m, {"t0": t0, "pool": pool, "n": len(alle), "swaps": sorted(rij), "overig": overig}
    with ThreadPoolExecutor(8) as ex:
        uit.update({m: v for m, v in ex.map(een, todo) if v})
    with gzip.open(pad, "wt") as f:
        json.dump(uit, f)
    print(f"{w[:6]}: {len(uit)} coins, met overig {sum("overig" in v for v in uit.values())}")


OVERGANG = "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg"     # Pump.fun: dit adres zit in elke overgang van curve naar PumpSwap-pool


def overgeslagen(h, w, data_dir="data", paginas=40, aantal=114):
    """Welke coins haalden de pool in dezelfde periode, maar werden door deze volumebot overgeslagen? Schrijft
    data/botstart/<w>.overgang.json (alle overgangen: coin -> tijd) en daarna voorpool-gegevens van een gelijkmatige steekproef
    onder de naam geen_<eerste 6 tekens>, om te vergelijken met de coins waar de bot wel in handelt."""
    from .connecties import history

    with open(f"{data_dir}/botstart/{w}.json") as f:
        d = json.load(f)
    tot = max(c[0] for c in d["coins"].values())
    over = {}
    for x in history(h, OVERGANG, paginas, since=int(d["vanaf"])):
        t = x.get("timestamp") or 0
        for k in x.get("tokenTransfers") or []:
            m = k.get("mint")
            if m and m not in GEEN_COIN and t <= tot and not x.get("transactionError"):
                over[m] = min(t, over.get(m, 9e99))
    with open(f"{data_dir}/botstart/{w}.overgang.json", "w") as f:
        json.dump(over, f)
    rest = sorted((m for m in over if m not in d["coins"] and m.endswith("pump")), key=over.get)
    stap = max(1, len(rest) / aantal)
    proef = [rest[int(i * stap)] for i in range(min(aantal, len(rest)))]
    with ThreadPoolExecutor(6) as ex:
        t0 = dict(zip(proef, ex.map(lambda m: start(h, m), proef)))
    naam = f"geen_{w[:6]}"
    with open(f"{data_dir}/botstart/{naam}.json", "w") as f:
        json.dump({"vanaf": d["vanaf"], "coins": {m: [over[m], 0, t0[m], over[m]] for m in proef}}, f)
    print(len(over), "overgangen,", sum(m in over for m in d["coins"]), "daarvan met de bot,", len(rest), "zonder")
    voorpool(h, naam, data_dir)


def viaapp(h, w, app, data_dir="data", eerste=300, laatste=300, budget_s=12 * 60):
    """Welke wallets handelen vóór de pool via een app die de kosten betaalt (zoals FHpcNS…wCT)? Kijkt in de coins uit het
    voorpool-bestand van <w>. Uitkomst: data/botstart/<w>.app.json: {coin: [[sec, b/s, SOL, koers, wallet]]}, alleen trades
    waarbij <app> de kosten betaalde."""
    from .sources import _get, parse_batch
    with gzip.open(f"{data_dir}/botstart/{w}.voorpool.json.gz", "rt") as f:
        coins = json.load(f)
    eind = time.time() + budget_s

    def een(m):
        t0, pool, rij = coins[m]["t0"], coins[m]["pool"], []
        if time.time() > eind:
            return m, None

        def sigs(volgorde, n):
            r = h._rpc("getTransactionsForAddress", [m, {"transactionDetails": "signatures", "sortOrder": volgorde, "limit": n, "filters": {
                "status": "succeeded", "blockTime": {"lte": int(pool)}}}]) or {}
            return [x["signature"] for x in r.get("data", [])]
        try:
            alle = list(dict.fromkeys(sigs("asc", eerste) + sigs("desc", laatste)))
            for i in range(0, len(alle), 100):
                txs = _get(f"{h.BASE}/transactions?api-key={h.key}", body={"transactions": alle[i:i + 100]}) or []
                van_app = {x.get("signature") for x in txs if x.get("feePayer") == app}
                rij += [[s.timestamp - t0, s.side[0], round(s.sol_amount, 4), s.sol_amount / s.token_amount, s.wallet]
                        for s in parse_batch(txs, focus=m) if s.signature in van_app and s.token_amount > 0]
        except Exception as e:
            print(f"[{m[:8]}: {type(e).__name__} {str(e)[:80]}]".replace(h.key, "***"))
            return m, None
        return m, sorted(rij)
    with ThreadPoolExecutor(8) as ex:
        uit = {m: r for m, r in ex.map(een, coins) if r is not None}
    with open(f"{data_dir}/botstart/{w}.app.json", "w") as f:
        json.dump(uit, f)
    print(f"{w[:10]}: {len(uit)} coins, {sum(bool(r) for r in uit.values())} met trades via de app")
