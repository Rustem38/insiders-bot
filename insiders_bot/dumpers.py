"""Wie dumpte? Na een rug zijn de grootste verkopers bovenin bijna altijd de insiders.

Leest de laatste transacties van een coin (nieuwste eerst, 100 credits per 100), telt per wallet hoeveel
SOL hij kocht en verkocht, en kijkt wanneer: de wallets die het meest verkochten rond de top, en die vroeg
en goedkoop kochten, zijn de verdachten. Ook: zat hij in de bundel, wie financierde hem, en financierde
dezelfde wallet meerdere verkopers? Uitkomst: data/dump/<mint>.md. Verdachten worden spoor-kandidaat.
"""
import json
import os
import time
from collections import Counter, defaultdict

from .models import Swap
from .sources import _get, parse_batch


def all_swaps(helius, mint, pages=15):
    out, before = [], None
    for _ in range(pages):
        url = f"{helius.BASE}/addresses/{mint}/transactions?api-key={helius.key}&limit=100"
        if before:
            url += f"&before={before}"
        txs = _get(url) or []
        if not txs:
            break
        out += parse_batch(txs, focus=mint)
        before = txs[-1].get("signature")
        if len(txs) < 100:
            break
    return out


def token_sources(helius, wallet, mint):
    """Wie stuurde deze wallet tokens van deze coin (zonder swap)? Verborgen koper -> verkoop-wallet."""
    from collections import Counter as C
    from .sources import _get
    src = C()
    url = f"{helius.BASE}/addresses/{wallet}/transactions?api-key={helius.key}&limit=100"
    for tx in _get(url) or []:
        if tx.get("type") == "SWAP":
            continue
        for t in tx.get("tokenTransfers", []):
            if t.get("mint") == mint and t.get("toUserAccount") == wallet and t.get("fromUserAccount") not in (None, wallet):
                src[t["fromUserAccount"]] += float(t.get("tokenAmount") or 0)
    return src


