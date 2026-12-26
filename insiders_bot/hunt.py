"""Jacht op de 5-minuten-trend (idee van Rus, 20-12): de live-bot kijkt zelf mee.

Elke paar minuten:
1. Haal de coins op die nu in de 5-minuten-trend staan (GeckoTerminal trending 5m, de gratis
   tegenhanger van DexScreener 5M-trending; DexScreener heeft daar geen openbare API voor).
2. Voor elke NIEUWE trend-coin: de eerste kopers (bundel = eerste 2 seconden) en hun financiers (2 lagen).
3. Zit er een financier in die we al volgen = TREND-TREFFER (bewijs dat die groep echt runs maakt).
4. Een financier die de bundel betaalde in 2 of meer trend-coins = nieuwe groep: automatisch volgen
   (data/hunt_makers.txt, alleen op de server, staat niet in git).

Credits worden begrensd met MAX_COINS_PER_HOUR.
"""
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

from .groups import KNOWN_EXCHANGES, bundle_of

GT = "https://api.geckoterminal.com/api/v2/networks/solana"

MAX_COINS_PER_HOUR = 30     # 20-12 10:00: zonder limiet ging het hele maandtegoed in ~1 uur op (Helius 429)
MAX_BUNDLE_LOOKUP = 12      # de 12 grootste bundel-kopers nasporen
PARALLEL = 6                # wallets tegelijk nasporen; het tempo zelf zit in sources.THROTTLE
GELD_WALLETS = 8            # geldspoor: de 8 grootste bundel-kopers
GELD_AFTER = 30 * 60        # geldspoor: 30 min na de trend kijken waar de bundelaars hun SOL heen stuurden
GELD_UNTIL = 6 * 3600
MIN_TREND_COINS = 2         # financier in 2+ trend-coins = groep
MIN_KOPER_COINS = 3         # zelfde vroege koper (bundel-wallet) in 3+ trend-coins = zelf volgen (zoals EBiqxz)


