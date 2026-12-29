#!/usr/bin/env python3
"""Insiders bot (Solana), alleen lezen.

Gebruik:
  python3 insiders.py demo                       # test zonder API key
  python3 insiders.py scan winners.txt           # rangschik wallets
  python3 insiders.py watch watchlist.txt        # meld nieuwe trades
  python3 insiders.py paper watchlist.txt        # meld + gesimuleerd meekopen (geen echt geld)
  python3 insiders.py paper-report               # stand van de papertrading
  python3 insiders.py demo-paper                 # papertrading testen met nepdata

Zet je gratis Helius key in de omgeving: export HELIUS_API_KEY=...
"""
import argparse
import csv
import os
import sys
import time

from insiders_bot import scoring, watcher
from insiders_bot.paper import PaperTrader, Settings
from insiders_bot.demo import DemoSource, make_demo
from insiders_bot.sources import DexScreenerSource, HeliusSource


def read_list(path):
    return [l.split("#")[0].strip() for l in open(path) if l.split("#")[0].strip()]


def print_ranking(ranked, top, out_csv=None):
    print(f"{'#':>3} {'wallet':46} {'score':>6} {'hits':>4} {'gem.pos':>7} {'winst SOL':>10} {'ROI':>6}  opmerkingen")
    for i, s in enumerate(ranked[:top], 1):
        avg = sum(s.ranks) / len(s.ranks)
        print(f"{i:>3} {s.wallet:46} {s.score:>6} {s.hits:>4} {avg:>7.1f} {s.profit:>10.2f} {s.roi:>5.1f}x  {', '.join(s.flags)}")
    if out_csv:
        with open(out_csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["wallet", "score", "hits", "avg_rank", "sol_in", "sol_out", "profit", "roi", "flags", "tokens"])
            for s in ranked:
                w.writerow([s.wallet, s.score, s.hits, round(sum(s.ranks) / len(s.ranks), 1), round(s.sol_in, 3),
                            round(s.sol_out, 3), round(s.profit, 3), round(s.roi, 2), ";".join(s.flags), ";".join(s.tokens)])
        print(f"\nOpgeslagen in {out_csv}")


