"""Optie O (24-12, Rus akkoord): naar de coin kijken in plaats van naar de wallet.

Een nieuwe coin wordt pas gekocht als hij 10 tot 30 minuten oud is en dan:
- nog leeft: genoeg marktwaarde en liquiditeit;
- twee keer achter elkaar (minstens 4 minuten ertussen) veel kopers heeft, meer kopen dan verkopen, en niet zakt;
- genoeg VERSCHILLENDE kopers heeft (GeckoTerminal), zodat één volumebot niet genoeg is;
- een dev heeft die minstens 75% van zijn tokens verkocht heeft.
De grenzen zijn vooraf gekozen, niet op resultaten afgesteld.
"""
import calendar
import json
import time
import urllib.request

MIN_AGE, MAX_AGE = 10 * 60, 30 * 60
MIN_MC, MAX_MC = 10_000, 1_000_000      # dollar; een pump.fun-coin begint rond $4.000
MIN_LIQ = 5_000                         # dollar; geldt niet op de bonding curve (daar kun je altijd verkopen)
MIN_BUYS = 20                           # kopen in de laatste 5 minuten
MIN_BUYERS = 15                         # verschillende kopers in de laatste 5 minuten
MIN_GAP = 4 * 60
MAX_DROP = 0.9                          # tussen de twee metingen hooguit 10% gezakt
MAX_WATCH = 1500
CURVES = ("pumpfun", "moonshot", "launchlab")


def summary(pairs):
    """Per coin het drukste paar en de echte leeftijd (het oudste paar telt: een coin die verhuist is niet nieuw)."""
    out = {}
    for p in pairs:
        m = (p.get("baseToken") or {}).get("address")
        if not m or p.get("chainId") != "solana":
            continue
        tx = (p.get("txns") or {}).get("m5") or {}
        try:
            r = {"mc": float(p.get("marketCap") or p.get("fdv") or 0), "buys": int(tx.get("buys") or 0),
                 "sells": int(tx.get("sells") or 0), "liq": float((p.get("liquidity") or {}).get("usd") or 0),
                 "dex": p.get("dexId"), "pair": p.get("pairAddress"), "born": (p.get("pairCreatedAt") or 0) / 1000}
        except (TypeError, ValueError):
            continue
        old = out.get(m)
        born = min([b for b in (r["born"], (old or {}).get("born")) if b] or [0])
        if old and old["buys"] >= r["buys"]:
            r = old
        r["born"] = born
        out[m] = r
    return out


def alive(r):
    return (MIN_MC <= r["mc"] <= MAX_MC and r["buys"] >= MIN_BUYS and r["buys"] > r["sells"]
            and (r["liq"] >= MIN_LIQ or r["dex"] in CURVES))


def judge(w, r, now):
    """'weg' = niet meer kijken, 'wacht' = later nog eens, 'koop' = klaar voor de laatste controles."""
    if not r:
        return "weg" if now - w["t0"] > MAX_AGE else "wacht"
    age = now - (r["born"] or w["t0"])
    if age > MAX_AGE:
        return "weg"
    if age < MIN_AGE:
        return "wacht"
    if not alive(r):
        return "weg"
    if "ok_t" not in w:
        w["ok_t"], w["mc"] = now, r["mc"]
        return "wacht"
    if now - w["ok_t"] < MIN_GAP:
        return "wacht"
    return "koop" if r["mc"] >= MAX_DROP * w["mc"] else "weg"


def _json(url):
    r = urllib.request.Request(url, headers={"User-Agent": "insiders-live", "Accept": "application/json"})
    return json.load(urllib.request.urlopen(r, timeout=15))


def new_mints(gecko, pages=5, pause=2.5):
    """Nieuwste pools van GeckoTerminal: {mint: moment van aanmaken}."""
    out = {}
    for page in range(1, pages + 1):
        for pool in (gecko(f"/new_pools?page={page}") or {}).get("data", []):
            tid = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
            born = (pool.get("attributes") or {}).get("pool_created_at")
            if tid.startswith("solana_") and born:
                out[tid[7:]] = calendar.timegm(time.strptime(born[:19], "%Y-%m-%dT%H:%M:%S"))
        time.sleep(pause)
    return out


def dex_pairs(mints):
    out = []
    for i in range(0, len(mints), 30):
        d = _json("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(mints[i:i + 30]))
        out += d if isinstance(d, list) else d.get("pairs") or []
        time.sleep(0.5)
    return out


def buyers_m5(gecko, pair):
    a = ((gecko(f"/pools/{pair}") or {}).get("data") or {}).get("attributes") or {}
    return int(((a.get("transactions") or {}).get("m5") or {}).get("buyers") or 0)


def step(watch, extra, gecko, dev_sold, now, log=print, pairs=dex_pairs):
    """Eén ronde. watch = {mint: {"t0": ...}} wordt bijgewerkt; geeft de coins die gekocht mogen worden."""
    try:
        extra = {**extra, **new_mints(gecko)}
    except Exception as e:
        log(f"[optie O: nieuwe coins ophalen mislukt: {type(e).__name__}: {e}]")
    for m, t0 in extra.items():
        if m not in watch and now - t0 <= MAX_AGE and len(watch) < MAX_WATCH:
            watch[m] = {"t0": t0}
    for m in [m for m, w in watch.items() if now - w["t0"] > MAX_AGE + 600]:
        del watch[m]              # afgekeurde coins blijven tot hier staan, anders komen ze opnieuw binnen
    look = [m for m, w in watch.items() if not w.get("af") and now - w["t0"] >= MIN_AGE]
    got, buy = summary(pairs(look)) if look else {}, []
    for m in look:
        w, r = watch[m], got.get(m)
        v = judge(w, r, now)
        if v == "weg":
            w["af"] = 1
        elif v == "koop":
            try:
                n = buyers_m5(gecko, r["pair"])
                sold = n >= MIN_BUYERS and dev_sold(m)
            except Exception as e:
                log(f"[optie O {m[:8]}: controle mislukt: {type(e).__name__}: {e}]")
                continue
            if sold:
                w["af"] = 1
                buy.append({"mint": m, "mc": round(r["mc"]), "kopers": n, "leeftijd": round(now - (r["born"] or w["t0"]))})
            else:
                log(f"optie O: {m[:8]} leeft nog, maar " + (f"pas {n} kopers" if n < MIN_BUYERS else "de dev heeft nog niet verkocht"))
    return buy
