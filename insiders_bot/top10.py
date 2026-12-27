"""Optie P (idee van Rus, 24-12): de groepen achter de top 10 van de 24-uurs-trend.

1. Elke paar minuten de top 10 ophalen (GeckoTerminal trending 24h; DexScreener heeft er geen openbare API voor).
   Ook een coin die maar even op plek 10 staat telt mee.
2. Van elke nieuwe coin vastleggen: de maker, de bundel, wie hen betaalde en waar hun SOL heen ging.
3. Die wallets volgen. Bij hun volgende launch zo vroeg mogelijk meekopen (testgeld, eigen lijst st["ptrades"]).
4. In elke 8 trades op rij moeten er minstens 2 lukken (zelf in de top 10 of 2x), anders gaat de bron eraf. Hij blijft
   onthouden en komt nooit terug.
"""
import json
import os
import time
from dataclasses import asdict

from .groups import KNOWN_EXCHANGES, bundle_of, is_service

TOP = 10
MAX_AGE = 30 * 86400        # coins ouder dan 30 dagen zijn gevestigde tokens, geen launch
MAX_BRONNEN = 400           # grens voor het aantal abonnementen op de websocket
GOED_X = 2.0                  # gelukt = 2x, net als bij de andere opties (met 10x vielen ook winnende bronnen stil)
PROEF, TREFFERS = 8, 2      # in elke 8 trades op rij minstens 2 treffers


