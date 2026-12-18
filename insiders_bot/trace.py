"""Spoorzoeker: wie zit er achter de bundel van één coin?

Per bundel-wallet (kocht in de eerste seconden):
  1. financier: wie stuurde hem zijn eerste SOL;
  2. uitstroom: naar welke adressen hij daarna SOL of deze tokens stuurde (vaak terug naar de eigenaar);
  3. andere stijgers waar dezelfde wallet ook vroeg in zat.
Adressen die bij meerdere bundel-wallets terugkomen (als financier of als ontvanger) zijn de
waarschijnlijke eigenaar / 'moeder-wallet'. Dat is het spoor naar de caller of dev.
"""
import json
import os
import time
from collections import Counter

from .models import Swap

BUNDLE_SECONDS = 2
MIN_OUT_SOL = 0.1


def outflows(helius, wallet, mint):
    """SOL- en tokenstromen VAN deze wallet naar andere adressen (laatste 100 transacties)."""
    sol, tok = Counter(), Counter()
    url = f"{helius.BASE}/addresses/{wallet}/transactions?api-key={helius.key}&limit=100"
    from .sources import _get
    for tx in _get(url) or []:
        # alleen pure overboekingen (geen swap): anders tellen pools en bonding curves mee
        pure = not tx.get("tokenTransfers") and tx.get("type") != "SWAP"
        for n in (tx.get("nativeTransfers", []) if pure else []):
            if n.get("fromUserAccount") == wallet and n.get("toUserAccount") not in (None, wallet):
                amt = float(n.get("amount") or 0) / 1e9
                if amt >= MIN_OUT_SOL:
                    sol[n["toUserAccount"]] += amt
        for t in tx.get("tokenTransfers", []):
            if t.get("mint") == mint and t.get("fromUserAccount") == wallet and t.get("toUserAccount") not in (None, wallet):
                # tokens naar een andere wallet (niet verkocht maar verplaatst); pools vallen er ook onder
                if not tx.get("type") == "SWAP":
                    tok[t["toUserAccount"]] += float(t.get("tokenAmount") or 0)
    return sol, tok


def trace(helius, mint, data_dir="data", max_wallets=25):
    early_path = f"{data_dir}/early/{mint}.json"
    if os.path.exists(early_path):
        swaps = [Swap(**d) for d in json.load(open(early_path))]
    else:
        swaps = helius.earliest_swaps(mint)
    swaps.sort(key=lambda s: s.timestamp)
    t0 = swaps[0].timestamp
    bundle = []
    for s in swaps:
        if s.side == "buy" and s.timestamp - t0 <= BUNDLE_SECONDS and s.wallet not in bundle:
            bundle.append(s.wallet)
    bundle = bundle[:max_wallets]
    print(f"{len(bundle)} bundel-wallets in {mint[:8]}")

    fund_path = f"{data_dir}/funding.json"
    funding = json.load(open(fund_path)) if os.path.exists(fund_path) else {}
    others = {}
    for f in os.listdir(f"{data_dir}/early") if os.path.isdir(f"{data_dir}/early") else []:
        m = f[:-5]
        if m != mint:
            others[m] = {d["wallet"] for d in json.load(open(f"{data_dir}/early/{f}")) if d["side"] == "buy"}

    rows, fund_c, sol_c, tok_c = [], Counter(), Counter(), Counter()
    for w in bundle:
        if w not in funding:
            try:
                helius.funder_why = ""
                funding[w] = helius.funder(w) or ("BOT" if getattr(helius, "funder_why", "").startswith("meer dan") else None)
            except Exception as e:
                print(f"[financier {w[:6]}: {e}]")
                funding[w] = None
        try:
            sol, tok = outflows(helius, w, mint)
        except Exception as e:
            print(f"[uitstroom {w[:6]}: {e}]")
            sol, tok = Counter(), Counter()
        f = funding.get(w)
        if f and f != "BOT":
            fund_c[f] += 1
        for a in sol:
            sol_c[a] += 1
        for a in tok:
            tok_c[a] += 1
        bought = sum(s.sol_amount for s in swaps if s.wallet == w and s.side == "buy")
        also = [m for m, ws in others.items() if w in ws]
        rows.append((w, bought, f, sol.most_common(2), tok.most_common(2), also))
        time.sleep(0.3)
    json.dump(funding, open(fund_path, "w"))

    def link(a):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/account/{a})"
    shared = [(a, n, "financier") for a, n in fund_c.items() if n >= 2] + \
             [(a, n, "ontving SOL") for a, n in sol_c.items() if n >= 2] + \
             [(a, n, "ontving tokens") for a, n in tok_c.items() if n >= 2]
    shared.sort(key=lambda x: -x[1])
    # Is het adres een gewone wallet, of een pool/programma (dan is het geen eigenaar)?
    kinds = {}
    addrs = list({a for a, _, _ in shared} | {a for r in rows for a, _ in r[3]})[:100]
    if addrs:
        try:
            info = helius._rpc("getMultipleAccounts", [addrs, {"encoding": "base64"}])["value"]
            for a, i in zip(addrs, info):
                own = (i or {}).get("owner")
                kinds[a] = "wallet" if own in (None, "11111111111111111111111111111111") else "pool/programma"
        except Exception as e:
            print(f"[soort adres: {e}]")
    L = [f"# Spoor: bundel van [{mint[:6]}…{mint[-4:]}](https://dexscreener.com/solana/{mint})", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {len(bundle)} wallets kochten in de eerste "
         f"{BUNDLE_SECONDS} seconden.", "",
         "## Gedeelde adressen (waarschijnlijke eigenaar)", "",
         "Een adres dat meerdere bundel-wallets financierde, of waar meerdere bundel-wallets hun SOL/tokens heen stuurden.", ""]
    if shared:
        L += ["| Adres | Rol | Aantal bundel-wallets | Soort |", "| --- | --- | --- | --- |"]
        L += [f"| {link(a)} | {r} | {n} | {kinds.get(a, '?')} |" for a, n, r in shared[:20]]
    else:
        L.append("Geen gedeeld adres gevonden.")
    L += ["", "## Per bundel-wallet", "",
          "| Wallet | Kocht (SOL) | Financier | SOL naar | Tokens naar | Ook vroeg in |", "| --- | --- | --- | --- | --- | --- |"]
    for w, b, f, so, to, also in rows:
        fs = "bot (5000+ tx)" if f == "BOT" else (link(f) if f else "?")
        ss = ", ".join(f"{link(a)} ({v:.1f})" for a, v in so) or "-"
        ts = ", ".join(link(a) for a, _ in to) or "-"
        L.append(f"| {link(w)} | {b:.2f} | {fs} | {ss} | {ts} | {len(also)} andere stijgers |")
    os.makedirs(f"{data_dir}/spoor", exist_ok=True)
    out = f"{data_dir}/spoor/{mint}.md"
    open(out, "w").write("\n".join(L) + "\n")
    print("\n".join(L[:20]))
    return out
