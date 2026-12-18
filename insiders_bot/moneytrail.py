"""Geldspoor: waar ging de winst van de insiders heen na een dump?

De wallets zijn per launch nieuw, maar het geld komt ergens samen: een verzamel-wallet (die vaak ook
de volgende launch financiert) of een persoonlijk stortingsadres bij een beurs. Komt hetzelfde adres
bij twee verschillende rugs terug, dan is het dezelfde groep.

Input: data/dump/<mint>.json (verdachten uit `dump`). Uitkomst: data/geld/<mint>.md en data/geld.json
(alle bestemmingen over alle rugs). Bestemmingen die meerdere insiders of meerdere rugs verbinden komen
op data/financiers.txt, zodat de makers-controle hun volgende launch ziet.
"""
import json
import os
import time
from collections import Counter, defaultdict

from .sources import _get

MIN_SOL = 0.5


def sol_out(helius, wallet, since=0):
    """SOL die deze wallet als pure overboeking verstuurde (laatste 100 transacties)."""
    out = Counter()
    url = f"{helius.BASE}/addresses/{wallet}/transactions?api-key={helius.key}&limit=100"
    for tx in _get(url) or []:
        if int(tx.get("timestamp") or 0) < since:
            continue
        if tx.get("type") == "SWAP" or tx.get("tokenTransfers"):
            continue
        for n in tx.get("nativeTransfers") or []:
            if n.get("fromUserAccount") == wallet and n.get("toUserAccount") not in (None, wallet):
                amt = float(n.get("amount") or 0) / 1e9
                if amt >= MIN_SOL:
                    out[n["toUserAccount"]] += amt
    return out


def busy(helius, addr):
    """Heel actief adres (>= 1000 transacties): beurs of dienst, geen eigen wallet."""
    try:
        return len(helius._rpc("getSignaturesForAddress", [addr, {"limit": 1000}]) or []) >= 1000
    except Exception:
        return False


def run(helius, mint, data_dir="data"):
    d = json.load(open(f"{data_dir}/dump/{mint}.json"))
    suspects = d["suspects"]
    since = d.get("t", 0) - 6 * 3600
    dest = defaultdict(lambda: {"sol": 0.0, "from": set()})
    for w in suspects:
        try:
            for a, amt in sol_out(helius, w, since).items():
                if a in suspects:
                    continue
                dest[a]["sol"] += amt
                dest[a]["from"].add(w)
        except Exception as e:
            print(f"[{w[:6]}: {e}]")
    top = sorted(dest.items(), key=lambda kv: -kv[1]["sol"])[:12]
    # tweede stap: waar stuurden de grootste bestemmingen het door?
    hop2 = defaultdict(lambda: {"sol": 0.0, "from": set()})
    kinds = {}
    for a, v in top:
        kinds[a] = "beurs/dienst" if busy(helius, a) else "wallet"
        if kinds[a] == "wallet" and v["sol"] >= 2:
            try:
                for b, amt in sol_out(helius, a, since).items():
                    hop2[b]["sol"] += amt
                    hop2[b]["from"].add(a)
            except Exception:
                pass
    top2 = sorted(hop2.items(), key=lambda kv: -kv[1]["sol"])[:8]
    for b, _ in top2:
        kinds.setdefault(b, "beurs/dienst" if busy(helius, b) else "wallet")

    # over alle rugs bijhouden
    gpath = f"{data_dir}/geld.json"
    g = json.load(open(gpath)) if os.path.exists(gpath) else {}
    for a, v in top + top2:
        e = g.setdefault(a, {"coins": [], "sol": 0.0, "kind": kinds.get(a)})
        if mint not in e["coins"]:
            e["coins"].append(mint)
            e["sol"] = round(e["sol"] + v["sol"], 2)
    json.dump(g, open(gpath, "w"), indent=1)

    def link(a, kind="account"):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/{kind}/{a})"
    L = [f"# Geldspoor na de dump van {link(mint, 'token')}", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {len(suspects)} verdachte wallets gevolgd", "",
         "## Stap 1: waar stuurden de insiders hun SOL heen", "",
         "| Bestemming | SOL | Van hoeveel insiders | Soort | Ook bij andere rugs |", "| --- | --- | --- | --- | --- |"]
    for a, v in top:
        other = [c for c in g.get(a, {}).get("coins", []) if c != mint]
        L.append(f"| {link(a)} | {v['sol']:.1f} | {len(v['from'])} | {kinds.get(a)} | {len(other) or ''} |")
    if not top:
        L.append("| nog niets verstuurd (zit nog in de wallets) | | | | |")
    L += ["", "## Stap 2: waar ging het daarna heen", "", "| Bestemming | SOL | Soort | Ook bij andere rugs |", "| --- | --- | --- | --- |"]
    for b, v in top2:
        other = [c for c in g.get(b, {}).get("coins", []) if c != mint]
        L.append(f"| {link(b)} | {v['sol']:.1f} | {kinds.get(b)} | {len(other) or ''} |")
    if not top2:
        L.append("| - | | | |")
    os.makedirs(f"{data_dir}/geld", exist_ok=True)
    open(f"{data_dir}/geld/{mint}.md", "w").write("\n".join(L) + "\n")

    # verzamel-wallets op de volglijst
    fpath = f"{data_dir}/financiers.txt"
    have = open(fpath).read() if os.path.exists(fpath) else ""
    with open(fpath, "a") as f:
        for a, v in top + top2:
            multi = len(v["from"]) >= 2 or len(g.get(a, {}).get("coins", [])) >= 2
            if kinds.get(a) == "wallet" and multi and v["sol"] >= 5 and a not in have:
                f.write(f"{a}  # auto: verzamel-wallet na dump {mint[:6]} ({v['sol']:.0f} SOL)\n")
    print(f"geld {mint[:8]}: {len(top)} bestemmingen, {len(top2)} in stap 2")
