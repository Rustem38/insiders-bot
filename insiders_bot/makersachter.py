"""Onderzoek (24-12, Rus akkoord): zit er een vaste coin-maker achter een trader? (`makersachter <trader[+side+side] ...>`)

Alleen lezen. Per groep (trader plus zijn side wallets): wie maakte de coins die hij kocht, welke makers komen steeds terug,
en loopt er geld tussen die maker (of zijn eerste betaler) en de groep. Uitkomst: data/makersachter.json.
"""
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

from .connecties import history
from .groups import KNOWN_EXCHANGES
from .sidewallets import counterparties
from .sources import _get, parse_helius_swap
from .topwallets import NO_MEME, clean

DAYS, PAGES = 7, 100
MIN_COINS = 3          # maker telt mee vanaf zoveel coins bij dezelfde trader
TOP = 12               # per trader hooguit zoveel makers natrekken


def first_buys(txs, w):
    out = {}
    for x in sorted(txs, key=lambda x: x.get("timestamp") or 0):
        s = None if x.get("transactionError") else parse_helius_swap(clean(x, w), wallet=w)
        if s and s.side == "buy" and s.sol_amount > 0.05 and s.mint not in NO_MEME:
            out.setdefault(s.mint, s.timestamp)
    return out


def recurring(buys, makers):
    """{groep: {mint: ts}}, {mint: [maker, ts]} -> per groep de terugkerende makers, met hoe vaak andere groepen ze ook kochten."""
    out = {}
    for g, ms in buys.items():
        mine = {}
        for m, t in ms.items():
            if m in makers:
                mine.setdefault(makers[m][0], []).append(t - makers[m][1])
        rows = []
        for a, lags in mine.items():
            if len(lags) >= MIN_COINS:
                other = {h: sum(1 for m in x if makers.get(m, [None])[0] == a) for h, x in buys.items() if h != g}
                lags.sort()
                rows.append({"maker": a, "coins": len(lags), "sec_na_launch": lags[len(lags) // 2],
                             "elders": {h[:6]: n for h, n in other.items() if n}})
        out[g] = sorted(rows, key=lambda r: -r["coins"])
    return out


def run(h, groups, data_dir="data", now=None):
    now = now or time.time()
    gr = {x.split("+")[0]: x.split("+") for x in groups}
    fout = []

    def one(w):
        return w, history(h, w, PAGES, now - DAYS * 86400)

    def maker(m):
        try:
            sigs = h.oldest_signatures(m, 1)
            return m, sigs[0] if sigs else None
        except Exception as e:
            fout.append(f"{type(e).__name__} {str(e)[:80]}".replace(h.key, "***"))
            return m, None

    def parse(chunk):
        return _get(f"{h.BASE}/transactions?api-key={h.key}", body={"transactions": chunk}) or []

    def funder(w):
        try:
            return w, h.funder(w)
        except Exception:
            return w, None

    with ThreadPoolExecutor(8) as ex:
        txs = dict(ex.map(one, [w for ws in gr.values() for w in ws]))
        buys = {t: first_buys(txs[t], t) for t in gr}
        geld = {w: counterparties(x, w) for w, x in txs.items()}
        txs = None
        print(f"{time.time() - now:.0f} s: {sum(map(len, buys.values()))} aankopen")
        sig = {s: m for m, s in ex.map(maker, sorted({m for b in buys.values() for m in b})) if s}
        ss, makers = sorted(sig), {}
        for got in ex.map(parse, [ss[i:i + 100] for i in range(0, len(ss), 100)]):
            for x in got:
                if x.get("signature") in sig and x.get("feePayer"):
                    makers[sig[x["signature"]]] = [x["feePayer"], x.get("timestamp") or 0]
        print(f"{time.time() - now:.0f} s: {len(makers)} makers bekend")
        rec = recurring(buys, makers)
        ask = sorted({r["maker"] for rows in rec.values() for r in rows[:TOP]})
        mtx = dict(ex.map(lambda w: (w, history(h, w, 15, now - DAYS * 86400)), ask))
        mgeld = {w: counterparties(x, w) for w, x in mtx.items()}
        fin = dict(ex.map(funder, sorted(set(ask) | set(geld))))
        betalers = sorted({f for w, f in fin.items() if w in mgeld and f and f not in KNOWN_EXCHANGES})
        fgeld = dict(ex.map(lambda w: (w, counterparties(history(h, w, 3), w)), betalers))
    total = Counter(v[0] for v in makers.values())
    for g, rows in rec.items():
        group = set(gr[g])
        near = {x for w in group for x in geld[w]} | {fin.get(w) for w in group}
        for r in rows[:TOP]:
            a, f = r["maker"], fin.get(r["maker"])
            mine = mgeld.get(a, {})
            r.update(financier=f, beurs=f in KNOWN_EXCHANGES, totaal=total[a], maker_tx=len(mtx.get(a, [])),
                     zelf=a in group,
                     direct={w[:6]: [round(z, 2) for z in mine[w]] for w in group if w in mine},
                     via_betaler={w[:6]: [round(z, 2) for z in fgeld[f][w]] for w in group if f in fgeld and w in fgeld[f]},
                     gedeeld=sorted((set(mine) | {f}) & near - group - {None} - set(KNOWN_EXCHANGES))[:8])
    json.dump({"t": int(now), "groepen": gr, "aankopen": {g: len(b) for g, b in buys.items()}, "makers": rec,
               "geld": {w: sorted(([x, *(round(z, 2) for z in v)] for x, v in g.items()), key=lambda r: -(r[1] + r[2]))[:40] for w, g in geld.items()},
               "financier": fin, "fouten": fout[:5]}, open(f"{data_dir}/makersachter.json", "w"), indent=0)
    print(f"klaar in {time.time() - now:.0f} s, {len(fout)} fouten")