def run(helius, mint, data_dir="data", pages=50, top=25):
    swaps = all_swaps(helius, mint, pages)
    early_path = f"{data_dir}/early/{mint}.json"
    early = [Swap(**d) for d in json.load(open(early_path))] if os.path.exists(early_path) else []
    seen = {s.signature for s in swaps}
    swaps += [s for s in early if s.signature not in seen]
    swaps.sort(key=lambda s: s.timestamp)
    if not swaps:
        print("geen swaps")
        return
    t0 = swaps[0].timestamp
    bundle = {s.wallet for s in early if s.side == "buy" and s.timestamp - t0 <= 2}
    # piek = hoogste prijs (SOL per token)
    priced = [(s.timestamp, s.sol_amount / s.token_amount) for s in swaps if s.token_amount and s.sol_amount > 0.01]
    peak_t, peak_p = max(priced, key=lambda x: x[1]) if priced else (0, 0)
    per = defaultdict(lambda: {"in": 0.0, "out": 0.0, "first": None, "sell_ts": [], "buy_p": []})
    for s in swaps:
        p = per[s.wallet]
        if s.side == "buy":
            p["in"] += s.sol_amount
            p["first"] = p["first"] or s.timestamp
            if s.token_amount:
                p["buy_p"].append(s.sol_amount / s.token_amount)
        else:
            p["out"] += s.sol_amount
            p["sell_ts"].append(s.timestamp)
    sellers = sorted(per.items(), key=lambda kv: -kv[1]["out"])[:top]
    funding_path = f"{data_dir}/funding.json"
    funding = json.load(open(funding_path)) if os.path.exists(funding_path) else {}
    for w, _ in sellers:
        if w not in funding:
            try:
                helius.funder_why = ""
                funding[w] = helius.funder(w) or ("BOT" if getattr(helius, "funder_why", "").startswith("meer dan") else None)
            except Exception as e:
                print(f"[financier {w[:6]}: {e}]")
                funding[w] = None
    json.dump(funding, open(funding_path, "w"))
    fc = Counter(funding.get(w) for w, _ in sellers if funding.get(w) not in (None, "BOT"))

    def link(a, kind="account"):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/{kind}/{a})"

    def tm(t):
        return time.strftime("%H:%M:%S", time.gmtime(t)) if t else "-"
    tot_out = sum(v["out"] for _, v in sellers)
    # financiers van bundel-wallets of van de dev: wallets die zij betaalden zijn ook verdacht
    suspect_funders = set(bundle) | {funding.get(w) for w in bundle if funding.get(w) not in (None, "BOT")}
    L = [f"# Wie dumpte {link(mint, 'token')}?", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {len(swaps)} swaps gelezen "
         f"(launch {tm(t0)} UTC, top rond {tm(peak_t)} UTC)", "",
         f"De {len(sellers)} grootste verkopers haalden samen {tot_out:.1f} SOL op.", "",
         "| Wallet | Kocht (SOL) | Verkocht (SOL) | x | Eerste koop | Verkocht rond | In bundel | Financier |",
         "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    suspects = []
    for w, v in sellers:
        x = v["out"] / v["in"] if v["in"] else float("inf")
        st = sorted(v["sell_ts"])
        f = funding.get(w)
        fl = "bot/beurs" if f == "BOT" else (link(f) + (f" (ook {fc[f] - 1} andere)" if fc.get(f, 0) > 1 else "") if f else "?")
        L.append(f"| {link(w)} | {v['in']:.2f} | {v['out']:.2f} | {('∞' if x == float('inf') else f'{x:.1f}')}x | "
                 f"{tm(v['first'])} | {tm(st[len(st) // 2]) if st else '-'} | {'ja' if w in bundle else ''} | {fl} |")
        if x >= 2 or w in bundle or (f and f in suspect_funders):
            suspects.append(w)
    # verkopers zonder (of met weinig) zichtbare koop kregen hun tokens van een andere wallet
    L += ["", "## Verkochten zonder zelf te kopen: van wie kregen ze de tokens?", "",
          "Zo'n bron-wallet kocht vroeg en schoof de tokens door: vaak de echte insider.", ""]
    srcs = {}
    for w, v in sellers:
        if v["in"] * 2 > v["out"]:
            continue
        try:
            srcs[w] = token_sources(helius, w, mint)
        except Exception as e:
            print(f"[bron {w[:6]}: {e}]")
            continue
        for b, amt in srcs[w].most_common(3):
            if b not in funding:
                try:
                    funding[b] = helius.funder(b)
                except Exception:
                    funding[b] = None
            pb = per.get(b, {"in": 0.0, "out": 0.0, "first": None})
            L.append(f"- {link(w)} (verkocht {v['out']:.1f} SOL) kreeg tokens van {link(b)}"
                     f" · die kocht {pb['in']:.2f} SOL, eerste koop {tm(pb['first'])}, financier "
                     f"{(link(funding[b]) if funding.get(b) not in (None, 'BOT') else (funding.get(b) or '?'))}")
            suspects.append(b)
    if not srcs:
        L.append("- geen")
    json.dump(funding, open(funding_path, "w"))
    shared = [(f, n) for f, n in fc.items() if n >= 2]
    L += ["", "## Financiers van meerdere grote verkopers", ""]
    L += [f"- {link(f)} financierde {n} van de grote verkopers" for f, n in shared] or ["- geen"]
    os.makedirs(f"{data_dir}/dump", exist_ok=True)
    open(f"{data_dir}/dump/{mint}.md", "w").write("\n".join(L) + "\n")
    json.dump({"mint": mint, "suspects": {w: round(per[w]["out"], 3) for w in suspects},
               "t": int(time.time())}, open(f"{data_dir}/dump/{mint}.json", "w"), indent=1)
    from .trace import add_candidates
    add_candidates(data_dir, suspects, f"dumpte {mint[:6]} met winst")
    print(f"dump {mint[:8]}: {len(swaps)} swaps, {len(suspects)} verdachten, {len(shared)} gedeelde financiers")
