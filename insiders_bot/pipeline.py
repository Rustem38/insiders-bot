"""Volledige automatische zoektocht naar insiders, volgens de regels van Rus."""
import json
import os
import time

from .models import Swap

from . import scoring
from .discover import find_winners


# Helius gratis plan: 1M credits/maand; een Enhanced-verzoek kost 100 credits (~330 verzoeken per dag).
# Daarom: vroege swaps per winnaar maar één keer ophalen (cache), en gecontroleerde wallets 7 dagen onthouden.
RECHECK_DAYS = 7


def _cached_early(helius, mint, cache_dir):
    path = f"{cache_dir}/{mint}.json"
    if os.path.exists(path):
        return [Swap(**d) for d in json.load(open(path))]
    swaps = helius.earliest_swaps(mint)
    with open(path, "w") as f:
        json.dump([s.__dict__ for s in swaps], f)
    return swaps


def auto_scan(helius, dex, data_dir="data", max_winners=150, candidates=15, extra_sources=(), peak_finder=None):
    winners = find_winners(dex, f"{data_dir}/winners_auto.txt", extra_sources)[-max_winners:]
    cache_dir = f"{data_dir}/early"
    os.makedirs(cache_dir, exist_ok=True)
    checked_path = f"{data_dir}/checked.json"
    checked = json.load(open(checked_path)) if os.path.exists(checked_path) else {}
    early = {}
    for m in winners:
        try:
            early[m] = _cached_early(helius, m, cache_dir)
        except Exception as e:
            print(f"[fout bij {m[:8]}: {e}]")
    print(f"{len(early)} winnaars met vroege swaps")
    try:   # devs die hun eigen bundel financieren -> volglijst makers (nieuwste coins eerst)
        from . import devfinder
        devfinder.run(helius, dict(reversed(list(early.items()))), data_dir, budget=25)
    except Exception as e:
        print(f"[devfinder: {e}]")
    try:   # groepenkaart: financiers die steeds de bundels betalen -> volglijst live-bot
        from . import groups
        groups.fill_funding(helius, data_dir, budget_coins=15)
        groups.build(data_dir, helius=helius)
    except Exception as e:
        print(f"[groepen: {e}]")
    # Marktwaarde bij instap: supply (cache) x SOL-prijs in USD.
    supply_path = f"{data_dir}/supply.json"
    supply = json.load(open(supply_path)) if os.path.exists(supply_path) else {}
    for m in early:
        if m not in supply:
            try:
                supply[m] = helius.token_supply(m)
            except Exception as e:
                print(f"[geen supply voor {m[:8]}: {e}]")
    json.dump(supply, open(supply_path, "w"))
    sol_usd = 0
    try:
        sol_usd = (dex.token_info("So11111111111111111111111111111111111111112") or {}).get("price_usd") or 0
    except Exception as e:
        print(f"[geen SOL-prijs: {e}]")
    factors = {m: supply[m] * sol_usd for m in early if supply.get(m) and sol_usd}
    from .sources import SOL_USD
    SOL_USD["price"] = sol_usd
    print(f"SOL = ${sol_usd:.2f}; instap-marktwaarde bekend voor {len(factors)} van {len(early)} winnaars")
    ranked = scoring.rank_wallets(early, min_hits=1, mcap_factors=factors)
    bundles = scoring.bundle_wallets(early)
    # Top-houders van elke stijger (direct van de blockchain), één keer per stijger opgehaald.
    holders_path = f"{data_dir}/holders.json"
    holders = json.load(open(holders_path)) if os.path.exists(holders_path) else {}
    for m in early:
        if m not in holders:
            try:
                holders[m] = helius.top_holders(m)
            except Exception as e:
                print(f"[geen houders voor {m[:8]}: {e}]")
    json.dump(holders, open(holders_path, "w"))
    held = {}
    for m, ws in holders.items():
        if m in early:
            for w in ws:
                held[w] = held.get(w, 0) + 1
    by_wallet = {s.wallet: s for s in ranked}
    for w, n in held.items():
        if w not in by_wallet:
            st = scoring.WalletStats(w)
            st.flags.append("top-houder")
            by_wallet[w] = st
        else:
            by_wallet[w].flags.append("top-houder")
    # Extra bron: wallets uit de spoorzoeker (rond bundels en grote winnaars)
    spoor_path = f"{data_dir}/spoor_kandidaten.json"
    spoor = json.load(open(spoor_path)) if os.path.exists(spoor_path) else {}
    for w, why in spoor.items():
        if w not in by_wallet:
            by_wallet[w] = scoring.WalletStats(w)
        by_wallet[w].flags.append("spoor: " + why)
    # Handmatige stijgers die nog geen spoor hebben: één keer automatisch nasporen
    man = f"{data_dir}/winners_handmatig.txt"
    if os.path.exists(man):
        from .trace import trace
        for m in [l.split("#")[0].strip() for l in open(man) if l.split("#")[0].strip()][:3]:
            if not os.path.exists(f"{data_dir}/spoor/{m}.md"):
                try:
                    trace(helius, m, data_dir, top_n=3)
                except Exception as e:
                    print(f"[spoor {m[:8]}: {e}]")
    groups = scoring.co_buy_groups(early)
    in_group = {w: len(ws) for ws, _ in groups for w in ws}
    for w in in_group:
        if w in by_wallet:
            by_wallet[w].flags.append("in groep")
    ranked = list(by_wallet.values())
    print(f"{len(groups)} groepen wallets gevonden die samen kopen")
    # Financier per groepslid (wie stuurde de eerste SOL). Max 60 nieuwe per run, gecachet.
    fund_path = f"{data_dir}/funding.json"
    funding = json.load(open(fund_path)) if os.path.exists(fund_path) else {}
    todo = [w for ws, _ in groups for w in ws if w not in funding][:60]
    reasons, examples = {}, []
    for w in todo:
        try:
            helius.funder_why = ""
            funding[w] = helius.funder(w)
            if funding[w] is None and getattr(helius, "funder_why", "").startswith("meer dan"):
                funding[w] = "BOT"   # 5.000+ transacties: actieve bot, geen verborgen insider-wallet
            if funding[w] is None:
                why = getattr(helius, "funder_why", "")
                reasons[why.split(":")[0]] = reasons.get(why.split(":")[0], 0) + 1
                if len(examples) < 3:
                    examples.append(why)
        except Exception as e:
            print(f"[financier {w[:6]}: {e}]")
    json.dump(funding, open(fund_path, "w"))
    group_funders = []
    for ws, _ in groups:
        cnt = {}
        for w in ws:
            f = funding.get(w)
            if f and f != "BOT":
                cnt[f] = cnt.get(f, 0) + 1
        top = max(cnt.items(), key=lambda kv: kv[1]) if cnt else (None, 0)
        group_funders.append(top if top[1] >= 2 else (None, 0))
        if top[1] >= 2:
            for w in ws:
                if funding.get(w) == top[0] and w in by_wallet:
                    by_wallet[w].flags.append("zelfde financier")
    print(f"geen financier gevonden: {reasons} {examples}")
    bots = {w for w, f in funding.items() if f == "BOT"}
    for w in bots:
        if w in by_wallet and "bot (5000+ tx)" not in by_wallet[w].flags:
            by_wallet[w].flags.append("bot (5000+ tx)")
    print(f"financiers bekend voor {sum(1 for v in funding.values() if v and v != 'BOT')} wallets, {len(bots)} bots; "
          f"{sum(1 for f in group_funders if f[0])} groepen met gedeelde financier")
    print(f"{len(held)} top-houders van {len(holders)} stijgers erbij als kandidaat")
    # Volgorde: bij meerdere stijgers betrokken (vroeg of houder), dan bundel, dan score
    ranked.sort(key=lambda s: (s.wallet in spoor, s.wallet in in_group, s.hits + held.get(s.wallet, 0), bundles.get(s.wallet, 0), s.score),
                reverse=True)
    now, approved, rows = int(time.time()), [], []
    peak_path = f"{data_dir}/peaks.json"
    peak_cache = json.load(open(peak_path)) if os.path.exists(peak_path) else {}
    peak_fn = peak_finder(peak_cache) if peak_finder else None
    n_new = 0
    for st in ranked:
        if "waarschijnlijk bot" in st.flags or "bot (5000+ tx)" in st.flags:
            continue
        prev = checked.get(st.wallet)
        if prev and now - prev["t"] < RECHECK_DAYS * 86400:
            ok, res = prev["ok"], prev["res"]
        else:
            if n_new >= candidates:
                continue
            n_new += 1
            try:
                hist = helius.swaps_for_address(st.wallet, limit=100, pages=1)
            except Exception as e:
                print(f"[fout bij {st.wallet[:6]}: {e}]")
                continue
            ok, res = scoring.strict_check([s for s in hist if s.wallet == st.wallet], now, peak_fn=peak_fn)
            if not res.get("onbekend"):
                checked[st.wallet] = {"t": now, "ok": ok, "res": res}  # met onbekende pieken: volgende run opnieuw
        rows.append((st, ok, res, bundles.get(st.wallet, 0)))
        if ok:
            approved.append(st.wallet)
    json.dump(checked, open(checked_path, "w"))
    json.dump(peak_cache, open(peak_path, "w"))
    with open(f"{data_dir}/watchlist.txt", "w") as f:
        f.write("\n".join(approved) + ("\n" if approved else ""))
    lines = ["# Gevonden insider wallets", "",
             f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {len(winners)} winnaars bekeken", "",
             "Regel: elke trade minimaal 2x (100% winst): zelf verkocht op 2x+ OF de coin haalde na zijn instap 2x+ (piek).",
             "Eén trade eronder = afgewezen. 'bezig' = nog niet alle pieken bekend, volgende run verder.",
             "Vroeg = ingestapt onder $30.000 marktwaarde; onder $10.000 geeft extra punten (anders: eerste 50 kopers / 30 min).", "",
             "| Wallet | Goedgekeurd | Bundel | Vroeg bij | Top-houder bij | Gem. instap $ | Trades 2x+ | Verlies | Open | Gem. x |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    rows.sort(key=lambda r: (r[1], r[3], r[2]["winst"]), reverse=True)
    for st, ok, res, b in rows[:100]:
        avg = sum(res["multiples"]) / len(res["multiples"]) if res["multiples"] else 0
        lines.append(f"| [{st.wallet[:6]}…{st.wallet[-4:]}](https://solscan.io/account/{st.wallet}) | "
                     f"{'JA' if ok else ('bezig' if res.get('onbekend') and not res['verlies'] else 'nee')} | {b} | {st.hits} | {held.get(st.wallet, 0)} | {(f"{sum(st.entry_mcaps) / len(st.entry_mcaps):,.0f}" if st.entry_mcaps else "?")} | {res['winst']} | {res['verlies']} | {res['open']} | {avg:.1f}x |")
    lines += ["", "## Groepen: wallets die samen kopen", "",
              "Kochten bij minstens 2 stijgers binnen 2 seconden na elkaar. Waarschijnlijk één eigenaar",
              "(bijv. een bekende wallet met zijn verborgen insider-wallets).", "",
              "Zelfde financier = minstens 2 wallets van de groep kregen hun eerste SOL van hetzelfde adres (sterk bewijs).", "",
              "Bots = wallets met meer dan 5.000 transacties (verborgen insider-wallets zijn meestal vers).", "",
              "| Groep | Wallets | Samen gekocht bij | Zelfde financier | Bots |", "| --- | --- | --- | --- | --- |"]
    order = sorted(range(len(groups)), key=lambda i: (group_funders[i][1], groups[i][1]), reverse=True)
    for n_, i in enumerate(order[:20], 1):
        ws, n = groups[i]
        f, k = group_funders[i]
        links = ", ".join(f"[{w[:6]}…](https://solscan.io/account/{w})" for w in ws[:12])
        fin = f"JA: [{f[:6]}…](https://solscan.io/account/{f}) financierde {k}" if f else "nee / onbekend"
        nb = sum(1 for w in ws if funding.get(w) == "BOT")
        nk = sum(1 for w in ws if w in funding)
        lines.append(f"| {n_} | {links}{' …' if len(ws) > 12 else ''} ({len(ws)}) | {n} stijgers | {fin} | {nb} van {nk} gecheckt |")
    lines += ["", "## Trades per gecontroleerde wallet", "",
              "SOL in = betaald, SOL uit = ontvangen bij verkoop. 'nee' bij verkocht = (deels) nog in bezit.", ""]
    for st, ok, res, b in rows[:30]:
        lines += [f"### {st.wallet[:6]}…{st.wallet[-4:]} ({'goedgekeurd' if ok else ('bezig' if res.get('onbekend') and not res['verlies'] else 'afgewezen')})", "",
                  "| Token | SOL in | SOL uit | Eigen x | Piek na instap | Verkocht |", "| --- | --- | --- | --- | --- | --- |"]
        for d in sorted(res.get("detail", []), key=lambda d: -max(d[3], d[5] if len(d) > 5 and d[5] else 0))[:25]:
            m, si, so, x, sold = d[:5]
            pk = d[5] if len(d) > 5 else None
            lines.append(f"| [{m[:6]}…](https://dexscreener.com/solana/{m}) | {si} | {so} | {x}x | "
                         f"{(str(pk) + 'x') if pk else '-'} | {'ja' if sold else 'nee'} |")
        if not res.get("detail"):
            lines.append("| geen eigen koop/verkoop gevonden in de laatste 100 swaps | | | | |")
        lines.append("")
    open(f"{data_dir}/WALLETS.md", "w").write("\n".join(lines) + "\n")
    print(f"{len(approved)} wallets goedgekeurd van {len(rows)} gecontroleerd")
    return approved
