import base64
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from insiders_bot import live as _live, replay, scoring
from insiders_bot.models import Swap
from insiders_bot.paper import Settings

DAY = 86400
WEG = _live.Live.WEG
_live.Live.WEG = frozenset()           # de oude opties blijven getest; TestWeg test het weghalen
_live.Live.lp_plicht = False       # de LP-regel heeft eigen tests (TestLP); de rest test de andere regels


def sw(w, m, side, sol, t, tok=1000.0, sig=None):
    return Swap(sig or f"{w}{m}{side}{t}", w, m, side, tok, sol, t)


class StrictRule(unittest.TestCase):
    def test_all_3x_ok(self):
        h = [sw("W", "A", "buy", 1, 0), sw("W", "A", "sell", 4, 100),
             sw("W", "B", "buy", 1, 0), sw("W", "B", "sell", 3, 100)]
        ok, r = scoring.strict_check(h, now=10 * DAY)
        self.assertTrue(ok)
        self.assertEqual(r["winst"], 2)

    def test_one_trade_under_3x_rejects(self):
        h = [sw("W", "A", "buy", 1, 0), sw("W", "A", "sell", 10, 100),
             sw("W", "B", "buy", 1, 0), sw("W", "B", "sell", 10, 100),
             sw("W", "C", "buy", 1, 0), sw("W", "C", "sell", 2.5, 100)]  # 2,5x = te weinig
        ok, r = scoring.strict_check(h, now=10 * DAY, min_mult=3)
        self.assertFalse(ok)
        self.assertEqual(r["fout_token"], "C")

    def test_held_over_7_days_counts_as_loss(self):
        h = [sw("W", "A", "buy", 1, 0), sw("W", "A", "sell", 5, 100),
             sw("W", "B", "buy", 1, 0), sw("W", "B", "sell", 5, 100),
             sw("W", "C", "buy", 1, 0)]
        self.assertFalse(scoring.strict_check(h, now=8 * DAY)[0])
        ok, r = scoring.strict_check(h, now=2 * DAY)   # jonger dan 7 dagen: nog open
        self.assertTrue(ok)
        self.assertEqual(r["open"], 1)

    def test_volume_bot_rejected(self):
        h = []
        for m in ("A", "B"):
            for i in range(12):
                h += [sw("W", m, "buy", 1, i * 10), sw("W", m, "sell", 1.0, i * 10 + 5)]
        ok, r = scoring.strict_check(h, now=1000)
        self.assertTrue(r["volume_bot"])
        self.assertFalse(ok)

    def test_entry_under_10k_mcap(self):
        # tok=1000; prijs = sol/1000; factor 1e7 -> mcap = sol*1e4
        data = [sw("Cheap", "A", "buy", 0.5, 1), sw("Mid", "A", "buy", 2, 2), sw("Pricey", "A", "buy", 4, 3)]
        early = scoring.analyse_token(data, mcap_factor=1e7)
        self.assertIn("Cheap", early)        # $5.000
        self.assertIn("Mid", early)          # $20.000 telt nog mee
        self.assertNotIn("Pricey", early)    # $40.000 niet
        self.assertEqual(early["Cheap"]["entry_mcap"], 5000)

    def test_co_buy_groups(self):
        data = {m: [sw("Known", m, "buy", 1, 100), sw("Hidden", m, "buy", 1, 101), sw("Other", m, "buy", 1, 300)]
                for m in ("A", "B")}
        groups = scoring.co_buy_groups(data)
        self.assertEqual(groups, [(["Hidden", "Known"], 2)])

    def test_peak_counts_as_win(self):
        # verkocht zelf op 1,5x, maar de coin haalde daarna 5x vanaf zijn instap
        h = [sw("W", "A", "buy", 1, 0), sw("W", "A", "sell", 1.5, 100),
             sw("W", "B", "buy", 1, 0), sw("W", "B", "sell", 4, 100)]
        ok, r = scoring.strict_check(h, now=10 * DAY, peak_fn=lambda m, ts: 5.0)
        self.assertTrue(ok)
        ok, r = scoring.strict_check(h, now=10 * DAY, peak_fn=lambda m, ts: 1.5)
        self.assertFalse(ok)
        ok, r = scoring.strict_check(h, now=10 * DAY, peak_fn=lambda m, ts: None)
        self.assertEqual(r["onbekend"], 1)
        self.assertFalse(ok)   # onbekend = nog niet goedkeuren

    def test_peak_from_candles(self):
        from insiders_bot.sources import peak_from_candles
        c = [[0, 1, 1, 1, 1, 0], [300, 1, 2, 1, 2, 0], [600, 2, 6, 2, 5, 0]]
        self.assertEqual(peak_from_candles(c, 310), 6.0)   # instap = open van candle 300 (1), piek 6

    def test_bundle_detection(self):
        data = {"A": [sw("X", "A", "buy", 1, 100), sw("B1", "A", "buy", 1, 101), sw("Late", "A", "buy", 1, 200)]}
        self.assertEqual(scoring.bundle_wallets(data), {"X": 1, "B1": 1})


class Replay(unittest.TestCase):
    def series(self, prices_):
        # prijs = sol/tok met tok=1000 -> sol = p*1000
        return [sw(f"r{i}", "M", "buy", p * 1000, 1000 + i * 60) for i, p in enumerate(prices_)]

    def pos(self):
        return dict(mint="M", wallet="INS", insider_ts=1000, status="open", entry_price=None)

    def test_take_profit(self):
        p = replay.simulate(self.pos(), self.series([1, 1, 1.5, 2.5, 3.5]), Settings(slippage=0, fee_sol=0), now=99999)
        self.assertEqual(p["status"], "dicht")
        self.assertIn("take profit", p["reason"])   # standaard op 2x (Rus 19-12)
        self.assertAlmostEqual(p["our_x"], 2.5)

    def test_stop_loss(self):
        p = replay.simulate(self.pos(), self.series([1, 1, 0.5]), Settings(slippage=0, fee_sol=0), now=99999)
        self.assertIn("stop-loss", p["reason"])
        self.assertLess(p["pnl_sol"], 0)

    def test_we_buy_after_insider(self):
        s = self.series([1, 1.8, 1.9])   # insider kocht op 1, wij pas 30s later
        p = replay.simulate(self.pos(), s, Settings(slippage=0, fee_sol=0), now=1100)
        self.assertEqual(p["entry_price"], 1.8)

    def test_follow_insider_sell(self):
        s = self.series([1, 1, 1.2]) + [sw("INS", "M", "sell", 1200, 1200), sw("z", "M", "buy", 1300, 1300)]
        s.sort(key=lambda x: x.timestamp)
        p = replay.simulate(self.pos(), s, Settings(slippage=0, fee_sol=0), now=99999)
        self.assertEqual(p["reason"], "insider verkocht")

    def test_round_with_fake_source(self):
        class Fake:
            def swaps_for_address(self, w, limit=50):
                return [sw("INS", "M", "buy", 1000, 1000, sig="s1")]

            def swaps_after(self, mint, ts):
                return [sw("INS", "M", "buy", 1000, 1000)] + self_series

        self_series = self.series([1, 1, 3])
        state = replay.run_round(Fake(), ["INS"], {"seen": {}, "positions": [], "started": 0},
                                 Settings(slippage=0, fee_sol=0), now=2000)
        self.assertEqual(len(state["positions"]), 1)
        self.assertEqual(state["positions"][0]["status"], "dicht")
        self.assertIn("Afgesloten trades | 1", replay.report(state))
        # tweede ronde: zelfde swap niet opnieuw kopen
        state = replay.run_round(Fake(), ["INS"], state, Settings(), now=3000)
        self.assertEqual(len(state["positions"]), 1)


class Parse(unittest.TestCase):
    def test_pumpfun_sell_without_native_transfer(self):
        from insiders_bot.sources import parse_helius_swap
        tx = {"signature": "x", "feePayer": "W", "timestamp": 5, "fee": 5000,
              "tokenTransfers": [{"mint": "M", "tokenAmount": 100, "fromUserAccount": "W", "toUserAccount": "Curve"}],
              "nativeTransfers": [], "accountData": [{"account": "W", "nativeBalanceChange": 2_999_995_000}]}
        s = parse_helius_swap(tx)
        self.assertEqual(s.side, "sell")
        self.assertAlmostEqual(s.sol_amount, 3.0)


    def test_sponsored_fee_app_wallet(self):
        from insiders_bot.sources import parse_helius_swap
        tx = {"signature": "a", "feePayer": "Relayer", "timestamp": 5, "fee": 5000,
              "tokenTransfers": [{"mint": "M", "tokenAmount": 100, "fromUserAccount": "Curve", "toUserAccount": "App"}],
              "nativeTransfers": [], "accountData": [{"account": "App", "nativeBalanceChange": -1_000_000_000}]}
        self.assertIsNone(parse_helius_swap(tx))           # vanuit de feePayer gezien: niets
        s = parse_helius_swap(tx, wallet="App")
        self.assertEqual((s.wallet, s.side), ("App", "buy"))
        self.assertAlmostEqual(s.sol_amount, 1.0)

    def test_usdc_buy(self):
        from insiders_bot import sources
        sources.SOL_USD["price"] = 100.0
        tx = {"signature": "u", "feePayer": "W", "timestamp": 5, "fee": 0, "nativeTransfers": [],
              "tokenTransfers": [{"mint": sources.USDC, "tokenAmount": 250, "fromUserAccount": "W", "toUserAccount": "P"},
                                 {"mint": "M", "tokenAmount": 1000, "fromUserAccount": "P", "toUserAccount": "W"}]}
        s = sources.parse_helius_swap(tx)
        self.assertEqual((s.side, s.mint), ("buy", "M"))
        self.assertAlmostEqual(s.sol_amount, 2.5)


class FocusParse(unittest.TestCase):
    def test_extra_token_and_relayer(self):
        from insiders_bot.sources import parse_batch
        M, X = "COINmint", "pumpCmHelper"
        def buy(i, w):
            return {"signature": f"s{i}", "timestamp": 100 + i, "feePayer": "RELAYER", "fee": 5000,
                    "tokenTransfers": [{"mint": M, "fromUserAccount": "CURVE", "toUserAccount": w, "tokenAmount": 1000},
                                       {"mint": X, "fromUserAccount": w, "toUserAccount": "CURVE", "tokenAmount": 1}],
                    "accountData": [{"account": w, "nativeBalanceChange": -1_000_000_000}]}
        txs = [buy(i, f"W{i}") for i in range(5)]
        out = parse_batch(txs, focus=M)
        self.assertEqual(sorted(s.wallet for s in out), [f"W{i}" for i in range(5)])
        self.assertTrue(all(s.side == "buy" and s.mint == M and abs(s.sol_amount - 1) < 1e-9 for s in out))


class SideMint(unittest.TestCase):
    def test_pump_token_ignored(self):
        from insiders_bot.sources import parse_helius_swap
        w = "W"
        tx = {"signature": "s", "timestamp": 1, "feePayer": w, "fee": 5000,
              "tokenTransfers": [{"mint": "COIN", "fromUserAccount": "CURVE", "toUserAccount": w, "tokenAmount": 10},
                                 {"mint": "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn", "fromUserAccount": w,
                                  "toUserAccount": "CURVE", "tokenAmount": 1}],
              "accountData": [{"account": w, "nativeBalanceChange": -2_000_005_000}]}
        s = parse_helius_swap(tx)
        self.assertEqual((s.mint, s.side), ("COIN", "buy"))
        self.assertAlmostEqual(s.sol_amount, 2.0)


class Makers(unittest.TestCase):
    def test_fresh_groups(self):
        from insiders_bot.makers import find_fresh_groups
        now = 10_000
        tr = [[now - 60, "A", 8.0], [now - 50, "B", 8.0], [now - 40, "C", 8.02], [now - 30, "D", 1.0],
              [now - 5000, "E", 8.0]]
        self.assertEqual(find_fresh_groups(tr, now), {"A", "B", "C"})

    def test_run_follow_buy_and_exit(self):
        from insiders_bot import makers
        d = tempfile.mkdtemp()
        open(f"{d}/financiers.txt", "w").write("MAKER  # test\n")
        now = 100_000
        state = {"price": 1e-6}
        fund = [{"signature": f"f{i}", "timestamp": now - 100, "type": "TRANSFER",
                 "nativeTransfers": [{"fromUserAccount": "MAKER", "toUserAccount": f"W{i}", "amount": 8e9}]}
                for i in range(3)]
        buy = {"signature": "b0", "timestamp": now - 20, "feePayer": "W0", "fee": 5000,
               "tokenTransfers": [{"mint": "COIN", "fromUserAccount": "CURVE", "toUserAccount": "W0", "tokenAmount": 1e6}],
               "accountData": [{"account": "W0", "nativeBalanceChange": -1_000_005_000}]}

        class H:
            BASE, key = "x", "k"
            def _rpc(self, m, p):
                a = p[0]
                if a == "MAKER":
                    return [{"signature": f"f{i}"} for i in range(3)]
                if a == "W0":
                    return [{"signature": "b0"}]
                return []
        txmap = {t["signature"]: t for t in fund + [buy]}
        orig_get, orig_price = makers._get, makers.price_now
        makers._get = lambda url, body=None, **k: [txmap[s] for s in body["transactions"]]
        makers.price_now = lambda h, m: (state["price"], now)
        try:
            st = makers.run(H(), d, now=now)
            self.assertEqual(set(st["follow"]), {"W0", "W1", "W2"})
            self.assertEqual(len(st["trades"]), 1)       # zelfde run: verse wallet kocht al
            self.assertEqual(st["trades"][0]["lag_s"], 20)
            st = makers.run(H(), d, now=now + 60)
            self.assertEqual(len(st["trades"]), 1)       # niet dubbel kopen
            state["price"] = 2.5e-6
            st = makers.run(H(), d, now=now + 120)
            self.assertEqual(st["trades"][0]["status"], "dicht")
            self.assertEqual(st["trades"][0]["reason"], "2x gehaald")
        finally:
            makers._get, makers.price_now = orig_get, orig_price


class DevFinder(unittest.TestCase):
    def test_dev_with_own_bundle_goes_on_watchlist(self):
        from insiders_bot import devfinder
        from insiders_bot.models import Swap
        d = tempfile.mkdtemp()
        sw = [Swap("s%d" % i, f"W{i}", "COIN", "buy", 1e6, 1.0, 1000 + i) for i in range(5)]
        sw.append(Swap("late", "LATE", "COIN", "buy", 1e6, 1.0, 1100))
        o1, o2 = devfinder.creator_of, devfinder.funded_by
        devfinder.creator_of = lambda h, m: "DEV"
        devfinder.funded_by = lambda h, a, pages=2: {"W0": 8.0, "W1": 8.0, "W2": 8.0, "LATE": 8.0, "X": 1.0}
        try:
            found = devfinder.run(object(), {"COIN": sw}, d)
        finally:
            devfinder.creator_of, devfinder.funded_by = o1, o2
        self.assertEqual(list(found), ["DEV"])
        self.assertIn("DEV", open(f"{d}/financiers.txt").read())
        self.assertEqual(json.load(open(f"{d}/devs.json"))["COIN"]["own"], ["W0", "W1", "W2"])


class Hunt(unittest.TestCase):
    def test_trend_hit_and_new_group(self):
        from insiders_bot.hunt import Hunter
        from insiders_bot.models import Swap

        class H:
            fund = {"w1": "F1", "w2": "F2", "w3": "F2", "F1": None, "F2": None}

            def earliest_swaps(self, mint, n=100):
                ws = {"m1": ["w1", "w2"], "m2": ["w3"]}[mint]
                return [Swap("s", w, mint, "buy", 1.0, 1.0, 100) for w in ws]

            def funder(self, w):
                return self.fund.get(w)
        pages = {"m1": 0}
        d = tempfile.mkdtemp()
        trend = [["m1"], ["m1", "m2"]]
        hu = Hunter(H(), gecko=lambda p: {"data": [{"relationships": {"base_token": {"data": {"id": "solana_" + m}}}}
                                                   for m in (trend[0] if "page=1" in p else [])]},
                    data_dir=d, log=lambda *a: None)
        self.assertEqual(hu.step({"F1"}), 0)
        self.assertEqual(len(hu.st["hits"]), 1)                 # m1: bundel via gevolgde F1
        trend.pop(0)
        self.assertEqual(hu.step({"F1"}), 1)                    # F2 betaalde bundels in m1 en m2
        self.assertIn("F2", open(d + "/hunt_makers.txt").read())
        self.assertTrue(any("Jacht" in x for x in hu.report_lines()))
        # geldspoor: bundelaars uit m1 en m2 sturen SOL naar dezelfde verzamel-wallet
        hu.outflows_cheap = lambda w: {"COLL": 5.0}
        for b in hu.st["bundles"].values():
            b["t"] -= 3600
        self.assertEqual(hu.money_trail({"F1"}), 1)
        self.assertIn("COLL", open(d + "/hunt_makers.txt").read())


