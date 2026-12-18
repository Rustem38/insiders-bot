"""Spoorzoeker: wie zit er achter de bundel van één coin? (extra bron van kandidaten naast de hoofdaanpak)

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

CAND_FILE = "spoor_kandidaten.json"


def add_candidates(data_dir, wallets, why):
    """Wallets uit het spoor worden kandidaat in de gewone controle (elke trade 3x)."""
    path = f"{data_dir}/{CAND_FILE}"
    cur = json.load(open(path)) if os.path.exists(path) else {}
    for w in wallets:
        if w and w != "BOT":
            cur.setdefault(w, why)
    json.dump(cur, open(path, "w"), indent=0)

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


def trace(helius, mint, data_dir="data", max_wallets=25, top_n=3, deep_pages=200):
    """deep_pages: voor coins die Rus doorstuurt bladeren we tot 200.000 transacties terug (kost ~200
    goedkope RPC-verzoeken). Een cache van een ondiepe scan (het begin niet bereikt) wordt overgedaan."""
    early_path = f"{data_dir}/early/{mint}.json"
    deep_mark = f"{data_dir}/early/{mint}.deep"
    if os.path.exists(early_path) and os.path.exists(deep_mark):
        swaps = [Swap(**d) for d in json.load(open(early_path))]
    else:
        swaps = helius.earliest_swaps(mint, max_pages=deep_pages)
        os.makedirs(f"{data_dir}/early", exist_ok=True)
        json.dump([x.__dict__ for x in swaps], open(early_path, "w"))
        open(deep_mark, "w").write("1")
    swaps.sort(key=lambda s: s.timestamp)
    if not swaps:
        print(f"[{mint[:8]}: geen swaps gevonden in de eerste transacties]")
        helius.debug_oldest(mint)
        for f in (early_path, deep_mark):
            if os.path.exists(f):
                os.remove(f)   # niet bewaren: volgende keer opnieuw proberen
        return None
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
        if not f.endswith(".json"):
            continue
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
    # Tweede laag: wie financierde de financiers? (verstopte bundels: elke wallet een eigen tussen-wallet)
    fund2_c = Counter()
    for f in {r[2] for r in rows if r[2] and r[2] != "BOT"}:
        if f not in funding:
            try:
                helius.funder_why = ""
                funding[f] = helius.funder(f) or ("BOT" if getattr(helius, "funder_why", "").startswith("meer dan") else None)
            except Exception as e:
                print(f"[financier2 {f[:6]}: {e}]")
                funding[f] = None
        g = funding.get(f)
        if g and g != "BOT":
            fund2_c[g] += 1
    json.dump(funding, open(fund_path, "w"))

    def link(a):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/account/{a})"
    shared = [(a, n, "financier") for a, n in fund_c.items() if n >= 2] + \
             [(a, n, "ontving SOL") for a, n in sol_c.items() if n >= 2] + \
             [(a, n, "ontving tokens") for a, n in tok_c.items() if n >= 2] + \
             [(a, n, "financier van de financiers") for a, n in fund2_c.items() if n >= 2]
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
    shared_f = {a for a, n in fund_c.items() if n >= 2}
    add_candidates(data_dir, [w for w, b, f, so, to, also in rows if f in shared_f], f"bundel {mint[:6]}, gedeelde financier")
    add_candidates(data_dir, [a for a, n, r in shared if kinds.get(a) == "wallet"], f"gedeeld adres bundel {mint[:6]}")
    add_candidates(data_dir, [w for w, b, f, so, to, also in rows if f != "BOT"], f"bundel {mint[:6]}")
    # Top-houders (grote winnaars) en hun verborgen wallets
    try:
        holders = helius.top_holders(mint)[:top_n]
    except Exception as e:
        print(f"[houders: {e}]")
        holders = []
    if holders:
        L += ["", "## Top-houders en hun spoor", "",
              "Per top-houder: wie kocht steeds in dezelfde seconden mee (mogelijke verborgen wallets).", ""]
        for h in holders:
            try:
                path = trace_wallet(helius, h, data_dir, max_tokens=6, pages=1, check=False)  # licht: scheelt tijd en credits
                L.append(f"- {link(h)}: [spoor]({os.path.basename(path)})")
            except Exception as e:
                L.append(f"- {link(h)}: mislukt ({e})")
    os.makedirs(f"{data_dir}/spoor", exist_ok=True)
    out = f"{data_dir}/spoor/{mint}.md"
    open(out, "w").write("\n".join(L) + "\n")
    print("\n".join(L[:20]))
    return out


def co_buyers_around(helius, mint, sig, ts, seconds=2, n=40):
    """Wallets die binnen `seconds` van een koop (signature `sig`) hetzelfde token kochten."""
    before = helius._rpc("getSignaturesForAddress", [mint, {"before": sig, "limit": n}]) or []
    after, until_page = [], None
    for _ in range(3):  # nieuwste eerst, terug tot aan de koop
        params = {"until": sig, "limit": 1000}
        if until_page:
            params["before"] = until_page
        page = helius._rpc("getSignaturesForAddress", [mint, params]) or []
        if not page:
            break
        after += page
        until_page = page[-1]["signature"]
        if len(page) < 1000:
            break
    near = [x["signature"] for x in before + after[-n:]
            if not x.get("err") and abs((x.get("blockTime") or 0) - ts) <= seconds]
    return {s.wallet for s in helius.parse_signatures(near, focus=mint) if s.side == "buy" and s.mint == mint}


def trace_wallet(helius, wallet, data_dir="data", max_tokens=15, pages=3, check=True):
    """Spoor vanaf één bekende wallet (bv. een caller of grote winnaar) naar zijn verborgen wallets."""
    from .sources import _get
    try:
        helius.funder_why = ""
        funder = helius.funder(wallet)
        fwhy = getattr(helius, "funder_why", "")
    except Exception as e:
        funder, fwhy = None, str(e)
    txs, before = [], None
    for _ in range(pages):
        url = f"{helius.BASE}/addresses/{wallet}/transactions?api-key={helius.key}&limit=100"
        if before:
            url += f"&before={before}"
        page = _get(url) or []
        if not page:
            break
        txs += page
        before = page[-1].get("signature")
    funded = Counter()
    for tx in txs:
        if tx.get("tokenTransfers") or tx.get("type") == "SWAP":
            continue
        for nt in tx.get("nativeTransfers", []):
            if nt.get("fromUserAccount") == wallet and nt.get("toUserAccount") not in (None, wallet):
                amt = float(nt.get("amount") or 0) / 1e9
                if amt >= MIN_OUT_SOL:
                    funded[nt["toUserAccount"]] += amt
    from .sources import parse_helius_swap
    buys = []
    for tx in txs:
        s = parse_helius_swap(tx, wallet=wallet)
        if s and s.wallet == wallet and s.side == "buy" and s.mint not in {b.mint for b in buys}:
            buys.append(s)
    co = Counter()
    for b in buys[:max_tokens]:
        try:
            for w in co_buyers_around(helius, b.mint, b.signature, b.timestamp) - {wallet}:
                co[w] += 1
        except Exception as e:
            print(f"[meekopers {b.mint[:8]}: {e}]")
    checked = min(len(buys), max_tokens)
    # Voorlopers: wallets die VÓÓR hem in dezelfde coins kochten (bij een caller kopen de verborgen
    # wallets eerst, daarna koopt hij zichtbaar en volgen zijn fans). Uit de vroegste swaps per coin.
    ahead, ahead_tok = Counter(), {}
    for b in buys[:max_tokens]:
        try:
            early_path = f"{data_dir}/early/{b.mint}.json"
            if os.path.exists(early_path):
                es = [Swap(**d) for d in json.load(open(early_path))]
            else:
                es = helius.earliest_swaps(b.mint)
                os.makedirs(f"{data_dir}/early", exist_ok=True)
                json.dump([x.__dict__ for x in es], open(early_path, "w"))
            for w in {x.wallet for x in es if x.side == "buy" and x.timestamp < b.timestamp and x.sol_amount >= 0.05}:
                if w != wallet:
                    ahead[w] += 1
                    ahead_tok.setdefault(w, set()).add(b.mint)
        except Exception as e:
            print(f"[voorlopers {b.mint[:8]}: {e}]")
    # soort adres (wallet of pool/programma)
    cand = [w for w, k in co.most_common(30)] + [w for w, k in ahead.most_common(30)] + list(funded)[:30] + ([funder] if funder else [])
    kinds = {}
    try:
        info = helius._rpc("getMultipleAccounts", [cand[:100], {"encoding": "base64"}])["value"] if cand else []
        for a, i in zip(cand, info):
            kinds[a] = "wallet" if (i or {}).get("owner") in (None, "11111111111111111111111111111111") else "pool/programma"
    except Exception as e:
        print(f"[soort: {e}]")

    def link(a):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/account/{a})"
    L = [f"# Spoor vanaf wallet {link(wallet)}", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}", "",
         f"**Financier:** {link(funder) if funder else 'onbekend (' + (fwhy or '?') + ')'}", "",
         f"## Wallets die steeds in dezelfde seconden meekochten ({checked} recente kopen bekeken)", "",
         "Hoe vaker, hoe waarschijnlijker het een verborgen wallet van dezelfde eigenaar is.", "",
         "| Wallet | Samen gekocht | Soort |", "| --- | --- | --- |"]
    L += [f"| {link(w)} | {n} van {checked} | {kinds.get(w, '?')} |" for w, n in co.most_common(25) if n >= 2] \
        or ["| geen wallet kocht vaker dan 1x mee | | |"]
    L += ["", f"## Voorlopers: kochten vóór hem in dezelfde coins ({checked} coins bekeken)", "",
          "Bij een caller kopen de verborgen wallets eerst; daarna koopt hij zichtbaar en volgen zijn fans.", "",
          "| Wallet | Vóór hem in | Soort |", "| --- | --- | --- |"]
    L += [f"| {link(w)} | {n} van {checked} coins | {kinds.get(w, '?')} |" for w, n in ahead.most_common(15) if n >= 2] \
        or ["| geen wallet kocht vaker dan 1x vóór hem | | |"]
    L += ["", "## Wallets die hij SOL stuurde (mogelijk zelf gefinancierd)", "", "| Wallet | SOL | Soort |", "| --- | --- | --- |"]
    L += [f"| {link(w)} | {v:.2f} | {kinds.get(w, '?')} |" for w, v in funded.most_common(20)] or ["| geen | | |"]
    # Meteen de 3x-controle op de sterkste meekopers (de mogelijke verborgen wallets)
    if check:
        from . import scoring
        from .sources import PeakFinder
        peak_path = f"{data_dir}/peaks.json"
        cache = json.load(open(peak_path)) if os.path.exists(peak_path) else {}
        pf = PeakFinder(cache, budget=60)
        # Voorlopers (Rus): kochten vóór hem en verkochten in DIE coins altijd met minimaal 2x.
        L += ["", "## Voorlopers: verkochten ze in de gedeelde coins met minimaal 2x?", "",
              "| Wallet | Uitslag | Coins 2x+ | Onder 2x | Nog in bezit | Details |", "| --- | --- | --- | --- | --- | --- |"]
        for w, n in ahead.most_common(10):
            if n < 2 or kinds.get(w) != "wallet":
                continue
            try:
                hist = [x for x in helius.swaps_for_address(w, limit=100, pages=2) if x.wallet == w]
                per = scoring.trades_per_token([x for x in hist if x.mint in ahead_tok[w]])
                good = bad = held = 0
                det = []
                for m, t in per.items():
                    if t["sol_in"] <= 0:
                        continue
                    x = t["sol_out"] / t["sol_in"]
                    sold = t["tok_out"] >= 0.95 * t["tok_in"]
                    if x >= 2:
                        good += 1
                    elif sold:
                        bad += 1
                    else:
                        held += 1
                    det.append(f"{m[:4]} {x:.1f}x")
                verdict = "STERK SPOOR" if good >= 2 and bad == 0 else ("afgewezen" if bad else "te weinig data")
                L.append(f"| {link(w)} | {verdict} | {good} | {bad} | {held} | {', '.join(det[:6])} |")
                if verdict == "STERK SPOOR":
                    add_candidates(data_dir, [w], f"verkoopt 2x+ vóór {wallet[:6]}")
            except Exception as e:
                L.append(f"| {link(w)} | mislukt: {e} | | | | |")
        L += ["", "## 3x-controle (hele geschiedenis)", "",
              "| Wallet | Uitslag | Trades 3x+ | Verlies | Open | Onbekend |", "| --- | --- | --- | --- | --- | --- |"]
        todo = [w for w, n in co.most_common(5) if n >= 2] + [w for w, n in ahead.most_common(8) if n >= 2]
        for w in dict.fromkeys(todo):
            if kinds.get(w) != "wallet":
                continue
            try:
                hist = [x for x in helius.swaps_for_address(w, limit=100, pages=1) if x.wallet == w]
                ok, r = scoring.strict_check(hist, int(time.time()), peak_fn=pf)
                verdict = "GOEDGEKEURD" if ok else ("bezig" if r["onbekend"] and not r["verlies"] else "afgewezen")
                L.append(f"| {link(w)} | {verdict} | {r['winst']} | {r['verlies']} | {r['open']} | {r['onbekend']} |")
                for d in r["detail"][:12]:
                    pk = d[5] if len(d) > 5 and d[5] else None
                    L.append(f"| ↳ [{d[0][:6]}…](https://dexscreener.com/solana/{d[0]}) | eigen {d[3]}x, piek {pk or '-'}x | | | | |")
            except Exception as e:
                L.append(f"| {link(w)} | mislukt: {e} | | | | |")
        json.dump(cache, open(peak_path, "w"))
    add_candidates(data_dir, [wallet], "top-houder/bekende wallet")
    add_candidates(data_dir, [w for w, n in co.items() if n >= 2 and kinds.get(w) == "wallet"], f"koopt mee met {wallet[:6]}")
    add_candidates(data_dir, [w for w, n in ahead.items() if n >= 2 and kinds.get(w) == "wallet"], f"koopt vóór {wallet[:6]}")
    add_candidates(data_dir, [w for w in funded if kinds.get(w) == "wallet"], f"gefinancierd door {wallet[:6]}")
    os.makedirs(f"{data_dir}/spoor", exist_ok=True)
    out = f"{data_dir}/spoor/wallet_{wallet}.md"
    open(out, "w").write("\n".join(L) + "\n")
    print("\n".join(L[:30]))
    return out
