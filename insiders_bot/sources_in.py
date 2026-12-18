"""Bronnen van een verzamel-wallet: wie stuurde er SOL naartoe, en uit welke coins kwam dat geld?
De afzenders zijn (bij een verzamel-wallet) de insider-wallets van eerdere launches. Uitkomst: data/bronnen/<adres>.md"""
import os
import time
from collections import Counter, defaultdict

from .sources import _get

MIN_SOL = 1.0


def run(helius, addr, data_dir="data", pages=5, top=15):
    senders, first = Counter(), {}
    before = None
    for _ in range(pages):
        url = f"{helius.BASE}/addresses/{addr}/transactions?api-key={helius.key}&limit=100"
        if before:
            url += f"&before={before}"
        txs = _get(url) or []
        print(f"  pagina: {len(txs)} transacties; types {Counter(t.get('type') for t in txs).most_common(4)}")
        if not txs:
            break
        for tx in txs:
            # ook SOL die via een andere route binnenkwam: saldo van addr omhoog, afzender = feePayer
            mine = next((a for a in tx.get("accountData") or [] if a.get("account") == addr), None)
            got = float((mine or {}).get("nativeBalanceChange") or 0) / 1e9
            if got >= MIN_SOL and not any(n.get("toUserAccount") == addr for n in tx.get("nativeTransfers") or []):
                fp = tx.get("feePayer")
                if fp and fp != addr:
                    senders[fp] += got
                    first[fp] = int(tx.get("timestamp") or 0)
            for n in tx.get("nativeTransfers") or []:
                amt = float(n.get("amount") or 0) / 1e9
                if n.get("toUserAccount") == addr and n.get("fromUserAccount") not in (None, addr) and amt >= MIN_SOL:
                    senders[n["fromUserAccount"]] += amt
                    first[n["fromUserAccount"]] = int(tx.get("timestamp") or 0)
        before = txs[-1].get("signature")
        if len(txs) < 100:
            break
    rows = []
    coins_all = Counter()
    for w, sol in senders.most_common(top):
        coins = defaultdict(lambda: [0.0, 0.0])
        try:
            for s in helius.swaps_for_address(w, pages=1):
                if s.wallet != w:
                    continue
                coins[s.mint][0 if s.side == "buy" else 1] += s.sol_amount
        except Exception as e:
            print(f"[{w[:6]}: {e}]")
        best = sorted(coins.items(), key=lambda kv: -kv[1][1])[:3]
        for m, _ in best:
            coins_all[m] += 1
        rows.append((w, sol, first.get(w), best))

    def link(a, kind="account"):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/{kind}/{a})"
    L = [f"# Bronnen van {link(addr)}", "", f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}", "",
         f"{len(senders)} wallets stuurden er samen {sum(senders.values()):.0f} SOL naartoe.", "",
         "| Afzender | SOL | Wanneer (UTC) | Grootste verkopen (coin: in → uit SOL) |", "| --- | --- | --- | --- |"]
    for w, sol, t, best in rows:
        b = ", ".join(f"{link(m, 'token')}: {v[0]:.1f} → {v[1]:.1f}" for m, v in best) or "-"
        L.append(f"| {link(w)} | {sol:.1f} | {time.strftime('%m-%d %H:%M', time.gmtime(t)) if t else '-'} | {b} |")
    L += ["", "## Coins die bij meerdere afzenders voorkomen (waarschijnlijk launches van deze groep)", ""]
    L += [f"- {link(m, 'token')}: {n} afzenders" for m, n in coins_all.most_common(15) if n >= 2] or ["- geen"]
    os.makedirs(f"{data_dir}/bronnen", exist_ok=True)
    open(f"{data_dir}/bronnen/{addr}.md", "w").write("\n".join(L) + "\n")
    print(f"bronnen {addr[:6]}: {len(senders)} afzenders, {sum(senders.values()):.0f} SOL")
    return [m for m, n in coins_all.items() if n >= 2]
