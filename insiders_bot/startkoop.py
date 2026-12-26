"""Optie T (Rus 26-12): meteen kopen als een bekende groep een nieuwe coin start, helft verkopen op 2x, de rest op 3x.

Snelheid: eigen verbinding, en de koers komt rechtstreeks uit de twee kluizen van de pool (coin en SOL) via
accountSubscribe. Zo weten we binnen ongeveer een seconde wat onze tokens bij verkoop echt opleveren, met
handelskosten en prijsinvloed. Elke koop en verkoop wordt pas VERTRAGING seconden later afgerekend, tegen de
stand van dat moment: is de pool in die tijd leeggehaald, dan is dat ook in de test verlies.
De groep koopt zelf als eerste (20-200 SOL); vóór die koop kan niemand instappen, dus die koop is het startsein.
"""
import asyncio
import json
import time
import urllib.request

WSOL = "So11111111111111111111111111111111111111112"
VERTRAGING = 1.0       # seconden voor versturen + verwerken, net als bij de andere opties
KOSTEN = 0.0125        # handelskosten PumpSwap per koop of verkoop, aan de hoge kant genomen
HELFT, REST = 2.0, 3.0
START_MAX = 60         # coin ouder dan dit bij de koop van de groep = geen start
LEEG_SOL = 0.5
HOUD = 24 * 3600


def pool_van(tx, mint):
    """De pool in deze tx: de eigenaar die na afloop én de coin én de meeste SOL heeft (niet een ondertekenaar)."""
    keys = tx["transaction"]["message"]["accountKeys"]
    adres = [k["pubkey"] if isinstance(k, dict) else k for k in keys]
    tekent = {k["pubkey"] for k in keys if isinstance(k, dict) and k.get("signer")}
    e = {}
    for b in (tx.get("meta") or {}).get("postTokenBalances") or []:
        if b.get("mint") in (mint, WSOL) and b.get("owner") not in tekent:
            soort = "coin" if b["mint"] == mint else "sol"
            n = float((b.get("uiTokenAmount") or {}).get("uiAmount") or 0)
            o = e.setdefault(b["owner"], {})
            if n >= o.get(soort, (0,))[0]:
                o[soort] = (n, adres[b["accountIndex"]])
    p = [o for o in e.values() if len(o) == 2 and o["coin"][0] > 0]
    if not p:
        return None
    o = max(p, key=lambda o: o["sol"][0])
    return {"coin": o["coin"][1], "sol": o["sol"][1], "n_coin": o["coin"][0], "n_sol": o["sol"][0]}


def tokens_voor(p, sol):
    s = sol * (1 - KOSTEN)
    return p["n_coin"] * s / (p["n_sol"] + s)


def opbrengst(p, tokens):
    return p["n_sol"] * tokens / (p["n_coin"] + tokens) * (1 - KOSTEN) if p["n_coin"] + tokens > 0 else 0.0


