"""Optie U (Rus 26-12, regels van hem, startgetallen door hem goedgekeurd): coins die al een uur op een beurs staan.

Anders dan optie O (coin van 10-30 minuten oud, dev verkocht) kijkt U naar oudere coins met een grote pool, een gezonde
verdeling en een koers die steeg, zakte en weer aantrekt. Met stop-loss, een maximum aantal coins en een testsaldo.
Alle getallen staan hieronder bij elkaar. Kosten tellen mee en een lege pool is verlies.
"""
import asyncio
import calendar
import time

from .startkoop import KOSTEN, WSOL

SALDO, DEEL, MAX_OPEN = 1.25, 0.20, 3     # testsaldo in SOL, hooguit 20% per coin, hooguit 3 tegelijk
MIN_LEEFTIJD = 3600                       # op een gewone beurs, dus niet de bonding curve
MIN_POOL = 50_000                         # dollar
MIN_KOPERS = 100                          # verschillende kopers in het laatste uur
MAX_TOP10 = 0.30                          # aandeel van de 10 grootste houders samen, zonder de pool
STIJGING, DIP_MIN, DIP_MAX, TERUG = 0.30, 0.10, 0.30, 0.5
HELFT, REST_ONDER_TOP, STOP = 2.0, 0.75, 0.75
STIL_NA, STIL_X = 3 * 3600, 1.25
MIN_VOLUME = 5_000                        # dollar per uur
DUMP, POOL_WEG = 0.5, 0.8                 # houder heeft de helft of minder over; pool onder 80% van bij de koop
LEEG = 500
VENSTER = 24 * 3600                       # koersverloop waarin we stijging en dip zoeken
CURVES = ("pump-fun", "pumpfun", "moonshot", "launchlab", "raydium-launchlab", "meteora-dbc", "boop-fun")
# beheerders van beurzen: hun saldo is de pool, geen houder
BEURS = {"5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1", "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL",
         "WLHv2UAZm6z4KyaaELi5pjdbJh6RESMva1Rnn8pJVVh", "HLnpSz9h2S4hiLQ43rnSD9XkcUThA7B8hQMKmDaiTLcC"}
SYSTEEM = "11111111111111111111111111111111"
LIJSTEN = [f"/trending_pools?duration={d}&page={p}" for d, n in (("1h", 3), ("6h", 2), ("24h", 2)) for p in range(1, n + 1)]
PER_RONDE = 8
PAUZE = 8.0
GEEN_MEME = {"orcaEKTdK7LKz57vaAYr9QeNsVEPfiu6QeMU1kektZE"}      # aanvulling op topwallets.NO_MEME


# -- regels (zonder netwerk, getest)
def kandidaten(pools, nu):
    """{mint: pool} uit GeckoTerminal-lijsten: oud genoeg, groot genoeg, genoeg kopers en een paar tegen SOL."""
    out = {}
    for p in pools:
        a, rel = p.get("attributes") or {}, p.get("relationships") or {}
        rid = lambda k: ((rel.get(k) or {}).get("data") or {}).get("id") or ""    # noqa: E731
        try:
            mint = rid("base_token").split("_", 1)[1]
            r = {"mint": mint, "pair": a["address"], "liq": float(a.get("reserve_in_usd") or 0),
                 "kopers": int(((a.get("transactions") or {}).get("h1") or {}).get("buyers") or 0),
                 "vol": float((a.get("volume_usd") or {}).get("h1") or 0), "mc": float(a.get("market_cap_usd") or a.get("fdv_usd") or 0),
                 "oud": nu - calendar.timegm(time.strptime(a["pool_created_at"][:19], "%Y-%m-%dT%H:%M:%S"))}
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if rid("quote_token") != "solana_" + WSOL or rid("dex") in CURVES:
            continue
        if r["oud"] >= MIN_LEEFTIJD and r["liq"] >= MIN_POOL and r["kopers"] >= MIN_KOPERS and r["vol"] >= MIN_VOLUME:
            if mint not in out or r["liq"] > out[mint]["liq"]:
                out[mint] = r
    return out


