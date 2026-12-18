"""Automatisch winnaars zoeken: memecoins die sinds hun launch enorm gestegen zijn.

AANNAME: pump.fun-tokens (mint eindigt op 'pump') starten rond $5.000 marktwaarde.
Een token met nu >= $50.000 FDV is dan ~10x of meer gestegen. We kijken naar tokens
van maximaal 30 dagen oud met voldoende liquiditeit. Winnaars worden bewaard in
winners_auto.txt, zodat de lijst elke dag groeit.
"""
import os
import time

MIN_FDV = 50_000            # pump.fun-tokens (start ~$5k), dus ~10x
# Andere Solana-tokens (Raydium, Meteora, Orca, ...): we kennen de startprijs niet, dus
# AANNAME: winnaar als hij +300% in 24 uur of +200% in 6 uur deed, of binnen 7 dagen $1M FDV haalde.
MIN_RISE_24H = 300
MIN_RISE_6H = 200
MIN_FDV_OTHER = 1_000_000
SKIP = {"So11111111111111111111111111111111111111112",
        "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
        "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}  # USDT
MIN_LIQ = 20_000
MAX_AGE_DAYS = 30


def gather_mints(dex, extra_sources=()):
    """Kandidaten uit alle bronnen; een bron die faalt slaan we over."""
    allm = list(dex.recent_solana_tokens())
    print(f"DexScreener: {len(allm)} tokens")
    for src in extra_sources:
        try:
            ms = src.mints()
            print(f"{type(src).__name__}: {len(ms)} tokens")
            allm += ms
        except Exception as e:
            print(f"[{type(src).__name__} mislukt: {e}]")
    return list(dict.fromkeys(allm))


def find_winners(dex, path="winners_auto.txt", extra_sources=()):
    known = set()
    if os.path.exists(path):
        known = {l.strip() for l in open(path) if l.strip() and not l.startswith("#")}
    allm = gather_mints(dex, extra_sources)
    cands = [m for m in allm if m not in known and m not in SKIP]
    print(f"{len(allm)} Solana-tokens gevonden, waarvan {len(cands)} nieuw")
    new, why = [], {"fdv": 0, "liq": 0, "age": 0}
    now_ms = time.time() * 1000
    for m, p in dex.pairs_bulk(cands).items():
        fdv = p.get("fdv") or 0
        liq = (p.get("liquidity") or {}).get("usd") or 0
        age_d = (now_ms - (p.get("pairCreatedAt") or now_ms)) / 86400000
        ch = p.get("priceChange") or {}
        rose = (m.endswith("pump") and fdv >= MIN_FDV) or (ch.get("h24") or 0) >= MIN_RISE_24H \
            or (ch.get("h6") or 0) >= MIN_RISE_6H or (age_d <= 7 and fdv >= MIN_FDV_OTHER)
        if not rose:
            why["fdv"] += 1
        elif liq < MIN_LIQ and p.get("dexId") not in ("pumpfun", "pumpswap"):
            # pump.fun-coins op de bonding curve hebben vaak geen 'liquidity'-getal; die laten we door
            why["liq"] += 1
        elif age_d > MAX_AGE_DAYS:
            why["age"] += 1
        else:
            new.append(m)
    print(f"afgewezen: niet hard genoeg gestegen {why['fdv']}, te weinig liquiditeit {why['liq']}, te oud {why['age']}")
    with open(path, "a") as f:
        for m in new:
            f.write(m + "\n")
    print(f"{len(cands)} nieuwe kandidaten bekeken, {len(new)} winnaars erbij ({len(known) + len(new)} totaal)")
    # Handmatige tips van Rus: elke mint in winners_handmatig.txt telt altijd als winnaar.
    manual_path = os.path.join(os.path.dirname(path) or ".", "winners_handmatig.txt")
    manual = []
    if os.path.exists(manual_path):
        manual = [l.split("#")[0].strip() for l in open(manual_path) if l.split("#")[0].strip()]
        print(f"{len(manual)} handmatige winnaars")
    return sorted(known | set(new)) + [m for m in manual if m not in known and m not in new]