class Startkoop:
    def __init__(self, bot, inzet, fee):
        self.b, self.inzet, self.fee, self.bezig = bot, inzet, fee, set()

    @property
    def trades(self):
        return self.b.st.setdefault("ttrades", [])

    def wallets(self):
        try:
            return set((json.load(open(f"{self.b.data_dir}/live_config.json")).get("optie_t") or {}).get("wallets") or [])
        except Exception:
            return set()

    def actief(self):
        return [j for j in self.trades if j["status"] in ("wacht", "open")]

    # -- regels (zonder netwerk, getest)
    def start(self, wallet, s, pool, eerst, nu):
        if any(j["mint"] == s["mint"] for j in self.trades):
            return None
        self.trades.append({"mint": s["mint"], "maker": wallet, "opt": "T", "how": f"groep startte de coin met {s['sol']:.0f} SOL",
                            "maker_px": s["price"], "first": eerst, "t_signal": nu, "status": "wacht", "x": None, "peak": None,
                            "pool": pool})
        self.b.log(f"OPTIE T: {wallet[:6]} start {s['mint'][:8]} met {s['sol']:.0f} SOL, {nu - eerst:.1f} s geleden, kopen")
        return self.trades[-1]

    def stap(self, j, nu):
        p = j["pool"]
        if j["status"] == "wacht":
            if j.get("geen_start"):
                j["status"], j["reden"] = "gemist", "coin bestond al"
            elif nu - j["first"] > 60:
                j["status"], j["reden"] = "gemist", "te laat"
            elif nu >= j["t_signal"] + VERTRAGING and j.get("gecheckt"):
                if p["n_sol"] < LEEG_SOL:
                    j["status"], j["reden"] = "gemist", "pool al leeg"
                    return
                n = tokens_voor(p, self.inzet)
                j.update(status="open", tokens=n, entry=self.inzet / n, t_in=nu, lag_s=round(nu - j["first"], 1), x=1.0, peak=1.0)
                self.b.log(f"OPTIE T PAPER KOOP {j['mint'][:8]} {j['lag_s']} s na de start, pool {p['n_sol']:.0f} SOL")
            return
        if j["status"] != "open":
            return
        deel = 0.5 if j.get("half") else 1.0
        x = opbrengst(p, j["tokens"] * deel) / (self.inzet * deel)
        j["x"], j["peak"], j["px_t"] = round(x, 3), max(j["peak"], round(x, 3)), round(nu)
        if p["n_sol"] < LEEG_SOL:
            j.setdefault("t_leeg", nu)
            if nu - j["t_leeg"] >= 5:
                return self.dicht(j, "pool leeggehaald", nu)
            return                                         # uit een lege pool valt niets te verkopen
        j.pop("t_leeg", None)
        if j.get("order"):
            if nu >= j["order"] + VERTRAGING:
                j.pop("order")
                if j.get("half"):
                    return self.dicht(j, "rest op 3x verkocht", nu)
                x = opbrengst(p, j["tokens"] / 2) / (self.inzet / 2)
                j["half"], j["pnl_half"], j["t_half"] = round(x, 3), round(self.inzet / 2 * (x - 1), 4), round(nu)
                self.b.log(f"OPTIE T {j['mint'][:8]}: helft verkocht op {x:.2f}x na {(nu - j['t_in']) / 60:.0f} min, rest wacht op 3x")
        elif x >= (REST if j.get("half") else HELFT):
            j["order"] = nu
        elif nu - j["t_in"] >= HOUD:
            self.dicht(j, "24 uur voorbij", nu)

    def dicht(self, j, why, nu):
        j["pnl"] = round(self.waarde(j), 4)
        j["status"], j["reden"], j["t_uit"] = "dicht", why, round(nu)
        self.b.log(f"OPTIE T VERKOOP {j['mint'][:8]} {j['x']}x: {why} ({j['pnl']:+} SOL)")

    def waarde(self, j):
        if j["status"] == "dicht":
            return j.get("pnl", 0)
        if j["status"] != "open":
            return 0.0
        if j.get("half"):
            return j["pnl_half"] + self.inzet / 2 * (j["x"] - 1) - 3 * self.fee
        return self.inzet * (j["x"] - 1) - 2 * self.fee

    def regels(self):
        w = self.wallets()
        if not w and not self.trades:
            return []
        q = [j for j in self.trades if j["status"] in ("open", "dicht")]
        v = [self.waarde(j) for j in q]
        return [f"- T (meteen kopen bij de start van een bekende groep, helft op 2x, rest op 3x): {sum(v):+.2f} SOL · {len(q)} trades · "
                f"{sum(1 for j in q if j.get('half'))} haalden 2x · {sum(1 for j in q if 'op 3x' in (j.get('reden') or ''))} haalden 3x · "
                f"W {sum(1 for a in v if a > 0.01)} / V {sum(1 for a in v if a < -0.01)} · {len(w)} groepen gevolgd"]

    # -- netwerk
    def rpc(self, method, params, cost=1):
        """Zonder de gedeelde wachtrij van de andere opties: hier telt elke tiende seconde."""
        self.b.st["rpc"].extend([self.b.clock()] * cost)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        r = urllib.request.Request(self.b.rpc_url, data=body, headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(r, timeout=10)).get("result")

    def haal_tx(self, sig):
        for _ in range(12):
            try:
                tx = self.rpc("getTransaction", [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}])
                if tx:
                    return tx
            except Exception:
                pass
            time.sleep(0.25)

    async def sein(self, wallet, sig):
        from .live import SKIP_MINTS, swap_of
        try:
            tx = await asyncio.to_thread(self.haal_tx, sig)
            s = swap_of(tx, wallet=wallet) if tx else None
            if not s or s["side"] != "buy" or s["mint"] in SKIP_MINTS or s["mint"] in self.bezig:
                return
            self.bezig.add(s["mint"])
            pool = pool_van(tx, s["mint"])
            if not pool:
                return self.b.log(f"optie T: geen pool gevonden bij {s['mint'][:8]}")
            eerst = tx.get("blockTime") or self.b.clock()
            j = self.start(wallet, s, pool, eerst, self.b.clock())
            if j:
                r = await asyncio.to_thread(self.rpc, "getTransactionsForAddress",
                                            [s["mint"], {"transactionDetails": "signatures", "sortOrder": "asc", "limit": 1}], 10)
                t0 = ((r or {}).get("data") or [{}])[0].get("blockTime")
                j["geen_start"] = not t0 or eerst - t0 > START_MAX
                await asyncio.sleep(max(0, j["t_signal"] + VERTRAGING - self.b.clock()))
                await asyncio.to_thread(self.ververs)        # stand van nu, ook als er al gehandeld is voor wij meeluisterden
                j["gecheckt"] = True
        except Exception as e:
            self.b.log(f"FOUT in optie T (gaat door): {type(e).__name__}: {e}")

    @staticmethod
    def saldo(v):
        """Aantal tokens in een kluis; een gesloten kluis is leeg."""
        d = (v or {}).get("data")
        return float(d["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0) if isinstance(d, dict) else 0.0

    def ververs(self):
        """Vangnet: elke minuut en na een verbroken verbinding alle kluizen opnieuw lezen."""
        js = self.actief()
        for i in range(0, len(js), 50):
            adr = [j["pool"][k] for j in js[i:i + 50] for k in ("coin", "sol")]
            v = (self.rpc("getMultipleAccounts", [adr, {"encoding": "jsonParsed", "commitment": "processed"}]) or {}).get("value")
            if v and len(v) == len(adr):
                for n, j in enumerate(js[i:i + 50]):
                    j["pool"]["n_coin"], j["pool"]["n_sol"] = self.saldo(v[2 * n]), self.saldo(v[2 * n + 1])

    async def volg(self):
        import websockets
        while True:
            try:
                async with websockets.connect(self.b.wss_url, ping_interval=20, max_size=None) as ws:
                    nr, vraagt, subs, volgt, vers = 0, {}, {}, set(), 0
                    while True:
                        want = {("wallet", w) for w in self.wallets()}
                        want |= {(k, j["pool"][k]) for j in self.actief() for k in ("coin", "sol")}
                        for soort, a in want - volgt:
                            nr += 1
                            vraagt[nr] = (soort, a)
                            m, p = ("logsSubscribe", [{"mentions": [a]}, {"commitment": "confirmed"}]) if soort == "wallet" else \
                                ("accountSubscribe", [a, {"encoding": "jsonParsed", "commitment": "processed"}])
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": nr, "method": m, "params": p}))
                        for sid in [i for i, x in subs.items() if x not in want]:
                            nr += 1
                            m = "logsUnsubscribe" if subs[sid][0] == "wallet" else "accountUnsubscribe"
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": nr, "method": m, "params": [sid]}))
                            del subs[sid]
                        volgt = want
                        if time.monotonic() - vers > 60:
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
                                        asyncio.create_task(self.sein(x[1], v["signature"]))
                                elif x:
                                    for j in self.actief():
                                        if j["pool"][x[0]] == x[1]:
                                            j["pool"]["n_" + x[0]] = self.saldo(v)
                        for j in self.actief():
                            self.stap(j, self.b.clock())
            except Exception as e:
                self.b.log(f"optie T: verbinding weg, opnieuw over 3 s: {type(e).__name__}: {e}")
                await asyncio.sleep(3)
