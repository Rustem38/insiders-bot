"""Groepscontrole per financier (idee: een team gebruikt per launch verse wallets).

Voor elke financier: alle wallets waar hij SOL heen stuurde, en van elk van die wallets de trades per coin.
Zo zien we of de GROEP steeds winst maakt, ook als elke losse wallet maar 1 of 2 trades heeft,
en welke van die wallets bij elke trade winst maakten. Uitkomst: data/groep/<financier>.md"""
import json
import os
import time
from collections import defaultdict

from .scoring import trades_per_token
from .sources import _get

MIN_SOL = 0.05


def funded_by(helius, addr, pages=5):
    """Wallets die van `addr` SOL kregen: {wallet: totaal SOL}. pages x 100 credits."""
    out, before = defaultdict(float), None
    for _ in range(pages):
        url = f"{helius.BASE}/addresses/{addr}/transactions?api-key={helius.key}&limit=100"
        if before:
            url += f"&before={before}"
        txs = _get(url) or []
        if not txs:
            break
        for tx in txs:
            for t in tx.get("nativeTransfers") or []:
                sol = float(t.get("amount") or 0) / 1e9
                to = t.get("toUserAccount")
                if t.get("fromUserAccount") == addr and to and to != addr and sol >= MIN_SOL:
                    out[to] += sol
        before = txs[-1].get("signature")
        if len(txs) < 100:
            break
    return dict(out)


def check_group(helius, addr, data_dir="data", max_wallets=40, note=""):
    funded = funded_by(helius, addr)
    wallets = sorted(funded, key=lambda w: -funded[w])[:max_wallets]
    rows, tot_in, tot_out, n_win, n_loss, n_open = [], 0.0, 0.0, 0, 0, 0
    per_coin = defaultdict(lambda: [0.0, 0.0, 0])
    now = time.time()
    for w in wallets:
        try:
            swaps = helius.swaps_for_address(w, pages=2)
        except Exception as e:
            print(f"[{w[:6]}: {e}]")
            continue
        swaps = [s for s in swaps if s.wallet == w]
        if len(swaps) > 150:   # heel actieve wallet: bot of beurs, geen verse launch-wallet
            rows.append((w, funded[w], None, 0, 0, 0, 0.0, 0.0, "bot/actief"))
            continue
        per = trades_per_token(swaps)
        win = loss = op = 0
        si = so = 0.0
        for m, t in per.items():
            if t["sol_in"] < MIN_SOL:
                continue
            x = t["sol_out"] / t["sol_in"]
            sold = t["tok_out"] >= 0.9 * t["tok_in"]
            if sold or now - t["first"] > 7 * 86400:
                if x >= 1:
                    win += 1
                else:
                    loss += 1
            else:
                op += 1
            si += t["sol_in"]
            so += t["sol_out"]
            pc = per_coin[m]
            pc[0] += t["sol_in"]; pc[1] += t["sol_out"]; pc[2] += 1
        tot_in += si; tot_out += so; n_win += win; n_loss += loss; n_open += op
        status = "alleen winst" if win and not loss else ("verlies" if loss else ("open" if op else "geen trades"))
        rows.append((w, funded[w], win + loss + op, win, loss, op, si, so, status))

    def link(a):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/account/{a})"
    pnl = tot_out - tot_in
    L = [f"# Groep van financier {link(addr)}", "", note, "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}", "",
         f"**{len(funded)} wallets** kregen SOL van hem; {len(wallets)} bekeken.", "",
         f"**Groep samen:** {tot_in:.1f} SOL ingelegd, {tot_out:.1f} SOL terug = **{pnl:+.1f} SOL**. "
         f"Trades: {n_win} winst, {n_loss} verlies, {n_open} nog open.", "",
         "Let op: tokens die een wallet doorstuurde in plaats van verkocht, tellen hier als niet verkocht.", "",
         "## Per wallet", "", "| Wallet | Kreeg SOL | Trades | Winst | Verlies | Open | SOL in | SOL uit | Uitslag |",
         "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for w, f, n, win, loss, op, si, so, st in sorted(rows, key=lambda r: (r[8] != "alleen winst", -(r[7] - r[6]))):
        L.append(f"| {link(w)} | {f:.2f} | {n if n is not None else '-'} | {win} | {loss} | {op} | {si:.2f} | {so:.2f} | {st} |")
    L += ["", "## Per coin (hele groep)", "", "| Coin | Wallets | SOL in | SOL uit | x |", "| --- | --- | --- | --- | --- |"]
    for m, (si, so, n) in sorted(per_coin.items(), key=lambda kv: -kv[1][0])[:30]:
        L.append(f"| {link(m)} | {n} | {si:.2f} | {so:.2f} | {so / si if si else 0:.2f}x |")
    os.makedirs(f"{data_dir}/groep", exist_ok=True)
    open(f"{data_dir}/groep/{addr}.md", "w").write("\n".join(L) + "\n")
    print(f"groep {addr[:6]}: {len(funded)} gefinancierd, {tot_in:.1f} in, {tot_out:.1f} uit, "
          f"{n_win} winst / {n_loss} verlies / {n_open} open, alleen-winst wallets: "
          f"{sum(1 for r in rows if r[8] == 'alleen winst')}")
    return rows
