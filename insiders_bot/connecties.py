"""Hoort deze wallet bij andere wallets, en neemt er een het over als hij stil is? (`connecties <wallet>`)

1. Leest de transacties van de wallet en telt met wie hij rechtstreeks SOL of tokens uitwisselt (swaps tellen niet mee).
2. Kijkt per tegenpartij op welke uren die actief is, hoeveel daarvan valt terwijl de wallet stil is, en welke coins hij
   handelt. Tegenpartijen met heel veel transacties zijn meestal diensten of beurzen en worden alleen genoemd.
3. Zoekt ook één stap verder: verse wallets die door zo'n tegenpartij gevuld werden.
Uitkomst: data/connecties/<wallet>.md en .json.
"""
import json
import os
import time
from collections import Counter, defaultdict

from .activiteit import TZ, by_hour, signatures
from .sources import _get, parse_helius_swap

MIN_SOL = 0.05
BUSY = 3000            # zoveel transacties in 7 dagen = dienst, beurs of volume-bot
DAYS = 7
SKIP = {"11111111111111111111111111111111", "So11111111111111111111111111111111111111112"}


def history(helius, wallet, pages, since=0):
    out, before = [], None
    for _ in range(pages):
        url = f"{helius.BASE}/addresses/{wallet}/transactions?api-key={helius.key}&limit=100" + (f"&before={before}" if before else "")
        txs = _get(url) or []
        out += [t for t in txs if (t.get("timestamp") or 0) >= since]
        if len(txs) < 100 or (txs[-1].get("timestamp") or 0) < since:
            break
        before = txs[-1]["signature"]
    return out


def flows(txs, wallet):
    """Rechtstreekse overboekingen: adres -> SOL in, SOL uit, aantal, tokens in/uit (aantal keer), eerste en laatste tijd."""
    p = defaultdict(lambda: {"in": 0.0, "uit": 0.0, "n": 0, "tok_in": 0, "tok_uit": 0, "t0": 1e12, "t1": 0})
    for tx in txs:
        t = tx.get("timestamp") or 0
        swap = parse_helius_swap(tx, wallet=wallet) is not None or tx.get("type") == "SWAP"
        hits = []
        if not swap and not tx.get("tokenTransfers"):
            for n in tx.get("nativeTransfers") or []:
                amt = float(n.get("amount") or 0) / 1e9
                if amt < MIN_SOL:
                    continue
                if n.get("toUserAccount") == wallet:
                    hits.append((n.get("fromUserAccount"), "in", amt))
                elif n.get("fromUserAccount") == wallet:
                    hits.append((n.get("toUserAccount"), "uit", amt))
        if not swap:
            for n in tx.get("tokenTransfers") or []:
                if n.get("toUserAccount") == wallet:
                    hits.append((n.get("fromUserAccount"), "tok_in", 1))
                elif n.get("fromUserAccount") == wallet:
                    hits.append((n.get("toUserAccount"), "tok_uit", 1))
        for a, k, v in hits:
            if not a or a == wallet or a in SKIP:
                continue
            p[a][k] += v
            p[a]["n"] += 1
            p[a]["t0"], p[a]["t1"] = min(p[a]["t0"], t), max(p[a]["t1"], t)
    return p


def trades(txs, wallet):
    """coin -> [aantal koop, SOL gekocht, aantal verkoop, SOL verkocht, eerste tijd, laatste tijd]"""
    c = {}
    for tx in txs:
        s = parse_helius_swap(tx, wallet=wallet)
        if not s:
            continue
        r = c.setdefault(s.mint, [0, 0.0, 0, 0.0, s.timestamp, s.timestamp])
        i = 0 if s.side == "buy" else 2
        r[i] += 1
        r[i + 1] += s.sol_amount
        r[4], r[5] = min(r[4], s.timestamp), max(r[5], s.timestamp)
    return c


