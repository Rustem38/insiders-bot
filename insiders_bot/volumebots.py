"""Volumebots opsporen (Rus 28-12 05:53): wallets die in trendcoins steeds dezelfde coin kopen én weer verkopen.

zoek() leest de laatste transacties van de coins die nu in de trend staan en schrijft per coin elke wallet die daar minstens
MIN_RONDES keer kocht én verkocht naar data/volumebots_zoek.json.gz: {coin: {tx, van, tot, wie: {wallet: [koop, verkoop,
SOL gekocht, SOL verkocht, eerste, laatste]}}}. Alleen lezen.

Volumestart = optie W: kopen zodra een van deze bots aan een nieuwe coin begint, nooit boven $100K MC, alles op 2x, anders na
24 uur. De lijst staat in data/volumebots.json: {wallet: [coins waar hij al in handelde]}. Elke bot heeft zijn eigen trades,
ook als ze aan dezelfde coin beginnen, zodat te zien is welke bot de meeste winst geeft.
"""
import asyncio
import gzip
import json
import time
from concurrent.futures import ThreadPoolExecutor

from .chainprice import PUMP
from .lpveilig import PUMPSWAP
from .startkoop import pool_van
from .vroegebots import Vroegebots

MIN_RONDES = 2
WENNEN = 600           # een net gevolgde bot is al bezig in coins die we nog niet kennen: eerst alleen kijken


def rondes(swaps):
    """{wallet: [koop, verkoop, SOL gekocht, SOL verkocht, eerste, laatste]} van wallets die heen en weer handelen."""
    w = {}
    for s in swaps:
        r = w.setdefault(s.wallet, [0, 0, 0.0, 0.0, s.timestamp, s.timestamp])
        i = s.side != "buy"
        r[i] += 1
        r[2 + i] = round(r[2 + i] + s.sol_amount, 4)
        r[4], r[5] = min(r[4], s.timestamp), max(r[5], s.timestamp)
    return {a: r for a, r in w.items() if min(r[:2]) >= MIN_RONDES}


def zoek(h, data_dir="data", paginas=3, extra=40):
    from .connecties import history
    from .sources import parse_batch
    from .top10 import Top10
    t10, coins = Top10(h), {}
    haal = t10.g
    for duur in ("5m", "1h", "6h", "24h"):
        t10.g = lambda pad, duur=duur: haal(pad.replace("duration=24h", f"duration={duur}"))
        try:
            for c in t10.top():
                coins.setdefault(c[0], duur)
        except Exception as e:
            print(f"[trend {duur} mislukt: {type(e).__name__} {str(e)[:80]}]")
        time.sleep(3)
    with gzip.open(f"{data_dir}/server/data.json.gz", "rt") as f:
        gezien = json.load(f)["hunt"]["seen"]
    for m in sorted(gezien, key=lambda m: -gezien[m])[:extra]:
        coins.setdefault(m, "jacht")

    def een(m):
        try:
            txs = history(h, m, paginas)
            t = [x["timestamp"] for x in txs if x.get("timestamp")]
            return m, {"soort": coins[m], "tx": len(txs), "van": min(t, default=None), "tot": max(t, default=None),
                       "wie": rondes(parse_batch(txs, focus=m))}
        except Exception as e:
            print(f"[{m[:8]}: {type(e).__name__} {str(e)[:60]}]".replace(h.key, "***"))
            return m, None
    with ThreadPoolExecutor(6) as ex:
        uit = {m: v for m, v in ex.map(een, coins) if v}
    with gzip.open(f"{data_dir}/volumebots_zoek.json.gz", "wt") as f:
        json.dump(uit, f)
    print(len(uit), "coins,", len({a for v in uit.values() for a in v["wie"]}), "wallets die heen en weer handelen")