class Pipeline(unittest.TestCase):
    def test_auto_scan(self):
        from insiders_bot import pipeline
        W = ["W1", "W2"]

        class Dex:
            def recent_solana_tokens(self):
                return ["T1pump", "T2pump", "T3moon", "T4flat"]

            def token_info(self, m):
                return None

            def pairs_bulk(self, mints):
                import time
                return {m: {"fdv": 2e5, "liquidity": {"usd": 5e4}, "pairCreatedAt": time.time() * 1000,
                            "priceChange": {"h24": 500 if m == "T3moon" else 10}} for m in mints}

        class Hel:
            def funder(self, w):
                return "F"

            def top_holders(self, m):
                return ["Holder1"]

            def token_supply(self, m):
                raise RuntimeError("geen supply in test")

            def earliest_swaps(self, m):
                return [sw("W1", m, "buy", 1, 100), sw("W2", m, "buy", 1, 150), sw("Rx", m, "buy", 1, 500)]

            def swaps_for_address(self, w, limit=100, pages=1):
                mult = 5 if w == "W1" else 1.5  # W2 haalt geen 2x
                return [s for m in ("T1pump", "T2pump") for s in
                        (sw(w, m, "buy", 1, 100), sw(w, m, "sell", mult, 200))]

        with tempfile.TemporaryDirectory() as d:
            approved = pipeline.auto_scan(Hel(), Dex(), d)
            self.assertEqual(approved, ["W1"])
            self.assertIn("JA", open(f"{d}/WALLETS.md").read())
            w = open(f"{d}/winners_auto.txt").read()
            self.assertIn("T3moon", w)        # ander Solana-token, +500% in 24 uur
            self.assertNotIn("T4flat", w)     # niet gestegen



def _rawtx(keys, pre, post, pre_tok=(), post_tok=(), logs=(), ins=(), t=1000):
    tb = lambda l: [{"accountIndex": 0, "owner": o, "mint": m, "uiTokenAmount": {"uiAmount": a}} for o, m, a in l]
    return {"blockTime": t, "transaction": {"message": {"accountKeys": [{"pubkey": k} for k in keys],
                                                        "instructions": list(ins)}},
            "meta": {"err": None, "preBalances": pre, "postBalances": post, "preTokenBalances": tb(pre_tok),
                     "postTokenBalances": tb(post_tok), "logMessages": list(logs), "innerInstructions": []}}


