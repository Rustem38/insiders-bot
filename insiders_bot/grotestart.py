"""Makers die bij het aanmaken van hun Pump.fun-coin meteen voor veel SOL kopen (Rus 28-12 16:48, groep van GFmtet).

terug() leest alle coins die de afgelopen uren op Pump.fun gemaakt zijn, houdt die met een grote eigen koop over en kijkt per
coin of er daarna een grote koop in één keer kwam (de "sprong"), en wie de maker betaalde. Zo zien we ook hoe vaak de sprong
NIET kwam. Alleen lezen. Uitkomst: data/grotestart.json.gz: {van, tot, gemaakt, coins: {coin: {t, maker, sol, mc_sol, betaler, ...,
trades: [[seconde, koop, SOL, wallet, SOL in curve, coins in curve]]}}}
"""
import base64
import gzip
import json
import time
from concurrent.futures import ThreadPoolExecutor

from .vroegebots import TRADE, curve_trades

MUNTBAAS = "TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM"      # tekent bij elke nieuwe coin van Pump.fun, en verder nooit
GEMAAKT = bytes.fromhex("1b72a94ddeeb6376")                  # CreateEvent
SPRONG = 40.0          # zoveel SOL in één koop = de grote koper
BEDRAGEN = {19.99: False, 20.0: False, 19.88: False, 19.358: True, 20.938: True, 18.42: True}      # startkopen (zonder kosten) waar de sprong op volgde, 28-12


def bedragen(logs):
    """SOL per trade, in dezelfde volgorde als curve_trades()."""
    uit = []
    for r in logs or []:
        if r.startswith("Program data: "):
            try:
                d = base64.b64decode(r[14:])
            except ValueError:
                continue
            if d[:8] == TRADE and len(d) >= 129:
                uit.append(int.from_bytes(d[40:48], "little") / 1e9)
    return uit


def trades(logs):
    return [{**t, "sol": s} for t, s in zip(curve_trades(logs), bedragen(logs))]


def past(sol, mint):
    """Is dit een van de vaste bedragen van de groep? Per bedrag eindigen hun coins altijd wel, of juist nooit, op "pump"."""
    return next((b for b, pump in BEDRAGEN.items() if abs(sol - b) < 0.006 and mint.endswith("pump") == pump), None)


def is_start(logs):
    for r in logs or []:
        if r.startswith("Program data: "):
            try:
                if base64.b64decode(r[14:])[:8] == GEMAAKT:
                    return True
            except ValueError:
                pass
    return False


def startkoop(logs):
    """De eerste koop in de transactie waarin de coin gemaakt werd, anders None."""
    return next((t for t in trades(logs) if t["koop"]), None) if is_start(logs) else None


def vol(h, adres, van=None, tot=None, volgorde="asc", paginas=1, tot_t=None):
    """Hele transacties van een adres, 100 per keer (hooguit tot moment tot_t)."""
    uit, verder = [], None
    f = {"status": "succeeded"}
    if van or tot:
        f["blockTime"] = {**({"gte": int(van)} if van else {}), **({"lt": int(tot)} if tot else {})}
    for _ in range(paginas):
        o = {"transactionDetails": "full", "encoding": "json", "maxSupportedTransactionVersion": 1, "sortOrder": volgorde, "limit": 100, "filters": f}
        r = h._rpc("getTransactionsForAddress", [adres, {**o, **({"paginationToken": verder} if verder else {})}])
        if r is None:
            raise RuntimeError("geen antwoord")
        uit += r.get("data") or []
        verder = r.get("paginationToken")
        if not verder or tot_t and uit and (uit[-1].get("blockTime") or 0) > tot_t:
            break
    return uit


def betaler(h, maker):
    """Wie gaf deze wallet zijn eerste SOL: [wallet, SOL, moment]."""
    for tx in vol(h, maker):
        ks = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
        m = tx["meta"]
        d = {k: (b - a) / 1e9 for k, a, b in zip(ks, m["preBalances"], m["postBalances"])}
        if d.get(maker, 0) > 1:
            van = min(d, key=d.get)
            return [van, round(d[maker], 3), tx.get("blockTime")]
    return None


def terug(h, uren=24.0, vanaf_sol=12.0, bekend=0, max_coins=250, data_dir="data"):
    tot = time.time() - 1200
    van = tot - uren * 3600
    stuk = 900

    def deel(t):
        n, uit = 0, {}
        try:
            for tx in vol(h, MUNTBAAS, t, min(t + stuk, tot), paginas=30):
                logs = tx["meta"].get("logMessages")
                n += is_start(logs)
                s = startkoop(logs)
                if s and s["sol"] >= vanaf_sol and (not bekend or past(s["sol"], s["mint"])):
                    uit[s["mint"]] = {"t": tx.get("blockTime"), "maker": s["wallet"], "sol": round(s["sol"], 3)}
        except Exception as e:
            print(f"[stuk {int(t)}: {type(e).__name__} {str(e)[:80]}]".replace(h.key, "***"))
        return n, uit
    with ThreadPoolExecutor(8) as ex:
        delen = list(ex.map(deel, range(int(van), int(tot), stuk)))
    coins = {m: c for _, u in delen for m, c in u.items()}
    gemaakt = sum(n for n, _ in delen)
    print(gemaakt, "coins gemaakt,", len(coins), "met een grote eigen koop")
    kies = sorted(coins, key=lambda m: -coins[m]["t"])[:max_coins]

    def een(m):
        c = coins[m]
        try:
            rij = []
            for tx in vol(h, m, paginas=30 if bekend else 6, tot_t=c["t"] + 3600):
                for s in trades(tx["meta"].get("logMessages")):
                    if s["mint"] == m:
                        rij.append([tx["blockTime"] - c["t"], int(s["koop"]), round(s["sol"], 3), s["wallet"], round(s["pool"]["n_sol"], 2), round(s["pool"]["n_coin"])])
            c["trades"] = rij
            c["betaler"] = betaler(h, c["maker"])
        except Exception as e:
            print(f"[{m[:8]}: {type(e).__name__} {str(e)[:80]}]".replace(h.key, "***"))
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(een, kies))
    with gzip.open(f"{data_dir}/grotestart.json.gz", "wt") as f:
        json.dump({"van": van, "tot": tot, "gemaakt": gemaakt, "coins": coins}, f)
    print(sum("trades" in c for c in coins.values()), "coins nagekeken")
