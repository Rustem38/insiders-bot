"""Verdienen deze wallets echt, en is het na te doen? (`topwallets <wallet ...>`)

Leest per wallet de laatste swaps op de blockchain en rekent alleen gerealiseerde winst: opbrengst min de gemiddelde
inkoopprijs van de verkochte tokens. Verkoopt een wallet tokens die hij in deze periode niet kocht, dan telt dat apart
(tokens van een andere wallet, een eigen launch of een koop van vóór de periode). Uitkomst: data/TOPWALLETS.md en .json.
"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from statistics import median

from .activiteit import TZ
from .connecties import history
from .sources import SOL_USD, parse_helius_swap

DAYS = 7
PAGES = 120         # 100 transacties per pagina
NO_MEME = {"J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn", "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",
           "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R",
           "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh", "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
           "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo"}


def clean(tx, w):
    """Tokens die alleen doorgesluisd worden (USDC of een hulptoken op de route) wegstrepen; de parser snapt anders de trade niet."""
    net, gross = {}, {}
    for t in tx.get("tokenTransfers") or []:
        a = float(t.get("tokenAmount") or 0)
        d = (t.get("toUserAccount") == w) - (t.get("fromUserAccount") == w)
        if d:
            net[t["mint"]] = net.get(t["mint"], 0) + d * a
            gross[t["mint"]] = gross.get(t["mint"], 0) + a
    keep = [{"mint": m, "tokenAmount": abs(n), "toUserAccount": w if n > 0 else None, "fromUserAccount": w if n < 0 else None}
            for m, n in net.items() if abs(n) > 0.02 * gross[m]]
    return {**tx, "tokenTransfers": keep}


def score(swaps):
    """Swaps van één wallet -> cijfers over gerealiseerde winst."""
    coins, free, weg = {}, 0.0, 0.0
    for s in sorted(swaps, key=lambda s: s.timestamp):
        if s.mint in NO_MEME or s.token_amount <= 0:
            continue
        c = coins.setdefault(s.mint, {"tok": 0.0, "cost": 0.0, "in": 0.0, "pnl": 0.0, "sold_cost": 0.0, "n": 0,
                                      "t0": None, "t_uit": None})
        c["n"] += 1
        if s.side == "buy":
            if s.sol_amount <= 0.001:          # tokens gekregen, niet gekocht
                continue
            c["tok"] += s.token_amount
            c["cost"] += s.sol_amount
            c["in"] += s.sol_amount
            c["t0"] = c["t0"] or s.timestamp
        elif s.sol_amount <= 0.001:            # weggestuurd, niet verkocht: geen winst en geen verlies
            f = min(1.0, s.token_amount / c["tok"]) if c["tok"] > 0 else 0
            weg += c["cost"] * f
            c["cost"] *= 1 - f
            c["tok"] *= 1 - f
        else:
            share = min(1.0, c["tok"] / s.token_amount)      # deel van deze verkoop dat hij echt gekocht had
            free += s.sol_amount * (1 - share)
            if share <= 0:
                continue
            part = s.token_amount * share / c["tok"]
            cost = c["cost"] * part
            c["pnl"] += s.sol_amount * share - cost
            c["sold_cost"] += cost
            c["tok"] = max(0.0, c["tok"] - s.token_amount * share)
            c["cost"] = max(0.0, c["cost"] - cost)
            c["t_uit"] = c["t_uit"] or s.timestamp
    detail = sorted(((m, round(c["pnl"], 2), round(c["in"], 2), c["n"]) for m, c in coins.items()), key=lambda z: -abs(z[1]))[:60]
    done = {m: c for m, c in coins.items() if c["t_uit"] and c["sold_cost"] > 0}
    p = sorted((c["pnl"] for c in done.values()), reverse=True)
    hold = [c["t_uit"] - c["t0"] for c in done.values()]
    best = sorted(done.items(), key=lambda kv: -kv[1]["pnl"])[:3]
    # eerste koop per coin [tijd, SOL], om twee wallets naast elkaar te leggen
    eerste = {m: [c["t0"], round(c["in"], 2)] for m, c in coins.items() if c["t0"]}
    return {"eerste": eerste, "detail": detail, "coins": len(coins), "verkocht": len(done), "winst": round(sum(p), 1), "zonder_top3": round(sum(p[3:]), 1),
            "inleg": round(sum(c["sold_cost"] for c in done.values()), 1), "raak": sum(x > 0 for x in p),
            "x2": sum(c["pnl"] >= c["sold_cost"] for c in done.values()),
            "kas": round(sum(s.sol_amount * (1 if s.side == "sell" else -1) for s in swaps if s.mint not in NO_MEME), 1),
            "gratis": round(free, 1), "weggestuurd": round(weg, 1), "open_inleg": round(sum(c["cost"] for c in coins.values()), 1),
            "houdt_sec": median(hold) if hold else None,
            "per_koop": round(median([c["in"] for c in done.values()]), 2) if done else None,
            "beste": [(m, round(c["pnl"], 1)) for m, c in best]}


def run(helius, wallets, data_dir="data", now=None):
    now = now or time.time()
    try:       # nodig om trades in USDC mee te tellen
        from .sources import DexScreenerSource
        SOL_USD["price"] = (DexScreenerSource().token_info("So11111111111111111111111111111111111111112") or {}).get("price_usd") or 0
    except Exception as e:
        print(f"[geen SOL-prijs: {type(e).__name__}, USDC-trades tellen niet mee]")

    def one(w):
        try:
            txs = history(helius, w, PAGES, now - DAYS * 86400)
            sw = [s for s in (parse_helius_swap(clean(t, w), wallet=w) for t in txs if not t.get("transactionError")) if s]
            ts = [t["timestamp"] for t in txs if t.get("timestamp")]
            return w, {"tx": len(txs), "swaps": len(sw), "maakt": sum(t.get("type") in ("CREATE", "TOKEN_MINT") and t.get("feePayer") == w for t in txs), "van": min(ts, default=0), "tot": max(ts, default=0),
                       "laatste_swap": max((s.timestamp for s in sw), default=0), **score(sw)}
        except Exception as e:
            return w, {"fout": f"{type(e).__name__} {str(e)[:80]}".replace(helius.key, "***")}

    with ThreadPoolExecutor(8) as ex:
        data = dict(ex.map(one, wallets))
    hm = lambda t: time.strftime("%d-%m %H:%M", time.gmtime(t + TZ)) if t else "-"
    lines = ["# Topwallets, nagerekend op de blockchain", "", f"SOL = ${SOL_USD['price']:.0f}. Gemaakt {hm(now)} NL, hooguit {DAYS} dagen of {PAGES * 100} transacties terug.", ""]
    for w, r in sorted(data.items(), key=lambda kv: -kv[1].get("winst", -1e9)):
        lines.append(f"- **{w}**: " + (r["fout"] if "fout" in r else f"{r['winst']:+.1f} SOL ({hm(r['van'])} tot {hm(r['tot'])}), zonder beste 3 "
                     f"{r['zonder_top3']:+.1f}, {r['raak']}/{r['verkocht']} coins met winst, {r['x2']} op 2x, eerste verkoop na {r['houdt_sec']} s, "
                     f"inzet {r['per_koop']} SOL, niet zelf gekocht {r['gratis']} SOL, nog open {r['open_inleg']}, weggestuurd {r['weggestuurd']}, zelf gemaakt {r['maakt']}"))
    open(f"{data_dir}/TOPWALLETS.md", "w").write("\n".join(lines) + "\n")
    json.dump(data, open(f"{data_dir}/topwallets.json", "w"), indent=1)
    print("\n".join(lines))