class LiveBot(unittest.TestCase):
    def setUp(self):
        from insiders_bot import live
        self.live = live
        self.now = [10000.0]
        self.dir = tempfile.mkdtemp()
        open(os.path.join(self.dir, "financiers.txt"), "w").write("MAKER  # test\n")
        self.bot = live.Live("k", data_dir=self.dir, clock=lambda: self.now[0])
        self.bot.load_makers()

    def buy(self, w, mint, sol, tok, t=1000):
        return _rawtx([w], [int(10e9)], [int(10e9 - sol * 1e9)], [], [(w, mint, tok)], t=t)

    def sell(self, w, mint, sol, tok, t=1000):
        return _rawtx([w], [int(10e9)], [int(10e9 + sol * 1e9)], [(w, mint, tok)], [], t=t)

    def test_swap_parse(self):
        s = self.live.swap_of(self.buy("W", "COIN", 1.0, 1000))
        self.assertEqual((s["side"], s["wallet"]), ("buy", "W"))
        self.assertAlmostEqual(s["price"], 0.001)

    def test_create_signal_and_entry_after_delay(self):
        tx = _rawtx(["MAKER"], [int(5e9)], [int(4e9)], [], [("MAKER", "NEWpump", 5e6)],
                    logs=["Program log: Instruction: Create"], t=9999)
        self.bot.on_tx("MAKER", tx)
        t = self.bot.st["trades"][0]
        self.assertEqual((t["mint"], t["status"]), ("NEWpump", "wacht"))
        self.assertIn("NEWpump", self.bot.wanted())
        self.bot.on_tx("NEWpump", self.buy("X", "NEWpump", 1, 1000))   # zelfde moment: te vroeg voor ons
        self.assertEqual(t["status"], "wacht")
        self.now[0] += 2
        self.bot.on_tx("NEWpump", self.buy("Y", "NEWpump", 1, 1000))   # 0.001 -> instap 0.00103
        self.assertEqual(t["status"], "open")
        self.now[0] += 60
        self.bot.on_tx("NEWpump", self.buy("Z", "NEWpump", 2.2, 1000))   # nog niet geijkt: swap telt niet
        self.assertEqual(t["status"], "open")
        self.bot.update_price(t, 0.001, self.now[0], source="dex")          # DexScreener bevestigt de schaal
        self.bot.on_tx("NEWpump", self.buy("Z", "NEWpump", 2.2, 1000))  # 0.0022*0.97/0.00103 = 2.07x
        self.assertEqual(t["status"], "dicht")
        self.assertGreater(t["pnl"], 0)
        self.bot.save()
        self.assertIn("afgesloten", open(os.path.join(self.dir, "LIVE.md")).read())

    def _fund(self, dest, sol):
        ins = [{"program": "system", "parsed": {"type": "transfer", "info": {"source": "MAKER", "destination": dest,
                                                                              "lamports": int(sol * 1e9)}}}]
        self.bot.on_tx("MAKER", _rawtx(["MAKER"], [int(9e9)], [int(3e9)], ins=ins, t=int(self.now[0])))

    def test_one_funded_wallet_is_enough(self):
        """Rus 25-12: '1 keer is genoeg'."""
        self._fund("SOLO", 4.0)
        self._fund("KLEIN", 0.1)          # Rus 25-12: 0,1 SOL is genoeg
        self._fund("TEWEINIG", 0.05)
        self.bot.off = {"UIT"}
        self._fund("UIT", 4.0)
        ins = [{"program": "system", "parsed": {"type": "transfer", "info": {"source": "MAKER", "destination": "POOL",
                                                                              "lamports": int(1e9)}}}]
        self.bot.on_tx("MAKER", _rawtx(["MAKER"], [int(9e9)], [int(8e9)], [], [("MAKER", "IETSpump", 5e6)], ins=ins,
                                       t=int(self.now[0])))        # koop: de SOL gaat naar de pool, geen verse wallet
        self.bot.st["trades"].clear()
        self.assertEqual(set(self.bot.st["follow"]), {"SOLO", "KLEIN"})
        self.assertIn("SOLO", self.bot.wanted())
        self.bot.on_tx("SOLO", _rawtx(["SOLO"], [int(5e9)], [int(4e9)], [], [("SOLO", "ZELFpump", 5e6)],
                                      logs=["Program log: Instruction: Create"], t=int(self.now[0])))
        self.assertEqual([(x["mint"], x["how"]) for x in self.bot.st["trades"]], [("ZELFpump", "verse wallet maakte de coin")])

    def test_funded_wallet_without_buy_is_dropped(self):
        self._fund("DRUK", 4.0)
        for i in range(self.live.LOS_MAX_TX):
            self.assertIn("DRUK", self.bot.st["follow"])
            self.bot.on_tx("DRUK", _rawtx(["DRUK"], [int(5e9)], [int(4e9)], t=int(self.now[0])))
        self.assertNotIn("DRUK", self.bot.st["follow"])

    def test_no_buy_above_30k(self):
        """Rus 25-12: 'na 30k zijn we absoluut laat'."""
        L = self.live
        old, L.SOL_USD_EST["v"] = L.SOL_USD_EST["v"], 60.0
        try:
            t0 = int(self.now[0])
            self.bot.on_tx("MAKER", self.buy("MAKER", "DUURpump", 1, 1 / 1.08e-6, t=t0))      # $65K: bron zelf laat
            t = self.bot.st["trades"][-1]
            self.assertEqual((t["mint"], t["status"]), ("DUURpump", "gemist"))
            self.bot.on_tx("MAKER", self.buy("MAKER", "SNELpump", 1, 1 / 1.9e-7, t=t0))       # $11K: bron op tijd
            t = self.bot.st["trades"][-1]
            self.assertEqual(t["status"], "wacht")
            self.now[0] += 2
            self.bot.on_tx("SNELpump", self.buy("X", "SNELpump", 1, 1 / 3.3e-6, t=t0 + 2))    # wij pas op $198K
            self.assertEqual(t["status"], "gemist")
            self.assertNotIn("I", t)
            self.bot.on_tx("MAKER", self.buy("MAKER", "GOEDpump", 1, 1 / 1.9e-7, t=int(self.now[0])))
            self.now[0] += 2
            self.bot.on_tx("GOEDpump", self.buy("X", "GOEDpump", 1, 1 / 4.8e-7, t=int(self.now[0])))   # $28.800
            self.assertEqual(self.bot.st["trades"][-1]["status"], "open")
            K = "K9nnvPcbowjeEpx7qTAWv81soz6Qr1PguomoefrHVro"      # Rus: "deze mag wel blijven zoals ie is"
            self.bot.makers.add(K)
            self.bot.on_tx(K, self.buy(K, "K9COINpump", 1, 1 / 7.5e-7, t=int(self.now[0])))            # $45.000
            self.assertEqual(self.bot.st["trades"][-1]["status"], "wacht")
        finally:
            L.SOL_USD_EST["v"] = old

    def test_fresh_wallets_followed_and_maker_sell_exits(self):
        ins = [{"program": "system", "parsed": {"type": "transfer", "info": {"source": "MAKER", "destination": d,
                                                                              "lamports": int(2e9)}}} for d in "ABC"]
        tx = _rawtx(["MAKER"], [int(9e9)], [int(3e9)], ins=ins, t=int(self.now[0]))
        self.bot.on_tx("MAKER", tx)
        self.assertEqual(set(self.bot.st["follow"]), {"A", "B", "C"})
        self.bot.on_tx("A", self.buy("A", "COINpump", 2, 1e6, t=int(self.now[0])))
        t = self.bot.st["trades"][0]
        self.assertEqual(t["how"], "verse wallet kocht")
        self.now[0] += 2
        self.bot.on_tx("COINpump", self.buy("Q", "COINpump", 1, 1e6))
        self.assertEqual(t["status"], "open")
        self.now[0] += 5
        self.bot.on_tx("B", self.sell("B", "COINpump", 1.5, 1e6))
        self.assertEqual((t["status"], t["reden"]), ("dicht", "maker-groep verkoopt"))
        self.assertGreater(t["maker_px"], 0)                      # eigen koop- en verkoopprijs van de maker
        self.assertAlmostEqual(t["maker_uit"], 1.5e-6, places=8)

    def test_log_filter(self):
        L = self.live
        buy = ["Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P invoke [1]", "Program log: Instruction: Buy"]
        tr = ["Program ComputeBudget111111111111111111111111111111 invoke [1]",
              "Program 11111111111111111111111111111111 invoke [1]", "Program 11111111111111111111111111111111 success"]
        other = ["Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA invoke [1]"]
        self.assertEqual(L.log_kind(buy), "trade")
        self.assertEqual(L.log_kind(tr), "transfer")
        self.assertEqual(L.log_kind(other), "other")
        self.assertTrue(L.needs_tx("maker", "transfer"))
        self.assertFalse(L.needs_tx("follow", "transfer"))
        self.assertFalse(L.needs_tx("open", "trade"))
        self.assertTrue(L.needs_tx("wacht", "trade"))

    def test_price_update_closes(self):
        t = {"mint": "M", "maker": "MAKER", "status": "open", "entry": 1.0, "t_in": self.now[0], "x": 1.0,
             "dex_checked": True}
        self.bot.st["trades"].append(t)
        self.bot.update_price(t, 2.2, self.now[0])
        self.assertEqual((t["status"], t["reden"]), ("dicht", "2.0x gehaald"))

    def test_dex_price_recalibrates_entry(self):
        t = {"mint": "M", "maker": "MAKER", "status": "open", "entry": 1.03, "t_in": self.now[0], "x": 1.0}
        self.bot.update_price(t, 100.0, self.now[0], source="dex")     # 100x verschil = andere meetbron
        self.assertEqual(t["status"], "open")
        self.assertTrue(t["geijkt"])
        self.bot.update_price(t, 220.0, self.now[0], source="dex")
        self.assertEqual(t["status"], "dicht")

    def test_option_b_ignores_dev_sell(self):
        t = {"mint": "M", "maker": "D", "how": "x", "t_signal": 0, "first": 0, "status": "open",
             "entry": 1.0, "t_in": 0, "x": 1.0, "peak": 1.0, "dex_checked": True,
             "B": {"status": "open", "x": 1.0, "peak": 1.0}}
        self.bot.st["trades"].append(t)
        self.bot.update_price(t, 0.9, 1)
        self.bot._close(t, "maker-groep verkoopt", 1)
        self.assertEqual(t["status"], "dicht")
        self.assertEqual(t["B"]["status"], "open")
        self.bot.update_price(t, 2.2, 2)
        self.assertEqual(t["B"]["status"], "dicht")
        self.assertGreater(t["B"]["pnl"], 0)
        self.assertIn("Optie B", self.bot.report())

    def test_after_rug_watch_and_reentry(self):
        t = {"mint": "R", "maker": "D", "how": "x", "t_signal": 0, "first": 0, "status": "open",
             "entry": 1.0, "t_in": 0, "x": 0.5, "peak": 1.2, "dex_checked": True}
        self.bot.st["trades"].append(t)
        self.bot.st["signals"].append({"t": 0, "maker": "D", "mint": "R", "how": "x", "first": 0})
        self.bot._close(t, "stop-loss", 1)
        self.assertIn("R", self.bot.st["narug"])
        self.bot.narug_price("R", 0.2, 2)
        self.bot.narug_price("R", 0.5, 3)
        r = self.bot.st["narug"]["R"]
        self.assertAlmostEqual(r["high"] / r["low"], 2.5)
        self.assertTrue(r.get("gemeld"))
        self.assertTrue(self.bot.signal("D", "R", "verse wallet kocht", 4))
        self.assertFalse(self.bot.signal("D", "R", "verse wallet kocht", 5))
        self.assertIn("opnieuw na rug", self.bot.st["trades"][-1]["how"])
        self.assertIn("Na de rug", self.bot.report())

    def test_busy_maker_muted(self):
        for k in range(5):
            self.bot.signal("BUSY", f"C{k}", "maker kocht", 0)
        self.assertIn("BUSY", self.bot.st["muted"])
        self.assertEqual(len([t for t in self.bot.st["trades"] if t["maker"] == "BUSY"]), 3)
        self.assertNotIn("BUSY", self.bot.wanted())

    def test_option_d_buys_after_dev_sold(self):
        self.bot.makers = {"MK"}
        self.bot.signal("MK", "DCOIN", "verse wallet kocht", self.now[0])
        t = self.bot.st["trades"][-1]
        self.bot.d_dev_found(t, "DEV", 1000, 600, self.now[0])        # al 40% verkocht
        self.assertEqual(t["D"]["status"], "volgt")
        self.assertIn("DEV", self.bot.wanted())
        self.bot.on_tx("DEV", self.sell("DEV", "DCOIN", 1, 400))          # nu 80%
        self.assertEqual(t["D"]["status"], "koop")
        self.bot.d_price(t, 1.0, self.now[0])
        self.assertEqual(t["D"]["status"], "open")
        self.bot.d_price(t, 2.2, self.now[0] + 60)
        self.assertEqual(t["D"]["status"], "dicht")
        self.assertGreater(t["D"]["pnl"], 0)
        self.assertIn("Optie D", self.bot.report())

    def test_option_g_holds_through_dip_sells_when_group_sells(self):
        self.bot.makers = {"MK"}
        self.bot.signal("MK", "GCOIN", "maker kocht", self.now[0])
        t = self.bot.st["trades"][-1]
        self.bot.d_dev_found(t, "DEV", 1000, 0, self.now[0])
        self.bot.d_price(t, 1.0, self.now[0])
        self.assertEqual(t["G"]["status"], "open")
        self.bot.d_price(t, 0.4, self.now[0] + 30)        # D: stop-loss, G blijft zitten
        self.assertEqual(t["D"]["status"], "dicht")
        self.assertEqual(t["G"]["status"], "open")
        self.bot.d_price(t, 1.6, self.now[0] + 60)
        self.bot.on_tx("MK", self.sell("MK", "GCOIN", 1, 100))   # groep verkoopt
        self.assertEqual(t["G"]["status"], "dicht")
        self.assertGreater(t["G"]["pnl"], 0)
        self.assertIn("Optie G", self.bot.report())

    def test_option_d_dev_already_dumped(self):
        self.bot.signal("MK", "Q48", "maker maakte de coin", self.now[0])
        t = self.bot.st["trades"][-1]
        self.bot.d_dev_found(t, "DEV", 245e6, 0, self.now[0])             # zoals Q48: alles verkocht
        self.assertEqual(t["D"]["status"], "koop")

    def test_option_e_no_stop_loss(self):
        t = {"mint": "E1", "maker": "D", "how": "x", "t_signal": 0, "first": 0, "status": "open",
             "entry": 1.0, "t_in": 0, "x": 1.0, "peak": 1.0, "dex_checked": True,
             "B": {"status": "open", "x": 1.0, "peak": 1.0}, "E": {"status": "open", "x": 1.0, "peak": 1.0}}
        self.bot.st["trades"].append(t)
        self.bot.update_price(t, 0.3, 1)
        self.assertEqual(t["B"]["status"], "dicht")     # B: stop-loss
        self.assertEqual(t["E"]["status"], "open")      # E: blijft zitten
        self.bot.update_price(t, 2.5, 2)
        self.assertEqual(t["E"]["status"], "dicht")
        self.assertGreater(t["E"]["pnl"], 0)
        self.assertIn("Optie E", self.bot.report())

    def test_option_i_half_at_2x_then_trailing(self):
        t = {"mint": "I1", "maker": "D", "how": "x", "t_signal": 1797747700, "first": 0, "status": "dicht", "pnl": 0,
             "entry": 1.0, "t_in": 0, "x": 1.0, "peak": 1.0, "dex_checked": True,
             "I": {"status": "open", "x": 1.0, "peak": 1.0}}
        self.bot.st["trades"].append(t)
        self.bot.update_price(t, 0.4, 1)
        self.assertEqual(t["I"]["status"], "open")       # geen stop-loss
        self.bot.update_price(t, 2.2, 2)
        self.assertTrue(t["I"]["half"])                  # helft weg op 2x
        self.bot.update_price(t, 10.0, 3)
        self.assertEqual(t["I"]["status"], "open")       # rest loopt door
        self.bot.update_price(t, 5.5, 4)                 # 45% onder de top
        self.assertEqual(t["I"]["status"], "dicht")
        self.assertGreater(t["I"]["pnl"], 0.5)
        self.assertIn("Optie I", self.bot.report())
        self.assertIn("1 trades", self.bot.report().split("Optie I")[1][:300])

    def test_option_k_only_trend_proven_groups(self):
        class FakeHunter:
            st = {"funders": {"MAKER": ["a", "b"]}, "dests": {}, "hits": []}

            def report_lines(self):
                return []
        self.bot.hunter = FakeHunter()
        self.assertEqual(self.bot.trend_score("MAKER"), 2)
        t = {"mint": "K1", "maker": "MAKER", "how": "x", "t_signal": 0, "first": 0, "status": "dicht", "pnl": 0,
             "entry": 1.0, "t_in": 0, "x": 1.0, "peak": 1.0, "dex_checked": True,
             "K": {"status": "open", "x": 1.0, "peak": 1.0}}
        self.bot.st["trades"].append(t)
        self.bot.update_price(t, 2.4, 1)
        self.assertTrue(t["K"]["half"])
        self.bot.update_price(t, 1.2, 2)
        self.assertEqual(t["K"]["status"], "dicht")
        self.assertIn("Optie K", self.bot.report())

    def test_option_j_new_stop_loss(self):
        t = {"mint": "J1", "maker": "M", "how": "x", "t_signal": 0, "first": 0, "status": "dicht", "pnl": 0,
             "entry": 1.0, "t_in": 0, "x": 1.0, "peak": 1.0, "dex_checked": True,
             "K": {"status": "open", "x": 1.0, "peak": 1.0}, "J": {"status": "open", "x": 1.0, "peak": 1.0}}
        self.bot.st["trades"].append(t)
        self.bot.update_price(t, 0.75, 1)
        self.assertEqual(t["J"]["status"], "dicht")
        self.assertLess(t["J"]["pnl"], 0)
        self.assertEqual(t["K"]["status"], "open")        # K heeft geen stop-loss
        self.assertIn("Optie J (nieuw", self.bot.report())

    def test_wrapped_sol_not_counted_twice(self):
        from insiders_bot.sources import WSOL, parse_helius_swap
        bal = lambda u, m, n, d: {"userAccount": u, "mint": m, "rawTokenAmount": {"tokenAmount": str(n), "decimals": d}}
        tx = {"feePayer": "W", "fee": 0, "timestamp": 1, "tokenTransfers": [
            {"mint": WSOL, "tokenAmount": 2.993, "toUserAccount": "W", "fromUserAccount": "P"},
            {"mint": "COIN", "tokenAmount": 100, "toUserAccount": "P", "fromUserAccount": "W"}],
            "accountData": [{"account": "W", "nativeBalanceChange": 2957000000, "tokenBalanceChanges": []},
                            {"account": "x", "tokenBalanceChanges": [bal("P", WSOL, -2993000000, 9), bal("W", "COIN", -100000000, 6)]}]}
        self.assertAlmostEqual(parse_helius_swap(tx, wallet="W").sol_amount, 2.957)
        # blijft de opbrengst op zijn eigen WSOL-rekening staan, dan telt die wel
        tx["accountData"][0]["nativeBalanceChange"] = 0
        tx["accountData"][1]["tokenBalanceChanges"].append(bal("W", WSOL, 2993000000, 9))
        self.assertAlmostEqual(parse_helius_swap(tx, wallet="W").sol_amount, 2.993)

    def test_topwallets_score(self):
        from insiders_bot.models import Swap
        from insiders_bot.topwallets import score
        S = lambda m, side, tok, sol, t: Swap("", "W", m, side, tok, sol, t)
        r = score([S("A", "buy", 100, 1, 0), S("A", "sell", 50, 2, 30), S("B", "buy", 10, 1, 5), S("B", "sell", 10, 0.5, 15),
                   S("C", "sell", 10, 9, 20), S("D", "buy", 5, 0, 1), S("D", "sell", 5, 3, 9)])
        # A: halve positie, winst 2 - 0,5; B: verlies 0,5; C en D niet zelf gekocht
        self.assertEqual((r["winst"], r["raak"], r["verkocht"], r["x2"], r["gratis"]), (1.0, 1, 2, 1, 12.0))
        self.assertEqual((r["houdt_sec"], r["open_inleg"]), (20, 0.5))
        r = score([S("A", "buy", 100, 1, 0), S("A", "sell", 100, 0, 30)])      # weggestuurd is geen verlies
        self.assertEqual((r["winst"], r["weggestuurd"]), (0, 1))
        from insiders_bot.topwallets import clean
        tt = lambda m, a, i: {"mint": m, "tokenAmount": a, "toUserAccount": "W" if i else "P", "fromUserAccount": "P" if i else "W"}
        c = clean({"tokenTransfers": [tt("U", 178, True), tt("U", 178, False), tt("COIN", 9, False)]}, "W")
        self.assertEqual([(x["mint"], x["fromUserAccount"]) for x in c["tokenTransfers"]], [("COIN", "W")])

    def test_impossible_pump_price(self):
        import insiders_bot.live as L
        self.assertEqual(L.drop_impossible({"Apump": 1e-10, "Bpump": 5e-8, "C": 1e-10}), {"Bpump": 5e-8, "C": 1e-10})
        # instap 770x te laag: niet afdoen als 'andere decimalen'
        t = {"mint": "Apump", "status": "dicht", "entry": 1.385e-10, "dex_checked": True,
             "ECHT": {"tokens": 2340234213605}, "I": {"status": "dicht", "x": 6781, "half": 2.0, "pnl": 847.0}}
        L.fix_entry(t)
        self.assertEqual((t["status"], t["I"]["status"]), ("ongeldig", "ongeldig"))
        # 9 decimalen bij een gewoon token is wel goed
        t = {"mint": "Abc", "status": "open", "entry": 1e-6, "ECHT": {"tokens": 0.25 / 1e-6 * 1e9}}
        L.fix_entry(t)
        self.assertEqual((t["status"], t["entry"]), ("open", 1e-6))
        # rest: echte prijs als de bot veel te hoog zat, anders met rust laten
        t = {"mint": "Abc", "status": "dicht", "ECHT": {"rest": 0.125},
             "I": {"status": "dicht", "x": 50, "half": 2.0, "pnl": 6.2, "reden": "rest verkocht: 40% onder de top"}}
        L.check_rest(t)
        self.assertEqual((t["I"]["x"], t["I"]["pnl"]), (1.0, round(0.125 - 2 * L.FEE_SOL, 4)))
        t = {"mint": "Abc", "status": "dicht", "D": {"status": "dicht", "x": 1839.0, "pnl": 459.0},
             "G": {"status": "dicht", "x": 2.4, "pnl": 0.3}}
        L.void_bad_prices(t)
        self.assertEqual((t["D"]["status"], t["G"]["status"]), ("ongeldig", "dicht"))

    def test_jupiter_real_value(self):
        from insiders_bot import live as L
        calls = []

        def fake(i, o, amt):
            calls.append((i, o, amt))
            return {"out": 1000 if o == "MJ" else int(0.25e9), "impact": 0.05}
        old, L.jupiter_quote = L.jupiter_quote, fake
        old_sleep, L.time.sleep = L.time.sleep, lambda s: None
        try:
            t = {"mint": "MJ", "maker": "M", "how": "x", "t_signal": 0, "first": 0, "status": "dicht", "pnl": 0,
                 "entry": 250.0, "t_in": 0, "x": 1.0, "peak": 1.0, "dex_checked": True,
                 "K": {"status": "open", "x": 1.0, "peak": 1.0}}
            self.bot.st["trades"].append(t)
            other = {"mint": "MJ", "maker": "N", "t_signal": 5, "status": "dicht", "K": {"status": "open", "x": 1.0}}
            self.bot.st["trades"].append(other)      # nieuwere trade in dezelfde coin mag niets krijgen
            self.bot.jup_queue().append(("koop", t, L.time.time()))
            self.bot.jup_queue().append(("koop", other, L.time.time() - 99))
            self.bot._jup_process()
            self.assertEqual(t["ECHT"]["tokens"], 1000)
            self.assertNotIn("tokens", other["ECHT"])
            self.bot.st["trades"].remove(other)
            self.bot.update_price(t, 600.0, 1)          # helft verkocht
            self.bot.update_price(t, 300.0, 2)          # rest verkocht
            self.bot._jup_process()
            self.assertIsNotNone(self.bot.real_value(t))
            self.assertEqual(calls[-1][2], 500)       # rest = de andere helft van de tokens
            self.assertIn("echte prijzen", self.bot.report())
        finally:
            L.jupiter_quote, L.time.sleep = old, old_sleep

    def test_removed_source_keeps_its_old_loss_in_h(self):
        import tempfile
        from insiders_bot import live as L
        self.bot.data_dir = tempfile.mkdtemp()
        with open(f"{self.bot.data_dir}/live_config.json", "w") as f:
            json.dump({"goede_bronnen": ["GOOD"], "bron_tot": {"WEG": 100}}, f)
        o = {"status": "dicht", "x": 0.2, "peak": 1.0, "pnl": -0.2}
        ts = [{"maker": "WEG1", "mint": "m", "status": "dicht", "t_signal": t, "I": dict(o)} for t in (50, 150)]
        line = next(l for l in self.bot.overview_lines(ts, 0) if l.startswith("- H"))
        self.assertIn("-0.20 SOL · 1 trades", line)

    def test_data_json(self):
        import json as _j
        self.bot.ws = None
        d = _j.loads(self.bot.data_json())
        self.assertIn("trades", d)
        self.assertIn("hunt", d)

    def test_option_j_trend_hit(self):
        self.bot.open_j("MJ", ["F1"])
        j = self.bot.st["jtrades"][0]
        self.bot.j_price(j, 1.0, 10)
        self.assertEqual(j["status"], "open")
        self.bot.j_price(j, 2.5, 20)
        self.assertTrue(j["half"])
        self.bot.j_price(j, 10.0, 30)
        self.bot.j_price(j, 5.0, 40)
        self.assertEqual(j["status"], "dicht")
        self.assertGreater(j["pnl"], 0.5)
        self.assertIn("Optie J", self.bot.report())

    def test_h_telt_nieuwe_bron_pas_vanaf_aanwijzen(self):
        import json as _j
        _j.dump({"goede_bronnen": ["GOEDEBRON"], "bron_vanaf": {"GOEDEB": 100}}, open(self.bot.data_dir + "/live_config.json", "w"))
        t = lambda ts: {"maker": "GOEDEBRON", "mint": "M", "status": "open", "t_signal": ts, "I": {"status": "open", "x": 1.0, "peak": 1.0}}
        h = next(r for r in self.bot.overview_lines([t(50), t(150)], 0) if r.startswith("- H "))
        self.assertIn("1 trades", h)

    def test_uit_bestand_schakelt_bron_uit(self):
        a, b = "A" * 40, "B" * 40
        d = self.bot.data_dir
        open(f"{d}/financiers.txt", "w").write(f"{a}  # groep\n{b}  # groep\n")
        open(f"{d}/uit.txt", "w").write(f"# UIT 24-12 (0 van 8 op 2x) {b}\n")
        self.assertEqual(self.bot.load_makers(), {a})

    def test_option_h_only_good_sources_after_since(self):
        import json as _j
        _j.dump({"goede_bronnen": ["GOOD"], "goede_bronnen_vanaf": 100}, open(self.bot.data_dir + "/live_config.json", "w"))
        tr = self.bot.st["trades"]
        tr.append({"mint": "m1", "maker": "GOODxyz", "status": "open", "t_signal": 200,
                   "E": {"status": "dicht", "pnl": 0.2, "x": 2.0}})
        tr.append({"mint": "m2", "maker": "GOODxyz", "status": "open", "t_signal": 50,
                   "E": {"status": "dicht", "pnl": 5.0, "x": 2.0}})
        tr.append({"mint": "m3", "maker": "BAD", "status": "open", "t_signal": 300,
                   "E": {"status": "dicht", "pnl": -1.0, "x": 0.1}})
        line = self.bot.option_h_lines(tr)[0]
        self.assertIn("E: +0.200 SOL (1 trades, 1 haalden 2x)", line)

    def test_fast_rug_is_a_loss_not_a_recalibration(self):
        from insiders_bot import live as L
        old, L.SOL_USD_EST["v"] = L.SOL_USD_EST["v"], 60.0
        try:
            for entry, want in ((2e-7, 0.1), (2e-3, 0.9)):      # $12K = launch, $120M = meetfout
                t = {"mint": "RUGSNEL1", "maker": "M", "status": "dicht", "pnl": 0, "entry": entry, "t_in": 0,
                     "t_signal": 0, "x": 1.0, "peak": 1.0, "K": {"status": "open", "x": 1.0, "peak": 1.0}}
                self.bot.update_price(t, entry * 0.1, 10, source="dex")
                self.assertAlmostEqual(t["K"]["x"], want, delta=0.05)
        finally:
            L.SOL_USD_EST["v"] = old

    def test_runaway_price_drops_coin_everywhere(self):
        from insiders_bot import live as L
        old, L.SOL_USD_EST["v"] = L.SOL_USD_EST["v"], 60.0
        try:
            t = {"mint": "RAAR1111", "maker": "M", "status": "open", "t_signal": 0, "entry": 5e-7,
                 "K": {"status": "open", "x": 7.7, "peak": 7.7, "half": 2.0}}
            self.bot.st["trades"].append(t)
            self.bot.st["narug"]["RAAR1111"] = {"entry": 1, "low": 1, "high": 1, "t0": 0}
            self.assertIsNone(self.bot.sane_price("RAAR1111", 0.02, 1))
            self.assertEqual((t["status"], t["K"]["status"]), ("ongeldig", "ongeldig"))
            self.assertNotIn("RAAR1111", self.bot._round_mints())
        finally:
            L.SOL_USD_EST["v"] = old

    def test_after_rug_with_zero_bottom(self):
        self.bot.st["narug"]["Z"] = {"entry": 1.0, "low": 0.0, "high": 0.0, "t0": 0}
        self.bot.narug_price("Z", 0.5, 1)
        self.assertTrue(self.bot.st["narug"]["Z"]["gemeld"])

    def test_option_h_keeps_losses_of_removed_source(self):
        import json as _j
        _j.dump({"goede_bronnen": ["GOOD"], "goede_bronnen_vanaf": 0, "goede_bronnen_vanaf2": 100,
                 "bron_tot": {"WEG": 300}}, open(self.bot.data_dir + "/live_config.json", "w"))
        def tr(maker, ts, pnl):
            return {"mint": f"m{ts}", "maker": maker, "status": "open", "t_signal": ts,
                    "I": {"status": "dicht", "pnl": pnl, "x": 1.0, "peak": 1.0}}
        lines = self.bot.option_h_lines([tr("GOODa", 200, 0.5), tr("WEGa", 200, -0.2), tr("WEGa", 400, -9), tr("GOODa", 50, 7)])
        self.assertIn("+0.30 SOL", lines[0])
        self.assertIn("2 trades", lines[0])

    def test_credit_limit(self):
        self.bot.st["rpc"] = [self.now[0]] * self.live.MAX_RPC_PER_HOUR
        self.assertIsNone(self.bot.get_tx("sig"))


