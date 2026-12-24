"""Onderzoek (24-12, vraag van Rus): hebben de top-traders verborgen side wallets? (`sidewallets <wallet ...>`)

Alleen lezen, niets kopen. Per trader:
- coins die hij onlangs kocht (steekproef), en wie daar vóór hem in zat of verkocht vlak nadat hij kocht;
- met wie hij rechtstreeks SOL of tokens uitwisselt;
- van de opvallendste wallets: wie ze betaalde.
De coins van de andere traders dienen als controle: een bot zit overal vroeg in, een side wallet alleen bij 'zijn' trader.
Uitkomst: data/sidewallets.json (de ruwe tellingen; de conclusie trekken we met de hand).
"""
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor

from .connecties import history
from .groups import KNOWN_EXCHANGES
from .sources import parse_helius_swap
from .topwallets import NO_MEME, clean

PAGES, DAYS, COINS = 60, 7, 25
BEFORE, AFTER = 3600, 180       # seconden rond zijn eerste koop


def counterparties(txs, w):
    """Rechtstreekse overboekingen (geen swaps): {adres: [SOL uit, SOL in, tokens uit (x), tokens in (x)]}."""
    out = {}
    for t in txs:
        if t.get("transactionError"):
            continue
        tok = [x for x in t.get("tokenTransfers") or [] if w in (x.get("fromUserAccount"), x.get("toUserAccount"))]
        if not tok and t.get("type") == "TRANSFER":
            for n in t.get("nativeTransfers") or []:
                a = float(n.get("amount") or 0) / 1e9
                other = n.get("toUserAccount") if n.get("fromUserAccount") == w else \
                    n.get("fromUserAccount") if n.get("toUserAccount") == w else None
                if other and other != w and a >= 0.1:
                    out.setdefault(other, [0.0, 0.0, 0, 0])[0 if n.get("fromUserAccount") == w else 1] += a
        elif len(tok) == 1 and parse_helius_swap(clean(t, w), wallet=w):
            s = parse_helius_swap(clean(t, w), wallet=w)
            if s.sol_amount <= 0.01:          # token zonder tegenprestatie = overgeboekt
                x = tok[0]
                uit = x.get("fromUserAccount") == w
                other = x.get("toUserAccount") if uit else x.get("fromUserAccount")
                if other:
                    out.setdefault(other, [0.0, 0.0, 0, 0])[2 if uit else 3] += 1
    return out


def around(h, mint, t0):
    """Wie handelde er bij de start en rond t0? {wallet: [eerste koop, SOL in vóór t0, SOL uit vóór t0, SOL uit binnen AFTER s erna]}"""
    def sigs(order, limit, **bt):
        f = {"status": "succeeded", **({"blockTime": bt} if bt else {})}
        r = h._rpc("getTransactionsForAddress", [mint, {"transactionDetails": "signatures", "sortOrder": order,
                                                        "limit": limit, "filters": f}])
        return [x["signature"] for x in (r or {}).get("data", [])]
    ss = dict.fromkeys(sigs("asc", 100) + sigs("desc", 300, gte=t0 - BEFORE, lte=t0) + sigs("asc", 200, gte=t0, lte=t0 + AFTER))
    out, born = {}, None
    for s in sorted(h.parse_signatures(list(ss), focus=mint), key=lambda s: s.timestamp):
        born = born or s.timestamp
        if s.timestamp > t0 + AFTER:
            continue
        r = out.setdefault(s.wallet, [0, 0.0, 0.0, 0.0])
        if s.side == "buy" and s.timestamp <= t0:
            r[0] = r[0] or s.timestamp
            r[1] += s.sol_amount
        elif s.side == "sell":
            r[2 if s.timestamp <= t0 else 3] += s.sol_amount
    return born, {w: [r[0], *(round(x, 3) for x in r[1:])] for w, r in out.items() if r[0]}