def koersbeeld(kaarsen, nu):
    """None = goed om te kopen, anders de reden waarom niet. Kaarsen van 5 minuten: [t, open, hoog, laag, slot, volume]."""
    k = sorted(x for x in kaarsen if x[0] >= nu - VENSTER)
    if len(k) < 12 or nu - k[-1][0] > 900:
        return "te weinig koersgegevens"
    uur = sum(x[5] for x in k if x[0] > nu - 3600)
    if uur <= sum(x[5] for x in k if nu - 7200 < x[0] <= nu - 3600):
        return "volume stijgt niet"
    i = max(range(len(k)), key=lambda n: k[n][2])
    top, laag = k[i][2], min(x[3] for x in k[:i + 1])
    if top < laag * (1 + STIJGING):
        return "nog niet genoeg gestegen"
    if i == len(k) - 1:
        return "nog geen dip"
    bodem, slot = min(x[3] for x in k[i + 1:]), k[-1][4]
    dip = 1 - bodem / top
    if dip < DIP_MIN:
        return "nog geen dip"
    if dip > DIP_MAX:
        return "te diep gezakt"
    return None if slot >= bodem + TERUG * (top - bodem) else "trekt nog niet aan"


def mint_veilig(info):
    """None = de maker kan niet bijmaken of blokkeren, anders de reden."""
    if not info:
        return "coin niet gevonden"
    if info.get("mintAuthority"):
        return "maker kan bijmaken"
    if info.get("freezeAuthority"):
        return "maker kan blokkeren"
    for e in info.get("extensions") or []:
        s, naam = e.get("state") or {}, e.get("extension")
        if (naam == "permanentDelegate" and s.get("delegate") or naam == "transferHook" and s.get("programId")
                or naam == "pausableConfig" and s.get("authority") or naam == "defaultAccountState" and s.get("accountState") == "frozen"
                or naam == "transferFeeConfig" and s.get("transferFeeConfigAuthority")):
            return "maker kan blokkeren"
    return None


def top10(rekeningen, eigenaren, pair, voorraad):
    """(aandeel van de 10 grootste houders, {rekening: aantal} van die houders). Pools en andere programma's tellen niet mee.
    rekeningen = [(adres, eigenaar, aantal)], eigenaren = {eigenaar: programma dat dat adres beheert}."""
    per = {}
    for adres, wie, n in rekeningen:
        if wie != pair and wie not in BEURS and eigenaren.get(wie, SYSTEEM) == SYSTEEM and n > 0:
            per.setdefault(wie, {})[adres] = n
    groot = sorted(per.values(), key=lambda r: -sum(r.values()))[:10]
    return (sum(sum(r.values()) for r in groot) / voorraad if voorraad else 1.0), [r for r in groot]