class Top10:
    def __init__(self, helius, gecko=None, data_dir="data", log=print, clock=time.time):
        if gecko is None:
            from .hunt import GT
            from .sources import _get
            gecko = lambda path: _get(GT + path)    # noqa: E731
        self.h, self.g, self.log, self.clock = helius, gecko, log, clock
        self.path = f"{data_dir}/top10_state.json"
        st = json.load(open(self.path)) if os.path.exists(self.path) else {}
        for k in ("coins", "bron", "uit", "dienst"):
            st.setdefault(k, {})
        self.st = st

    def save(self):
        with open(self.path + ".tmp", "w") as f:
            json.dump(self.st, f)
        os.replace(self.path + ".tmp", self.path)

    def top(self):
        """De eerste 10 verschillende coins van de 24-uurs-trend: [(mint, naam, marktwaarde, leeftijd in s)]."""
        out = {}
        for pool in (self.g("/trending_pools?duration=24h&page=1") or {}).get("data", []):
            tid = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
            a = pool.get("attributes") or {}
            if not tid.startswith("solana_") or tid[7:] in out:
                continue
            try:
                import calendar
                made = calendar.timegm(time.strptime(a["pool_created_at"], "%Y-%m-%dT%H:%M:%SZ"))
            except (KeyError, TypeError, ValueError):
                made = self.clock()
            out[tid[7:]] = (tid[7:], a.get("name", ""), float(a.get("market_cap_usd") or a.get("fdv_usd") or 0),
                            self.clock() - made)
            if len(out) == TOP:
                break
        return list(out.values())

    def _bruikbaar(self, a):
        return bool(a) and a != "BOT" and a not in KNOWN_EXCHANGES and a not in self.st["uit"] \
            and not is_service(self.h, a, self.st["dienst"])

    def maker(self, mint):
        sigs = self.h.oldest_signatures(mint, 1)
        tx = self.h._rpc("getTransaction", [sigs[0], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}]) \
            if sigs else None
        if not tx:
            return None
        k = tx["transaction"]["message"]["accountKeys"][0]
        return k["pubkey"] if isinstance(k, dict) else k

    def onderzoek(self, mint, uitstroom):
        """{adres: soort} van iedereen achter deze coin. Beurzen, diensten en afgevallen bronnen doen niet mee."""
        dev = self.maker(mint)
        swaps = [asdict(s) if not isinstance(s, dict) else s for s in self.h.earliest_swaps(mint, n=300)]
        bundel = bundle_of(swaps, limit=len(swaps) or None)      # de hele bundel (Rus 24-12: zoveel mogelijk)
        found = {}
        if self._bruikbaar(dev):
            found[dev] = "maker"
        for w in bundel:
            if w not in found and self._bruikbaar(w):
                found[w] = "bundel"
        for w in list(found):
            a = w
            for _ in range(2):                          # wie betaalde deze wallet, en wie betaalde die weer
                a = self.h.funder(a)
                if a in found or not self._bruikbaar(a):
                    break
                found[a] = "betaler"
        geld = {}
        for w in [w for w, s in found.items() if s in ("maker", "bundel")]:
            for d in uitstroom(w):
                geld.setdefault(d, set()).add(w)
        for d, van in geld.items():                     # winst van de maker, of van 2+ bundelaars naar één adres
            if d not in found and (dev in van or len(van) >= 2) and self._bruikbaar(d):
                found[d] = "geld"
        return found

    def step(self, uitstroom):
        """Eén ronde. Geeft het aantal nieuwe bronnen."""
        nieuw = 0
        for plek, (mint, naam, mc, age) in enumerate(self.top(), 1):
            c = self.st["coins"].get(mint)
            if c:
                c["hoogste"] = min(c["hoogste"], plek)
                c["mc_top"] = max(c["mc_top"], round(mc))
                if c["wie"] and not c.get("heel"):       # eerder maar 8 bundel-wallets bekeken: opnieuw, nu allemaal
                    c.update(klaar=False, pogingen=0, heel=True)
                if c["klaar"] or c["pogingen"] >= 3:
                    continue
            else:
                c = self.st["coins"][mint] = {"t": int(self.clock()), "naam": naam, "hoogste": plek, "mc_top": round(mc),
                                              "klaar": age > MAX_AGE, "pogingen": 0, "wie": {}, "heel": True}
                if c["klaar"]:
                    self.log(f"TOP 10: {naam} is ouder dan 30 dagen, overgeslagen")
                    continue
            c["pogingen"] += 1
            try:
                c["wie"] = self.onderzoek(mint, uitstroom)
                c["klaar"] = True
            except Exception as e:
                self.log(f"[top 10 {mint[:8]} mislukt: {type(e).__name__}: {e}]")
                continue
            for a, soort in c["wie"].items():
                b = self.st["bron"].get(a)
                if b is None:
                    b = self.st["bron"][a] = {"soort": soort, "coins": [], "t": int(self.clock())}
                    nieuw += 1
                if mint not in b["coins"]:
                    b["coins"].append(mint)
            self.log(f"TOP 10: {naam} (plek {plek}, ${mc:,.0f}): {len(c['wie'])} wallets erachter, nu gevolgd")
        # te veel abonnementen: de oudste bron met maar één top 10-coin gaat er als eerste af
        for a in sorted(self.st["bron"], key=lambda a: (len(self.st["bron"][a]["coins"]), self.st["bron"][a]["t"])
                        )[:max(0, len(self.st["bron"]) - MAX_BRONNEN)]:
            del self.st["bron"][a]
        self.save()
        return nieuw

    # -- 1 van de 8
    def gelukt(self, j):
        c = self.st["coins"].get(j["mint"])
        return (j.get("peak") or 0) >= GOED_X or bool(c and c["t"] > j["t_signal"])

    @staticmethod
    def per_bron(trades):
        """{bron: zijn trades}. Voor wie alle bronnen langsgaat: 250 keer alle trades doorzoeken kostte op de server
        ~4 seconden waarin de bot niets anders kon (27-12)."""
        r = {}
        for j in trades:
            r.setdefault(j["maker"], []).append(j)
        return r

    def laatste(self, bron, trades):
        ts = [j for j in trades if j["maker"] == bron and j["status"] in ("wacht", "open", "dicht")]
        return sorted(ts, key=lambda j: j["t_signal"])[-PROEF:]

    def mag_kopen(self, bron, trades, waarde=None):
        """Rus 26-12 15:30: in elke 8 trades op rij moet 2 keer een 2x zitten. Bij 7 missers kan dat niet meer.
        Eerdere treffers geven geen extra trades. Rus 15:33: een wallet die zelf in de plus staat blijft (waarde = winst per trade)."""
        if waarde and sum(waarde(j) for j in trades if j["maker"] == bron and j["status"] in ("open", "dicht")) > 0:
            return True
        return sum(not self.gelukt(j) for j in self.laatste(bron, trades)) <= PROEF - TREFFERS

    def opruimen(self, trades, waarde=None):
        """Bronnen met minder dan 2 treffers in hun laatste 8 trades: eraf en onthouden. Open trades die nog kunnen stijgen wachten we af."""
        weg, per = [], self.per_bron(trades)
        for a in list(self.st["bron"]):
            trades = per.get(a, [])
            if self.mag_kopen(a, trades, waarde) or any(j["status"] != "dicht" and (j.get("x") is None or j["x"] > 0.1)
                                                for j in self.laatste(a, trades)):
                continue
            ts = [j for j in trades if j["maker"] == a and j["status"] in ("wacht", "open", "dicht")]
            self.st["uit"][a] = f"{sum(self.gelukt(j) for j in ts)} van {len(ts)} gelukt"
            del self.st["bron"][a]
            weg.append(a)
            self.log(f"TOP 10: bron {a[:6]} eraf ({self.st['uit'][a]}), wordt onthouden")
        if weg:
            self.save()
        return weg
