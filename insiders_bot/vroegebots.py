"""Optie V (Rus 28-12): kopen zodra NODIG van de 12 vroege bots in dezelfde Pump.fun-coin zitten, nog vóór de pool.

Gemeten op 27-12, deel dat de pool haalde: 13% bij 7+ bots, 8% bij 5+, 2,8% bij minstens 1.
De helft op 2x verkopen, de rest zodra hij 30% onder zijn top zakt (Rus 28-12 08:26), anders na 24 uur; nooit instappen boven MAX_MC.

De bots volgen we via hun logs: Pump.fun zet bij elke koop de coin en de voorraden in de melding, dus daar is geen
extra verzoek voor nodig. De koers komt rechtstreeks uit de curve (en na de overstap uit de kluizen van de PumpSwap-pool),
zodat x altijd is wat onze tokens op dat moment echt opleveren. Staat de handel stil, dan telt winst niet mee.
"""
import asyncio
import base64
import json
import time

from .chainprice import PUMP, WSOL, b58decode, b58encode, curve_address, pda
from .lpveilig import PUMPSWAP
from .startkoop import Startkoop, opbrengst, tokens_voor

NODIG = 5              # Rus 28-12 05:50 "zo vroeg mogelijk"; was 7, maar 3 van de 12 bots handelen niet meer
VERTRAGING = 1.0
DOEL = 2.0
ONDER_TOP = 0.7        # Rus 28-12: na de helft op 2x de rest verkopen op 30% onder de top
HOUD = 24 * 3600
STIL = 300             # zoveel seconden geen trade in de coin = de handel staat stil
TE_LAAT = 60
TRADE = bytes.fromhex("bddb7fd34ee661ee")      # TradeEvent van Pump.fun


def curve_trades(logs):
    """Trades op de curve van Pump.fun uit de logs, zonder extra verzoek."""
    uit = []
    for r in logs or []:
        if not r.startswith("Program data: "):
            continue
        try:
            d = base64.b64decode(r[14:])
        except ValueError:
            continue
        if d[:8] != TRADE or len(d) < 129:
            continue
        g = lambda i: int.from_bytes(d[i:i + 8], "little")
        uit.append({"mint": b58encode(d[8:40]), "koop": bool(d[56]), "wallet": b58encode(d[57:89]), "t": g(89),
                    "pool": {"n_coin": g(105) / 1e6, "n_sol": g(97) / 1e9, "echt": g(113) / 1e9}})
    return uit


def lees_curve(raw):
    """Voorraden van de curve; "klaar" = de coin is overgestapt naar PumpSwap."""
    if len(raw) < 49:
        return None
    g = lambda i: int.from_bytes(raw[i:i + 8], "little")
    return {"n_coin": g(8) / 1e6, "n_sol": g(16) / 1e9, "echt": g(32) / 1e9, "klaar": bool(raw[48])}


def pumpswap_pool(mint):
    """Adres van de pool waar Pump.fun een coin zelf naartoe laat overstappen."""
    m = b58decode(mint)
    baas = pda([b"pool-authority", m], PUMP)
    return pda([b"pool", b"\0\0", b58decode(baas), m, b58decode(WSOL)], PUMPSWAP)


