"""Caller-check (systeem van Rus): een caller koopt zichtbaar en houdt vast of verkoopt met verlies,
terwijl zijn verborgen insider-wallets in DEZELFDE coins met winst verkopen op zijn volgers.

Werkwijze: neem de recente coins van één of meer callers. Lees per coin alle trades. Een wallet die in
2 of meer van die coins minstens 2x maakte (of tokens kreeg en die verkocht), is een kandidaat-insider
van deze caller(s). Uitkomst: data/callers/<naam>.md; kandidaten gaan naar de 3x-controle.
"""
import os
import time
from collections import defaultdict

from .dumpers import all_swaps

MIN_X = 2.0
MIN_OUT = 1.0


def caller_coins(helius, caller, max_coins=8):
    coins = {}
    for s in helius.swaps_for_address(caller, pages=2):
        if s.wallet == caller and s.side == "buy" and s.mint not in coins:
            coins[s.mint] = s.timestamp
    return list(coins)[:max_coins]


def run(helius, callers, data_dir="data", max_coins=8, pages=8):
    coins = []
    for c in callers:
        try:
            for m in caller_coins(helius, c, max_coins):
                if m not in coins:
                    coins.append(m)
        except Exception as e:
            print(f"[caller {c[:6]}: {e}]")
    hits = defaultdict(dict)          # wallet -> {coin: (in, out)}
    caller_res = defaultdict(dict)    # caller -> {coin: (in, out)}
    for m in coins:
        try:
            swaps = all_swaps(helius, m, pages)
        except Exception as e:
            print(f"[coin {m[:6]}: {e}]")
            continue
        per = defaultdict(lambda: [0.0, 0.0])
        for s in swaps:
            per[s.wallet][0 if s.side == "buy" else 1] += s.sol_amount
        for w, (i, o) in per.items():
            if w in callers:
                caller_res[w][m] = (i, o)
            elif o >= MIN_OUT and (i == 0 or o / i >= MIN_X):
                hits[w][m] = (i, o)
    ranked = sorted(((w, d) for w, d in hits.items() if len(d) >= 2), key=lambda x: (-len(x[1]), -sum(v[1] for v in x[1].values())))

    def link(a, kind="account"):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/{kind}/{a})"
    name = "_".join(c[:6] for c in callers)
    L = [f"# Caller-check: {', '.join(link(c) for c in callers)}", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {len(coins)} coins van de caller(s) bekeken", "",
         "## Hoe deden de callers het zelf?", "", "| Caller | Coin | SOL in | SOL uit |", "| --- | --- | --- | --- |"]
    for c, d in caller_res.items():
        for m, (i, o) in d.items():
            L.append(f"| {link(c)} | {link(m, 'token')} | {i:.2f} | {o:.2f} |")
    L += ["", f"## Wallets die in 2+ van deze coins minstens {MIN_X:.0f}x maakten", "",
          "| Wallet | Coins met winst | SOL in | SOL uit | Per coin |", "| --- | --- | --- | --- | --- |"]
    for w, d in ranked[:30]:
        si, so = sum(v[0] for v in d.values()), sum(v[1] for v in d.values())
        per = ", ".join(f"{m[:4]}: {v[0]:.1f}→{v[1]:.1f}" for m, v in d.items())
        L.append(f"| {link(w)} | {len(d)} van {len(coins)} | {si:.1f} | {so:.1f} | {per} |")
    if not ranked:
        L.append("| geen | | | | |")
    os.makedirs(f"{data_dir}/callers", exist_ok=True)
    open(f"{data_dir}/callers/{name}.md", "w").write("\n".join(L) + "\n")
    from .trace import add_candidates
    add_candidates(data_dir, [w for w, _ in ranked[:30]], f"winst in coins van caller {name}")
    print(f"callers {name}: {len(coins)} coins, {len(ranked)} wallets met winst in 2+ coins")