def tally(data):
    """Per trader de wallets die vaker vóór hem kochten dan bij andere traders. data = {trader: {mint: {"voor": {...}}}}"""
    out = {}
    for t, coins in data.items():
        mine, other = {}, {}
        ctrl = {m: c for u, cs in data.items() if u != t for m, c in cs.items() if m not in coins}
        for m, c in coins.items():
            for w, r in c["voor"].items():
                if w != t:
                    z = mine.setdefault(w, {"voor": 0, "verkocht_na": 0, "in": 0.0, "uit": 0.0})
                    z["voor"] += 1
                    z["verkocht_na"] += r[3] > 0.02
                    z["in"] += r[1]
                    z["uit"] += r[2] + r[3]
        for c in ctrl.values():
            for w in c["voor"]:
                other[w] = other.get(w, 0) + 1
        rows = []
        for w, z in mine.items():
            a, b = z["voor"] / len(coins), other.get(w, 0) / max(1, len(ctrl))
            if z["voor"] >= 3:
                rows.append({"w": w, **z, "in": round(z["in"], 2), "uit": round(z["uit"], 2), "elders": other.get(w, 0),
                             "aandeel": round(a, 3), "aandeel_elders": round(b, 3)})
        out[t] = sorted(rows, key=lambda r: (-(r["aandeel"] - r["aandeel_elders"])))[:40]
    return out


def run(h, traders, data_dir="data", now=None):
    now = now or time.time()
    clean_err = lambda e: f"{type(e).__name__} {str(e)[:100]}".replace(h.key, "***")

    def one(t):
        txs = history(h, t, PAGES, now - DAYS * 86400)
        first = {}
        for x in sorted(txs, key=lambda x: x.get("timestamp") or 0):
            s = None if x.get("transactionError") else parse_helius_swap(clean(x, t), wallet=t)
            if s and s.mint not in NO_MEME and s.mint not in first:
                first[s.mint] = s.timestamp if s.side == "buy" and s.sol_amount > 0.05 else None
        ms = sorted(m for m, ts in first.items() if ts)
        pick = random.Random(24).sample(ms, min(COINS, len(ms)))
        return t, {m: first[m] for m in pick}, counterparties(txs, t), len(ms)

    with ThreadPoolExecutor(6) as ex:
        hist = list(ex.map(one, traders))
        print(f"{time.time() - now:.0f} s: geschiedenis klaar", [(t[:6], n) for t, _, _, n in hist])
        jobs = {(t, m): ex.submit(around, h, m, ts) for t, ms, _, _ in hist for m, ts in ms.items()}
        data, fout = {t: {} for t in traders}, []
        for (t, m), j in jobs.items():
            try:
                born, voor = j.result()
                data[t][m] = {"t": dict(hist_ms(hist, t))[m], "start": born, "voor": voor}
            except Exception as e:
                fout.append(clean_err(e))
        print(f"{time.time() - now:.0f} s: coins klaar, {len(fout)} mislukt", fout[:3])
        tel = tally(data)
        geld = {t: cp for t, _, cp, _ in hist}
        ask = set(traders)
        for t in traders:
            ask |= {r["w"] for r in tel[t] if r["aandeel"] >= 3 * r["aandeel_elders"]}
            ask |= {w for w, _ in sorted(geld[t].items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:8]}

        def funder(w):
            try:
                return w, h.funder(w)
            except Exception:
                return w, None
        funders = dict(ex.map(funder, sorted(ask)))
    out = {"t": int(now), "coins": {t: {m: {"t": c["t"], "start": c["start"], "n": len(c["voor"])} for m, c in cs.items()} for t, cs in data.items()},
           "vroeg": tel, "geld": {t: sorted(([w, *(round(x, 2) for x in v)] for w, v in g.items()), key=lambda r: -(r[1] + r[2] + r[3] + r[4]))[:40]
                                  for t, g in geld.items()},
           "financier": funders, "beurzen": sorted(w for w in funders.values() if w in KNOWN_EXCHANGES), "fouten": len(fout)}
    json.dump(out, open(f"{data_dir}/sidewallets.json", "w"), indent=0)
    print(f"klaar in {time.time() - now:.0f} s")


def hist_ms(hist, t):
    return next(ms for u, ms, _, _ in hist if u == t)
