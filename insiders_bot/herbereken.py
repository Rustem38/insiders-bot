"""Achteraf nagaan wat de live-trades écht hadden opgeleverd als de bot elke koers had gezien.

Aanleiding (23-12): ~190 trades kregen urenlang geen koers (DexScreener gaf niets terug) en bleven
op 1,0x staan. Een deel ging eerst naar 2x en rugde daarna, zonder dat de bot verkocht.
Dit script haalt per coin de 5-minuten-candles van GeckoTerminal op en speelt de opties opnieuw na.

Werkt in stappen: candles worden bewaard in data/candles_cache.json, dus een volgende run gaat
verder waar de vorige stopte (GeckoTerminal staat maar ~30 verzoeken per minuut toe).
"""
import gzip
import json
import os
import time
import urllib.request

BASE = "https://api.geckoterminal.com/api/v2/networks/solana"
TRADE = 0.25
FEE = 0.002
TRAIL = 0.6
STOP_J = 0.8
HOLD = 24 * 3600
MAX_PRICE_USD = 0.3
PAUSE = 6.0      # GitHub deelt zijn IP-adressen: sneller geeft 429 en kost dan 65 s per keer


def find_pools(mints):
    """Pool-adressen via DexScreener, 30 coins per verzoek (scheelt één GeckoTerminal-verzoek per coin)."""
    out = {}
    for i in range(0, len(mints), 30):
        try:
            req = urllib.request.Request("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(mints[i:i + 30]),
                                         headers={"User-Agent": "insiders-bot/0.1"})
            with urllib.request.urlopen(req, timeout=20) as r:
                pairs = json.loads(r.read())
        except Exception as e:
            print(f"[DexScreener: {e}]")
            continue
        for p in pairs or []:
            m = (p.get("baseToken") or {}).get("address")
            vol = float((p.get("volume") or {}).get("h24") or 0)
            if m and p.get("pairAddress") and (m not in out or vol > out[m][0]):
                out[m] = (vol, p["pairAddress"])
        time.sleep(0.5)
    return {m: v[1] for m, v in out.items()}


def _get(url):
    for attempt in range(4):
        time.sleep(PAUSE)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "insiders-bot/0.1", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except Exception as e:
            if "429" in str(e) and attempt < 3:
                print("[GeckoTerminal 429: 65 s wachten]")
                time.sleep(65)
                continue
            if "404" in str(e):
                return None
            raise


def candles_for(mint, t0, cache, pool=None):
    if mint in cache:
        return cache[mint]
    if not pool:
        pools = (_get(f"{BASE}/tokens/{mint}/pools?page=1") or {}).get("data") or []
        if not pools:
            cache[mint] = []
            return []
        pool = pools[0]["attributes"]["address"]
    out = []
    before = int(min(t0 + HOLD + 600, time.time()))
    for _ in range(2):   # 2 x 1000 candles van 1 min = ruim 24 uur
        d = _get(f"{BASE}/pools/{pool}/ohlcv/minute?aggregate=1&limit=1000&currency=usd&token=base"
                 f"&before_timestamp={before}") or {}
        lst = ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        if not lst:
            break
        out.extend(lst)
        oldest = min(c[0] for c in lst)
        if oldest <= t0 - 120 or len(lst) < 1000:
            break
        before = oldest
    out = sorted({c[0]: c[:5] for c in out if c[0] >= t0 - 120}.values())
    cache[mint] = out
    return out


