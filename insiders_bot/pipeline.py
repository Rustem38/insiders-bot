"""Volledige automatische zoektocht naar insiders, volgens de regels van Rus."""
import time

from . import scoring
from .discover import find_winners


def auto_scan(helius, dex, data_dir="data", max_winners=40, candidates=60):
    winners = find_winners(dex, f"{data_dir}/winners_auto.txt")[-max_winners:]
    early = {}
    for m in winners:
        try:
            early[m] = helius.earliest_swaps(m)
            print(f"{m[:8]}…: {len(early[m])} vroege swaps")
        except Exception as e:
            print(f"[fout bij {m[:8]}: {e}]")
    ranked = scoring.rank_wallets(early, min_hits=scoring.MIN_HITS)
    bundles = scoring.bundle_wallets(early)
    # bundel-wallets eerst, dan de rest op score
    ranked.sort(key=lambda s: (bundles.get(s.wallet, 0), s.score), reverse=True)
    now, approved, rows = int(time.time()), [], []
    for st in ranked[:candidates]:
        if "waarschijnlijk bot" in st.flags:
            continue
        try:
            hist = helius.swaps_for_address(st.wallet, limit=100, pages=3)
        except Exception as e:
            print(f"[fout bij {st.wallet[:6]}: {e}]")
            continue
        ok, res = scoring.strict_check([s for s in hist if s.wallet == st.wallet], now)
        rows.append((st, ok, res, bundles.get(st.wallet, 0)))
        if ok:
            approved.append(st.wallet)
    with open(f"{data_dir}/watchlist.txt", "w") as f:
        f.write("\n".join(approved) + ("\n" if approved else ""))
    lines = ["# Gevonden insider wallets", "",
             f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {len(winners)} winnaars bekeken", "",
             "Regel: elke trade minimaal 3x (200% winst); één trade eronder = afgewezen.", "",
             "| Wallet | Goedgekeurd | Bundel | Vroeg bij | Trades 3x+ | Verlies | Open | Gem. x |",
             "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for st, ok, res, b in rows:
        avg = sum(res["multiples"]) / len(res["multiples"]) if res["multiples"] else 0
        lines.append(f"| [{st.wallet[:6]}…{st.wallet[-4:]}](https://solscan.io/account/{st.wallet}) | "
                     f"{'JA' if ok else 'nee'} | {b} | {st.hits} | {res['winst']} | {res['verlies']} | {res['open']} | {avg:.1f}x |")
    open(f"{data_dir}/WALLETS.md", "w").write("\n".join(lines) + "\n")
    print(f"{len(approved)} wallets goedgekeurd van {len(rows)} gecontroleerd")
    return approved
