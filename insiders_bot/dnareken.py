"""Optie D narekenen met 1-minuutkoersen (GeckoTerminal): had de instap en de verkoop op 2x echt gekund?

De live-bot leest koersen via DexScreener, soms een halve minuut oud. Dit script zet per D-trade de instapprijs
van de bot naast de grafiek en speelt de trade na met een instap op de slechtste prijs van die minuut.
Uitkomst: data/dnareken.json (candles in data/candles_d.json.gz, een volgende run gaat verder waar hij stopte).
"""
import gzip
import json
import os
import time

from .herbereken import add_later_pools, candles_for, find_pools

SLIP = 1.03
FEE = 0.002
TRADE = 0.25


def speel(candles, t_in, instap="hoog", wacht=0, stop=0.6, doel=2.0):
    """(uitkomst x, reden, minuten). instap: 'hoog' = duurste prijs van de minuut, 'slot' = slotkoers.
    In een minuut waarin zowel de stop als 2x voorkomt telt de stop (voorzichtig)."""
    cs = [c for c in candles if t_in + wacht - 60 < c[0] <= t_in + 24 * 3600]
    if not cs or cs[0][0] > t_in + wacht + 300:
        return None
    ref = cs[0][2 if instap == "hoog" else 4] * SLIP
    if not ref:
        return None
    for c in cs[1:]:
        if c[3] / SLIP / ref <= stop:
            return min(stop, c[4] / SLIP / ref), "stop", round((c[0] - t_in) / 60)
        if c[2] / SLIP / ref >= doel:
            return doel, "2x", round((c[0] - t_in) / 60)
    return cs[-1][4] / SLIP / ref, "einde", round((cs[-1][0] - t_in) / 60)


def run(wallets, data_dir="data", budget_s=15 * 60, since=1798026600):
    d = json.load(gzip.open(f"{data_dir}/server/data.json.gz"))
    sol, end = float(d["sol_usd"]), float(d["t"])
    tr = [t for t in d["trades"] if t["maker"][:6] in wallets and t["t_signal"] >= since and t["status"] != "ongeldig"
          and (t.get("D") or {}).get("status") in ("open", "dicht") and t["D"].get("t_in")]
    tr.sort(key=lambda t: (wallets.index(t["maker"][:6]), t["t_signal"]))
    cpath = f"{data_dir}/candles_d.json.gz"
    cache = json.load(gzip.open(cpath, "rt")) if os.path.exists(cpath) else {}
    eerste = {}
    for t in tr:
        eerste[t["mint"]] = min(eerste.get(t["mint"], 1e12), t["D"]["t_in"])
    pools, start = find_pools([m for m in eerste if m not in cache]), time.time()
    for m, t0 in eerste.items():
        if time.time() - start > budget_s:
            break
        try:
            if m not in cache:
                candles_for(m, int(t0), cache, pools.get(m))
            if "+" + m not in cache:
                add_later_pools(m, int(t0), cache, end)
        except Exception as e:
            print(f"[{m[:8]}: {type(e).__name__}: {e}]")
    with gzip.open(cpath, "wt") as f:
        json.dump(cache, f)
    out = []
    for t in tr:
        o, c = t["D"], cache.get(t["mint"]) or []
        nu = [x for x in c if o["t_in"] - 60 < x[0] <= o["t_in"]]
        out.append({"mint": t["mint"], "maker": t["maker"][:6], "t_in": o["t_in"], "bot_x": o.get("x"), "bot_reden": o.get("reden"),
                    "bot_entry": o["entry"] * sol, "minuut": nu[0] if nu else None, "candles": len(c),
                    "hoog": speel(c, o["t_in"]), "slot": speel(c, o["t_in"], "slot"), "laat": speel(c, o["t_in"], "slot", 60)})
    json.dump(out, open(f"{data_dir}/dnareken.json", "w"), indent=0)
    print(f"{len(out)} trades, {sum(x['hoog'] is not None for x in out)} nagespeeld, coins met grafiek "
          f"{sum(bool(cache.get(m)) for m in eerste)} van {len(eerste)}")
