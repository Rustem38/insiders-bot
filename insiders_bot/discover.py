"""Automatisch winnaars zoeken: memecoins die sinds hun launch enorm gestegen zijn.

AANNAME: pump.fun-tokens (mint eindigt op 'pump') starten rond $5.000 marktwaarde.
Een token met nu >= $100.000 FDV is dan ~20x of meer gestegen. We kijken naar tokens
van maximaal 30 dagen oud met voldoende liquiditeit. Winnaars worden bewaard in
winners_auto.txt, zodat de lijst elke dag groeit.
"""
import os
import time

MIN_FDV = 100_000
MIN_LIQ = 20_000
MAX_AGE_DAYS = 30


def find_winners(dex, path="winners_auto.txt"):
    known = set()
    if os.path.exists(path):
        known = {l.strip() for l in open(path) if l.strip() and not l.startswith("#")}
    allm = dex.recent_solana_tokens()
    cands = [m for m in allm if m.endswith("pump") and m not in known]
    print(f"{len(allm)} Solana-tokens gevonden, waarvan {len(cands)} nieuwe pump.fun-tokens")
    new, why = [], {"fdv": 0, "liq": 0, "age": 0}
    now_ms = time.time() * 1000
    for m, p in dex.pairs_bulk(cands).items():
        fdv = p.get("fdv") or 0
        liq = (p.get("liquidity") or {}).get("usd") or 0
        age_d = (now_ms - (p.get("pairCreatedAt") or now_ms)) / 86400000
        if fdv < MIN_FDV:
            why["fdv"] += 1
        elif liq < MIN_LIQ:
            why["liq"] += 1
        elif age_d > MAX_AGE_DAYS:
            why["age"] += 1
        else:
            new.append(m)
    print(f"afgewezen: te lage FDV {why['fdv']}, te weinig liquiditeit {why['liq']}, te oud {why['age']}")
    with open(path, "a") as f:
        for m in new:
            f.write(m + "\n")
    print(f"{len(cands)} nieuwe kandidaten bekeken, {len(new)} winnaars erbij ({len(known) + len(new)} totaal)")
    return sorted(known | set(new))
