"""Optie X (Rus 28-12 16:48): zo vroeg mogelijk kopen in coins van de groep van GFmtet, 25UJ92 en CK4pCY.

Hun werkwijze: een verse maker maakt een coin op Pump.fun en koopt er in dezelfde transactie voor een vast bedrag van. Even
later koopt een grote wallet in één keer voor zo'n 45-60 SOL (de "sprong": van ongeveer $4K naar $20K MC). Die grote wallet
volgen is te laat, dus het startsein is het vaste bedrag van de maker, te zien zodra de coin bestaat.

Elke nieuwe coin van Pump.fun komt langs via MUNTBAAS (tekent alleen bij het aanmaken). We kopen als de startkoop een van de
vaste bedragen is, en houden twee manieren naast elkaar bij:
- "direct": meteen na de start.
- "wacht": WACHT seconden later, en alleen als de maker nog niet verkocht heeft. Bij de meeste starts (133 van 161, 28-12
  02:35-16:35) komt er geen sprong en verkoopt de maker alles, vaak al binnen een minuut. Teruggerekend over die 161 starts:
  direct -0,5 SOL, na 45 s +4,1 SOL.
Verkoop als bij V en W: de helft op 2x, de rest 30% onder de top, anders na 24 uur.

Om meer wallets van de groep te vinden kijken we een uur mee in elke coin met een grote startkoop, ook bij andere bedragen.
Komt daar een sprong, dan zoeken we op wie dat was en bewaren we maker, bedrag en koper. De groep wisselt om de paar uur van
bedrag (28-12: 19,99, 20,0, 16,0 ...), dus vanaf de eerste sprong op een nieuw bedrag kopen we daar ook in.
"""
import asyncio
import time

from .grotestart import MUNTBAAS, past, startkoop, trades
from .chainprice import curve_address
from .vroegebots import Vroegebots

KIJK_VANAF = 12.0      # startkoop vanaf zoveel SOL: meekijken
KIJK_DUUR = 3600
GROTE_KOOP = 40.0      # vanaf zoveel SOL telt een sprong mee om een nieuw bedrag te leren
WACHT = 45
DUMP = 8.0             # zoveel SOL eruit in één keer: alleen de maker heeft zoveel
SPRONG = 35.0          # zoveel SOL erbij in één keer = de grote koper