def takeover(main, other):
    """Van de uren (kalenderuur) dat `other` actief is: welk deel valt in uren dat `main` helemaal stil is?"""
    m, o = {t // 3600 for t in main}, {t // 3600 for t in other}
    return (len(o - m) / len(o), len(o & m), len(o - m)) if o else (0.0, 0, 0)


def summary(tr):
    b, s = sum(r[1] for r in tr.values()), sum(r[3] for r in tr.values())
    done = [r for r in tr.values() if r[0] and r[2] and r[1] > 0.02]
    return {"coins": len(tr), "sol_in": round(b, 1), "sol_uit": round(s, 1), "klaar": len(done),
            "2x": sum(r[3] >= 2 * r[1] for r in done)}


def run(helius, wallet, data_dir="data", pages=15, top=18, now=None):
    now = now or time.time()
    since = now - DAYS * 86400
    hm = lambda t: time.strftime("%d-%m %H:%M", time.gmtime(t + TZ)) if t else "-"
    txs = history(helius, wallet, pages)
    p, tr = flows(txs, wallet), trades(txs, wallet)
    own = [t for t, _ in signatures(helius.key, wallet, since)[0]]
    last = max(own, default=0) or max((t.get("timestamp") or 0 for t in txs), default=0)
    first = min((t.get("timestamp") or 0 for t in txs), default=0)
    hrs = lambda ts: " ".join(f"{h:02d}:{n[0]}" for h, n in sorted(by_hour(ts).items()))
    lines = [f"# Connecties van {wallet}", "", f"Gemaakt {hm(now)} NL. {len(txs)} transacties gelezen, van {hm(first)} tot {hm(last)}.",
             f"Eigen handel: {json.dumps(summary(tr))}", f"Eigen uren (7 dagen): {hrs(own)}", ""]
    ranked = sorted(p.items(), key=lambda kv: -(kv[1]["in"] + kv[1]["uit"] + 0.5 * (kv[1]["tok_in"] + kv[1]["tok_uit"])))
    data = {"wallet": wallet, "laatste": last, "eigen": summary(tr), "coins": tr, "partijen": {}}
    second = {}
    for a, r in ranked[:top]:
        try:
            sig, full = signatures(helius.key, a, since, pages=4)
            ts = [t for t, _ in sig]
            info = {**r, "tx_7d": len(ts), "volledig": full, "eerste7d": min(ts, default=0), "laatste": max(ts, default=0)}
            line = (f"- **{a}**: kreeg {r['uit']:.2f} SOL, gaf {r['in']:.2f} SOL, tokens in/uit {r['tok_in']}/{r['tok_uit']}, "
                    f"{r['n']}x tussen {hm(r['t0'])} en {hm(r['t1'])}")
            if len(ts) > BUSY or not full:
                info["soort"] = "druk"
                lines.append(line + f" · {len(ts)}+ transacties in 7 dagen: waarschijnlijk dienst, beurs of volume-bot")
            else:
                share, both, alone = takeover(own, ts)
                atx = history(helius, a, 5, since)
                atr = trades(atx, a)
                after = [t for t in ts if t > last]
                info.update(soort="wallet", stil_deel=round(share, 2), samen_uren=both, alleen_uren=alone, handel=summary(atr),
                            gedeelde_coins=sorted(set(atr) & set(tr)), na_stop=len(after), uren=by_hour(ts),
                            handel_na=summary(trades([t for t in atx if (t.get("timestamp") or 0) > last], a)))
                lines += [line, f"  - {len(ts)} transacties in 7 dagen, laatste {hm(info['laatste'])}; {alone} uren actief terwijl de hoofdwallet stil was, "
                          f"{both} uren tegelijk", f"  - handel: {json.dumps(info['handel'])} · na het stilvallen: {json.dumps(info['handel_na'])} "
                          f"({len(after)} transacties) · gedeelde coins: {len(info['gedeelde_coins'])}", f"  - uren: {hrs(ts)}"]
                for b, q in flows(atx, a).items():
                    if b != wallet and b not in p and q["uit"] >= 0.2:
                        second.setdefault(b, []).append((a, round(q["uit"], 2), q["t0"]))
            data["partijen"][a] = info
        except Exception as e:
            lines.append(f"- {a}: fout {type(e).__name__}")
    lines += ["", "## Eén stap verder (gevuld door een tegenpartij)", ""]
    data["stap2"] = {}
    for b, src in sorted(second.items(), key=lambda kv: (-len(kv[1]), -sum(x[1] for x in kv[1])))[:20]:
        try:
            sig, full = signatures(helius.key, b, since, pages=4)
            ts = [t for t, _ in sig]
            if len(ts) > BUSY or not full:
                lines.append(f"- {b}: {len(ts)}+ transacties, dienst of beurs")
                continue
            btx = history(helius, b, 3, since)
            btr = trades(btx, b)
            share, both, alone = takeover(own, ts)
            data["stap2"][b] = {"via": src, "tx_7d": len(ts), "handel": summary(btr), "alleen_uren": alone, "samen_uren": both,
                                "eerste": min(ts, default=0), "laatste": max(ts, default=0), "gedeelde_coins": sorted(set(btr) & set(tr))}
            lines.append(f"- **{b}** via {', '.join(f'{x[0][:6]} ({x[1]} SOL, {hm(x[2])})' for x in src)}: {len(ts)} transacties, "
                         f"{hm(min(ts, default=0))} tot {hm(max(ts, default=0))}, {json.dumps(summary(btr))}, {alone} uren alleen / {both} samen, "
                         f"gedeelde coins {len(set(btr) & set(tr))}")
        except Exception as e:
            lines.append(f"- {b}: fout {type(e).__name__}")
    os.makedirs(f"{data_dir}/connecties", exist_ok=True)
    open(f"{data_dir}/connecties/{wallet}.md", "w").write("\n".join(lines) + "\n")
    json.dump(data, open(f"{data_dir}/connecties/{wallet}.json", "w"))
    print("\n".join(lines))