class Groups(unittest.TestCase):
    def test_groups_from_shared_funders(self):
        from insiders_bot import groups
        d = tempfile.mkdtemp()
        os.makedirs(d + "/early")
        sw = lambda w, t: {"wallet": w, "side": "buy", "sol_amount": 1.0, "timestamp": t, "token_amount": 1, "mint": "x",
                           "signature": w}
        json.dump([sw("a1", 100), sw("a2", 101), sw("late", 200)], open(d + "/early/C1.json", "w"))
        json.dump([sw("b1", 100), sw("b2", 100)], open(d + "/early/C2.json", "w"))
        json.dump({"a1": "MID1", "MID1": "BOSS", "b1": "BOSS", "a2": "X", "b2": "Y", "late": "BOSS"},
                  open(d + "/funding.json", "w"))
        json.dump({"mapped": ["C1", "C2"]}, open(d + "/groups_state.json", "w"))
        out = groups.build(d)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["funders"], ["BOSS"])
        self.assertEqual(out[0]["coins"], ["C1", "C2"])
        self.assertIn("BOSS", open(d + "/financiers.txt").read())

class TestConnecties(unittest.TestCase):
    def test_flows_and_takeover(self):
        from insiders_bot import connecties as C
        sol = lambda a, b, n, t: {"timestamp": t, "type": "TRANSFER", "feePayer": a, "tokenTransfers": [],
                                  "nativeTransfers": [{"fromUserAccount": a, "toUserAccount": b, "amount": n * 1e9}]}
        p = C.flows([sol("W", "X", 2, 10), sol("X", "W", 3, 50), sol("W", "Y", 0.001, 60)], "W")
        self.assertEqual(set(p), {"X"})
        self.assertEqual((p["X"]["uit"], p["X"]["in"], p["X"]["t0"], p["X"]["t1"]), (2, 3, 10, 50))
        self.assertEqual(C.takeover([0, 3600], [3700, 7300, 11000]), (2 / 3, 1, 2))


class TestChainPrice(unittest.TestCase):
    def test_known_address_and_curve(self):
        from insiders_bot import chainprice as C
        self.assertEqual(C.pda([b"global"], C.PUMP), "4wTV1YmiEkRvAtNtsSGPtUrqRYQMe5SKy2uB4Jjaxnjf")
        head = bytes(8) + (1073 * 10 ** 12).to_bytes(8, "little") + (30 * 10 ** 9).to_bytes(8, "little") + bytes(24)
        self.assertAlmostEqual(C.curve_price(head + b"\0") * 1e9, 27.96, places=2)
        self.assertIsNone(C.curve_price(head + b"\1"))       # doorgestroomd naar een beurs

    def test_reserve_source_cannot_book_profit(self):
        import io
        from insiders_bot import chainprice as C, live as L
        saved, C._gecko["next"] = C.urllib.request.urlopen, 0
        d = {"data": {"attributes": {"token_prices": {"A": "2", "B": "2", C.WSOL: "100"},
                                     "total_reserve_in_usd": {"A": "9000", "B": "12"}}}}
        try:
            C.urllib.request.urlopen = lambda *a, **k: io.BytesIO(json.dumps(d).encode())
            self.assertEqual(C.gecko_prices(["A", "B"], now=1e12), {"A": 0.02, "B": 0.02})
        finally:
            C.urllib.request.urlopen, C._gecko["next"] = saved, 0
        self.assertEqual(("A" in C.THIN, "B" in C.THIN), (False, True))
        bot = L.Live.__new__(L.Live)
        L.PRICE_SOURCE["A"] = "GeckoTerminal"
        self.assertEqual(bot.sane_price("A", 1e-9, now=1), 1e-9)
        self.assertIsNone(bot.sane_price("A", 9e-9, now=2))
        self.assertIsNone(bot.sane_price("A", 9e-9, now=60))      # ook niet na bevestiging
        self.assertEqual(bot.sane_price("A", 5e-10, now=61), 5e-10)

    def test_later_pool_is_appended(self):
        from insiders_bot import herbereken as h
        saved = h._get
        h._get = lambda u: {"data": [{"attributes": {"address": "P"}}]} if "/tokens/" in u else \
            {"data": {"attributes": {"ohlcv_list": [[1060, 1, 1, 1, 1, 5], [1200, 3, 3, 3, 3, 5]]}}}
        try:
            cache = {"M": [[1060, 1, 1, 1, 1]]}
            self.assertTrue(h.add_later_pools("M", 1000, cache, 9000))
            self.assertEqual(cache["M"], [[1060, 1, 1, 1, 1], [1200, 3, 3, 3, 3]])
        finally:
            h._get = saved

    def test_entry_is_checked_against_real_quote(self):
        from insiders_bot import live as L

        def trade(price, **k):
            real = L.TRADE_SOL / price * 1e6
            return dict({"mint": "M", "status": "open", "entry": 1e-7, "ECHT": {"tokens": real, "impact_in": 0.01},
                         "K": {"status": "open", "x": 0.2, "peak": 1.0}, "E": {"status": "dicht", "x": 2.1, "pnl": .2},
                         "D": {"status": "open", "entry": 5e-8, "x": 1.1}}, **k)
        t = trade(1.2e-7)
        L.fix_entry(t)
        self.assertEqual((t["entry"], t["K"]["x"], t["E"]["status"]), (1e-7, 0.2, "dicht"))
        t = trade(1e-8)                 # bot dacht 10x te duur: open trade omrekenen, verkochte telt niet mee
        L.fix_entry(t)
        self.assertAlmostEqual(t["entry"], 1e-8)
        self.assertEqual((t["K"]["x"], t["K"]["peak"]), (1.0, 1.0))
        self.assertEqual((t["E"]["status"], t["D"]["x"]), ("ongeldig", 1.1))
        t["K"]["x"] = 1.5
        L.fix_entry(t)                  # maar één keer
        self.assertEqual(t["K"]["x"], 1.5)
        t = trade(1e-10)                # 9 decimalen in plaats van 6: zelfde prijs
        L.fix_entry(t)
        self.assertEqual(t["entry"], 1e-7)
        t = trade(1e-2, ECHT={"tokens": 25, "impact_in": 0.63})
        L.fix_entry(t)
        self.assertEqual((t["status"], t["K"]["status"]), ("ongeldig", "ongeldig"))

    def test_wrong_price_source_books_real_sale(self):
        from insiders_bot import live as L

        def trade(helft):
            o = {"status": "open", "x": 140.0, "peak": 140.0, "half": 140.0, "pnl_half": 17.4}
            return {"mint": "M", "status": "dicht", "entry": 1e-7, "ECHT": {"tokens": 1, "helft": helft},
                    "K": dict(o), "I": dict(o), "E": {"status": "dicht", "x": 140.0, "pnl": 34.7}}
        t = trade(0.1136)
        L.check_sale(t)
        for k in "KIE":
            self.assertEqual((t[k]["status"], t[k]["x"], t[k]["half"]), ("dicht", 0.909, t[k]["half"]))
            self.assertAlmostEqual(t[k]["pnl"], 0.25 * (0.9088 - 1) - 2 * L.FEE_SOL, places=3)
            self.assertIsNone(t[k]["half"])
        t = trade(16.0)
        L.check_sale(t)
        self.assertEqual(t["K"]["status"], "open")

    def test_wrong_tracking_price_is_voided(self):
        from insiders_bot import live as L
        t = {"mint": "M", "status": "open", "entry": 1e-5, "geijkt": True, "K": {"status": "open", "x": 1.0},
             "ECHT": {"tokens": L.TRADE_SOL / 7e-8 * 1e6, "impact_in": 0.02}}
        L.fix_entry(t)
        self.assertEqual((t["status"], t["K"]["status"]), ("ongeldig", "ongeldig"))

    def test_fallback_order(self):
        from insiders_bot import live as L
        saved = (L.chainprice.chain_prices, L.chainprice.gecko_prices, L.jupiter_prices, L.urllib.request.urlopen)
        asked = []

        def src(name, give):
            def f(ms, *a):
                asked.append((name, list(ms)))
                return {m: 1.0 for m in ms if m == give}
            return f

        def down(*a, **k):
            raise OSError("weg")
        try:
            L.chainprice.chain_prices, L.chainprice.gecko_prices = src("keten", "A"), src("gecko", "B")
            L.jupiter_prices, L.urllib.request.urlopen = src("jup", "C"), down
            self.assertEqual(L.dexscreener_prices(["A", "B", "C", "D"], "http://rpc"), {"A": 1.0, "B": 1.0, "C": 1.0})
            self.assertEqual(asked, [("keten", ["A", "B", "C", "D"]), ("gecko", ["B", "C", "D"]), ("jup", ["C", "D"])])
        finally:
            L.chainprice.chain_prices, L.chainprice.gecko_prices, L.jupiter_prices, L.urllib.request.urlopen = saved


class TestBestPrices(unittest.TestCase):
    def test_empty_pool_and_usdc_pair_still_give_a_price(self):
        from insiders_bot import live
        old = live.SOL_USD_EST["v"]
        def pair(mint, quote, native, usd, liq):
            return {"chainId": "solana", "dexId": "raydium", "baseToken": {"address": mint},
                    "quoteToken": {"address": quote}, "priceNative": native, "priceUsd": usd, "liquidity": {"usd": liq}}
        try:
            out = live._best_prices([pair("U", "USDC", "3", "3", 9000), pair("RUG", live.WSOL, "0.001", "0.1", 20),
                                     pair("OK", live.WSOL, "0.02", "2", 9000), pair("OK", live.WSOL, "9", "900", 10)],
                                    {"U", "RUG", "OK"})
            self.assertAlmostEqual(out["U"], 0.03)
            self.assertEqual((out["RUG"], out["OK"]), (0.001, 0.02))
            self.assertIn("RUG", live.LOW_LIQ)
            leeg = {**pair("PS", live.WSOL, "9", "900", 0), "dexId": "pumpswap"}
            live._best_prices([{**leeg, "txns": {"h1": {"buys": 0, "sells": 0}}}], {"PS"})
            self.assertIn("PS", live.LOW_LIQ)          # leeggehaald: winst telt niet
            live._best_prices([{**leeg, "txns": {"h1": {"buys": 5, "sells": 1}}}], {"PS"})
            self.assertNotIn("PS", live.LOW_LIQ)       # er wordt nog gehandeld
            self.assertNotIn("OK", live.LOW_LIQ)
        finally:
            live.SOL_USD_EST["v"] = old
            live.LOW_LIQ.clear()


class TestNoLaunch(unittest.TestCase):
    def test_only_entry_price_counts(self):
        from insiders_bot import live
        old = live.SOL_USD_EST["v"]
        live.SOL_USD_EST["v"] = 60.0
        try:
            big = {"mint": "BESTAAND1", "status": "open", "entry": 1.0, "K": {"status": "open", "x": 3.0}}
            coin = {"mint": "LAUNCH111", "status": "open", "entry": 1e-7, "K": {"status": "open", "x": 0.01}}
            self.assertTrue(live.void_if_no_launch(big))
            self.assertEqual((big["status"], big["K"]["status"]), ("ongeldig", "ongeldig"))
            self.assertFalse(live.void_if_no_launch(coin))
            leeg = {"mint": "LEEG", "status": "open", "entry": 1.4e-10, "K": {"status": "open", "x": 1450.0}}
            self.assertTrue(live.void_if_no_launch(leeg))
            self.assertEqual(leeg["K"]["status"], "ongeldig")
            self.assertFalse(live.void_if_no_launch({**leeg, "status": "open", "instap_ok": True}))
            self.assertEqual(coin["K"]["status"], "open")
        finally:
            live.SOL_USD_EST["v"] = old


class TestPriceSanity(unittest.TestCase):
    def test_jump_needs_confirmation(self):
        import tempfile
        from insiders_bot import live
        b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: 1000.0)
        self.assertEqual(b.sane_price("M", 1.0, 1000), 1.0)
        self.assertIsNone(b.sane_price("M", 50.0, 1010))       # sprong: eerst negeren
        self.assertEqual(b.sane_price("M", 52.0, 1020), 52.0)  # bevestigd
        self.assertIsNone(b.sane_price("N", None, 1000))


class TestRecurringBuyers(unittest.TestCase):
    def test_buyer_in_three_trend_coins_is_followed(self):
        import tempfile
        from insiders_bot.hunt import Hunter
        d = tempfile.mkdtemp()
        h = Hunter(helius=None, gecko=object(), data_dir=d, log=lambda *a: None)
        h.st["bundles"] = {"m1": {"w": ["GOODw1x", "nnnBOT"]}, "m2": {"w": ["GOODw1x", "nnnBOT"]},
                           "m3": {"w": ["GOODw1x", "nnnBOT", "once"]}}
        self.assertEqual(h.recurring_buyers(set()), 1)
        self.assertIn("GOODw1x", open(f"{d}/hunt_makers.txt").read())
        self.assertEqual(h.recurring_buyers(set()), 0)


class TestTraders(unittest.TestCase):
    def test_option_n_stands_apart(self):
        import tempfile
        from insiders_bot import live
        d = tempfile.mkdtemp()
        open(f"{d}/traders.txt", "w").write("# uitleg\nTRADER1  # The Doc\n")
        nu = [1000.0]
        b = live.Live("k", data_dir=d, clock=lambda: nu[0])
        b.load_makers()
        self.assertEqual(b.traders, {"TRADER1": "The Doc"})
        self.assertNotIn("TRADER1", b.makers)
        self.assertIn("TRADER1", b.wanted())
        koop = lambda m: b.on_trader("TRADER1", {"side": "buy", "mint": m, "price": 1e-7}, nu[0], nu[0])
        koop("A"); koop("A"); koop("B")
        a, fout = b.st["ntrades"]
        self.assertEqual(b.st["trades"], [])                 # andere opties merken er niets van
        nu[0] += 10
        b.n_price(a, 1e-7, nu[0]); b.n_price(fout, 1e-5, nu[0])
        self.assertEqual((a["status"], fout["status"]), ("open", "ongeldig"))
        b.on_trader("TRADER1", {"side": "sell", "mint": "A", "price": 1.5e-7}, nu[0], nu[0])
        b.n_price(a, 1.5e-7, nu[0]); b.n_price(a, 2.5e-7, nu[0])
        self.assertGreater(a["half"], 2)
        self.assertLess(a["x_uit"], 1.5)
        b.n_price(a, 1.2e-7, nu[0])
        self.assertEqual(a["status"], "dicht")
        self.assertGreater(a["pnl"], 0)
        self.assertIn("The Doc", "\n".join(b.overview_lines([], 0)))