class Groepstart(Vroegebots):
    LETTER = "X"
    COMMIT = "processed"       # een halve seconde eerder dan bevestigd

    @property
    def trades(self):
        return self.b.st.setdefault("xtrades", [])

    @property
    def starts(self):
        """{coin: {t, maker, sol, sprong: [seconde, SOL], koper}}, ook van coins die we niet kopen"""
        return self.b.st.setdefault("xstarts", {})

    @property
    def kijkers(self):
        return self.b.st.setdefault("xkijkt", [])

    def wallets(self):
        return {MUNTBAAS}

    def actief(self):
        return super().actief() + self.kijkers

    def bedrag(self, sol, mint):
        """Het vaste bedrag van de groep dat hierbij hoort: uit de lijst, of eerder zelf gezien met een sprong erna."""
        return past(sol, mint) or next((s["sol"] for m, s in self.starts.items() if s.get("sprong", (0, 0))[1] >= GROTE_KOOP
                                        and abs(s["sol"] - sol) < 0.006 and m.endswith("pump") == mint.endswith("pump")), None)

    # -- regels (zonder netwerk, getest)
    def start(self, s, nu):
        """Een maker startte een coin met koop s. Geeft de trades terug als het een vast bedrag van de groep is."""
        m = s["mint"]
        if m in self.starts or s["sol"] < KIJK_VANAF:
            return None
        self.starts[m] = {"t": s["t"], "maker": s["wallet"], "sol": round(s["sol"], 3)}
        for k in list(self.starts)[:-3000]:
            del self.starts[k]
        bedrag = self.bedrag(s["sol"], m)
        if not bedrag:
            self.kijkers.append({"mint": m, "status": "kijkt", "first": s["t"], "pool": dict(s["pool"])})
            return None
        for hoe, na in (("wacht", WACHT), ("direct", 0)):
            self.trades.append({"mint": m, "maker": s["wallet"], "opt": "X", "hoe": hoe, "how": f"startkoop {bedrag} SOL", "bedrag": bedrag,
                                "maker_px": None, "first": s["t"], "t_signal": nu + na, "status": "wacht", "x": None, "peak": None,
                                "pool": dict(s["pool"])})
        self.b.log(f"OPTIE X: maker {s['wallet'][:6]} start {m[:8]} met {bedrag} SOL, kopen")
        return self.trades[-2:]

    def nieuw(self, j, p, nu):
        erbij = (p.get("n_sol") or 0) - (j["pool"].get("n_sol") or 1e9)
        super().nieuw(j, p, nu)
        if erbij <= -DUMP and j["status"] == "wacht":
            j["maker_weg"] = True
        st = self.starts.get(j["mint"])
        if erbij >= SPRONG and st and "sprong" not in st:
            st["sprong"] = [round(nu - st["t"]), round(erbij, 1)]
            st["zoek"] = True

    def stap(self, j, nu):
        if j["status"] == "kijkt":
            if nu - j["first"] > KIJK_DUUR or j["pool"].get("klaar"):
                self.kijkers.remove(j)
            return
        if j["status"] == "wacht" and j["hoe"] == "wacht":
            weg = "maker verkocht al" if j.get("maker_weg") else "sprong was er al" if "sprong" in self.starts.get(j["mint"], {}) else None
            if weg:
                j["status"], j["reden"] = "gemist", weg
                return
            if nu >= j["t_signal"] + 5:       # herstart tijdens het wachten: de curve wordt live gevolgd, dus de stand klopt
                j["gecheckt"] = True
        super().stap(j, nu)

    def lp_ok(self, j):
        return True            # we zagen zelf dat de coin op de curve van Pump.fun gemaakt werd: die LP is veilig

    def gevonden(self, m, koper, sol):
        self.starts[m]["koper"] = koper
        self.b.log(f"optie X: sprong in {m[:8]} door {koper} met {sol:.0f} SOL, startkoop {self.starts[m]['sol']} door {self.starts[m]['maker'][:6]}")

    def regels(self):
        raak = lambda r: sum("helft" in j for j in r)
        spr = {m: s for m, s in self.starts.items() if s.get("sprong")}
        kopers = {}
        for s in spr.values():
            if s.get("koper"):
                kopers[s["koper"][:6]] = kopers.get(s["koper"][:6], 0) + 1
        uit = [f"- X (groep van GFmtet, helft op 2x, rest 30% onder de top): {len(self.starts)} grote starts gezien, {len(spr)} met een sprong"]
        for hoe, naam in (("direct", "meteen kopen"), ("wacht", f"kopen na {WACHT} s als de maker er nog in zit")):
            q = [j for j in self.trades if j["hoe"] == hoe and j["status"] in ("open", "dicht")]
            per = {b: [j for j in q if j["bedrag"] == b] for b in sorted({j["bedrag"] for j in q})}
            uit.append(f"  - X {naam}: {sum(self.waarde(j) for j in q):+.2f} SOL · {len(q)} trades · {raak(q)} haalden 2x" + "".join(
                f" · {b} SOL {sum(self.waarde(j) for j in r):+.2f} ({raak(r)}/{len(r)})" for b, r in per.items() if r))
        if kopers:
            uit.append("  - X grote kopers: " + ", ".join(f"{k} {n}x" for k, n in sorted(kopers.items(), key=lambda p: -p[1])[:15]))
        return uit

    # -- netwerk
    async def sein(self, wallet, sig, logs=None):
        try:
            for m in [m for m, s in self.starts.items() if s.pop("zoek", None)]:
                asyncio.create_task(asyncio.to_thread(self.zoek_koper, m))
            s = startkoop(logs)
            js = self.start(s, self.b.clock()) if s else None
            if js:
                await asyncio.gather(*(self.instap(j) for j in js))
        except Exception as e:
            self.b.log(f"FOUT in optie X (gaat door): {type(e).__name__}: {e}")

    async def instap(self, j):
        await asyncio.sleep(max(0, j["t_signal"] - self.b.clock()))
        await super().instap(j)

    def zoek_koper(self, m):
        """Wie deed de sprong? De grootste koop in de laatste transacties op de curve."""
        try:
            beste = None
            time.sleep(5)              # de sprong zagen we al voor de bevestiging
            for x in self.rpc("getSignaturesForAddress", [curve_address(m), {"limit": 200, "commitment": "confirmed"}]) or []:
                if x.get("err"):
                    continue
                tx = self.haal_tx(x["signature"])
                for t in trades(((tx or {}).get("meta") or {}).get("logMessages")):
                    if t["mint"] == m and t["koop"] and t["sol"] >= SPRONG * .9 and (not beste or t["sol"] > beste["sol"]):
                        beste = t
                if beste:
                    return self.gevonden(m, beste["wallet"], beste["sol"])
            self.b.log(f"optie X: grote koper van {m[:8]} niet gevonden")
        except Exception as e:
            self.b.log(f"optie X: grote koper van {m[:8]} niet gevonden: {type(e).__name__}")
