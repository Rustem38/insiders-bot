"""Onderzoek (25-12, Rus): coins vinden die 100x deden sinds hun launch, en de wallets die er vroeg in zaten.

Alleen lezen, niets kopen. Kan in stukken: wat al bekeken is staat in data/honderd.json.gz (`python insiders.py honderd`).
1. Kandidaten: alle trend-coins die de server ooit zag, plus de trend- en volumelijsten van nu (GeckoTerminal).
2. Van elke coin die van de bonding curve af is: hoogste koers (slotkoers per kwartier) gedeeld door de launchprijs.
3. Bij 100x of meer: maker, iedereen die op 1/100 van de top of lager kocht, en wie hen betaalde.
"""
import gzip
import json
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from .groups import KNOWN_EXCHANGES, is_service
from .hunt import GT
from .sources import _get
from .top10 import MAX_AGE, Top10

X = 100
PUMP_START = 2.8e-8         # SOL per token bij de launch op pump.fun
CURVE = ("pumpfun", "launchlab", "moonit")     # nog op de bonding curve: kan nooit 100x zijn (die loopt vol rond 15x)
VROEG = 1000                # eerste transacties per coin
MIN_VOLUME = 500            # dollar in het topkwartier: zonder echte handel is een koers niets waard (zelfde grens als een lege pool)
MIN_KOPERS = 10             # verloop: minder vroege kopers of een onmogelijke x = nepkoers
MAX_X = 20000
MAX_WIE = 60                # wallets per coin, de grootste eerst
ECHTE_KOOP = 0.05           # SOL: launchprijs alleen uit echte kopen, stofjes geven onzinprijzen


def _dex(mints):
    url = "https://api.dexscreener.com/tokens/v1/solana/" + ",".join(mints)
    r = urllib.request.Request(url, headers={"User-Agent": "insiders-bot/0.1"})
    return json.loads(urllib.request.urlopen(r, timeout=20).read()) or []


def beste_pool(pairs):
    """{mint: (pool, prijs in dollar, launchtijd)} van de drukste pool buiten de bonding curve."""
    out = {}
    for p in pairs:
        m = (p.get("baseToken") or {}).get("address")
        if not m or p.get("dexId") in CURVE or not p.get("pairAddress"):
            continue
        rang = (float((p.get("volume") or {}).get("h24") or 0), float((p.get("liquidity") or {}).get("usd") or 0))
        if m not in out or rang > out[m][0]:
            out[m] = (rang, p["pairAddress"], float(p.get("priceUsd") or 0), (p.get("pairCreatedAt") or 0) / 1000)
    return {m: v[1:] for m, v in out.items()}


def top_van(candles):
    """Hoogste slotkoers waarbij echt gehandeld werd: (moment, prijs). Een losse uitschieter binnen een kwartier telt niet."""
    c = [(k[4], k[0]) for k in candles if len(k) > 5 and k[5] >= MIN_VOLUME and k[4]]
    if not c:
        return None
    p, t = max(c)
    return t, p


