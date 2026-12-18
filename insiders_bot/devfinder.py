"""Devs vinden die hun eigen bundel financieren (patroon van de WALTER-dev, Rus 18-12).

Per stijger:
1. De maker = wie de eerste transactie (CREATE) betaalde.            ~110 credits
2. Naar welke wallets stuurde de maker SOL (laatste 200 transacties). ~200 credits
3. Hoeveel van de vroege kopers (eerste 10 seconden) kregen SOL van hem?
Zijn dat er 3 of meer, dan volgt dezelfde werkwijze: de maker gaat op data/financiers.txt en de
makers-controle (elke 5 minuten) let op zijn volgende launch.
Uitkomst: data/devs.json (cache) en data/DEVS.md.
"""
import json
import os
import time

from .groupcheck import funded_by
from .sources import _get

EARLY_SECONDS = 10
MIN_OWN_WALLETS = 3


def creator_of(helius, mint):
    sigs = helius.oldest_signatures(mint, 5) or []
    if not sigs:
        return None
    txs = _get(f"{helius.BASE}/transactions?api-key={helius.key}", body={"transactions": sigs}) or []
    for tx in txs:
        if tx.get("type") == "CREATE" or "CREATE" in str(tx.get("description", "")).upper():
            return tx.get("feePayer")
    return txs[0].get("feePayer") if txs else None


def check_mint(helius, mint, early_swaps):
    dev = creator_of(helius, mint)
    if not dev:
        return {"dev": None}
    t0 = min((s.timestamp for s in early_swaps), default=0)
    early = {s.wallet for s in early_swaps if s.side == "buy" and s.timestamp - t0 <= EARLY_SECONDS}
    early.discard(dev)
    funded = funded_by(helius, dev, pages=2)
    own = sorted(w for w in early if w in funded)
    dev_buy = sum(s.sol_amount for s in early_swaps if s.wallet == dev and s.side == "buy")
    return {"dev": dev, "own": own, "own_sol": round(sum(funded[w] for w in own), 2),
            "dev_buy": round(dev_buy, 2), "early": len(early), "t": int(time.time())}


def run(helius, mints_with_swaps, data_dir="data", budget=40):
    """mints_with_swaps: {mint: [Swap]} (vroege swaps, al in cache). Controleert max `budget` nieuwe coins."""
    path = f"{data_dir}/devs.json"
    cache = json.load(open(path)) if os.path.exists(path) else {}
    done = 0
    for mint, swaps in mints_with_swaps.items():
        if mint in cache or not swaps:
            continue
        if done >= budget:
            break
        try:
            cache[mint] = check_mint(helius, mint, swaps)
        except Exception as e:
            print(f"[dev {mint[:8]}: {e}]")
            continue
        done += 1
    json.dump(cache, open(path, "w"), indent=1)
    found = {}
    for mint, r in cache.items():
        if r.get("dev") and len(r.get("own", [])) >= MIN_OWN_WALLETS:
            found.setdefault(r["dev"], []).append(mint)
    # op de volglijst zetten
    fpath = f"{data_dir}/financiers.txt"
    have = open(fpath).read() if os.path.exists(fpath) else ""
    added = 0
    with open(fpath, "a") as f:
        for dev, mints in found.items():
            if dev not in have:
                f.write(f"{dev}  # auto: dev die eigen bundel financierde ({len(mints)} coins)\n")
                added += 1
    write_report(cache, found, f"{data_dir}/DEVS.md")
    print(f"devs: {done} coins bekeken, {len(found)} devs met eigen bundel, {added} nieuw op de volglijst")
    return found


def write_report(cache, found, path):
    def link(a, kind="account"):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/{kind}/{a})"
    L = ["# Devs die hun eigen bundel financieren", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {len(cache)} stijgers bekeken", "",
         f"Patroon: de maker van de coin stuurde SOL naar {MIN_OWN_WALLETS} of meer wallets die in de eerste "
         f"{EARLY_SECONDS} seconden kochten. Deze devs staan op de volglijst (makers-controle elke 5 minuten).", "",
         "| Dev | Coin | Eigen wallets bij launch | SOL naar die wallets | Dev kocht zelf (SOL) |",
         "| --- | --- | --- | --- | --- |"]
    rows = [(m, r) for m, r in cache.items() if r.get("dev") and len(r.get("own", [])) >= MIN_OWN_WALLETS]
    for m, r in sorted(rows, key=lambda x: -len(x[1]["own"])):
        L.append(f"| {link(r['dev'])} | {link(m, 'token')} | {len(r['own'])} van {r['early']} | {r['own_sol']} | {r['dev_buy']} |")
    if not rows:
        L.append("| nog geen gevonden | | | | |")
    L += ["", f"Devs die meerdere keren voorkomen: " +
          (", ".join(f"{link(d)} ({len(ms)}x)" for d, ms in found.items() if len(ms) > 1) or "nog geen")]
    open(path, "w").write("\n".join(L) + "\n")