def add_later_pools(mint, t0, cache, end):
    """Een grafiek stopt als de coin naar een andere pool verhuist (bonding curve -> beurs). Vul het vervolg aan.
    Geeft True als er iets bijkwam. Elke coin wordt één keer nagekeken (sleutel "+<mint>")."""
    cs = cache.get(mint) or []
    last = cs[-1][0] if cs else int(t0) - 120
    cache["+" + mint] = 1
    if last > end - 900 or last > t0 + HOLD:
        return False         # grafiek loopt nog door tot het einde
    pools = (_get(f"{BASE}/tokens/{mint}/pools?page=1") or {}).get("data") or []
    extra = {}
    for p in pools[:3]:
        d = _get(f"{BASE}/pools/{p['attributes']['address']}/ohlcv/minute?aggregate=1&limit=1000&currency=usd&token={mint}"
                 f"&before_timestamp={int(min(t0 + HOLD + 600, end))}") or {}
        for c in ((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []:
            if c[0] > last and (c[0] not in extra or c[5] > extra[c[0]][5]):      # drukste pool wint
                extra[c[0]] = c
    cache[mint] = cs + [extra[k][:5] for k in sorted(extra)]
    return bool(extra)


def simulate(candles, t_in, stop=None, half_at=2.0, trail=True, entry_usd=None):
    """Geeft (pnl_sol, haalde_2x, uitleg). Koersen tegenover onze echte instapprijs (entry_usd, met slippage);
    zonder die prijs tegenover de opening van de candle, wat te gunstig is: wij kopen seconden later, dus hoger."""
    cs = [c for c in candles if c[0] + 60 > t_in and c[0] <= t_in + HOLD]
    if not cs:
        return None
    if max(c[4] for c in cs) > MAX_PRICE_USD:
        return None      # ontspoorde koers (> $300M bij 1 mld tokens): telt ook in de live-bot nergens mee
    ref = entry_usd or cs[0][1] or cs[0][4]
    if not ref or not cs[0][1] or not 0.2 <= ref / cs[0][1] <= 5:
        return None      # grafiek en instap passen niet bij elkaar (ander paar): niet meetellen
    half = None
    peak = 0
    for c in cs[1:] if len(cs) > 1 else cs:
        hi, lo, cl = c[2] / ref, c[3] / ref, c[4] / ref
        if half is None:
            if stop and lo <= stop:      # voorzichtig: in dezelfde candle eerst de stop
                x = min(stop, cl)        # rugs vallen in één klap door de stop heen: reken met het slot
                return TRADE * (x - 1) - 2 * FEE, False, f"stop op {x:.2f}x"
            if hi >= half_at:
                if not trail:
                    return TRADE * (half_at - 1) - 2 * FEE, True, "alles op 2x"
                half = half_at
                peak = hi
                continue
        else:
            peak = max(peak, hi)
            if lo <= TRAIL * peak:
                x = max(TRAIL * peak, lo)
                return TRADE / 2 * (half - 1) + TRADE / 2 * (x - 1) - 2 * FEE, True, f"rest op {x:.2f}x (top {peak:.1f}x)"
    last = cs[-1][4] / ref
    if half is None:
        return TRADE * (last - 1) - 2 * FEE, False, f"nog {last:.2f}x"
    return TRADE / 2 * (half - 1) + TRADE / 2 * (last - 1) - 2 * FEE, True, f"rest nog {last:.2f}x"


def run(data_dir="data", budget_s=22 * 60):
    d = json.load(gzip.open(f"{data_dir}/server/data.json.gz"))
    cfg = json.load(open(f"{data_dir}/live_config.json"))
    good = cfg.get("goede_bronnen", []) + list(cfg.get("bron_tot", {}))   # weggehaalde bronnen blijven meetellen
    since_h = float((cfg.get("h_vorige") or cfg).get("goede_bronnen_vanaf", 0))     # ook de trades van vóór de reset
    since_r = float(cfg.get("opnieuw_vanaf_vorige", cfg.get("opnieuw_vanaf", 0)))
    since_h2 = float((cfg.get("h_vorige") or cfg).get("goede_bronnen_vanaf2", 0))
    sol = float(d.get("sol_usd") or 0)
    cpath = f"{data_dir}/candles_cache.json.gz"
    cache = json.load(gzip.open(cpath, "rt")) if os.path.exists(cpath) else {}

    def save():
        with gzip.open(cpath, "wt") as f:
            json.dump(cache, f)

    is_good = lambda t: any(t["maker"].startswith(g) for g in good)
    trades = [t for t in d["trades"] if t.get("status") != "ongeldig" and t.get("t_signal", 0) >= since_h
              and isinstance(t.get("K") or t.get("I"), dict) and t.get("entry") and t.get("t_in")]
    first = {t["mint"] for t in trades if is_good(t)}      # winnende bronnen eerst
    mints = {}
    for t in trades:
        mints[t["mint"]] = min(mints.get(t["mint"], 1e12), t.get("t_in") or t["t_signal"])
    start = time.time()
    done = 0
    end = float(d["t"]) if float(d["t"]) < 1e11 else float(d["t"]) / 1000
    after = {t["mint"] for t in trades if is_good(t) and t["t_signal"] >= since_h2}

    def later_pools(until):
        more = 0
        for m, t0 in sorted(mints.items(), key=lambda kv: (kv[0] not in after, kv[0] not in first, kv[1])):
            if m not in cache or "+" + m in cache:
                continue
            if time.time() - start > until:
                break
            try:
                more += add_later_pools(m, t0, cache, end)
            except Exception as e:
                print(f"[{m[:8]}: {e}]")
        save()
        print(f"vervolg-pool gevonden bij {more} coins, nagekeken {sum(1 for m in mints if '+' + m in cache)}")

    later_pools(budget_s * 0.7)      # eerst de grafieken die we al hebben volledig maken, winnende bronnen voorop
    pools = find_pools([m for m in mints if m not in cache])
    print(f"{len(pools)} pool-adressen via DexScreener")
    for m, t0 in sorted(mints.items(), key=lambda kv: (kv[0] not in first, kv[1])):
        if m in cache:
            continue
        if time.time() - start > budget_s:
            break
        try:
            candles_for(m, int(t0), cache, pools.get(m))
            done += 1
        except Exception as e:
            print(f"[{m[:8]}: {e}]")
        if done % 20 == 0:
            save()
    save()
    later_pools(budget_s)
    have = sum(1 for m in mints if m in cache)
    print(f"candles: {have} van {len(mints)} coins")

    def opt(t, key):
        o = t.get(key)
        return isinstance(o, dict) and o.get("status") in ("open", "dicht")

    groups = {
        "K (alle bronnen)": lambda t: opt(t, "K"),
        "J (K met stop 0,8x)": lambda t: opt(t, "J"),
        "I (vanaf 06:35)": lambda t: opt(t, "I") and t["t_signal"] >= since_r,
        "H met I (winnende bronnen)": lambda t: opt(t, "I") and is_good(t),
        "H na aanwijzen (vanaf 09:05)": lambda t: opt(t, "I") and is_good(t) and t["t_signal"] >= since_h2,
    }
    lines = ["# Herberekening met volledige koersgrafiek (GeckoTerminal, 1-min candles)", "",
             f"Coins met grafiek: {have} van {len(mints)}. Trades vanaf {time.strftime('%d-%m %H:%M', time.gmtime(since_h))} UTC.",
             "Per optie: wat de bot zag (live) tegenover wat er was gebeurd als hij elke koers had gezien.", ""]
    summary = {}
    for name, sel in groups.items():
        live_sum, re_sum, n, n2_live, n2_re, nm = 0.0, 0.0, 0, 0, 0, 0
        stop = STOP_J if name.startswith("J") else None
        key = "J" if name.startswith("J") else ("K" if name.startswith("K") else "I")
        for t in trades:
            if not sel(t):
                continue
            c = cache.get(t["mint"])
            if not c:
                nm += 1
                continue
            r = simulate(c, t["t_in"], stop=stop, entry_usd=t["entry"] * sol if sol else None)
            if r is None:
                nm += 1
                continue
            o = t[key]
            x = min(o.get("x") or 0, 50)
            if o["status"] == "dicht":
                lv = o.get("pnl") or 0
            elif o.get("half"):
                lv = (o.get("pnl_half") or TRADE / 2 * (o["half"] - 1)) + TRADE / 2 * (x - 1) - 2 * FEE
            else:
                lv = TRADE * (x - 1) - 2 * FEE
            n += 1
            live_sum += lv
            re_sum += r[0]
            n2_live += (o.get("peak") or 0) >= 2
            n2_re += r[1]
        summary[name] = dict(n=n, live=round(live_sum, 2), echt=round(re_sum, 2), x2_live=n2_live, x2_echt=n2_re, zonder=nm)
        lines.append(f"- **{name}**: {n} trades · live {live_sum:+.2f} SOL ({n2_live}x 2x) · "
                     f"met volledige grafiek {re_sum:+.2f} SOL ({n2_re}x 2x) · {nm} zonder grafiek")
    open(f"{data_dir}/HERBEREKENING.md", "w").write("\n".join(lines) + "\n")
    json.dump(summary, open(f"{data_dir}/herberekening.json", "w"), indent=1)
    print("\n".join(lines))