class TestQuickEntry(unittest.TestCase):
    def test_trader_buy_and_sell_use_fresh_price(self):
        import asyncio
        import tempfile
        from insiders_bot import live
        d = tempfile.mkdtemp()
        with open(f"{d}/traders.txt", "w") as f:
            f.write("T1 # The Doc\n")
        nu = [1000.0]
        b = live.Live("k", data_dir=d, clock=lambda: nu[0])
        b.load_makers()
        px = {"M": 1e-7}
        old = live.dexscreener_prices, live.asyncio.sleep

        async def sleep(s, _s=old[1]):
            nu[0] += s
            await _s(0)
        live.dexscreener_prices, live.asyncio.sleep = (lambda ms, rpc=None: {m: px[m] for m in ms}), sleep
        try:
            b.on_trader("T1", {"side": "buy", "mint": "M", "price": 1e-7}, nu[0], nu[0])
            j, = b._quick
            asyncio.run(b.quick(b._quick.pop()))
            self.assertEqual(j["status"], "open")
            self.assertLess(j["lag_s"], 3)
            b.on_trader("T1", {"side": "sell", "mint": "M", "price": 1.4e-7}, nu[0], nu[0])
            px["M"] = 1.4e-7
            asyncio.run(b.quick(b._quick.pop()))
            self.assertAlmostEqual(j["x_uit"], 1.318, 2)
            b.on_trader("T1", {"side": "buy", "mint": "LAAT", "price": 1e-7}, nu[0] - 60, nu[0])
            self.assertEqual(len(b.st["ntrades"]), 1)
        finally:
            live.dexscreener_prices, live.asyncio.sleep = old


class TestCoinWatch(unittest.TestCase):
    def run_rounds(self, buys2=30, mc2=21000, buyers=20, sold=True):
        from insiders_bot import coinwatch as c
        t0, watch, bought = 1_000_000, {}, []
        born = "1970-01-12T13:46:40Z"            # = t0

        def gecko(path):
            if path.startswith("/new_pools"):
                return {"data": [{"attributes": {"pool_created_at": born},
                                  "relationships": {"base_token": {"data": {"id": "solana_COIN"}}}}]}
            return {"data": {"attributes": {"transactions": {"m5": {"buyers": buyers}}}}}
        old, c.new_mints = c.new_mints, lambda g: old(g, pages=1, pause=0)
        try:
            for dt, buys, mc in ((300, 99, 20000), (660, 30, 20000), (780, buys2, mc2), (960, buys2, mc2), (1100, buys2, mc2)):
                pair = {"chainId": "solana", "dexId": "pumpswap", "baseToken": {"address": "COIN"}, "pairAddress": "P",
                        "marketCap": mc, "liquidity": {"usd": 9000}, "pairCreatedAt": t0 * 1000,
                        "txns": {"m5": {"buys": buys, "sells": 10}}}
                got = c.step(watch, {}, gecko, lambda m: sold, t0 + dt, log=lambda *a: None, pairs=lambda ms: [pair])
                bought += [(dt, x["mint"]) for x in got]
        finally:
            c.new_mints = old
        return bought

    def test_buys_once_when_everything_holds(self):
        self.assertEqual(self.run_rounds(), [(960, "COIN")])

    def test_each_condition_blocks(self):
        for kw in ({"buys2": 5}, {"mc2": 12000}, {"buyers": 3}, {"sold": False}):
            self.assertEqual(self.run_rounds(**kw), [], kw)

    def test_age_counts_from_oldest_pair(self):
        from insiders_bot import coinwatch as c
        p = lambda born, buys: {"chainId": "solana", "baseToken": {"address": "A"}, "pairCreatedAt": born * 1000,
                                "txns": {"m5": {"buys": buys, "sells": 0}}}
        self.assertEqual(c.summary([p(500, 3), p(100, 1)])["A"]["born"], 100)
        self.assertEqual(c.summary([p(100, 1), p(500, 3)])["A"]["born"], 100)

    def test_paper_trade_and_overview(self):
        import tempfile
        from insiders_bot import live
        nu = [1000.0]
        b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: nu[0])
        b.load_makers()
        c = {"mint": "COIN", "mc": 20000, "kopers": 20, "leeftijd": 900}
        b.open_o(c); b.open_o(c)
        self.assertEqual(len(b.st["otrades"]), 1)
        nu[0] += 10
        b.n_price(b.st["otrades"][0], 1e-7, nu[0])
        self.assertEqual(b.st["otrades"][0]["status"], "open")
        self.assertIn("COIN", b._round_mints())
        self.assertIn("- O (", "\n".join(b.overview_lines([], 0)))


class TestTop10(unittest.TestCase):
    def maak(self, uit=()):
        from insiders_bot.models import Swap
        from insiders_bot.top10 import Top10

        class H:
            def oldest_signatures(self, a, n=1):
                return ["sig-" + a]

            def _rpc(self, m, p):
                if m == "getTransaction":
                    return {"transaction": {"message": {"accountKeys": [{"pubkey": "DEV"}]}}}
                return []

            def earliest_swaps(self, mint, n=100):
                return [Swap("s", w, mint, "buy", 1.0, 1.0, 100) for w in ("DEV", "B1", "B2")]

            def funder(self, w):
                return {"DEV": "BAAS", "B1": "BAAS", "B2": "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9"}.get(w)
        self.nu = [1_000_000.0]
        pool = lambda m: {"relationships": {"base_token": {"data": {"id": "solana_" + m}}},     # noqa: E731
                          "attributes": {"name": m, "fdv_usd": "460000", "pool_created_at": "1970-01-12T00:00:00Z"}}
        self.lijst = ["C1"] + [f"X{i}" for i in range(11)]
        d = tempfile.mkdtemp()
        t = Top10(H(), gecko=lambda p: {"data": [pool(m) for m in self.lijst]}, data_dir=d, log=lambda *a: None,
                  clock=lambda: self.nu[0])
        t.st["uit"].update({u: "0 van 8" for u in uit})
        return t, d

    def test_legt_vast_wie_erachter_zit(self):
        t, _ = self.maak(uit=("B2",))
        t.step(lambda w: {"KAS": 3.0} if w == "DEV" else {"LOS": 1.0} if w == "B1" else {})
        self.assertEqual(len(t.st["coins"]), 10)             # plek 11 en 12 doen niet mee
        self.assertEqual({a: b["soort"] for a, b in t.st["bron"].items()},
                         {"DEV": "maker", "B1": "bundel", "BAAS": "betaler", "KAS": "geld"})     # B2 viel eerder af

    def test_hele_bundel_ook_bij_eerdere_coins(self):
        from insiders_bot.models import Swap
        t, _ = self.maak()
        t.step(lambda w: {})
        for c in t.st["coins"].values():
            c.pop("heel")                                    # zoals opgeslagen door de vorige versie
        t.h.earliest_swaps = lambda mint, n=100: [Swap("s", f"W{i}", mint, "buy", 1.0, 1.0, 100) for i in range(60)]
        t.step(lambda w: {})
        self.assertEqual(sum(1 for b in t.st["bron"] if b.startswith("W")), 60)

    def test_twee_van_elke_acht(self):
        t, _ = self.maak()
        t.step(lambda w: {})

        def reeks(*tops):
            return [{"mint": f"m{i}", "maker": "DEV", "status": "dicht", "x": 0.1, "peak": p, "t_signal": self.nu[0] + i} for i, p in enumerate(tops)]
        self.assertTrue(t.mag_kopen("DEV", reeks(*[1] * 6)))
        self.assertTrue(t.mag_kopen("DEV", reeks(*[1] * 6, 2, 2)))
        self.assertTrue(t.mag_kopen("DEV", reeks(*[1] * 9, 2, 2)))                  # alleen de laatste 8 tellen
        self.assertFalse(t.mag_kopen("DEV", reeks(*[3] * 9, *[1] * 6, 2, 1)))         # veel treffers van vroeger helpen niet
        self.assertFalse(t.mag_kopen("DEV", reeks(*[1] * 7)))                       # 2 van de 8 kan niet meer
        tr = reeks(1, 1, 1, 1, 1, 1, 2, 1)
        tr[-1].update(status="open", x=1.5)
        self.assertFalse(t.mag_kopen("DEV", tr))
        self.assertEqual(t.opruimen(tr), [])                 # de laatste kan nog stijgen
        tr[-1]["peak"] = 2.1
        self.assertTrue(t.mag_kopen("DEV", tr))
        tr[-1].update(peak=1.5, status="dicht")
        self.assertTrue(t.mag_kopen("DEV", tr, lambda j: 0.1))                     # in de plus: blijft
        self.assertEqual(t.opruimen(tr, lambda j: 0.1), [])
        self.assertFalse(t.mag_kopen("DEV", tr, lambda j: -0.1))
        self.assertEqual(t.opruimen(tr, lambda j: -0.1), ["DEV"])
        self.lijst = ["C2"]
        t.step(lambda w: {})
        self.assertNotIn("DEV", t.st["bron"])                # onthouden: komt niet terug

    def test_live_koopt_volgende_launch(self):
        from insiders_bot import live
        t, d = self.maak()
        t.step(lambda w: {})
        b = live.Live("k", data_dir=d, clock=lambda: self.nu[0])
        b.load_makers()
        b.top10 = t
        self.assertIn("DEV", b.wanted())
        self.assertEqual(b.role_of("DEV"), "maker")
        oud = live.swap_of, live.created_mints, live.sol_transfers_from
        wat = {}
        live.swap_of = lambda tx, mint=None, wallet=None: wat.get("s")
        live.created_mints = lambda tx: wat.get("m", [])
        live.sol_transfers_from = lambda tx, a: wat.get("geld", [])
        try:
            tx = {"blockTime": self.nu[0]}
            wat.update(geld=[("NIEUW", 5.0), ("KLEIN", 0.01)])
            b.on_tx("DEV", tx)
            self.assertIn("NIEUW", b.wanted())
            self.assertNotIn("KLEIN", b.wanted())
            wat.clear()
            wat.update(s={"side": "buy", "mint": "LAUNCH", "price": 3e-8, "tokens": 1, "wallet": "NIEUW"}, m=["LAUNCH"])
            b.on_tx("NIEUW", tx)
            j, = b.st["ptrades"]
            self.assertEqual((j["maker"], j["mint"]), ("DEV", "LAUNCH"))
            self.nu[0] += 2
            b.n_price(j, 3.1e-8, self.nu[0])
            self.assertEqual(j["status"], "open")
            self.assertEqual(b.st["trades"], [])             # andere opties merken er niets van
            self.assertTrue(any(r.startswith("- P ") and "1 trades" in r for r in b.p_lines()))
            b.ws = None
            b.data_json()
        finally:
            live.swap_of, live.created_mints, live.sol_transfers_from = oud


class TestOptieQ(unittest.TestCase):
    def test_75_procent_op_3x_rest_op_4x(self):
        from insiders_bot import live
        d = tempfile.mkdtemp()
        with open(f"{d}/live_config.json", "w") as f:
            json.dump({"optie_q": {"wallets": ["W"], "vanaf": 100}}, f)
        b = live.Live("k", data_dir=d, clock=lambda: 1000.0)
        net = lambda x: 1e-7 * x / (1 - live.SLIPPAGE)     # noqa: E731

        def trade(maker="W", ts=200):
            t = {"mint": "M", "maker": maker, "t_signal": ts, "t_in": 300, "status": "dicht", "entry": 1e-7, "dex_checked": True,
                 "I": {"status": "open", "x": 1.0, "peak": 1.0}}
            b.st["trades"].append(t)
            return t
        t = trade()
        for x in (2.5, 1.2, 3.1):
            b.update_price(t, net(x), 1000, source="dex")
        self.assertEqual(t["I"]["status"], "dicht")          # optie I stapte al uit, Q wacht door
        self.assertEqual((t["Q"]["status"], t["Q"]["half"]), ("open", 3.1))
        b.update_price(t, net(4.2), 1000, source="dex")
        self.assertEqual(t["Q"]["status"], "dicht")
        self.assertAlmostEqual(t["Q"]["pnl"], 0.75 * live.TRADE_SOL * 2.1 + 0.25 * live.TRADE_SOL * 3.2 - 2 * live.FEE_SOL, 3)
        for ander in (trade("ANDER"), trade(ts=50)):
            b.update_price(ander, net(3.5), 1000, source="dex")
            self.assertNotIn("Q", ander)
        rug = trade()
        b.update_price(rug, net(3.5), 1000, source="dex")
        b.clock = lambda: 300 + live.MAX_HOLD_B
        rug["Q"]["x"] = 0.0
        b.tick()
        self.assertEqual(rug["Q"]["status"], "dicht")
        self.assertTrue(any(r.startswith("- Q ") and "2 trades" in r for r in b.q_lines(b.st["trades"])))


class TestSideWallets(unittest.TestCase):
    def test_tally_separates_side_wallet_from_bot(self):
        from insiders_bot.sidewallets import tally
        c = lambda *ws: {"voor": {w: [1, 1.0, 0.0, 2.0] for w in ws}}
        data = {"T1": {f"a{i}": c("SIDE", "BOT", "T1") for i in range(4)}, "T2": {f"b{i}": c("BOT") for i in range(4)}}
        rows = tally(data)["T1"]
        self.assertEqual([r["w"] for r in rows], ["SIDE", "BOT"])
        self.assertEqual((rows[0]["voor"], rows[0]["elders"], rows[0]["verkocht_na"]), (4, 0, 4))
        self.assertEqual(rows[1]["aandeel_elders"], 1.0)


class TestMakerOnderzoek(unittest.TestCase):
    def test_created_only_own_launches(self):
        from insiders_bot.makeronderzoek import created
        t = lambda ty, payer, mint, ts: {"type": ty, "feePayer": payer, "timestamp": ts, "tokenTransfers": [{"mint": mint}]}
        txs = [t("CREATE", "W", "A", 9), t("SWAP", "W", "B", 5), t("CREATE", "X", "C", 6), t("CREATE", "W", "A", 7)]
        self.assertEqual(created(txs, "W"), {"A": 7})


class TestMakersAchter(unittest.TestCase):
    def test_recurring_maker_per_trader(self):
        from insiders_bot.makersachter import recurring
        buys = {"TRADER": {"a": 12, "b": 22, "c": 35, "d": 9}, "ANDER": {"a": 50, "z": 5}}
        makers = {"a": ["M", 10], "b": ["M", 20], "c": ["M", 30], "d": ["X", 1], "z": ["X", 1]}
        r = recurring(buys, makers)
        self.assertEqual(r["ANDER"], [])
        self.assertEqual(r["TRADER"], [{"maker": "M", "coins": 3, "sec_na_launch": 2, "elders": {"ANDER": 1}}])


class TestHonderd(unittest.TestCase):
    def test_top_en_vroege_kopers(self):
        from insiders_bot.honderd import beste_pool, launchprijs, top_van, vroege_kopers
        self.assertEqual(top_van([[1, 1, 90, 1, 2, 5000], [2, 2, 4, 2, 3, 5000], [3, 9, 9, 9, 9, 10]]), (2, 3))    # piek zonder slot of handel telt niet
        S = lambda w, side, tok, sol, t: Swap("s", w, "M", side, tok, sol, t)
        self.assertEqual(launchprijs("M", [S("A", "buy", 1e9, 1e-9, 1), S("B", "buy", 100, 1, 2)]), 0.01)       # stofje telt niet
        k = vroege_kopers([S("A", "buy", 100, 1, 10), S("B", "buy", 1, 1, 11), S("A", "sell", 50, 9, 20)], 0.02)
        self.assertEqual(k, {"A": [0, 1.0, 100.0, 9.0, 50.0]})
        P = lambda dex, addr, vol: {"baseToken": {"address": "M"}, "dexId": dex, "pairAddress": addr, "volume": {"h24": vol}, "priceUsd": "1"}
        self.assertEqual(beste_pool([P("pumpfun", "c", 9), P("pumpswap", "a", 1), P("raydium", "b", 2)])["M"][0], "b")