class Vroegebots(Startkoop):
    LETTER = "V"
    COMMIT = "confirmed"
    MAX_MC = 30_000        # Rus 25-12: boven $30K zijn we te laat

    @property
    def trades(self):
        return self.b.st.setdefault("vtrades", [])

    @property
    def kijkt(self):
        return self.b.st.setdefault("vkijkt", {})

    def wallets(self):
        try:
            return set((json.load(open(f"{self.b.data_dir}/live_config.json")).get("optie_v") or {}).get("wallets") or [])
        except Exception:
            return set()

    def mc(self, p):
        from .live import SOL_USD_EST
        return p["n_sol"] / p["n_coin"] * 1e9 * SOL_USD_EST["v"] if p.get("n_coin") else 0

    # -- regels (zonder netwerk, getest)
    def koop(self, wallet, mint, pool, eerst, nu):
        """Een van de bots kocht op de curve. Geeft de trade terug als dit het startsein is."""
        c = self.kijkt.setdefault(mint, {"t": round(nu), "w": []})
        if wallet in c["w"]:
            return None
        c["w"].append(wallet)
        for m in [m for m, v in self.kijkt.items() if nu - v["t"] > HOUD]:
            del self.kijkt[m]
        if len(c["w"]) < NODIG or any(j["mint"] == mint for j in self.trades):
            return None
        self.trades.append({"mint": mint, "maker": wallet, "opt": "V", "how": f"{len(c['w'])} vroege bots kochten", "maker_px": None,
                            "first": eerst, "t_signal": nu, "status": "wacht", "x": None, "peak": None, "pool": pool,
                            "duur": round(nu - c["t"])})
        self.b.log(f"OPTIE {self.LETTER}: {len(c['w'])} vroege bots in {mint[:8]}, {round(nu - c['t'])} s na de eerste, kopen")
        return self.trades[-1]

    def nieuw(self, j, p, nu):
        """Nieuwe voorraden; alleen een verandering telt als handel."""
        o = j["pool"]
        if (p["n_coin"], p["n_sol"]) != (o.get("n_coin"), o.get("n_sol")):
            j["t_handel"] = round(nu)
        o.update(p)

    def stap(self, j, nu):
        p = j["pool"]
        if j["status"] == "wacht":
            if p.get("klaar"):
                j["status"], j["reden"] = "gemist", "al in de pool"
            elif nu - j["t_signal"] > TE_LAAT:
                j["status"], j["reden"] = "gemist", "te laat"
            elif nu >= j["t_signal"] + VERTRAGING and j.get("gecheckt") and p.get("n_coin"):
                mc = self.mc(p)
                if mc > self.MAX_MC:
                    j["status"], j["reden"] = "gemist", f"te duur (${mc:,.0f})"
                    return
                if not self.lp_ok(j):
                    return
                n = tokens_voor(p, self.inzet)
                j.update(status="open", tokens=n, entry=self.inzet / n, t_in=nu, lag_s=round(nu - j["first"], 1), x=1.0, peak=1.0,
                         mc=round(mc), t_handel=round(nu))
                self.b.log(f"OPTIE {self.LETTER} PAPER KOOP {j['mint'][:8]} op ${mc:,.0f} MC, {j['lag_s']} s na de bot")
            return
        if j["status"] != "open" or not p.get("n_coin") or (p.get("klaar") and not p.get("sol")):
            return                       # tijdens de overstap naar de pool kan niemand handelen
        geld = opbrengst(p, j["tokens"])
        if p.get("echt") is not None:    # de curve betaalt nooit meer uit dan erin zit; onze eigen inzet is niet echt gestort
            geld = min(geld, p["echt"] + max(0.0, self.inzet - j.get("helft", 0)))
        x = geld / (self.inzet / 2 if "helft" in j else self.inzet)
        j["x"], j["px_t"] = round(x, 3), round(nu)
        if nu - j["t_handel"] <= STIL:
            j["peak"] = max(j["peak"], round(x, 3))
        self.verkoop(j, x, nu)

    def lp_ok(self, j):
        return self.b.lp_mag(j)

    def verkoop(self, j, x, nu):
        if j.get("order"):
            if nu < j["order"] + VERTRAGING:
                return
            j.pop("order")
            if "helft" in j:
                self.dicht(j, "helft op 2x, rest 30% onder de top", nu)
            else:
                j["helft"], j["tokens"] = round(x * self.inzet / 2, 4), j["tokens"] / 2
                self.b.log(f"OPTIE {self.LETTER} VERKOOP helft {j['mint'][:8]} op {x:.2f}x")
        elif "helft" in j and x <= ONDER_TOP * j["peak"] or "helft" not in j and x >= DOEL and nu - j["t_handel"] <= STIL:
            j["order"] = nu
        elif nu - j["t_in"] >= HOUD:
            self.dicht(j, "helft op 2x, rest na 24 uur" if "helft" in j else "24 uur voorbij", nu)

    def dicht(self, j, why, nu):
        j["x"] = self.telt(j, nu)
        j["pnl"] = round(self.waarde(j), 4)
        j["status"], j["reden"], j["t_uit"] = "dicht", why, round(nu)
        self.b.log(f"OPTIE {self.LETTER} VERKOOP {j['mint'][:8]} {j['x']}x: {why} ({j['pnl']:+} SOL)")

    def telt(self, j, nu):
        return min(j["x"], 1.0) if nu - j.get("t_handel", 0) > STIL else j["x"]

    def waarde(self, j):
        if j["status"] == "dicht":
            return j.get("pnl", 0)
        if j["status"] == "open" and "helft" in j:
            return j["helft"] + self.inzet / 2 * self.telt(j, self.b.clock()) - self.inzet - 3 * self.fee
        return self.inzet * (self.telt(j, self.b.clock()) - 1) - 2 * self.fee if j["status"] == "open" else 0.0

    def regels(self):
        w = self.wallets()
        if not w and not self.trades:
            return []
        q = [j for j in self.trades if j["status"] in ("open", "dicht")]
        v = [self.waarde(j) for j in q]
        return [f"- V (kopen als {NODIG} van de {len(w)} vroege bots in een coin zitten, vóór de pool, helft op 2x, rest 30% onder de top): {sum(v):+.2f} SOL · "
                f"{len(q)} trades · {sum(1 for j in q if 'helft' in j or 'op 2x' in (j.get('reden') or ''))} haalden 2x · "
                f"W {sum(1 for a in v if a > 0.01)} / V {sum(1 for a in v if a < -0.01)} · {len(self.kijkt)} coins bekeken"]

    # -- netwerk
    async def sein(self, wallet, sig, logs=None):
        from .live import SKIP_MINTS, log_kind, swap_of
        try:
            ts = [s for s in curve_trades(logs) if s["koop"] and s["wallet"] == wallet]
            if not ts and "Program data: " not in " ".join(logs or []) and log_kind(logs) == "trade":
                tx = await asyncio.to_thread(self.haal_tx, sig)        # afgekapte logs: dan de hele transactie
                s = swap_of(tx, wallet=wallet) if tx else None
                if s and s["side"] == "buy" and any(PUMP == (k["pubkey"] if isinstance(k, dict) else k) for k in
                                                    tx["transaction"]["message"]["accountKeys"]):
                    ts = [{"mint": s["mint"], "t": tx.get("blockTime") or self.b.clock(), "pool": {}}]
            for s in ts:
                if s["mint"] in SKIP_MINTS:
                    continue
                j = self.koop(wallet, s["mint"], s["pool"], s["t"], self.b.clock())
                if j:
                    await self.instap(j)
        except Exception as e:
            self.b.log(f"FOUT in optie {self.LETTER} (gaat door): {type(e).__name__}: {e}")

    async def instap(self, j):
        await asyncio.sleep(VERTRAGING)
        await asyncio.to_thread(self.ververs, [j])          # stand van nu, na onze vertraging
        j["gecheckt"] = True

    def ververs(self, js=None):
        """Curves en kluizen opnieuw lezen. Is een curve klaar, dan meteen de pool erbij zoeken."""
        js = self.actief() if js is None else js
        op = [j for j in js if not j["pool"].get("sol")]
        for i in range(0, len(op), 100):
            deel = op[i:i + 100]
            v = (self.rpc("getMultipleAccounts", [[curve_address(j["mint"]) for j in deel],
                                                  {"encoding": "base64", "commitment": "processed"}]) or {}).get("value") or []
            for j, a in zip(deel, v):
                if a:
                    self.curve(j, a)
        for j in [j for j in op if j["pool"].get("klaar") and j["status"] == "open"]:
            a = (self.rpc("getAccountInfo", [pumpswap_pool(j["mint"]), {"encoding": "base64", "commitment": "confirmed"}]) or {}).get("value")
            if a and a.get("owner") == PUMPSWAP:
                d = base64.b64decode(a["data"][0])
                j["pool"] = {"coin": b58encode(d[139:171]), "sol": b58encode(d[171:203]), "klaar": True}
                self.b.log(f"optie {self.LETTER}: {j['mint'][:8]} haalde de pool")
        in_pool = [j for j in js if j["pool"].get("sol")]
        for i in range(0, len(in_pool), 50):
            deel = in_pool[i:i + 50]
            v = (self.rpc("getMultipleAccounts", [[j["pool"][k] for j in deel for k in ("coin", "sol")],
                                                  {"encoding": "jsonParsed", "commitment": "processed"}]) or {}).get("value")
            if v and len(v) == 2 * len(deel):
                for n, j in enumerate(deel):
                    self.nieuw(j, {"n_coin": self.saldo(v[2 * n]), "n_sol": self.saldo(v[2 * n + 1])}, self.b.clock())

    def curve(self, j, a):
        d = a.get("data")
        p = lees_curve(base64.b64decode(d[0])) if a.get("owner") == PUMP and isinstance(d, list) else None
        if p and p["klaar"]:
            j["pool"]["klaar"] = True          # bij de overstap gaan de voorraden naar nul: de laatste koers laten staan
        elif p:
            self.nieuw(j, p, self.b.clock())

    async def volg(self):
        import websockets
        while True:
            try:
                async with websockets.connect(self.b.wss_url, ping_interval=20, ping_timeout=120, max_size=None) as ws:
                    nr, vraagt, subs, volgt, vers = 0, {}, {}, set(), 0
                    while True:
                        want = {("wallet", w) for w in self.wallets()}
                        for j in self.actief():
                            p = j["pool"]
                            want |= {("coin", p["coin"]), ("sol", p["sol"])} if p.get("sol") else {("curve", curve_address(j["mint"]))}
                        for soort, a in want - volgt:
                            nr += 1
                            vraagt[nr] = (soort, a)
                            m, p = ("logsSubscribe", [{"mentions": [a]}, {"commitment": self.COMMIT}]) if soort == "wallet" else \
                                ("accountSubscribe", [a, {"encoding": "base64" if soort == "curve" else "jsonParsed", "commitment": "processed"}])
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": nr, "method": m, "params": p}))
                        for sid in [i for i, x in subs.items() if x not in want]:
                            nr += 1
                            m = "logsUnsubscribe" if subs[sid][0] == "wallet" else "accountUnsubscribe"
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": nr, "method": m, "params": [sid]}))
                            del subs[sid]
                        volgt = want
                        over = any(j["pool"].get("klaar") and not j["pool"].get("sol") for j in self.actief())
                        if time.monotonic() - vers > (5 if over else 60):
                            vers = time.monotonic()
                            if self.actief():
                                await asyncio.to_thread(self.ververs)
                        tot = time.monotonic() + 0.25
                        while time.monotonic() < tot:
                            try:
                                msg = json.loads(await asyncio.wait_for(ws.recv(), max(0.01, tot - time.monotonic())))
                            except asyncio.TimeoutError:
                                break
                            if msg.get("id") in vraagt:
                                x = vraagt.pop(msg["id"])
                                if isinstance(msg.get("result"), int):
                                    subs[msg["result"]] = x
                                else:
                                    volgt.discard(x)
                            elif msg.get("method") in ("logsNotification", "accountNotification"):
                                x = subs.get(msg["params"]["subscription"])
                                v = msg["params"]["result"]["value"]
                                if x and x[0] == "wallet":
                                    if not v.get("err"):
                                        asyncio.create_task(self.sein(x[1], v["signature"], v.get("logs")))
                                elif x:
                                    for j in self.actief():
                                        if x[0] == "curve" and curve_address(j["mint"]) == x[1] and not j["pool"].get("sol"):
                                            self.curve(j, v)
                                        elif j["pool"].get(x[0]) == x[1]:
                                            self.nieuw(j, {**{k: j["pool"].get(k) for k in ("n_coin", "n_sol")}, "n_" + x[0]: self.saldo(v)}, self.b.clock())
                        for j in self.actief():
                            self.stap(j, self.b.clock())
            except Exception as e:
                self.b.log(f"optie {self.LETTER}: verbinding weg, opnieuw over 3 s: {type(e).__name__}: {e}")
                await asyncio.sleep(3)