class Hunter:
    def __init__(self, helius, gecko=None, data_dir="data", log=print, clock=time.time):
        if gecko is None:
            from .sources import _get
            gecko = lambda path: _get(GT + path)    # noqa: E731
        self.h, self.g, self.data_dir, self.log, self.clock = helius, gecko, data_dir, log, clock
        self.path = f"{data_dir}/hunt_state.json"
        self.makers_path = f"{data_dir}/hunt_makers.txt"
        st = json.load(open(self.path)) if os.path.exists(self.path) else {}
        for k, v in (("seen", {}), ("funding", {}), ("funders", {}), ("hits", []), ("added", []), ("done", []),
                     ("bundles", {}), ("geld_done", []), ("dests", {}), ("geld_added", []), ("koper_added", [])):
            st.setdefault(k, v)
        self.st = st

    def save(self):
        with open(self.path, "w") as f:
            f.write(json.dumps(self.st))

    def trending(self):
        out = []
        for page in (1, 2, 3):
            try:
                data = self.g(f"/trending_pools?duration=5m&page={page}") or {}
            except Exception as e:
                self.log(f"[jacht: trend ophalen mislukt: {e}]")
                break
            for pool in data.get("data", []):
                tid = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
                if tid.startswith("solana_"):
                    out.append(tid[len("solana_"):])
            time.sleep(3)
        return list(dict.fromkeys(out))

    def funder(self, w):
        f = self.st["funding"]
        if w in f:
            return f[w]
        try:
            self.h.funder_why = ""
            r = self.h.funder(w)
            if not r and getattr(self.h, "funder_why", "").startswith("meer dan"):
                r = "BOT"
        except Exception as e:
            self.log(f"[jacht: financier {w[:6]}: {e}]")
            r = None
        f[w] = r
        return r

    def cap(self):
        try:
            return int(json.load(open(f"{self.data_dir}/live_config.json")).get("jacht_coins_per_uur", MAX_COINS_PER_HOUR))
        except Exception:
            return MAX_COINS_PER_HOUR

    def coins_last_hour(self):
        now = self.clock()
        self.st["done"] = [t for t in self.st["done"] if now - t < 3600]
        return len(self.st["done"])

    def check_coin(self, mint, makers):
        """Geeft (bekende financiers, nieuwe groepen) voor één trend-coin."""
        swaps = [asdict(s) if not isinstance(s, dict) else s for s in self.h.earliest_swaps(mint, n=100)]
        size = {}
        for x in swaps:
            if x["side"] == "buy":
                size[x["wallet"]] = size.get(x["wallet"], 0) + x["sol_amount"]
        bundle = sorted(bundle_of(swaps), key=lambda w: -size.get(w, 0))[:MAX_BUNDLE_LOOKUP]
        known, new = set(), []

        def betalers(w):
            chain, a = [], w
            for _ in range(2):
                a = self.funder(a)
                if not a or a == "BOT" or a in KNOWN_EXCHANGES:
                    break
                chain.append(a)
            return chain
        with ThreadPoolExecutor(PARALLEL) as ex:
            ketens = list(ex.map(betalers, bundle))
        for w, chain in zip(bundle, ketens):
            for a in [w] + chain:
                if a in makers:
                    known.add(a)
            for a in chain:
                ms = self.st["funders"].setdefault(a, [])
                if mint not in ms:
                    ms.append(mint)
                if len(ms) >= MIN_TREND_COINS and a not in makers and a not in self.st["added"]:
                    self.st["added"].append(a)
                    new.append(a)
        return bundle, known, new

    def step(self, makers):
        """Eén ronde. Geeft het aantal nieuw gevolgde financiers (dan moet de bot zijn lijst herladen)."""
        added = 0
        for mint in self.trending():
            if mint in self.st["seen"]:
                continue
            if self.coins_last_hour() >= self.cap():
                break
            self.st["seen"][mint] = int(self.clock())
            self.st["done"].append(self.clock())
            try:
                bundle, known, new = self.check_coin(mint, makers)
            except Exception as e:
                self.log(f"[jacht: {mint[:8]} mislukt: {e}]")
                continue
            self.st["bundles"][mint] = {"t": int(self.clock()), "w": bundle}
            if known:
                self.st["hits"].append({"t": int(self.clock()), "mint": mint, "via": sorted(known)})
                self.log(f"TREND-TREFFER {mint[:8]}: bundel via gevolgde {', '.join(k[:6] for k in known)}")
            else:
                self.log(f"jacht: trend-coin {mint[:8]} bekeken, {len(bundle)} bundel-wallets, geen bekende groep")
            if new:
                with open(self.makers_path, "a") as f:
                    for a in new:
                        f.write(f"{a}  # trend: betaalde bundels in {len(self.st['funders'][a])} trend-coins (jacht)\n")
                self.log(f"NIEUWE TREND-GROEP: {', '.join(a[:6] for a in new)} (bundels in 2+ trend-coins), nu gevolgd")
                added += len(new)
            self.save()
        added += self.money_trail(makers)
        added += self.recurring_buyers(makers)
        self.save()
        return added

    @staticmethod
    def _vanity(w):
        """Adressen als haqq...qqqq / nnn... / AAAAA... zijn bijna altijd handelsbots."""
        import re as _re
        return bool(_re.search(r"(.)\1{2,}", w[:6] + "|" + w[-6:]))

    def recurring_buyers(self, makers):
        """Wallets die zelf in de bundel van 3+ trend-coins zaten: die kopen steeds vroeg in coins die gaan lopen."""
        cnt = {}
        for v in self.st["bundles"].values():
            for w in set(v.get("w", [])):
                cnt[w] = cnt.get(w, 0) + 1
        new = [w for w, n in cnt.items() if n >= MIN_KOPER_COINS and w not in makers and not self._vanity(w)
               and w not in self.st["koper_added"] and w not in self.st["added"] and w not in self.st["geld_added"]]
        if new:
            with open(self.makers_path, "a") as f:
                for w in new:
                    self.st["koper_added"].append(w)
                    f.write(f"{w}  # trend: vroege koper in {cnt[w]} trend-coins (jacht)\n")
            self.log(f"NIEUWE VROEGE KOPERS: {', '.join(w[:6] for w in new)} (in de bundel van 3+ trend-coins), nu gevolgd")
        return len(new)

    def outflows_cheap(self, w):
        """SOL die deze wallet naar andere adressen stuurde: gewone RPC (~1 credit per tx) i.p.v. de dure
        enhanced API (100 credits per verzoek)."""
        out = {}
        sigs = self.h._rpc("getSignaturesForAddress", [w, {"limit": 15}]) or []
        for x in sigs:
            if x.get("err"):
                continue
            tx = self.h._rpc("getTransaction", [x["signature"], {"encoding": "jsonParsed",
                                                                  "maxSupportedTransactionVersion": 1}])
            if not tx:
                continue
            meta = tx.get("meta") or {}
            if meta.get("preTokenBalances") or meta.get("postTokenBalances"):
                continue        # swap of tokenoverboeking: geen pure SOL-overboeking
            ixs = list(tx["transaction"]["message"]["instructions"])
            for ix in ixs:
                pr = ix.get("parsed") if isinstance(ix, dict) else None
                if isinstance(pr, dict) and pr.get("type") == "transfer" and (pr.get("info") or {}).get("source") == w:
                    lam = (pr["info"].get("lamports") or 0) / 1e9
                    d = pr["info"].get("destination")
                    if d and d != w and lam >= 0.1:
                        out[d] = out.get(d, 0) + lam
        return out

    def money_trail(self, makers):
        """Geld volgen: waar sturen de bundel-wallets van trend-coins hun SOL heen? Een adres dat geld krijgt
        van bundelaars uit 2+ trend-coins = verzamel-wallet van een groep (zoals F5EhA1): volgen."""
        now, added = self.clock(), 0
        for mint, b in list(self.st["bundles"].items()):
            age = now - b["t"]
            if mint in self.st["geld_done"] or age < GELD_AFTER:
                continue
            self.st["geld_done"].append(mint)
            if age > GELD_UNTIL:
                continue
            dests = set()

            def uit(w):
                try:
                    return self.outflows_cheap(w)
                except Exception as e:
                    self.log(f"[geldspoor {w[:6]}: {e}]")
                    return {}
            with ThreadPoolExecutor(PARALLEL) as ex:
                stromen = list(ex.map(uit, b["w"][:GELD_WALLETS]))
            for sol in stromen:
                dests |= {d for d, amt in sol.items() if d not in KNOWN_EXCHANGES and d not in b["w"]}
            new = []
            for d in dests:
                ms = self.st["dests"].setdefault(d, [])
                if mint not in ms:
                    ms.append(mint)
                if len(ms) >= MIN_TREND_COINS and d not in makers and d not in self.st["geld_added"] \
                        and d not in self.st["added"]:
                    self.st["geld_added"].append(d)
                    new.append(d)
            self.log(f"geldspoor {mint[:8]}: bundelaars stuurden SOL naar {len(dests)} adressen")
            if new:
                with open(self.makers_path, "a") as f:
                    for d in new:
                        f.write(f"{d}  # trend: verzamel-wallet, kreeg geld van bundelaars uit "
                                f"{len(self.st['dests'][d])} trend-coins (geldspoor)\n")
                self.log(f"NIEUWE VERZAMEL-WALLET: {', '.join(d[:6] for d in new)} (geld uit 2+ trend-coins), nu gevolgd")
                added += len(new)
            self.save()
        return added

    def report_lines(self):
        n = len(self.st["seen"])
        hits = self.st["hits"]
        L = [f"**Jacht op 5m-trend** (elke 2 min, max {self.cap()} nieuwe trend-coins per uur): {n} trend-coins bekeken · "
             f"{len(hits)} met een groep die we al volgen · {len(self.st['added'])} nieuwe financiers gevolgd · "
             f"geldspoor: {len(self.st['geld_done'])} coins nagegaan, {len(self.st['geld_added'])} verzamel-wallets gevolgd · "
             f"{len(self.st.get('koper_added', []))} vroege kopers gevolgd (in de bundel van 3+ trend-coins)"]
        L += [f"- treffer {h['mint'][:8]} via {', '.join(v[:6] for v in h['via'])} "
              f"({time.strftime('%H:%M', time.gmtime(h['t']))} UTC)" for h in hits[-8:]]
        L += [f"- nieuw gevolgd {a[:6]} (bundels in {len(self.st['funders'].get(a, []))} trend-coins)"
              for a in self.st["added"][-8:]]
        L += [f"- verzamel-wallet {d[:6]} (geld uit {len(self.st['dests'].get(d, []))} trend-coins)"
              for d in self.st["geld_added"][-8:]]
        L += [f"- vroege koper {w[:6]}" for w in self.st.get("koper_added", [])[-8:]]
        return L + [""]