class TestHonderdVerloop(unittest.TestCase):
    def test_verloop(self):
        from insiders_bot.honderd import Honderd
        from insiders_bot.models import Swap

        class H:
            def _rpc(self, m, p):
                return {"data": [{"signature": p[0]}]}

            def parse_signatures(self, sigs, focus=None):
                return [Swap("s", sigs[0], "COIN", "sell", 9.0, 50.0, 160), Swap("s", sigs[0], "COIN", "buy", 9.0, 1.0, 101)]
        h = Honderd(H(), data_dir=tempfile.mkdtemp())
        k = {f"W{i}": [0, 1.0, 9.0, 0.0, 0.0] for i in range(10)}
        k["WEG"] = [0, 1.0, 9.0, 1.0, 9.0]
        h.st["coins"] = {"COIN": {"x": 200, "launch": 100, "maker": "DEV", "kopers": k, "drukke_bots": ["W1"]},
                         "NEP": {"x": 200, "launch": 100, "maker": "DEV", "kopers": {}, "drukke_bots": []}}
        h.verloop()
        v = h.st["coins"]["COIN"]["verloop"]
        self.assertEqual(v["W0"], [[1, "b", 1.0, 9.0], [60, "s", 50.0, 9.0]])
        self.assertIn("DEV", v)
        self.assertFalse({"W1", "WEG"} & set(v))
        self.assertNotIn("verloop", h.st["coins"]["NEP"])


class TestWeg(unittest.TestCase):
    def test_opties_weg(self):
        from insiders_bot import live
        nu = [1_000_000.0]
        b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: nu[0])
        b.WEG = WEG
        b.open_j("COIN", ["F1"])
        self.assertFalse(b.st.get("jtrades"))
        t = {"mint": "COIN", "maker": "M", "first": nu[0], "t_signal": nu[0], "t_in": nu[0], "status": "dicht", "how": "koop", "pnl": 0.0,
             "x": 1.0, "entry": 1e-7, "dex_checked": True, "D": {"status": "koop"},
             "I": {"status": "open", "x": 1.0, "peak": 1.0}, "E": {"status": "open", "x": 1.0, "peak": 1.0},
             "K": {"status": "open", "x": 1.0, "peak": 1.0}}
        b.st["trades"].append(t)
        b.d_price(t, 1e-7, nu[0])
        b.update_price(t, 2.2e-7, nu[0])
        self.assertEqual(t["D"]["status"], "open")
        self.assertNotIn("G", t)
        self.assertNotIn("Q", t)
        self.assertEqual((t["I"]["half"] > 2, t["K"]["half"] > 2), (True, True))     # I telt door voor H, open K-trade loopt af
        r = b.report()
        for naam in "GIJKLMQ":
            self.assertNotIn(f"\n- {naam} (", r)
            self.assertNotIn(f"**Optie {naam}", r)
        for naam in "HED":
            self.assertIn(f"\n- {naam} (", r)


class TestLopend(unittest.TestCase):
    def test_index_volgt_de_lijst(self):
        from insiders_bot import live
        b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: 1e6)
        ts = b.st["trades"] = [{"mint": "A", "status": "dicht"}, {"mint": "B", "status": "open"}]
        self.assertIsNone(b.lopend("A"))
        self.assertIs(b.lopend("B"), ts[1])
        ts.append({"mint": "A", "status": "wacht"})            # tweede trade in dezelfde coin
        self.assertIs(b.lopend("A"), ts[2])
        ts[2]["status"] = "gemist"
        self.assertIsNone(b.lopend("A"))
        del ts[0]                                               # lijst ingekort: index opnieuw
        ts.append({"mint": "C", "status": "open"})
        self.assertIs(b.lopend("C"), ts[-1])
        b.st["trades"] = [{"mint": "B", "status": "dicht"}]     # andere lijst
        self.assertIsNone(b.lopend("B"))


class TestWachter(unittest.TestCase):
    def test_wijst_de_drukke_thread_aan(self):
        import threading
        import time
        from insiders_bot import wachter
        stop = []
        code = compile("def druk():\n    while not stop:\n        sum(range(1000))\n", "/x/insiders_bot/nep.py", "exec")
        g = {"stop": stop}
        exec(code, g)
        voor = wachter.cpu_per_thread()
        t = threading.Thread(target=g["druk"], daemon=True)
        t.start()
        time.sleep(0.6)
        r = wachter.drukste(voor, wachter.cpu_per_thread())
        stop.append(1)
        self.assertIn("nep.py:druk", r)
        self.assertIn("geheugen", wachter.geheugen())


class TestLP(unittest.TestCase):
    PUMP = "2DJHA6raumg7j1t5GFxzyYLij3sGoEBBsvs1wSs3pump"
    EIGEN = "yLbhE8iNyRFVNR7rLSUgxcagkERWHRBMvtLR8qkjnvS"

    def setUp(self):
        from insiders_bot import live, lpveilig
        self.lp, self.live, self.nu = lpveilig, live, [1_000_000.0]
        self.curve = lpveilig.curves(self.PUMP)[0][0]
        self.over, self.vragen = "0", []
        self.b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: self.nu[0])
        self.b.lp_plicht = True
        self.b._lp = lpveilig.Wacht(self.b.st.setdefault("lp", {}), self.rpc, lambda m: "POOL")

    def rpc(self, method, params):
        import base64
        self.vragen.append(method)
        if method == "getMultipleAccounts":
            return {"value": [{"owner": self.lp.PUMP} if a == self.curve else None for a in params[0]]}
        if method == "getAccountInfo":
            d = bytearray(300)
            d[107:139], d[203:211] = b"\7" * 32, (5000).to_bytes(8, "little")
            return {"value": {"owner": self.lp.PUMPSWAP, "data": [base64.b64encode(bytes(d)).decode(), "base64"]}}
        return {"value": {"amount": self.over}}

    def kijk(self, keer=1):
        for _ in range(keer):
            self.b.lp.onthoud(self.b.lp.kijk(self.b.lp_wachtend(), self.nu[0]))

    def test_launchpad_meteen_goed(self):
        self.assertEqual(self.lp.van_launchpad(self.rpc, [self.EIGEN, self.PUMP]), {self.PUMP: "Pump.fun"})
        self.assertRaises(RuntimeError, self.lp.van_launchpad, lambda m, p: None, [self.PUMP])

    def test_eigen_pool(self):
        self.assertTrue(self.lp.geburnd(self.rpc, "POOL"))
        self.over = "5000"
        self.assertFalse(self.lp.geburnd(self.rpc, "POOL"))
        self.assertFalse(self.lp.geburnd(lambda m, p: {"value": {"owner": "RAYDIUM", "data": ["", "base64"]}}, "POOL"))

    def trade(self, mint, **kw):
        return {"mint": mint, "maker": "M", "first": self.nu[0], "t_signal": self.nu[0] - 2, "status": "wacht", "x": None, "peak": None, **kw}

    def test_koop_wacht_op_controle(self):
        goed, fout = self.trade(self.PUMP, opt="O"), self.trade(self.EIGEN, opt="O")
        self.b.st["otrades"] = [goed, fout]
        self.over = "5000"
        for j in (goed, fout):
            self.b.n_price(j, 1e-7, self.nu[0])
            self.assertEqual(j["status"], "wacht")            # nog niet nagekeken: niet kopen
        self.kijk()
        for j in (goed, fout):
            self.b.n_price(j, 1e-7, self.nu[0])
        self.assertEqual((goed["status"], fout["status"]), ("open", "wacht"))       # pas na 4 keer kijken is "nee" echt nee
        self.kijk(3)
        self.b.n_price(fout, 1e-7, self.nu[0])
        self.assertEqual((fout["status"], fout["reden"]), ("gemist", self.live.LP_REDEN))
        n = len(self.vragen)
        self.b.st["otrades"].append(self.trade(self.EIGEN))
        self.kijk()
        self.assertEqual(len(self.vragen), n)                 # al bekend
        self.nu[0] += 700
        self.assertIsNone(self.b.lp.mag(self.EIGEN, self.nu[0]))       # een "nee" vervalt na 10 minuten, een "ja" niet
        self.assertTrue(self.b.lp.mag(self.PUMP, self.nu[0]))

    def test_alle_opties(self):
        nee = {"lp": "", "t": self.nu[0]}
        self.b.st["lp"][self.EIGEN] = nee
        d = self.trade(self.EIGEN, D={"status": "koop"})
        d["status"] = "open"
        self.b.d_price(d, 1e-7, self.nu[0])
        self.assertEqual((d["D"]["status"], d["status"]), ("gemist", "open"))      # wat al open stond loopt gewoon af
        j = self.trade(self.EIGEN)
        self.b.j_price(j, 1e-7, self.nu[0])
        self.assertEqual(j["status"], "gemist")
        t = self.trade(self.EIGEN, gecheckt=True, pool={"coin": "C", "sol": "S", "n_coin": 1e9, "n_sol": 100.0})
        self.b.optie_t.stap(t, self.nu[0])
        self.assertEqual((t["status"], t["reden"]), ("gemist", self.live.LP_REDEN))
        u = self.trade(self.EIGEN, inzet=0.25)
        self.b.optie_u.stap(u, {"px": 1e-7, "liq": 90000, "vol": 9000}, self.nu[0])
        self.assertEqual(u["status"], "gemist")


class TestOptieT(unittest.TestCase):
    def setUp(self):
        from insiders_bot import live, startkoop
        self.sk, self.nu = startkoop, [1_000_000.0]
        self.b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: self.nu[0])
        json.dump({"optie_t": {"wallets": ["GROEP"]}}, open(f"{self.b.data_dir}/live_config.json", "w"))
        self.t = self.b.optie_t

    def koop(self, eerst=0):
        pool = {"coin": "KC", "sol": "KS", "n_coin": 5e8, "n_sol": 100.0}
        j = self.t.start("GROEP", {"mint": "COIN", "sol": 80, "price": 2e-7}, pool, self.nu[0] - eerst, self.nu[0])
        j["gecheckt"] = True
        self.tik(1.1, j)
        return j

    def tik(self, sec, j, keer=None):
        """Koers naar `keer` maal de start, bij gelijk product."""
        if keer is not None:
            j["pool"].update(n_sol=100 * keer ** .5, n_coin=5e8 / keer ** .5)
        self.nu[0] += sec
        self.t.stap(j, self.nu[0])

    def test_pool_uit_tx(self):
        bal = lambda i, m, o, n: {"accountIndex": i, "mint": m, "owner": o, "uiTokenAmount": {"uiAmount": n}}
        tx = {"transaction": {"message": {"accountKeys": [{"pubkey": "GROEP", "signer": True}, {"pubkey": "A1"}, {"pubkey": "KC"},
                                                          {"pubkey": "KS"}, {"pubkey": "FEE"}]}},
              "meta": {"postTokenBalances": [bal(1, "COIN", "GROEP", 9e8), bal(2, "COIN", "POOL", 1e8), bal(3, self.sk.WSOL, "POOL", 90),
                                             bal(4, self.sk.WSOL, "FEEBAAS", 500)]}}
        self.assertEqual(self.sk.pool_van(tx, "COIN"), {"coin": "KC", "sol": "KS", "n_coin": 1e8, "n_sol": 90.0})
        self.assertIsNone(self.sk.pool_van(tx, "ANDERE"))

    def test_alles_op_2x(self):
        j = self.koop()
        self.assertEqual(j["status"], "open")
        self.assertIsNone(self.t.start("GROEP", {"mint": "COIN", "sol": 1, "price": 1}, j["pool"], self.nu[0], self.nu[0]))
        self.tik(5, j, 1.9)
        self.assertNotIn("order", j)
        self.tik(5, j, 2.2)
        self.assertEqual(j["status"], "open")             # verkoop is pas na de vertraging rond
        self.tik(1.1, j)
        self.assertEqual((j["status"], j["reden"]), ("dicht", "alles op 2x verkocht"))
        self.assertAlmostEqual(j["pnl"], 0.25 * (j["x"] - 1) - 0.004, places=3)
        self.assertIn("1 haalden 2x", self.t.regels()[0])

    def test_oude_trade_met_halve_verkoop(self):
        j = self.koop()
        j.update(half=2.0, pnl_half=0.125)
        self.tik(5, j, 2.9)
        self.assertNotIn("order", j)
        self.tik(5, j, 3.3)
        self.tik(1.1, j)
        self.assertEqual(j["reden"], "rest op 3x verkocht")

    def test_pool_leeg_tijdens_de_verkoop_is_verlies(self):
        j = self.koop()
        self.tik(5, j, 2.2)
        j["pool"].update(n_sol=0.0, n_coin=0.0)            # leeggehaald voor onze verkoop aankomt
        self.nu[0] += 1.1
        self.t.stap(j, self.nu[0])
        self.nu[0] += 6
        self.t.stap(j, self.nu[0])
        self.assertEqual(j["reden"], "pool leeggehaald")
        self.assertAlmostEqual(j["pnl"], -0.254, places=3)
        self.assertIn("0 haalden 2x", self.t.regels()[0])

    def test_bestaande_coin_is_geen_start(self):
        j = self.t.start("GROEP", {"mint": "OUD", "sol": 5, "price": 1}, {"n_coin": 1, "n_sol": 50}, self.nu[0], self.nu[0])
        j["geen_start"] = True
        self.tik(1.1, j)
        self.assertEqual(j["status"], "gemist")
        self.assertIn("+0.00 SOL · 0 trades", self.t.regels()[0])