class Coinstrategie:
    def __init__(self, bot, fee, gecko=None, pairs=None):
        self.b, self.fee, self.g, self.p, self.reden, self.vast, self.gezien = bot, fee, gecko, pairs, {}, {}, {}

    @property
    def trades(self):
        return self.b.st.setdefault("utrades", [])

    def open(self):
        return [j for j in self.trades if j["status"] in ("wacht", "open")]

    def waarde(self, j):
        if j["status"] == "dicht":
            return j["pnl"]
        if j["status"] != "open":
            return 0.0
        if j.get("half"):
            return j["pnl_half"] + j["inzet"] / 2 * (j["x"] - 1) - 3 * self.fee
        return j["inzet"] * (j["x"] - 1) - 2 * self.fee

    def inzet(self):
        saldo = SALDO + sum(j["pnl"] for j in self.trades if j["status"] == "dicht")
        return round(DEEL * min(SALDO, saldo), 4)

    def koop(self, c, aandeel, houders, nu):
        if len(self.open()) >= MAX_OPEN or any(j["mint"] == c["mint"] for j in self.trades) or self.inzet() < 0.01:
            return None
        self.trades.append({"mint": c["mint"], "maker": "", "opt": "U", "pair": c["pair"], "first": nu, "t_signal": nu, "status": "wacht",
                            "x": None, "peak": None, "inzet": self.inzet(), "mc": round(c["mc"]), "kopers": c["kopers"],
                            "top10": round(aandeel, 3), "houders": houders,
                            "how": f"{c['oud'] / 3600:.0f} uur oud, pool ${c['liq']:,.0f}, {c['kopers']} kopers, top 10 heeft {aandeel:.0%}"})
        self.b.log(f"OPTIE U: {c['mint'][:8]} voldoet aan alles ({self.trades[-1]['how']}), kopen")
        return self.trades[-1]

    def stap(self, j, m, nu, gedumpt=False):
        """m = {"px": SOL per coin, "liq": dollar, "vol": dollar per uur}. Een besluit wordt pas bij de volgende meting afgerekend."""
        if not m or not m["px"]:
            return
        if j["status"] == "wacht":
            if nu - j["t_signal"] > 120 or m["liq"] < MIN_POOL * POOL_WEG:
                j["status"], j["reden"] = "gemist", "te laat of pool kleiner geworden"
                return
            if not self.b.lp_mag(j):
                return
            j.update(status="open", entry=m["px"] * (1 + KOSTEN), liq0=m["liq"], t_in=nu, x=round(1 - 2 * KOSTEN, 3), peak=round(1 - 2 * KOSTEN, 3))
            self.b.log(f"OPTIE U PAPER KOOP {j['mint'][:8]} {j['inzet']} SOL, pool ${m['liq']:,.0f}")
            return
        x = 0.0 if m["liq"] < LEEG else m["px"] * (1 - KOSTEN) / j["entry"]
        j["x"], j["peak"], j["px_t"] = round(x, 3), max(j["peak"], round(x, 3)), round(nu)
        order = j.pop("order", None)
        if m["liq"] < LEEG:
            return self.dicht(j, "pool leeggehaald", nu)
        if order == "helft":
            j["half"], j["pnl_half"], j["t_half"] = round(x, 3), round(j["inzet"] / 2 * (x - 1), 4), round(nu)
            self.b.log(f"OPTIE U {j['mint'][:8]}: helft verkocht op {x:.2f}x na {(nu - j['t_in']) / 60:.0f} min")
            return
        if order:
            return self.dicht(j, order, nu)
        if gedumpt:
            j["order"] = "grote houder verkocht"
        elif m["liq"] < POOL_WEG * j["liq0"]:
            j["order"] = "geld uit de pool gehaald"
        elif x <= STOP:
            j["order"] = "stop-loss op -25%"
        elif j.get("half") and x <= REST_ONDER_TOP * j["peak"]:
            j["order"] = "rest 25% onder de top"
        elif not j.get("half") and x >= HELFT:
            j["order"] = "helft"
        elif nu - j["t_in"] >= STIL_NA and j["peak"] < STIL_X:
            j["order"] = "na 3 uur te weinig gebeurd"
        elif m["vol"] < MIN_VOLUME:
            j["order"] = "handel opgedroogd"

    def dicht(self, j, why, nu):
        j["pnl"] = round(self.waarde(j), 4)
        j["status"], j["reden"], j["t_uit"] = "dicht", why, round(nu)
        self.b.log(f"OPTIE U VERKOOP {j['mint'][:8]} {j['x']}x: {why} ({j['pnl']:+} SOL)")

    def regels(self):
        q = [j for j in self.trades if j["status"] in ("open", "dicht")]
        v = [self.waarde(j) for j in q]
        n = {}
        for r in self.reden.values():
            n[r] = n.get(r, 0) + 1
        return [f"- U (coin 1+ uur op een beurs, koopt na een dip, stop op -25%): {sum(v):+.2f} SOL · {len(q)} trades · "
                f"{sum(1 for j in q if j.get('half'))} haalden 2x · W {sum(1 for a in v if a > 0.01)} / V {sum(1 for a in v if a < -0.01)} · "
                f"{sum(1 for j in q if j['status'] == 'open')} van de {MAX_OPEN} open",
                f"  - U: {len(self.reden)} coins voldoen aan leeftijd, pool en kopers; nog niet gekocht omdat: "
                + (", ".join(f"{r} ({a})" for r, a in sorted(n.items(), key=lambda z: -z[1])) or "nog niets bekeken")]

    # -- netwerk
    def houders(self, mint, pair):
        """(reden om niet te kopen, aandeel, houders)."""
        rpc = self.b.optie_t.rpc
        waarden = lambda adr: (rpc("getMultipleAccounts", [adr, {"encoding": "jsonParsed"}]) or {}).get("value") or []    # noqa: E731
        info = lambda v: (((v or {}).get("data") or {}).get("parsed") or {}).get("info") if isinstance((v or {}).get("data"), dict) else None    # noqa: E731
        if mint not in self.vast:
            i = info((waarden([mint]) or [None])[0])
            if not i:
                return "coin niet gevonden", 1, []
            self.vast[mint] = (mint_veilig(i), float(i["supply"]) / 10 ** i["decimals"])
        fout, voorraad = self.vast[mint]
        if fout:
            return fout, 1, []
        adr = [x["address"] for x in (rpc("getTokenLargestAccounts", [mint]) or {}).get("value") or []]
        rek = [(a, i["owner"], float(i["tokenAmount"]["uiAmount"] or 0)) for a, i in ((a, info(v)) for a, v in zip(adr, waarden(adr))) if i]
        if not rek:
            return "houders onbekend", 1, []
        wie = sorted({r[1] for r in rek})
        beheer = {w: v["owner"] for w, v in zip(wie, waarden(wie)) if v}
        deel, groot = top10(rek, beheer, pair, voorraad)
        return ("top 10 te groot" if deel > MAX_TOP10 else None), deel, groot

    def haal(self, pad):
        """Rustig aan: GeckoTerminal staat maar zo'n 30 verzoeken per minuut toe, en de andere opties gebruiken hem ook."""
        time.sleep(PAUZE)
        try:
            return self.g(pad)
        except Exception as e:
            self.b.log(f"[optie U: {pad[:30]} mislukt: {type(e).__name__}: {e}]")

    def zoek(self, nu):
        """Eén zoekronde: lijsten ophalen, een paar coins volledig nakijken. Geeft de coins die gekocht mogen worden."""
        from .live import SKIP_MINTS
        from .topwallets import NO_MEME
        pools = []
        for pad in LIJSTEN:
            pools += (self.haal(pad) or {}).get("data") or []
        had = {j["mint"] for j in self.trades}
        k = {m: c for m, c in kandidaten(pools, nu).items() if m not in had and m not in SKIP_MINTS and m not in NO_MEME | GEEN_MEME}
        self.reden = {m: self.reden.get(m, "moet nog bekeken worden") for m in k}
        goed = []
        for m in sorted(k, key=lambda m: self.gezien.get(m, 0))[:PER_RONDE]:
            self.gezien[m] = nu
            if self.vast.get(m, (None,))[0]:
                self.reden[m] = self.vast[m][0]
                continue
            d = self.haal(f"/pools/{k[m]['pair']}/ohlcv/minute?aggregate=5&limit=300&currency=token&token=base") or {}
            if not d:
                self.gezien[m] = 0
            r = koersbeeld((((d.get("data") or {}).get("attributes")) or {}).get("ohlcv_list") or [], nu) if d else "koers niet kunnen ophalen, zo opnieuw"
            deel, groot = 1, []
            if not r:
                r, deel, groot = self.houders(m, k[m]["pair"])
            self.reden[m] = r or "voldoet, maar er staan al 3 coins open"
            if not r:
                goed.append((k[m], deel, groot))
        return goed

    def gedumpt(self, j):
        """Heeft een van de 10 grootste houders sinds onze koop minstens de helft weggedaan?"""
        adr = [a for h in j["houders"] for a in h]
        v = (self.b.optie_t.rpc("getMultipleAccounts", [adr, {"encoding": "jsonParsed"}]) or {}).get("value") if adr else None
        if not v or len(v) != len(adr):
            return False
        nu = dict(zip(adr, (self.b.optie_t.saldo(x) for x in v)))
        return any(sum(nu[a] for a in h) <= DUMP * sum(h.values()) for h in j["houders"])

    def meting(self, js):
        """{paar: koers, pool en volume} van DexScreener."""
        out = {}
        for p in self.p(sorted({j["pair"] for j in js})):
            try:
                out[p["pairAddress"]] = {"px": float(p["priceNative"]), "liq": float((p.get("liquidity") or {}).get("usd") or 0),
                                         "vol": float((p.get("volume") or {}).get("h1") or 0)}
            except (KeyError, TypeError, ValueError):
                pass
        return out

    async def zoeken(self):
        await asyncio.sleep(60)
        while True:
            try:
                if len(self.open()) < MAX_OPEN:
                    for c, deel, groot in await asyncio.to_thread(self.zoek, self.b.clock()):
                        self.koop(c, deel, groot, self.b.clock())
            except Exception as e:
                self.b.log(f"FOUT in optie U zoeken (gaat door): {type(e).__name__}: {e}")
            await asyncio.sleep(20)

    async def volgen(self):
        ronde = 0
        while True:
            await asyncio.sleep(5)
            js = self.open()
            if not js:
                continue
            ronde += 1
            try:
                m = await asyncio.to_thread(self.meting, js)
                for j in js:
                    dump = ronde % 4 == 0 and j["status"] == "open" and await asyncio.to_thread(self.gedumpt, j)
                    self.stap(j, m.get(j["pair"]), self.b.clock(), dump)
            except Exception as e:
                self.b.log(f"FOUT in optie U (gaat door): {type(e).__name__}: {e}")
