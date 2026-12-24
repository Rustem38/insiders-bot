"""Groepenkaart: welke groepen zitten steeds weer in de bundels? (idee Rus, 19-12)

Rus: er zijn zo'n 8 à 9 groepen die continu launchen en bundelen; telkens zitten dezelfde
personen in de bundels. De wallets zijn per launch nieuw, maar het geld komt van dezelfde plek.

Werkwijze (goedkoop: ~11 credits per opzoeking, alles wordt bewaard in data/funding.json):
1. Per stijger in data/early: de bundel = wallets die in de eerste 2 seconden kochten (>= 0,05 SOL).
2. Per bundel-wallet de financier, en van die financier weer de financier (2 lagen).
3. Een financier die bundels betaalde in >= 2 verschillende coins = kern van een groep.
   Financiers die via dezelfde bundel-wallets aan elkaar hangen, vormen één groep.
4. Beurzen en diensten (duizenden transacties per dag) eruit: die betalen iedereen.
5. Kernen van groepen gaan automatisch op data/financiers.txt -> de live-bot op de server volgt ze
   en ziet direct wanneer ze verse wallets vullen voor de volgende launch.

Uitkomst: data/GROEPEN.md en data/groups.json.
"""
import json
import os
import time
from collections import defaultdict

BUNDLE_SECONDS = 2
MIN_BUY = 0.05
MAX_BUNDLE = 25
MIN_COINS = 2
MIN_WALLETS = 2
KNOWN_EXCHANGES = {
    "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9": "Binance",
    "u6PJ8DtQuPFnfmwHbGFULQ4u4EgjDiyYKjVEsynXq2w": "beurs",
}


def bundle_of(swaps, limit=None):
    swaps = sorted(swaps, key=lambda s: s["timestamp"])
    if not swaps:
        return []
    t0, out = swaps[0]["timestamp"], []
    for s in swaps:
        if s["timestamp"] - t0 > BUNDLE_SECONDS:
            break
        if s["side"] == "buy" and s["sol_amount"] >= MIN_BUY and s["wallet"] not in out:
            out.append(s["wallet"])
    return out[:limit or MAX_BUNDLE]


def _load(path, default):
    return json.load(open(path)) if os.path.exists(path) else default


def fill_funding(helius, data_dir="data", budget_coins=20):
    """Zoek financiers (2 lagen) op voor bundels van coins die nog niet in kaart zijn. Geeft aantal coins."""
    fpath, spath = f"{data_dir}/funding.json", f"{data_dir}/groups_state.json"
    funding, state = _load(fpath, {}), _load(spath, {"mapped": []})
    done = set(state["mapped"])
    edir = f"{data_dir}/early"
    files = sorted((f for f in os.listdir(edir) if f.endswith(".json")),
                   key=lambda f: os.path.getmtime(os.path.join(edir, f)), reverse=True) if os.path.isdir(edir) else []
    n = 0

    def look(w):
        if w in funding or w in KNOWN_EXCHANGES:
            return
        try:
            helius.funder_why = ""
            funding[w] = helius.funder(w) or ("BOT" if getattr(helius, "funder_why", "").startswith("meer dan") else None)
        except Exception as e:
            print(f"[financier {w[:6]}: {e}]")
            funding[w] = None
        time.sleep(0.2)

    for f in files:
        mint = f[:-5]
        if mint in done or n >= budget_coins:
            continue
        bundle = bundle_of(json.load(open(os.path.join(edir, f))))
        for w in bundle:
            look(w)
        for w in bundle:
            g = funding.get(w)
            if g and g != "BOT":
                look(g)
        done.add(mint)
        n += 1
        json.dump(funding, open(fpath, "w"))
    state["mapped"] = sorted(done)
    json.dump(state, open(spath, "w"))
    print(f"groepenkaart: {n} nieuwe coins in kaart gebracht ({len(done)} totaal)")
    return n


def is_service(helius, addr, cache):
    """Beurs of dienst? 1000 transacties binnen 1 dag = te druk voor een groep."""
    if addr in KNOWN_EXCHANGES:
        return True
    if addr in cache:
        return cache[addr]
    try:
        page = helius._rpc("getSignaturesForAddress", [addr, {"limit": 1000}]) or []
        busy = len(page) >= 1000 and (page[0].get("blockTime") or 0) - (page[-1].get("blockTime") or 0) < 86400
    except Exception:
        busy = False
    cache[addr] = busy
    return busy