def launchprijs(mint, swaps):
    """SOL per token bij de start: vast op pump.fun, anders de middelste van de eerste echte kopen."""
    if mint.endswith("pump"):
        return PUMP_START
    p = sorted([s.sol_amount / s.token_amount for s in swaps if s.token_amount > 0 and s.sol_amount >= ECHTE_KOOP][:5])
    return p[len(p) // 2] if p else None


def vroege_kopers(swaps, grens):
    """{wallet: [sec na launch, SOL in, tokens in, SOL uit, tokens uit]} van wie op of onder 'grens' (SOL per token) kocht."""
    sw = sorted((s for s in swaps if s.token_amount > 0 and s.sol_amount > 0), key=lambda s: s.timestamp)
    out = {}
    for s in sw:
        w = out.get(s.wallet)
        if s.side == "buy" and s.sol_amount / s.token_amount <= grens:
            w = out.setdefault(s.wallet, [s.timestamp - sw[0].timestamp, 0.0, 0.0, 0.0, 0.0])
            w[1] += s.sol_amount
            w[2] += s.token_amount
        elif s.side == "sell" and w:
            w[3] += s.sol_amount
            w[4] += s.token_amount
    return out


class Honderd:
    def __init__(self, helius, data_dir="data", budget=20 * 60):
        self.h, self.dir, self.path = helius, data_dir, f"{data_dir}/honderd.json.gz"
        self.eind = time.time() + budget
        st = json.load(gzip.open(self.path)) if os.path.exists(self.path) else {}
        for k in ("bekeken", "coins", "dienst"):
            st.setdefault(k, {})
        self.st = st

    def save(self):
        self.st["t"] = int(time.time())
        with gzip.open(self.path, "wt") as f:
            json.dump(self.st, f)

    def kandidaten(self):
        srv = json.load(gzip.open(f"{self.dir}/server/data.json.gz"))
        self.sol = srv["sol_usd"]
        out = dict.fromkeys(srv["top10"]["coins"])
        for lijst in ("trending_pools?duration=24h", "trending_pools?duration=6h", "pools?sort=h24_volume_usd_desc"):
            for page in range(1, 6):
                try:
                    data = (_get(f"{GT}/{lijst}&page={page}") or {}).get("data", [])
                except Exception as e:
                    print(f"[{lijst} {page}: {e}]")
                    break
                for p in data:
                    tid = (((p.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
                    if tid.startswith("solana_"):
                        out[tid[7:]] = None
                time.sleep(2.1)
        out.update(dict.fromkeys(sorted(srv["hunt"]["seen"], key=lambda m: -srv["hunt"]["seen"][m])))
        return [m for m in out if m not in self.st["bekeken"]]

    def meet(self, mint, pool):
        """(topmoment, topprijs in SOL) of None als er geen koersgrafiek is. In dollars, want niet elke pool rekent in SOL."""
        d = _get(f"{GT}/pools/{pool}/ohlcv/minute?aggregate=15&limit=1000&currency=usd&token={mint}")
        top = top_van(((d.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or [])
        return top and (top[0], top[1] / self.sol)

    def achter(self, mint, top_px):
        swaps = self.h.earliest_swaps(mint, n=VROEG)
        if not swaps or time.time() - swaps[0].timestamp > MAX_AGE:      # gevestigde munten en aandelen-tokens: geen launch
            return None
        start = launchprijs(mint, swaps)
        if not start or top_px / start < X:
            return None
        k = vroege_kopers(swaps, top_px / X)
        maker = Top10.maker(self, mint)
        soort = {}
        with ThreadPoolExecutor(6) as ex:
            wie = [w for w in dict.fromkeys([maker, *k]) if w and w not in KNOWN_EXCHANGES]
            for w, dienst in zip(wie, ex.map(lambda w: is_service(self.h, w, self.st["dienst"]), wie)):
                soort[w] = dienst

            def betaler(w):
                try:
                    return self.h.funder(w)
                except Exception:
                    return None
            rust = [w for w in wie if not soort[w]]
            fin = dict(zip(rust, ex.map(betaler, rust)))
        return {"x": round(top_px / start), "start": start, "launch": swaps[0].timestamp, "maker": maker, "kopers": k,
                "drukke_bots": [w for w in wie if soort[w]], "betaler": fin}

    def handel(self, wallet, mint, born):
        """Alle kopen en verkopen van deze wallet in deze coin: [sec na launch, "b"/"s", SOL, tokens]."""
        r = self.h._rpc("getTransactionsForAddress", [wallet, {"transactionDetails": "signatures", "sortOrder": "asc", "limit": 1000,
                                                               "filters": {"status": "succeeded", "blockTime": {"gte": int(born)}}}])
        if r is None:
            raise RuntimeError("geen antwoord")
        sw = self.h.parse_signatures([x["signature"] for x in r.get("data", [])], focus=mint)
        return [[s.timestamp - born, "b" if s.side == "buy" else "s", round(s.sol_amount, 4), s.token_amount]
                for s in sorted(sw, key=lambda s: s.timestamp) if s.wallet == wallet and s.mint == mint]

    def verloop(self):
        """Wat deden de maker en de vroege kopers die nog niets verkocht hadden daarna? Alleen coins met echte handel."""
        for m, c in self.st["coins"].items():
            if "verloop" in c or len(c["kopers"]) < MIN_KOPERS or c["x"] > MAX_X:
                continue
            if time.time() > self.eind:
                return
            wie = [w for w, v in sorted(c["kopers"].items(), key=lambda kv: -kv[1][1])
                   if v[4] < v[2] / 2 and v[1] >= ECHTE_KOOP and w not in c["drukke_bots"]][:MAX_WIE]
            wie = list(dict.fromkeys([c["maker"], *wie]))

            def een(w):
                try:
                    return self.handel(w, m, c["launch"])
                except Exception:
                    return None
            with ThreadPoolExecutor(6) as ex:
                c["verloop"] = {w: h for w, h in zip(wie, ex.map(een, wie)) if w and h is not None}
            print(f"verloop {m[:6]}: {len(c['verloop'])} van {len(wie)} wallets")

    def run(self):
        self.verloop()
        todo = self.kandidaten()
        print(f"{len(todo)} kandidaten, SOL ${self.sol:.0f}")
        pools = {}
        for i in range(0, len(todo), 30):
            try:
                pools.update(beste_pool(_dex(todo[i:i + 30])))
            except Exception as e:
                print(f"[DexScreener: {e}]")
                todo[i:i + 30] = [None] * len(todo[i:i + 30])     # niet als bekeken noteren
            time.sleep(0.25)
        for m in todo:
            if m and m not in pools:
                self.st["bekeken"][m] = 0
        oud = [m for m in pools if pools[m][2] and time.time() - pools[m][2] > MAX_AGE]
        self.st["bekeken"].update(dict.fromkeys(oud, 0))
        # pump.fun-coins eerst (vaste launchprijs), daarbinnen de hoogste prijs eerst
        rij = sorted((m for m in todo if m in pools and m not in self.st["bekeken"]), key=lambda m: (not m.endswith("pump"), -pools[m][1]))
        print(f"{len(rij)} coins van de curve af")
        n = 0
        for m in rij:
            if time.time() > self.eind:
                break
            try:
                top = self.meet(m, pools[m][0])
                time.sleep(2.1)
                if not top:
                    self.st["bekeken"][m] = 0
                    continue
                n += 1
                self.st["bekeken"][m] = round(top[1] / PUMP_START, 1)
                if m.endswith("pump") and top[1] / PUMP_START < X:
                    continue
                if not m.endswith("pump") and top[1] * 1e9 < 2000:       # onder 2.000 SOL marktwaarde is geen 100x sinds een launch
                    continue
                c = self.achter(m, top[1])
                if c:
                    self.st["coins"][m] = {**c, "top": top[0], "top_px": top[1]}
                    print(m[:6], c["x"], len(c["kopers"]))
            except Exception as e:
                print(f"[{m[:8]}: {type(e).__name__} {str(e)[:90]}]".replace(self.h.key, "***"))
        self.save()
        print(f"{n} gemeten, {len(self.st['coins'])} coins met {X}x, nog {sum(m not in self.st['bekeken'] for m in rij)} te doen")