class Volumestart(Vroegebots):
    LETTER = "W"
    MAX_MC = 100_000       # Rus 28-12

    @property
    def trades(self):
        return self.b.st.setdefault("wtrades", [])

    @property
    def gezien(self):
        """{bot: {"vanaf": moment, "coins": {coin: moment}}}"""
        return self.b.st.setdefault("wgezien", {})

    def bots(self):
        try:
            with open(f"{self.b.data_dir}/volumebots.json") as f:
                return json.load(f)
        except Exception:
            return {}

    def wallets(self):
        return set(self.bots())

    # -- regels (zonder netwerk, getest)
    def handel(self, bot, mint, koop, pool, eerst, nu):
        """Een bot handelde. Geeft de trade terug als dit het begin van die bot in deze coin is."""
        g = self.gezien.get(bot)
        if g is None:
            g = self.gezien[bot] = {"vanaf": round(nu), "coins": {m: round(nu) for m in self.bots().get(bot, [])}}
        nieuw = mint not in g["coins"]
        g["coins"][mint] = round(nu)
        for m in sorted(g["coins"], key=g["coins"].get)[:-2000]:
            del g["coins"][m]
        if not nieuw or not koop or nu - g["vanaf"] < WENNEN or pool is None:
            return None
        if mint in self.bots().get(bot, []):          # lijst later aangevuld met oudere coins van deze bot
            return None
        self.trades.append({"mint": mint, "maker": bot, "opt": "W", "how": "volumebot begon", "maker_px": None, "first": eerst, "t_signal": nu,
                            "status": "wacht", "x": None, "peak": None, "pool": pool})
        self.b.log(f"OPTIE W: volumebot {bot[:6]} begint in {mint[:8]}, kopen")
        return self.trades[-1]

    def geen_start(self):
        """Koop in een coin waar de bot al eerder in handelde (nagekeken in zijn geschiedenis): telt niet mee."""
        try:
            with open(f"{self.b.data_dir}/volumebots_oud.json") as f:
                oud = json.load(f)
        except Exception:
            return
        for j in self.trades:
            if j["status"] in ("open", "dicht") and j["mint"] in oud.get(j["maker"], []):
                j["status"], j["reden"] = "ongeldig", "geen start: de bot zat er al eerder in"

    def regels(self):
        n = len(self.bots())
        if not n and not self.trades:
            return []
        self.geen_start()
        q = [(j, self.waarde(j)) for j in self.trades if j["status"] in ("open", "dicht")]
        raak = lambda r: sum(1 for j, _ in r if "op 2x" in (j.get("reden") or ""))
        per = {}
        for j, v in q:
            per.setdefault(j["maker"], []).append((j, v))
        top = sorted(per.items(), key=lambda p: -sum(v for _, v in p[1]))
        return [f"- W (kopen zodra een volumebot aan een coin begint, max $100K MC, alles op 2x): {sum(v for _, v in q):+.2f} SOL · {len(q)} trades · "
                f"{raak(q)} haalden 2x · {n} bots gevolgd",
                *([f"  - W per bot: " + ", ".join(f"{b[:6]} {sum(v for _, v in r):+.2f} ({raak(r)}/{len(r)})" for b, r in top[:25])] if top else [])]

    # -- netwerk
    async def sein(self, wallet, sig, logs=None):
        from .live import SKIP_MINTS, swap_of
        try:
            tx = await asyncio.to_thread(self.haal_tx, sig)
            s = swap_of(tx, wallet=wallet) if tx else None
            if not s or s["mint"] in SKIP_MINTS:
                return
            via = {k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]}
            # alleen Pump.fun en PumpSwap: daar kennen we de opbrengst precies, en elders weigert de LP-regel vrijwel alles
            pool = pool_van(tx, s["mint"]) if PUMPSWAP in via else {} if PUMP in via else None
            j = self.handel(wallet, s["mint"], s["side"] == "buy", pool, tx.get("blockTime") or self.b.clock(), self.b.clock())
            if j:
                await self.instap(j)
        except Exception as e:
            self.b.log(f"FOUT in optie W (gaat door): {type(e).__name__}: {e}")
