"""Volumebots opsporen (Rus 28-12 05:53): wallets die in trendcoins steeds dezelfde coin kopen én weer verkopen.

zoek() leest de laatste transacties van de coins die nu in de trend staan en schrijft per coin elke wallet die daar minstens
MIN_RONDES keer kocht én verkocht naar data/volumebots_zoek.json.gz: {coin: {tx, van, tot, wie: {wallet: [koop, verkoop,
SOL gekocht, SOL verkocht, eerste, laatste]}}}. Alleen lezen.

Volumestart = optie W: kopen zodra een van deze bots aan een nieuwe coin begint, nooit boven $100K MC. De helft verkopen op
2x, de rest zodra hij 30% onder zijn top zakt (Rus 28-12 08:18), anders na 24 uur; bij de bots in
ALLES_OP alles in één keer op dat doel. De lijst staat in data/volumebots.json: {wallet: [coins waar hij al in handelde]}. Elke coin
kopen we maar één keer, bij de eerste bot die eraan begint (Rus 28-12 09:33). De andere bots krijgen op de achtergrond hun
eigen trade in die coin, die alleen meetelt in de vergelijking per bot.
"""
import asyncio
import gzip
import json
import time
from concurrent.futures import ThreadPoolExecutor

from .chainprice import PUMP
from .lpveilig import PUMPSWAP
from .startkoop import pool_van
from .vroegebots import DOEL, HOUD, STIL, VERTRAGING, Vroegebots

MIN_RONDES = 2
ALLES_OP = {"39ggosF42zQ9rLzPfCTb1CXQLxFvvWa46vArqDsRpzMi": 4.0}      # Rus 28-12 11:25: bij de uur-bot alles op 4x, geen helft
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

    def betalers(self):
        """{wallet: {"sol": bedrag, "nu": [wallet, moment]}}: geeft steeds een verse wallet dat bedrag, en die handelt dan een uur."""
        try:
            with open(f"{self.b.data_dir}/volumebots_betalers.json") as f:
                return json.load(f)
        except Exception:
            return {}

    @property
    def vers(self):
        """{verse wallet: [betaler, moment]}"""
        u = self.b.st.setdefault("wvers", {})
        for b, v in self.betalers().items():
            w, t = v["nu"]
            if w not in u and all(x[1] < t for x in u.values() if x[0] == b):      # ook als we een wissel misten
                u[w] = [b, t]
        return u

    def wallets(self):
        for b in {**self.bots(), **self.betalers()}:           # vanaf nu volgen we hem, ook als hij nog niets doet
            self.begin(b, self.b.clock())
        nieuwste = {}
        for w, (b, t) in self.vers.items():
            if t > nieuwste.get(b, (0,))[0]:
                nieuwste[b] = (t, w)
        nu = self.b.clock()          # de vorige nog 10 minuten, die kan nog bezig zijn
        return set(self.bots()) | set(self.betalers()) | {w for _, w in nieuwste.values()} | \
            {w for w, (b, t) in self.vers.items() if nu - t < 4200}

    def betaald(self, betaler, tx, nu):
        """Stuurde deze betaler zijn vaste bedrag naar een wallet? Dan is dat vanaf nu de wallet van deze bot."""
        ks = [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]
        m, bedrag = tx.get("meta") or {}, self.betalers()[betaler]["sol"]
        d = {k: (b - a) / 1e9 for k, a, b in zip(ks, m.get("preBalances") or [], m.get("postBalances") or [])}
        if d.get(betaler, 0) > -bedrag * .98:
            return None
        for k, v in d.items():
            if abs(v - bedrag) < .02 and k not in self.vers:
                self.vers[k] = [betaler, round(nu)]
                for w in sorted(self.vers, key=lambda w: self.vers[w][1])[:-200]:
                    del self.vers[w]
                self.b.log(f"optie W: volumebot {betaler[:6]} gaat verder met {k[:6]}")
                return k
        return None

    def begin(self, bot, nu):
        if bot not in self.gezien:
            self.gezien[bot] = {"vanaf": round(nu), "coins": {m: round(nu) for m in self.bots().get(bot, [])}}
        return self.gezien[bot]

    # -- regels (zonder netwerk, getest)
    def handel(self, bot, mint, koop, pool, eerst, nu):
        """Een bot handelde. Geeft de trade terug als dit het begin van die bot in deze coin is."""
        g = self.begin(bot, nu)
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

    def verkoop(self, j, x, nu):
        doel = ALLES_OP.get(j["maker"])
        if not doel or "helft" in j:
            return super().verkoop(j, x, nu)
        if j.get("order"):
            if nu >= j["order"] + VERTRAGING:
                j.pop("order")
                self.dicht(j, f"alles op {doel:.0f}x verkocht", nu)
        elif x >= doel and nu - j["t_handel"] <= STIL:
            j["order"] = nu
        elif nu - j["t_in"] >= HOUD:
            self.dicht(j, "24 uur voorbij", nu)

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

    def echte(self):
        """Per coin alleen de trade van de bot die er het eerst aan begon; de rest loopt mee op de achtergrond."""
        per = {}
        for j in sorted((j for j in self.trades if j["status"] in ("open", "dicht")), key=lambda j: j["t_in"]):
            per.setdefault(j["mint"], j)
        return list(per.values())

    def regels(self):
        n = len(self.bots()) + len(self.betalers())
        if not n and not self.trades:
            return []
        self.geen_start()
        alles = [(j, self.waarde(j)) for j in self.trades if j["status"] in ("open", "dicht")]
        q = [(j, self.waarde(j)) for j in self.echte()]
        raak = lambda r: sum(1 for j, _ in r if "helft" in j or "op 2x" in (j.get("reden") or "") or j["maker"] in ALLES_OP and j["peak"] >= DOEL)
        per = {}
        for j, v in alles:
            per.setdefault(j["maker"], []).append((j, v))
        top = sorted(per.items(), key=lambda p: -sum(v for _, v in p[1]))
        return [f"- W (kopen zodra een volumebot aan een coin begint, max $100K MC, helft op 2x, rest 30% onder de top, uur-bot alles op 4x, elke coin 1 keer): {sum(v for _, v in q):+.2f} SOL · {len(q)} trades · "
                f"{raak(q)} haalden 2x · {n} bots gevolgd",
                *([f"  - W per bot (ook op de achtergrond): " + ", ".join(f"{b[:6]} {sum(v for _, v in r):+.2f} ({raak(r)}/{len(r)})" for b, r in top[:25])] if top else [])]

    # -- netwerk
    async def sein(self, wallet, sig, logs=None):
        from .live import SKIP_MINTS, swap_of
        try:
            tx = await asyncio.to_thread(self.haal_tx, sig)
            if tx and wallet in self.betalers():
                self.betaald(wallet, tx, self.b.clock())
                return
            s = swap_of(tx, wallet=wallet) if tx else None
            if not s or s["mint"] in SKIP_MINTS:
                return
            via = {k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]}
            # alleen Pump.fun en PumpSwap: daar kennen we de opbrengst precies, en elders weigert de LP-regel vrijwel alles
            pool = pool_van(tx, s["mint"]) if PUMPSWAP in via else {} if PUMP in via else None
            j = self.handel(self.vers.get(wallet, [wallet])[0], s["mint"], s["side"] == "buy", pool, tx.get("blockTime") or self.b.clock(), self.b.clock())
            if j:
                await self.instap(j)
        except Exception as e:
            self.b.log(f"FOUT in optie W (gaat door): {type(e).__name__}: {e}")