def build(data_dir="data", helius=None):
    """Bouw de groepen uit de bewaarde gegevens. helius is alleen nodig om diensten te herkennen."""
    funding = _load(f"{data_dir}/funding.json", {})
    state = _load(f"{data_dir}/groups_state.json", {"mapped": []})
    svc_cache = _load(f"{data_dir}/services.json", {})
    edir = f"{data_dir}/early"
    coins_of = defaultdict(set)      # financier -> coins
    wallets_of = defaultdict(set)    # financier -> bundel-wallets
    chains = []                      # [(mint, wallet, [financiers])]
    money = {}                       # (mint, wallet) -> [SOL in, SOL uit] in de vroege swaps
    for mint in state["mapped"]:
        p = os.path.join(edir, mint + ".json")
        if not os.path.exists(p):
            continue
        sw = json.load(open(p))
        for x in sw:
            mm = money.setdefault((mint, x["wallet"]), [0.0, 0.0])
            mm[0 if x["side"] == "buy" else 1] += x["sol_amount"]
        for w in bundle_of(sw):
            chain, a = [], w
            for _ in range(2):
                a = funding.get(a)
                if not a or a == "BOT":
                    break
                chain.append(a)
            chains.append((mint, w, chain))
            for a in chain:
                coins_of[a].add(mint)
                wallets_of[a].add(w)

    cores = [a for a, cs in coins_of.items() if len(cs) >= MIN_COINS]
    services = {a for a in cores if (is_service(helius, a, svc_cache) if helius else svc_cache.get(a))} | \
               {a for a in cores if a in KNOWN_EXCHANGES}
    json.dump(svc_cache, open(f"{data_dir}/services.json", "w"))
    cores = [a for a in cores if a not in services]

    # union-find: financiers in dezelfde keten = zelfde groep
    parent = {a: a for a in cores}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for _, _, chain in chains:
        cs = [a for a in chain if a in parent]
        for a, b in zip(cs, cs[1:]):
            parent[find(a)] = find(b)
    groups = defaultdict(list)
    for a in cores:
        groups[find(a)].append(a)
    out = []
    for members in groups.values():
        coins = set().union(*(coins_of[a] for a in members))
        wallets = set().union(*(wallets_of[a] for a in members))
        ms = set(members)
        pairs = {(m, w) for m, w, ch in chains if ms & set(ch)}
        sin = sum(money.get(pw, [0, 0])[0] for pw in pairs)
        sout = sum(money.get(pw, [0, 0])[1] for pw in pairs)
        x2 = sum(1 for pw in pairs if money.get(pw, [0, 0])[0] > 0 and money[pw][1] >= 2 * money[pw][0])
        out.append({"funders": sorted(members, key=lambda a: -len(coins_of[a])), "coins": sorted(coins),
                    "wallets": len(wallets), "sol_in": round(sin, 2), "sol_uit": round(sout, 2),
                    "x2": x2, "buys": len(pairs)})
    # één wallet die in meerdere coins vroeg kocht = sniper-bot, geen groep: minstens 2 bundel-wallets
    out = [g for g in out if g["wallets"] >= MIN_WALLETS]
    out.sort(key=lambda g: (-len(g["coins"]), -g["wallets"]))
    json.dump({"groups": out, "services": sorted(services)}, open(f"{data_dir}/groups.json", "w"), indent=1)
    write_report(out, services, coins_of, len(state["mapped"]), f"{data_dir}/GROEPEN.md")
    add_to_watch(out, f"{data_dir}/financiers.txt")
    return out


def _l(a):
    return f"[{a[:6]}…{a[-4:]}](https://solscan.io/account/{a})"


def write_report(groups, services, coins_of, n_coins, path):
    L = ["# Bundel-groepen", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {n_coins} stijgers in kaart · "
         f"**{len(groups)} groepen** gevonden.", "",
         "Een groep = financiers die in minstens 2 verschillende coins de bundel-wallets betaalden "
         "(direct of via een tussen-wallet). De live-bot volgt deze financiers.", "",
         "Winst = wat hun bundel-wallets in de eerste swaps van die coin al terugverkochten (latere verkopen "
         "zien we hier niet, dus het is een ondergrens).", "",
         "| # | Coins | Bundel-wallets | SOL in | SOL uit (vroeg) | Kopen met 2x | Financiers (aantal coins) |",
         "| --- | --- | --- | --- | --- | --- | --- |"]
    for i, g in enumerate(groups, 1):
        fs = ", ".join(f"{_l(a)} ({len(coins_of[a])})" for a in g["funders"][:4])
        if len(g["funders"]) > 4:
            fs += f" +{len(g['funders']) - 4}"
        L.append(f"| {i} | {len(g['coins'])} | {g['wallets']} | {g.get('sol_in', 0):.1f} | {g.get('sol_uit', 0):.1f} | "
                 f"{g.get('x2', 0)} van {g.get('buys', 0)} | {fs} |")
    if services:
        L += ["", "Niet gevolgd (beurs of dienst, betaalt iedereen): " + ", ".join(_l(a) for a in sorted(services))]
    open(path, "w").write("\n".join(L) + "\n")


def add_to_watch(groups, path):
    """Zet nieuwe groep-financiers op de volglijst (er gaat nooit iets af)."""
    have = open(path).read() if os.path.exists(path) else ""   # bestaande regels blijven staan
    add = []
    for i, g in enumerate(groups, 1):
        for a in g["funders"]:
            if a not in have:
                add.append(f"{a}  # auto-groep {i}: betaalde bundels in {len(g['coins'])} coins")
    if add:
        with open(path, "a") as f:
            f.write("\n".join(add) + "\n")
        print(f"{len(add)} groep-financiers op de volglijst gezet")