def helius():
    key = os.getenv("HELIUS_API_KEY")
    if not key:
        sys.exit("Zet eerst HELIUS_API_KEY (gratis via https://dashboard.helius.dev).")
    return HeliusSource(key)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("demo")
    sc = sub.add_parser("scan")
    sc.add_argument("winners", help="bestand met token mints die fors gestegen zijn, één per regel")
    sc.add_argument("--pages", type=int, default=10, help="pagina's van 100 swaps per token")
    sc.add_argument("--top", type=int, default=25)
    sc.add_argument("--min-hits", type=int, default=scoring.MIN_HITS)
    sc.add_argument("--csv", default="kandidaten.csv")
    sc.add_argument("--watchlist", default="watchlist.txt", help="schrijf top-wallets hierheen")
    wa = sub.add_parser("watch")
    wa.add_argument("watchlist")
    wa.add_argument("--interval", type=int, default=30)
    pa = sub.add_parser("paper", help="watch + gesimuleerd meekopen")
    pa.add_argument("watchlist")
    pa.add_argument("--interval", type=int, default=30)
    for name, d in Settings().__dict__.items():
        pa.add_argument("--" + name.replace("_", "-"), type=type(d) if not isinstance(d, bool) else lambda v: v.lower() in ("1", "true", "ja"), default=d)
    sub.add_parser("paper-report")
    sub.add_parser("auto-scan", help="zoek zelf winnaars + insiders (voor GitHub Actions)")
    sub.add_parser("financiers", help="kijk wat de financiers in data/financiers.txt nu doen")
    dp = sub.add_parser("dump", help="wie verkocht het meest bij de top/rug van een coin")
    dp.add_argument("mint")
    gp = sub.add_parser("geld", help="waar ging de winst van de dumpers heen (na `dump`)")
    gp.add_argument("mint")
    bp = sub.add_parser("bronnen", help="wie stuurde SOL naar een verzamel-wallet, en uit welke coins")
    bp.add_argument("mint")
    cp = sub.add_parser("callers", help="insiders achter callers: winst in 2+ van hun coins")
    cp.add_argument("mint")
    op = sub.add_parser("herkomst", help="hoe kwam wallet aan tokens: 'wallet:mint wallet:mint'")
    op.add_argument("mint")
    sub.add_parser("devs", help="zoek devs die hun eigen bundel financieren (alle coins in data/early)")
    sub.add_parser("makers", help="launches van makers volgen + papertrades (elke paar minuten)")
    vp = sub.add_parser("verkoopcheck", help="kun je deze coins echt verkopen (contract, kopers tegenover verkopers)")
    vp.add_argument("mints", nargs="+")
    tw = sub.add_parser("topwallets", help="gerealiseerde winst van bekende topwallets narekenen")
    tw.add_argument("wallets", nargs="+")
    sw = sub.add_parser("sidewallets", help="onderzoek: verborgen side wallets van traders zoeken")
    sw.add_argument("wallets", nargs="+")
    mo = sub.add_parser("makeronderzoek", help="onderzoek: een coin-maker uitpluizen")
    mo.add_argument("wallets", nargs="+")
    ma = sub.add_parser("makersachter", help="onderzoek: zit er een vaste coin-maker achter een trader")
    ma.add_argument("wallets", nargs="+")
    cp = sub.add_parser("connecties", help="met welke wallets hoort deze wallet samen, en wie neemt het over")
    cp.add_argument("wallets", nargs="+")
    sub.add_parser("top10", help="proef: de top 10 van de 24-uurs-trend en wie erachter zit")
    sub.add_parser("lpcheck", help="welke coins kwamen van een launchpad (LP niet leeg te halen)")
    wd = sub.add_parser("walletdiep", help="onderzoek: hele geschiedenis van een wallet, compact bewaard")
    wd.add_argument("wallets", nargs="+")
    bs = sub.add_parser("botstart", help="onderzoek: hoe snel na de start van een coin begint een volumebot")
    bs.add_argument("wallets", nargs="+")
    bg = sub.add_parser("botgrafiek", help="onderzoek: koersverloop vanaf de eerste koop van een volumebot")
    bg.add_argument("wallets", nargs="+")
    bm = sub.add_parser("botmakers", help="onderzoek: wie maakte en betaalde de coins van een volumebot")
    bm.add_argument("wallets", nargs="+")
    lc = sub.add_parser("launchcheck", help="koersverloop in de eerste minuten van een coin")
    lc.add_argument("mints", nargs="+")
    dn = sub.add_parser("dnareken", help="optie D naspelen met 1-minuutkoersen")
    dn.add_argument("wallets", nargs="+")
    sub.add_parser("honderd", help="onderzoek: coins die 100x deden en wie er vroeg in zat")
    ap2 = sub.add_parser("activiteit", help="op welke uren zijn deze wallets actief")
    ap2.add_argument("wallets", nargs="*")
    sub.add_parser("herbereken", help="live-trades opnieuw naspelen met volledige koersgrafiek (GeckoTerminal)")
    gp = sub.add_parser("groepen", help="groepenkaart: welke financiers betalen steeds de bundels")
    gp.add_argument("--coins", type=int, default=40)
    sub.add_parser("live", help="altijd-aan bot voor een eigen server (websocket, testmodus)")
    gr = sub.add_parser("groep", help="winst van alle wallets die een financier betaalde")
    gr.add_argument("mint", nargs="?", default="")
    tr = sub.add_parser("trace", help="spoorzoeker: wie zit achter de bundel van een coin")
    tr.add_argument("mint")
    sub.add_parser("replay", help="testronde: insidertrades naspelen met echte prijzen (voor GitHub Actions)")
    sub.add_parser("demo-paper")
    a = p.parse_args()

    dex, cache = DexScreenerSource(), {}

    def info(mint, ttl=10):
        hit = cache.get(mint)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            val = dex.token_info(mint)
        except Exception:
            val = hit[1] if hit else None
        cache[mint] = (time.time(), val)
        return val

    if a.cmd == "groep":
        from insiders_bot import groupcheck
        from insiders_bot.financiers import _read
        from insiders_bot.sources import SOL_USD
        SOL_USD["price"] = (info("So11111111111111111111111111111111111111112") or {}).get("price_usd") or 0
        h = helius()
        addrs = a.mint.replace(",", " ").split() or [x for x, _ in _read("data/financiers.txt")]
        notes = dict(_read("data/financiers.txt"))
        for addr in addrs:
            groupcheck.check_group(h, addr, "data", note=notes.get(addr, ""))
        return

    if a.cmd == "dump":
        from insiders_bot import dumpers
        from insiders_bot.sources import SOL_USD
        SOL_USD["price"] = (info("So11111111111111111111111111111111111111112") or {}).get("price_usd") or 0
        for m in a.mint.replace(",", " ").split():
            dumpers.run(helius(), m, "data")
            from insiders_bot import moneytrail
            moneytrail.run(helius(), m, "data")
        return

    if a.cmd == "geld":
        from insiders_bot import moneytrail
        for m in a.mint.replace(",", " ").split():
            moneytrail.run(helius(), m, "data")
        return

    if a.cmd == "bronnen":
        from insiders_bot import sources_in
        for x in a.mint.replace(",", " ").split():
            sources_in.run(helius(), x, "data")
        return

    if a.cmd == "callers":
        from insiders_bot import callers
        from insiders_bot.sources import SOL_USD
        SOL_USD["price"] = (info("So11111111111111111111111111111111111111112") or {}).get("price_usd") or 0
        callers.run(helius(), a.mint.replace(",", " ").split(), "data")
        return

    if a.cmd == "herkomst":
        from insiders_bot import origin
        for pair in a.mint.split():
            w, m = pair.split(":")
            origin.run(helius(), w, m)
        return

    if a.cmd == "devs":
        import glob
        import json
        from insiders_bot import devfinder
        from insiders_bot.models import Swap
        files = sorted(glob.glob("data/early/*.json"), key=os.path.getmtime, reverse=True)
        early = {os.path.basename(f)[:-5]: [Swap(**d) for d in json.load(open(f))] for f in files}
        devfinder.run(helius(), early, "data", budget=60)
        return

    if a.cmd == "topwallets":
        from insiders_bot import topwallets
        topwallets.run(helius(), a.wallets, "data")
        return
    if a.cmd == "sidewallets":
        from insiders_bot import sidewallets
        sidewallets.run(helius(), a.wallets, "data")
        return
    if a.cmd == "makeronderzoek":
        from insiders_bot import makeronderzoek
        for w in a.wallets:
            makeronderzoek.run(helius(), w, "data")
        return
    if a.cmd == "makersachter":
        from insiders_bot import makersachter
        makersachter.run(helius(), a.wallets, "data")
        return
    if a.cmd == "connecties":
        from insiders_bot import connecties
        for w in a.wallets:
            connecties.run(helius(), w, "data")
        return
    if a.cmd == "lpcheck":
        import gzip
        import json
        from insiders_bot import lpveilig
        h = helius()
        d = json.load(gzip.open("data/server/data.json.gz"))
        ms = sorted({t["mint"] for k in ("trades", "otrades", "ptrades", "ntrades", "rtrades", "strades", "ttrades", "utrades")
                     for t in d.get(k, []) if t["t_signal"] >= 1798026600 and not t["mint"].endswith("BAGS")})
        van = lpveilig.van_launchpad(h._rpc, ms)
        json.dump({"van": van, "rest": [m for m in ms if m not in van]}, open("data/lpcheck.json", "w"))
        print(len(ms), "coins,", len(van), "van een launchpad")
        return
    if a.cmd == "walletdiep":
        from insiders_bot import walletdiep
        walletdiep.run(helius(), a.wallets, "data")
        return
    if a.cmd == "botstart":
        from insiders_bot import botstart
        if a.wallets == ["zoek"]:
            botstart.zoek(helius())
        else:
            botstart.run(helius(), a.wallets, "data")
        return
    if a.cmd == "botgrafiek":
        from insiders_bot import botstart
        if a.wallets[0] == "volumebots":
            from insiders_bot import volumebots
            volumebots.zoek(helius())
            return
        if a.wallets[0] == "grotestart":
            from insiders_bot import grotestart
            grotestart.terug(helius(), *map(float, a.wallets[1:4]))
            return
        if a.wallets[0] == "curvebot":
            from insiders_bot import curvebot
            if a.wallets[1] == "zoek":
                curvebot.zoek(helius(), a.wallets[2])
                return
            if a.wallets[1] == "score":
                curvebot.poolscore(helius(), *a.wallets[2:4])
                return
            for w in a.wallets[1:]:
                curvebot.run(helius(), *[f(x) for f, x in zip((str, float), w.split(":"))])
            return
        if a.wallets[0] == "lp":
            import json
            from insiders_bot import lpveilig
            h, uit = helius(), {}
            van = lpveilig.van_launchpad(h._rpc, a.wallets[1:])
            for m in a.wallets[1:]:
                try:
                    p = None if m in van else lpveilig.hoofdpool(m)
                    uit[m] = van.get(m) or ("geburnd" if p and lpveilig.geburnd(h._rpc, p) else "")
                except Exception as e:
                    uit[m] = type(e).__name__
            json.dump(uit, open("data/volumebots_lp.json", "w"))
            print(uit)
            return
        if a.wallets[0] == "overgeslagen":
            botstart.overgeslagen(helius(), a.wallets[1])
            return
        if a.wallets[0] == "tegoed":      # wat zegt Helius zelf? (1 verzoek, sleutel nooit in de uitvoer)
            import json as j
            import urllib.error
            import urllib.request
            h = helius()
            try:
                r = urllib.request.urlopen(urllib.request.Request(
                    f"https://mainnet.helius-rpc.com/?api-key={h.key}", headers={"Content-Type": "application/json"},
                    data=j.dumps({"jsonrpc": "2.0", "id": 1, "method": "getSlot"}).encode()), timeout=20)
                code, tekst = r.status, r.read()
            except urllib.error.HTTPError as e:
                code, tekst = e.code, e.read()
            print("HELIUS", code, tekst.decode(errors="replace").replace(h.key, "***")[:400])
            return
        if a.wallets[0] == "app":
            for w in a.wallets[2:]:
                botstart.viaapp(helius(), w, a.wallets[1])
            return
        if a.wallets[0] == "voorpool":
            for w in a.wallets[1:]:
                botstart.voorpool(helius(), w, max_coins=40)
            return
        botstart.grafiek(a.wallets, "data")
        return
    if a.cmd == "botmakers":
        from insiders_bot import botstart
        botstart.makers(helius(), a.wallets, "data")
        return
    if a.cmd == "launchcheck":
        from insiders_bot import launchcheck
        launchcheck.run(helius(), a.mints, "data")
        return
    if a.cmd == "dnareken":
        from insiders_bot import dnareken
        dnareken.run(a.wallets, "data")
        return
    if a.cmd == "honderd":
        from insiders_bot.honderd import Honderd
        Honderd(helius()).run()
        return
    if a.cmd == "top10":
        from insiders_bot.hunt import Hunter
        from insiders_bot.top10 import Top10
        h = helius()
        os.makedirs("data/top10proef", exist_ok=True)       # eigen map: de server bewaart zijn stand in data/top10_state.json
        t = Top10(h, data_dir="data/top10proef")
        t.step(Hunter(h, data_dir="data").outflows_cheap)
        return
    if a.cmd == "activiteit":
        from insiders_bot import activiteit
        import json as _json
        cfg = _json.load(open("data/live_config.json"))
        activiteit.run(helius().key, a.wallets or cfg["goede_bronnen"] + list(cfg.get("bron_tot", {})), "data")
        return
    if a.cmd == "verkoopcheck":
        from insiders_bot import verkoopcheck
        verkoopcheck.run(helius(), a.mints, "data")
        return
    if a.cmd == "herbereken":
        from insiders_bot import herbereken
        herbereken.run("data")
        return
    if a.cmd == "groepen":
        from insiders_bot import groups
        h = helius()
        groups.fill_funding(h, "data", budget_coins=a.coins)
        out = groups.build("data", helius=h)
        print(open("data/GROEPEN.md").read())
        return

    if a.cmd == "live":
        from insiders_bot import live
        live.main("data", os.path.dirname(os.path.abspath(__file__)))
        return

    if a.cmd == "makers":
        from insiders_bot import makers
        makers.run(helius(), "data")
        return

    if a.cmd == "financiers":
        from insiders_bot import financiers
        financiers.watch(helius(), "data")
        return

    if a.cmd == "trace":
        from insiders_bot.trace import trace, trace_wallet
        os.makedirs("data", exist_ok=True)
        h = helius()
        for addr in a.mint.replace(",", " ").split():
            # coin (mint) of wallet? Een mint heeft een token-supply, een wallet niet.
            try:
                h.token_supply(addr)
                is_mint = True
            except Exception:
                is_mint = False
            if not is_mint:
                # Misschien een pool-adres (zoals in de DexScreener-link): zoek de coin erbij
                base = dex.pair_base(addr)
                if base:
                    print(f"{addr[:8]} is een pool; coin = {base}")
                    addr, is_mint = base, True
            if is_mint:
                trace(h, addr, "data")
            else:
                trace_wallet(h, addr, "data")
        return

    if a.cmd in ("auto-scan", "replay"):
        import json
        os.makedirs("data", exist_ok=True)
        if a.cmd == "auto-scan":
            from insiders_bot.pipeline import auto_scan
            from insiders_bot.sources import GeckoTerminalSource, PeakFinder, PumpFunSource
            auto_scan(helius(), dex, "data", extra_sources=(GeckoTerminalSource(), PumpFunSource()),
                      peak_finder=lambda cache: PeakFinder(cache, budget=80))
            from insiders_bot import financiers
            financiers.watch(helius(), "data")
        else:
            from insiders_bot import replay
            from insiders_bot.sources import SOL_USD
            SOL_USD["price"] = (info("So11111111111111111111111111111111111111112") or {}).get("price_usd") or 0
            wl = read_list("data/watchlist.txt") if os.path.exists("data/watchlist.txt") else []
            state = replay.run_round(helius(), wl, replay.load("data/replay_state.json"))
            json.dump(state, open("data/replay_state.json", "w"), indent=1)
            open("data/RAPPORT.md", "w").write(replay.report(state))
            print(replay.report(state))
        return

    if a.cmd == "demo-paper":
        from insiders_bot.demo import run_paper_demo
        run_paper_demo()
        return

    if a.cmd == "paper-report":
        print(PaperTrader(price_fn=info).report())
        return

    if a.cmd == "paper":
        st = Settings(**{k: getattr(a, k) for k in Settings().__dict__})
        trader = PaperTrader(st, price_fn=info)
        print("PAPERTRADING: er wordt niets echt gekocht. Instellingen:", st)
        try:
            watcher.watch(helius(), read_list(a.watchlist), a.interval, info, trader)
        except KeyboardInterrupt:
            print("\n" + trader.report())
        return

    if a.cmd == "demo":
        ranked = scoring.rank_wallets(make_demo())
        print("DEMO met nepdata (Insider1-3 zijn bewust verstopt):\n")
        print_ranking(ranked, 10)
        print("\nDemo watcher, 3 rondes:")
        src, state = DemoSource(), {}
        for _ in range(3):
            watcher.poll_once(src, [ranked[0].wallet], state)
        return

    if a.cmd == "scan":
        src, data = helius(), {}
        for mint in read_list(a.winners):
            print(f"Ophalen swaps voor {mint} ...", flush=True)
            data[mint] = src.swaps_for_address(mint, limit=100, pages=a.pages)
            print(f"  {len(data[mint])} swaps")
        ranked = scoring.rank_wallets(data, min_hits=a.min_hits)
        print()
        print_ranking(ranked, a.top, a.csv)
        good = [s.wallet for s in ranked[:a.top] if "waarschijnlijk bot" not in s.flags]
        with open(a.watchlist, "w") as f:
            f.write("\n".join(good) + "\n")
        print(f"{len(good)} wallets in {a.watchlist}. Volgen: python3 insiders.py watch {a.watchlist}")
        return

    if a.cmd == "watch":
        watcher.watch(helius(), read_list(a.watchlist), a.interval, info)


def _log_credits():
    from insiders_bot import sources
    c = sources.credits_used()
    if not c:
        return
    print(f"Helius-credits deze run: {c:,} (enhanced {sources.CREDITS['enhanced']}, "
          f"oudste-tx {sources.CREDITS['gtfa']}, rpc {sources.CREDITS['rpc']})")
    d = os.environ.get("DATA_DIR", "data")
    if os.path.isdir(d):
        new = not os.path.exists(f"{d}/credits.csv")
        with open(f"{d}/credits.csv", "a") as f:
            if new:
                f.write("tijd_utc,commando,credits\n")
            f.write(f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime())},{' '.join(sys.argv[1:2])},{c}\n")


if __name__ == "__main__":
    try:
        main()
    finally:
        _log_credits()