class TestOptieV(unittest.TestCase):
    def setUp(self):
        from insiders_bot import live, vroegebots
        self.v, self.nu = vroegebots, [1_800_000_000.0]
        self.b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: self.nu[0])
        self.b.lp_plicht = False
        self.oud, live.SOL_USD_EST["v"] = live.SOL_USD_EST["v"], 60.0
        self.addCleanup(live.SOL_USD_EST.__setitem__, "v", self.oud)
        self.o = self.b.optie_v

    def pool(self, keer=1.0, start=40.0):
        """Curve waarvan de koers `keer` maal die bij `start` virtuele SOL is."""
        s = start * keer ** .5
        return {"n_sol": s, "n_coin": 32.19e9 / s, "echt": s - 30}

    def koop(self, n=5, **kw):
        j = None
        for i in range(n):
            j = self.o.koop(f"BOT{i}", "COIN", self.pool(**kw), self.nu[0], self.nu[0]) or j
        if j:
            j["gecheckt"] = True
            self.tik(1.1, j)
        return j

    def tik(self, sec, j, **kw):
        self.nu[0] += sec
        if kw:
            self.o.nieuw(j, self.pool(**kw), self.nu[0])
        self.o.stap(j, self.nu[0])

    def test_vijf_verschillende_bots(self):
        self.assertIsNone(self.koop(4))
        self.assertIsNone(self.o.koop("BOT0", "COIN", self.pool(), self.nu[0], self.nu[0]))     # dezelfde bot telt één keer
        j = self.koop(5)
        self.assertEqual(j["status"], "open")
        self.assertIsNone(self.o.koop("BOT9", "COIN", self.pool(), self.nu[0], self.nu[0]))     # elke coin één keer
        self.assertEqual(len(self.o.trades), 1)

    def test_te_duur_en_al_in_de_pool(self):
        j = self.koop(start=130.0)
        self.assertIn("te duur", j["reden"])
        self.b.st["vtrades"], self.b.st["vkijkt"] = [], {}
        for i in range(5):
            k = self.o.koop(f"BOT{i}", "COIN", {**self.pool(), "klaar": True}, self.nu[0], self.nu[0])
        self.o.stap(k, self.nu[0])
        self.assertEqual(k["reden"], "al in de pool")

    def test_helft_op_2x_rest_30_onder_de_top(self):
        j = self.koop()
        self.tik(5, j, keer=1.9)
        self.assertNotIn("order", j)
        self.tik(5, j, keer=2.2)
        self.assertNotIn("helft", j)
        self.tik(1.1, j)
        self.assertGreater(j["helft"], self.o.inzet)
        self.tik(5, j, keer=4)
        self.tik(5, j, keer=3)                                   # 25% onder de top
        self.assertNotIn("order", j)
        self.tik(5, j, keer=2.7)
        self.tik(1.1, j)
        self.assertEqual(j["reden"], "helft op 2x, rest 30% onder de top")
        self.assertGreater(j["pnl"], self.o.inzet)
        self.assertIn("1 haalden 2x", self.o.regels()[0])

    def test_stilstaande_coin_is_geen_winst(self):
        j = self.koop()
        self.tik(5, j, keer=1.7)
        self.assertGreater(self.o.waarde(j), 0.1)
        self.tik(301, j)
        self.assertLessEqual(self.o.waarde(j), 0)
        self.tik(24 * 3600, j)
        self.assertEqual((j["reden"], j["x"]), ("24 uur voorbij", 1.0))
        self.assertLess(j["pnl"], 0)

    def test_curve_betaalt_niet_meer_dan_erin_zit(self):
        j = self.koop()
        self.nu[0] += 5
        self.o.nieuw(j, {**self.pool(keer=9), "echt": 0.0}, self.nu[0])
        self.o.stap(j, self.nu[0])
        self.assertEqual(j["x"], 1.0)

    def test_logs_en_curve(self):
        import base64
        g = lambda n: int(n).to_bytes(8, "little")
        m, w = self.v.b58encode(b"\x07" * 32), self.v.b58encode(b"\x09" * 32)
        d = self.v.TRADE + b"\x07" * 32 + g(3e8) + g(9e12) + b"\x01" + b"\x09" * 32 + g(1_800_000_000) + g(40e9) + g(8e14) + g(10e9) + g(5e14)
        s, = self.v.curve_trades(["Program log: Instruction: Buy", "Program data: " + base64.b64encode(d).decode(), "Program data: xx"])
        self.assertEqual((s["mint"], s["wallet"], s["koop"], s["t"]), (m, w, True, 1_800_000_000))
        self.assertEqual(s["pool"], {"n_coin": 8e8, "n_sol": 40.0, "echt": 10.0})
        self.assertEqual(self.v.lees_curve(bytes(8) + g(8e14) + g(40e9) + g(5e14) + g(10e9) + g(1e15) + b"\0"),
                         {"n_coin": 8e8, "n_sol": 40.0, "echt": 10.0, "klaar": False})

    def test_overstap_naar_de_pool(self):
        import base64
        j = self.koop()
        mint = "Hu7o93UsaRNPFR6VYwBTZKbthdd9Yw3GgcWwZbCtpump"
        j["mint"] = mint
        curve = {"owner": self.v.PUMP, "data": [base64.b64encode(bytes(48) + b"\x01").decode(), "base64"]}
        kluis = lambda n: {"data": {"parsed": {"info": {"tokenAmount": {"uiAmount": n}}}}}
        pool = {"owner": self.v.PUMPSWAP, "data": [base64.b64encode(bytes(139) + b"\x05" * 32 + b"\x06" * 32 + bytes(50)).decode(), "base64"]}

        def rpc(method, params, cost=1):
            if method == "getAccountInfo":
                self.assertEqual(params[0], self.v.pumpswap_pool(mint))
                return {"value": pool}
            return {"value": [curve] if len(params[0]) == 1 else [kluis(2e8), kluis(85.0)]}
        self.o.rpc = rpc
        self.o.ververs()
        self.assertEqual((j["pool"]["n_coin"], j["pool"]["n_sol"]), (2e8, 85.0))
        self.tik(1, j)
        self.assertIn("order", j)


class TestOptieX(unittest.TestCase):
    def setUp(self):
        from insiders_bot import live
        self.nu = [1_800_000_000.0]
        self.b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: self.nu[0])
        self.addCleanup(live.SOL_USD_EST.__setitem__, "v", live.SOL_USD_EST["v"])
        live.SOL_USD_EST["v"] = 60.0
        self.o = self.b.optie_x

    def start(self, mint, sol=19.99):
        r = self.o.start({"mint": mint, "wallet": "MAKER", "sol": sol, "t": self.nu[0], "pool": self.pool(30 + sol)}, self.nu[0])
        for j in r or []:
            j["gecheckt"] = True
        return r

    def pool(self, sol):
        return {"n_sol": sol, "n_coin": 30 * 1.073e9 / sol, "echt": sol - 30}

    def tik(self, sec, sol=None):
        self.nu[0] += sec
        for j in self.o.actief():
            if sol:
                self.o.nieuw(j, self.pool(sol), self.nu[0])
        for j in list(self.o.actief()):
            self.o.stap(j, self.nu[0])

    def test_alleen_vaste_bedragen(self):
        self.assertIsNone(self.start("Apump"))                # 19,99 hoort juist niet op pump te eindigen
        self.assertIsNone(self.start("B", 5))
        self.assertIsNone(self.start("C", 19.753))
        self.assertEqual(len(self.start("D")), 2)
        self.assertEqual(self.start("F", 20.0)[0]["bedrag"], 20.0)   # sinds 28-12 16:33 ook precies 20
        self.assertEqual(len(self.start("Epump", 19.358)), 2)
        self.assertIsNone(self.start("D"))                    # maar een keer
        self.assertEqual({k["mint"] for k in self.o.kijkers}, {"Apump", "C"})
        self.tik(3601)
        self.assertEqual(self.o.kijkers, [])

    def test_sprong_en_verkoop(self):
        wacht, direct = self.start("D")
        self.tik(2)
        self.assertEqual((direct["status"], wacht["status"]), ("open", "wacht"))
        self.tik(45)
        self.assertEqual(wacht["status"], "open")
        self.assertLess(wacht["mc"], 6000)
        self.tik(5, 104)
        self.assertEqual(self.o.starts["D"]["sprong"][0], 52)
        self.assertTrue(self.o.starts["D"]["zoek"])
        self.tik(2)
        self.assertGreater(direct["helft"], self.o.inzet)     # helft verkocht op ruim 4x
        self.o.gevonden("D", "GROOT1", 54)
        self.assertIn("GROOT1 1x", self.o.regels()[-1])
        self.tik(5, 50)
        self.tik(2)
        self.assertEqual(direct["status"], "dicht")

    def test_leert_nieuw_bedrag(self):
        self.assertIsNone(self.start("G", 16.0))
        self.assertIsNone(self.start("H", 16.0))
        self.tik(5, 104)
        self.assertEqual(self.start("I", 16.0)[0]["bedrag"], 16.0)
        self.assertIsNone(self.start("Jpump", 16.0))

    def test_herstart_tijdens_wachten(self):
        wacht, _ = self.start("D")
        del wacht["gecheckt"]
        self.tik(47)
        self.assertEqual(wacht["status"], "wacht")
        self.tik(5)
        self.assertEqual(wacht["status"], "open")

    def test_wachten_als_maker_weg_is(self):
        wacht, direct = self.start("D")
        self.tik(2)
        self.tik(10, 30.5)
        self.assertEqual(wacht["reden"], "maker verkocht al")
        self.assertEqual(direct["status"], "open")
        wacht, _ = self.start("E")
        self.tik(5, 104)
        self.assertEqual(wacht["reden"], "sprong was er al")
        self.assertIn("X meteen kopen", self.o.regels()[1])

    def test_startkoop_uit_logs(self):
        from insiders_bot import grotestart
        from insiders_bot.vroegebots import TRADE
        g = lambda n: int(n).to_bytes(8, "little")
        d = TRADE + bytes([7]) * 32 + g(19.99e9) + g(1) + b"\1" + bytes([9]) * 32 + g(1_800_000_000) + g(50e9) + g(6e14) + g(20e9) + g(5e14)
        regel = lambda b: "Program data: " + base64.b64encode(b).decode()
        self.assertIsNone(grotestart.startkoop([regel(d)]))
        s = grotestart.startkoop([regel(grotestart.GEMAAKT + b"x"), regel(d)])
        self.assertAlmostEqual(s["sol"], 19.99)


class TestOptieW(unittest.TestCase):
    def setUp(self):
        from insiders_bot import live, volumebots
        self.v, self.nu = volumebots, [1_800_000_000.0]
        self.b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: self.nu[0])
        self.b.lp_plicht = False
        json.dump({"BOT": ["OUD"], "BOT2": []}, open(f"{self.b.data_dir}/volumebots.json", "w"))
        self.addCleanup(live.SOL_USD_EST.__setitem__, "v", live.SOL_USD_EST["v"])
        live.SOL_USD_EST["v"] = 60.0
        self.o = self.b.optie_w

    def handel(self, mint, bot="BOT", koop=True, mc=50_000):
        n = (85 * 60e9 / mc)
        return self.o.handel(bot, mint, koop, {"coin": "KC", "sol": "KS", "n_coin": n, "n_sol": 85.0}, self.nu[0], self.nu[0])

    def test_alleen_het_begin(self):
        self.assertIsNone(self.handel("BEZIG"))           # net gevolgd: eerst kijken waar hij al in zit
        self.nu[0] += 700
        self.assertIsNone(self.handel("BEZIG"))
        self.assertIsNone(self.handel("OUD"))
        self.assertIsNone(self.handel("VERKOOP", koop=False))
        self.assertIsNone(self.handel("VERKOOP"))
        self.assertIsNotNone(self.handel("NIEUW"))
        self.assertIsNone(self.handel("NIEUW"))
        self.assertIsNone(self.handel("NIEUW", bot="BOT2"))
        self.nu[0] += 700
        self.assertIsNotNone(self.handel("NIEUW2", bot="BOT2"))      # elke bot zijn eigen trades
        json.dump({"BOT": ["OUD", "OUD2"], "BOT2": []}, open(f"{self.b.data_dir}/volumebots.json", "w"))
        self.assertIsNone(self.handel("OUD2"))            # lijst later aangevuld

    def test_grens_100k_en_per_bot(self):
        self.handel("X")
        self.nu[0] += 700
        duur, goed = self.handel("DUUR", mc=101_000), self.handel("GOED", mc=95_000)
        for j in (duur, goed):
            j["gecheckt"] = True
            self.o.stap(j, self.nu[0] + 1.1)
        self.assertIn("te duur", duur["reden"])
        self.assertEqual(goed["status"], "open")
        self.nu[0] += 60
        self.o.nieuw(goed, {"n_coin": goed["pool"]["n_coin"] / 1.5, "n_sol": 85 * 1.5}, self.nu[0])
        self.o.stap(goed, self.nu[0])
        self.o.stap(goed, self.nu[0] + 1.1)
        self.assertEqual(goed["status"], "open")                 # de helft is weg, de rest loopt door
        self.assertAlmostEqual(goed["helft"], self.o.inzet * goed["peak"] / 2, places=3)
        n = goed["pool"]["n_coin"] * 1.5
        def koers(k):                                            # k keer de koers van de instap
            self.nu[0] += 5
            self.o.nieuw(goed, {"n_coin": n / k ** .5, "n_sol": 85 * k ** .5}, self.nu[0])
            self.o.stap(goed, self.nu[0])
            self.o.stap(goed, self.nu[0] + 1.1)
        koers(4)
        koers(3)
        self.assertEqual(goed["status"], "open")                 # 25% onder de top
        koers(2.7)
        self.assertEqual(goed["reden"], "helft op 2x, rest 30% onder de top")
        self.assertAlmostEqual(goed["pnl"], goed["helft"] + self.o.inzet / 2 * goed["x"] - self.o.inzet - 3 * self.o.fee, places=3)
        self.assertGreater(goed["pnl"], self.o.inzet)
        self.assertIn("BOT ", self.o.regels()[1])
        self.assertIn("(1/1)", self.o.regels()[1])
        json.dump({"BOT": ["GOED"]}, open(f"{self.b.data_dir}/volumebots_oud.json", "w"))
        self.assertIn("0 trades", self.o.regels()[0])
        self.assertEqual(goed["status"], "ongeldig")

    def test_elke_coin_een_keer_in_het_totaal(self):
        self.handel("X"), self.handel("X", bot="BOT2")
        self.nu[0] += 700
        for bot in ("BOT2", "BOT"):
            j = self.handel("SAMEN", bot=bot)
            j["gecheckt"] = True
            self.o.stap(j, self.nu[0] + 1.1)
            self.nu[0] += 5
        totaal, per_bot = self.o.regels()
        self.assertIn(" 1 trades", totaal)
        self.assertEqual([j["maker"] for j in self.o.echte()], ["BOT2"])       # de eerste bot telt
        self.assertEqual(per_bot.count("(0/1)"), 2)                            # maar per bot zien we allebei

    def test_uurbot_alles_op_4x(self):
        baas, = self.v.ALLES_OP
        self.handel("X", bot=baas)
        self.nu[0] += 700
        j = self.handel("COIN", bot=baas)
        j["gecheckt"] = True
        self.o.stap(j, self.nu[0] + 1.1)
        n = j["pool"]["n_coin"]
        def koers(k):
            self.nu[0] += 5
            self.o.nieuw(j, {"n_coin": n / k ** .5, "n_sol": 85 * k ** .5}, self.nu[0])
            self.o.stap(j, self.nu[0])
            self.o.stap(j, self.nu[0] + 1.1)
        koers(3)
        koers(1.5)
        self.assertEqual(j["status"], "open")                    # geen helft op 2x, geen 30% onder de top
        self.assertNotIn("helft", j)
        self.assertIn("(1/1)", self.o.regels()[1])
        koers(4.3)
        self.assertEqual(j["reden"], "alles op 4x verkocht")
        self.assertAlmostEqual(j["pnl"], self.o.inzet * (j["x"] - 1) - 2 * self.o.fee, places=3)
        self.assertGreater(j["pnl"], 0.7)

    def test_elk_uur_een_verse_wallet(self):
        json.dump({"BAAS": {"sol": 0.55, "nu": ["W1", self.nu[0]]}}, open(f"{self.b.data_dir}/volumebots_betalers.json", "w"))
        self.assertEqual(self.o.wallets(), {"BOT", "BOT2", "BAAS", "W1"})
        tx = lambda a, v: {"transaction": {"message": {"accountKeys": ["BAAS", a]}}, "meta": {"preBalances": [10**9, 0], "postBalances": [10**9 - v - 5000, v]}}
        self.nu[0] += 3600
        self.assertIsNone(self.o.betaald("BAAS", tx("NEP", 10_000), self.nu[0]))         # nep-overboeking met een lijkend adres
        self.assertEqual(self.o.betaald("BAAS", tx("W2", 550_000_000), self.nu[0]), "W2")
        self.assertEqual(self.o.vers["W2"][0], "BAAS")
        self.assertIn("W1", self.o.wallets())
        self.nu[0] += 9000
        self.assertEqual(self.o.wallets(), {"BOT", "BOT2", "BAAS", "W2"})                 # de nieuwste blijft, ook na uren
        json.dump({"BAAS": {"sol": 0.55, "nu": ["W3", self.nu[0]]}}, open(f"{self.b.data_dir}/volumebots_betalers.json", "w"))
        self.assertIn("W3", self.o.wallets())                                             # wissel gemist: lijst bijgewerkt
        self.assertIsNotNone(self.o.handel("BAAS", "NIEUW", True, {}, self.nu[0], self.nu[0]))

    def test_heen_en_weer(self):
        import types
        s = lambda w, side, t: types.SimpleNamespace(wallet=w, side=side, sol_amount=0.1, timestamp=t)
        r = self.v.rondes([s("A", "buy", 1), s("A", "sell", 2), s("A", "buy", 3), s("A", "sell", 4), s("B", "buy", 1), s("B", "buy", 2), s("B", "sell", 3)])
        self.assertEqual(r, {"A": [2, 2, 0.2, 0.2, 1, 4]})


class TestOptieU(unittest.TestCase):
    def setUp(self):
        from insiders_bot import coinstrategie, live
        self.u, self.nu = coinstrategie, [1_800_000_000.0]
        self.b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: self.nu[0])
        self.o = coinstrategie.Coinstrategie(self.b, 0.002)
        coinstrategie.PAUZE = 0

    def kaarsen(self, koersen, vol=lambda n: 10 + n):
        n = len(koersen)
        return [[self.nu[0] - 300 * (n - i), k, k, k, k, vol(i)] for i, k in enumerate(koersen)]

    def test_kandidaten(self):
        def pool(mint, uur=2, liq=60000, kopers=150, dex="pumpswap", quote=self.u.WSOL, vol=9000):
            return {"attributes": {"address": "P" + mint, "reserve_in_usd": str(liq), "volume_usd": {"h1": str(vol)}, "market_cap_usd": "9e5",
                                   "transactions": {"h1": {"buyers": kopers}},
                                   "pool_created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.nu[0] - uur * 3600))},
                    "relationships": {"base_token": {"data": {"id": "solana_" + mint}}, "quote_token": {"data": {"id": "solana_" + quote}},
                                      "dex": {"data": {"id": dex}}}}
        k = self.u.kandidaten([pool("GOED"), pool("JONG", uur=.9), pool("KLEIN", liq=49000), pool("STIL", kopers=99), pool("CURVE", dex="pump-fun"),
                               pool("USDC", quote="X"), pool("DOOD", vol=4000), {}], self.nu[0])
        self.assertEqual(list(k), ["GOED"])

    def test_koersbeeld(self):
        b = lambda ks, **kw: self.u.koersbeeld(self.kaarsen(ks, **kw), self.nu[0])
        op = [1.0] * 15 + [1.2, 1.4, 1.6, 1.8, 2.0]
        self.assertIsNone(b(op + [1.8, 1.6, 1.7, 1.85]))
        self.assertEqual(b(op + [1.8, 1.6, 1.7, 1.75]), "trekt nog niet aan")
        self.assertEqual(b(op + [1.9, 1.95]), "nog geen dip")
        self.assertEqual(b(op), "nog geen dip")
        self.assertEqual(b(op + [1.2, 1.9]), "te diep gezakt")
        self.assertEqual(b([1.0] * 20 + [1.2, 1.0, 1.15]), "nog niet genoeg gestegen")
        self.assertEqual(b(op + [1.8, 1.6, 1.7, 1.85], vol=lambda n: 99 - n), "volume stijgt niet")

    def test_maker_en_houders(self):
        v = self.u.mint_veilig
        self.assertIsNone(v({"mintAuthority": None, "freezeAuthority": None, "extensions": [{"extension": "metadataPointer", "state": {}}]}))
        self.assertEqual(v({"mintAuthority": "X"}), "maker kan bijmaken")
        self.assertEqual(v({"freezeAuthority": "X"}), "maker kan blokkeren")
        self.assertEqual(v({"extensions": [{"extension": "permanentDelegate", "state": {"delegate": "X"}}]}), "maker kan blokkeren")
        rek = [("a", "POOL", 500), ("b", "KLUIS", 100)] + [(f"r{i}", f"w{i}", 10) for i in range(12)] + [("z", "w0", 5)]
        deel, h = self.u.top10(rek, {"KLUIS": "Programma", "w0": self.u.SYSTEEM}, "POOL", 1000)
        self.assertAlmostEqual(deel, 0.105)
        self.assertEqual((len(h), h[0]), (10, {"r0": 10, "z": 5}))

    def koop(self, mint="COIN"):
        j = self.o.koop({"mint": mint, "pair": "P", "mc": 9e5, "kopers": 120, "liq": 60000, "oud": 7200}, .2, [{"a": 100.0}], self.nu[0])
        if j:
            self.tik(j, 1.0)
        return j

    def tik(self, j, x, liq=60000, vol=9000, sec=5, dump=False):
        self.nu[0] += sec
        self.o.stap(j, {"px": 1e-6 * x, "liq": liq, "vol": vol}, self.nu[0], dump)

    def test_helft_en_rest(self):
        j = self.koop()
        self.assertEqual((j["status"], j["x"], j["inzet"]), ("open", 0.975, 0.25))       # kosten tellen mee
        for x in (2.1, 2.1):
            self.tik(j, x)
        self.assertAlmostEqual(j["half"], 2.05, delta=.01)
        for x in (3.0, 2.4, 2.2, 2.2):
            self.assertEqual(j["status"], "open")
            self.tik(j, x)
        self.assertEqual((j["status"], j["reden"]), ("dicht", "rest 25% onder de top"))
        self.assertAlmostEqual(j["pnl"], .125 * (j["half"] - 1) + .125 * (j["x"] - 1) - .006, places=3)

    def test_alles_verkopen(self):
        for kw, reden in (({"x": .7}, "stop-loss op -25%"), ({"x": 1, "liq": 47000}, "geld uit de pool gehaald"),
                          ({"x": 1, "vol": 4000}, "handel opgedroogd"), ({"x": 1, "dump": True}, "grote houder verkocht"),
                          ({"x": 1, "sec": 3 * 3600}, "na 3 uur te weinig gebeurd")):
            j = self.koop(reden)
            self.tik(j, **kw)
            self.assertEqual(j["status"], "open")
            self.tik(j, kw["x"], liq=kw.get("liq", 60000))
            self.assertEqual((j["status"], j["reden"]), ("dicht", reden))
        j = self.koop("LEEG")
        self.tik(j, 5, liq=100)                               # hoge koers, maar er zit niets meer in de pool
        self.assertEqual(j["reden"], "pool leeggehaald")
        self.assertAlmostEqual(j["pnl"], -j["inzet"] - .004, places=3)

    def test_grenzen(self):
        for m in "ABC":
            self.koop(m)
        self.assertIsNone(self.koop("D"))                      # hooguit 3 tegelijk
        self.o.trades[0].update(status="dicht", pnl=-0.25)
        self.assertIsNone(self.koop("A"))                      # een coin maar een keer
        self.assertAlmostEqual(self.koop("D")["inzet"], 0.2)   # 20% van wat er over is

    def test_zoekronde(self):
        tijd = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.nu[0] - 9000))
        pool = {"attributes": {"address": "PAAR", "reserve_in_usd": "80000", "volume_usd": {"h1": "20000"}, "fdv_usd": "9e5",
                               "transactions": {"h1": {"buyers": 300}}, "pool_created_at": tijd},
                "relationships": {"base_token": {"data": {"id": "solana_COIN"}}, "quote_token": {"data": {"id": "solana_" + self.u.WSOL}},
                                  "dex": {"data": {"id": "pumpswap"}}}}
        k = self.kaarsen([1.0] * 15 + [1.5, 2.0, 1.6, 1.85])
        self.o.g = lambda pad: {"data": [pool]} if "trending" in pad else {"data": {"attributes": {"ohlcv_list": k[::-1]}}}
        acc = lambda wie, n: {"owner": "Tok", "data": {"parsed": {"info": {"owner": wie, "tokenAmount": {"uiAmount": n}}}}}
        db = {"COIN": {"data": {"parsed": {"info": {"supply": "1000000000", "decimals": 6, "mintAuthority": None}}}},
              "t1": acc("PAAR", 700), "t2": acc("WIE", 100), "WIE": {"owner": self.u.SYSTEEM, "data": ["", "base64"]}, "PAAR": {"owner": "Amm", "data": ["", "base64"]}}
        def rpc(m, p, cost=1):
            return {"value": [{"address": "t1"}, {"address": "t2"}] if m == "getTokenLargestAccounts" else [db.get(a) for a in p[0]]}
        self.b.optie_t.rpc = rpc
        (c, deel, h), = self.o.zoek(self.nu[0])
        self.assertAlmostEqual(deel, 0.1)
        j = self.o.koop(c, deel, h, self.nu[0])
        self.assertFalse(self.o.gedumpt(j))
        db["t2"] = acc("WIE", 40)
        self.assertTrue(self.o.gedumpt(j))
        self.assertIn("- U (", self.o.regels()[0])


class TestOptieR(unittest.TestCase):
    def setUp(self):
        from insiders_bot import live
        self.live, self.nu = live, [1_000_000.0]
        self.b = live.Live("k", data_dir=tempfile.mkdtemp(), clock=lambda: self.nu[0])
        self.b.load_makers()
        self.b.st["rwatch"] = {"COIN": {"maker": "DEV", "born": 990_000, "t": 999_000}}
        self.oud, self.s = live.swap_of, {"side": "buy", "mint": "COIN", "price": 1e-6, "sol": 2.0, "tokens": 1, "wallet": "DEV"}
        live.swap_of = lambda tx, mint=None, wallet=None: self.s if mint in (None, self.s["mint"]) else None

    def tearDown(self):
        self.live.swap_of = self.oud

    def test_eerste_bijkoop_geeft_een_koop(self):
        b, tx = self.b, {"blockTime": self.nu[0]}
        self.assertNotIn("DEV", b.wanted())                  # eigen verbinding, de andere opties merken er niets van
        self.s["side"] = "sell"
        b.on_maker("DEV", tx, self.nu[0], self.nu[0])
        self.assertFalse(b.__dict__.get("_rkoop"))
        self.s["side"] = "buy"
        b.on_maker("DEV", tx, self.nu[0], self.nu[0])
        b.on_maker("DEV", tx, self.nu[0], self.nu[0])
        (mint, maker, s, ts, opties), = b._rkoop                     # alleen de eerste
        j = b.open_r(mint, maker, s, ts, 3.0, 0.0)
        self.assertIsNone(b.open_r(mint, maker, s, ts, 3.0, 0.0))        # een coin maar een keer
        self.nu[0] += 4
        b.n_price(j, 1.01e-6, self.nu[0])
        self.assertEqual(j["status"], "open")
        self.assertEqual(opties, ["R", "S"])
        self.assertIn("- R (maker koopt", b.r_lines()[0])
        self.assertIn("- S (2e inkoop", b.r_lines()[1])

    def koop(self, saldo):
        """Draait _makers_kopen even met dit saldo (erin, eruit, eerdere kopen)."""
        import asyncio
        from insiders_bot import makerkoop
        b, oud = self.b, makerkoop.saldo
        b.rh, makerkoop.saldo = None, lambda *a: saldo

        async def quick(j):
            pass
        b.quick = quick

        async def kort():
            t = asyncio.create_task(b._makers_kopen())
            await asyncio.sleep(0.8)
            t.cancel()
        b.on_maker("DEV", {}, self.nu[0], self.nu[0])
        try:
            asyncio.run(kort())
        finally:
            makerkoop.saldo = oud

    def test_optie_s(self):
        b = self.b
        self.koop((1.0, 0.0, 0))                              # pas zijn eerste inkoop: R koopt, S wacht op de tweede
        self.assertEqual((len(b.st["rtrades"]), b.st.get("strades")), (1, None))
        self.koop((2.0, 5.0, 1))                              # tweede inkoop na verkopen: S koopt, R niet nog eens
        self.assertEqual((len(b.st["rtrades"]), len(b.st["strades"])), (1, 1))
        self.assertEqual(b.st["strades"][0]["opt"], "S")
        self.koop((3.0, 5.0, 2))
        self.assertEqual(len(b.st["strades"]), 1)

    def test_verkocht_dan_alleen_s(self):
        self.koop((2.0, 1.0, 1))
        self.assertEqual((self.b.st["rtrades"], len(self.b.st["strades"])), ([], 1))

    def test_eigen_verbinding(self):
        import asyncio, sys, types
        b, nu = self.b, self.nu
        berichten = [{"id": 1, "result": 77}, {"method": "logsNotification", "params": {"subscription": 77, "result": {
            "value": {"err": None, "signature": "sig", "logs": ["Program log: Instruction: Buy"]}}}}]

        class WS:
            verstuurd = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def send(self, m):
                WS.verstuurd.append(json.loads(m))

            async def recv(self):
                if berichten:
                    return json.dumps(berichten.pop(0))
                await asyncio.sleep(60)
        b.get_tx = lambda sig: {"blockTime": nu[0]}
        nep = types.SimpleNamespace(connect=lambda *a, **k: WS())
        echt = sys.modules.get("websockets")
        sys.modules["websockets"] = nep

        async def kort():
            taak = asyncio.create_task(b._makers_volgen(self.live.ws_deel("DEV", self.live.R_DELEN)))
            await asyncio.sleep(0.4)
            taak.cancel()
        try:
            asyncio.run(kort())
        finally:
            if echt:
                sys.modules["websockets"] = echt
            else:
                del sys.modules["websockets"]
        self.assertEqual(WS.verstuurd[0]["params"][0], {"mentions": ["DEV"]})
        self.assertEqual(b._rkoop[0][:2], ("COIN", "DEV"))

    def test_abonnementen_verdeeld_over_verbindingen(self):
        import asyncio
        b, live = self.b, self.live
        namen = {f"W{i:04d}" for i in range(3000)}
        b.wanted = lambda: namen
        per = {}

        class WS:
            def __init__(self, deel):
                self.deel = deel

            async def send(self, m):
                m = json.loads(m)
                per.setdefault(self.deel, []).append(m)
        b.wss = {d: WS(d) for d in range(live.WS_DELEN - 1)}           # laatste deel nog niet verbonden
        asyncio.run(b._sync_subs())
        self.assertNotIn(live.WS_DELEN - 1, per)
        b.wss[live.WS_DELEN - 1] = WS(live.WS_DELEN - 1)
        asyncio.run(b._sync_subs())
        self.assertEqual(sum(map(len, per.values())), 3000)
        self.assertLess(max(map(len, per.values())), 1000)
        i = per[0][0]["id"]
        a = per[0][0]["params"][0]["mentions"][0]
        b._op_antwoord(0, {"id": i, "error": {"code": -32006}})
        self.assertNotIn(a, b.watching)                                  # geweigerd: volgende ronde opnieuw
        b._op_antwoord(0, {"id": per[0][1]["id"], "result": 9})
        a = b.subs[0, 9]
        b.wanted = lambda: namen - {a}
        asyncio.run(b._sync_subs())
        self.assertNotIn((0, 9), b.subs)

    def test_maker_die_al_verkocht_niet(self):
        self.assertIsNone(self.b.open_r("COIN", "DEV", self.s, self.nu[0], 5.0, 0.2))
        self.assertEqual(self.b.st["rtrades"], [])

    def test_makers_opzoeken(self):
        from insiders_bot import makerkoop

        class H:
            def oldest_signatures(self, a, n=1):
                return ["sig"]

            def _rpc(self, m, p):
                if m == "getTransaction":
                    return {"blockTime": 999_500, "transaction": {"message": {"accountKeys": ["DEV2"]}}}
                return []
        w = {"OUD": {"maker": "X", "born": 1, "t": 1}}
        self.assertEqual(makerkoop.bijwerken(w, {"NIEUW": 999_900, "VER": 5}, H(), {}, self.nu[0]), 1)
        self.assertEqual(makerkoop.makers(w), {"DEV2": ["NIEUW"]})
        self.assertEqual(makerkoop.bijwerken(w, {"NIEUW": 999_900}, H(), {}, self.nu[0]), 0)       # niet nog eens


class TestDNareken(unittest.TestCase):
    def test_speel(self):
        from insiders_bot.dnareken import speel
        c = [[0, 1, 1, 1, 1], [60, 1, 2.3, .9, 2], [120, 2, 2.2, .1, .1]]
        self.assertEqual(speel(c, 30)[:2], (2.0, "2x"))
        self.assertEqual(speel([c[0], [60, 1, 2.3, .1, .1]], 30)[1], "stop")      # beide in één minuut = stop
        self.assertEqual(speel(c, 30, "hoog", 60)[1], "stop")                     # een minuut later = duurder erin
        self.assertIsNone(speel([[9000, 1, 1, 1, 1]], 30))


class TestLaunchcheck(unittest.TestCase):
    def test_coin(self):
        from types import SimpleNamespace as N
        from insiders_bot.launchcheck import coin
        class H:
            def _rpc(self, m, p): return {"data": [{"signature": "a", "blockTime": 100, "slot": 7}, {"signature": "b", "blockTime": 103, "slot": 9}]}
            def parse_signatures(self, s, focus=None):
                return [N(signature="b", timestamp=103, side="buy", sol_amount=1.0, token_amount=4.0, wallet="WALLETxx")]
        r = coin(H(), "M")
        self.assertEqual((r["t0"], r["slot0"], r["swaps"]), (100, 7, [[3, 9, 1, "b", 1.0, .25, "WALLET"]]))


if __name__ == "__main__":
    unittest.main()
