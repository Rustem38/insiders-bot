"""Live-bot voor op een eigen server (alleen testmodus, geen echt geld, geen private keys).

Waarom: GitHub Actions kijkt hooguit elke 30 minuten. Deze bot staat altijd aan en hoort via de
Helius-websocket binnen ongeveer een seconde dat een dev/maker iets doet.

Werking:
1. Abonneert op alle makers uit data/financiers.txt (logsSubscribe, Helius gratis plan).
2. Bij een transactie van een maker (getTransaction, 1 credit):
   - maakt hij een nieuwe coin           -> launch-signaal;
   - stuurt hij >= 3 verse wallets ongeveer hetzelfde bedrag -> die wallets volgen (24 uur);
   - koopt een gevolgde wallet een coin  -> launch-signaal.
3. Launch-signaal: we volgen de swaps van die coin. De EERSTE swap na onze reactietijd
   (detectie + EXEC_DELAY) is onze instapprijs, plus 3% slippage. Zo meten we eerlijk hoe snel we zijn.
4. Verkopen (papier): op 2x, bij 0,6x, na 2 uur, of zodra de maker of zijn wallets verkopen.
5. Harde limiet op credits per uur, zodat het gratis tegoed niet opraakt.

Uitkomst: data/LIVE.md en data/live_state.json. Met een GitHub-token (optioneel) zet de bot
LIVE.md elke 15 minuten in de branch 'live' van de repo, zodat Claude meekijkt.
"""
import asyncio
import base64
import builtins
import html
import json
import re
import os
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import chainprice
from .groups import KNOWN_EXCHANGES
from . import coinwatch, lpveilig, makerkoop
from .coinstrategie import Coinstrategie
from .startkoop import Startkoop
from .groepstart import Groepstart
from .volumebots import Volumestart
from .vroegebots import Vroegebots
from .makers import (FEE_SOL, FOLLOW_FOR, MAX_HOLD, SLIPPAGE, STOP_LOSS, TAKE_PROFIT, TRADE_SOL,
                     find_fresh_groups)

WSOL = "So11111111111111111111111111111111111111112"
SKIP_MINTS = {WSOL, "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn",
              "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
EXEC_DELAY = 1.0          # seconden die een echte koop extra zou kosten (versturen + blok)
PRICE_EVERY = 3.0         # per coin hooguit elke 3 s een swap ophalen (credits sparen)
MAX_RPC_PER_HOUR = int(os.environ.get("MAX_RPC_PER_HOUR", "300"))
REPO_REFRESH = 600        # elke 10 min git pull voor nieuwe makers
PUBLISH_EVERY = 900
STATUS_PORT = int(os.environ.get("STATUS_PORT", "8080"))

LOG = deque(maxlen=80)
LOG_LONG = deque(maxlen=2000)     # voor /data.json: Claude haalt dit via GitHub op en analyseert mee
_RATE = threading.Lock()
# Seconden tussen twee Helius-verzoeken: ~30/s, met de jacht (10/s) samen onder de 50/s van het betaalde plan. Stond tot
# 26-12 op 5/s (gratis plan): met 1.000 wallets liep de rij toen op tot 500 s en kwam elke koop te laat.
TEMPO = 0.03
WERKERS = 32              # de standaard is 5 op deze server (1 processor); alles wat wacht op internet deelt die
_SECRETS = []


def print(*a, **k):   # noqa: A001  - ook in de statuspagina tonen, zonder geheimen
    line = " ".join(str(x) for x in a)
    for sec in _SECRETS:
        if sec:
            line = line.replace(sec, "***")
    LOG.append(time.strftime("%H:%M:%S ", time.gmtime()) + line)
    LOG_LONG.append(time.strftime("%m-%d %H:%M:%S ", time.gmtime()) + line)
    builtins.print(line, **k)


# ---------------------------------------------------------------- transactie-ontleding (puur, getest)

def _keys(tx):
    return [k["pubkey"] if isinstance(k, dict) else k for k in tx["transaction"]["message"]["accountKeys"]]


def token_deltas(tx):
    """{(owner, mint): verschil in tokens} uit pre/postTokenBalances."""
    meta = tx.get("meta") or {}
    d = defaultdict(float)
    for sign, key in ((-1, "preTokenBalances"), (1, "postTokenBalances")):
        for b in meta.get(key) or []:
            amt = (b.get("uiTokenAmount") or {}).get("uiAmount") or 0
            d[(b.get("owner"), b.get("mint"))] += sign * float(amt)
    return {k: v for k, v in d.items() if abs(v) > 1e-9}


def sol_delta(tx, wallet):
    meta = tx.get("meta") or {}
    keys = _keys(tx)
    if wallet not in keys:
        return 0.0
    i = keys.index(wallet)
    return (meta["postBalances"][i] - meta["preBalances"][i]) / 1e9


def _wsol_delta(tx, wallet):
    return token_deltas(tx).get((wallet, WSOL), 0.0)


def swap_of(tx, mint=None, wallet=None):
    """Zoek de swap in een tx. Geeft dict(wallet, mint, side, sol, tokens, price) of None.
    Koper/verkoper = eigenaar van de tokens; SOL = native + wrapped SOL van die eigenaar."""
    if (tx.get("meta") or {}).get("err"):
        return None
    best = None
    for (owner, m), dt in token_deltas(tx).items():
        if m in SKIP_MINTS or (mint and m != mint) or (wallet and owner != wallet):
            continue
        ds = sol_delta(tx, owner) + _wsol_delta(tx, owner)
        if dt > 0 and ds < 0:
            side = "buy"
        elif dt < 0 and ds > 0:
            side = "sell"
        else:
            continue
        cand = {"wallet": owner, "mint": m, "side": side, "sol": abs(ds), "tokens": abs(dt),
                "price": abs(ds) / abs(dt)}
        if not best or cand["sol"] > best["sol"]:
            best = cand
    return best


def created_mints(tx):
    """Nieuwe coins die in deze tx gemaakt zijn (pump.fun 'Create' of InitializeMint)."""
    logs = " ".join((tx.get("meta") or {}).get("logMessages") or [])
    if "Instruction: Create" not in logs and "InitializeMint" not in logs:
        return []
    meta = tx.get("meta") or {}
    pre = {b.get("mint") for b in meta.get("preTokenBalances") or []}
    post = {b.get("mint") for b in meta.get("postTokenBalances") or []}
    return [m for m in post - pre if m and m not in SKIP_MINTS]


def sol_transfers_from(tx, src):
    """[(ontvanger, SOL)] voor gewone SOL-overboekingen vanaf src (ook inner instructions)."""
    ins = list(tx["transaction"]["message"].get("instructions") or [])
    for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
        ins += inner.get("instructions") or []
    out = []
    for i in ins:
        p = i.get("parsed") if isinstance(i, dict) else None
        if isinstance(p, dict) and p.get("type") == "transfer" and i.get("program") == "system":
            info = p.get("info") or {}
            if info.get("source") == src and info.get("destination") != src:
                out.append((info["destination"], int(info.get("lamports") or 0) / 1e9))
    return out


def pure_transfer(tx):
    """Alleen SOL overgemaakt, geen handel? Bij een koop gaat de SOL naar de pool en fooien-adressen: die volgen we niet."""
    m = tx.get("meta") or {}
    return not m.get("preTokenBalances") and not m.get("postTokenBalances")


SYSTEM_PROGRAMS = {"11111111111111111111111111111111", "ComputeBudget111111111111111111111111111111"}


def log_kind(logs):
    """Wat voor tx is dit, alleen aan de logs te zien (gratis, zit in de websocket-melding)?
    'create' (nieuwe coin), 'trade' (koop/verkoop), 'transfer' (alleen SOL overmaken) of 'other'."""
    text = " ".join(logs or [])
    if "Instruction: Create" in text or "InitializeMint" in text:
        return "create"
    if any(k in text for k in ("Instruction: Buy", "Instruction: Sell", "Instruction: Swap", "Instruction: Route",
                                "Instruction: SharedAccountsRoute", "ray_log")):
        return "trade"
    progs = {line.split()[1] for line in logs or [] if line.startswith("Program ") and " invoke" in line}
    if progs and progs <= SYSTEM_PROGRAMS:
        return "transfer"
    return "other"


def ws_deel(addr, delen=None):
    """Vaste verbinding voor dit adres."""
    return sum(map(ord, addr)) % (delen or WS_DELEN)


def needs_tx(role, kind):
    """Moeten we de hele tx ophalen (1 credit)? role: 'maker', 'follow', 'wacht' of 'open'."""
    if role == "maker":
        return kind in ("create", "trade", "transfer")
    if role == "follow":
        return kind in ("create", "trade")       # een gevulde wallet kan de coin ook zelf maken
    if role == "wacht":
        return kind == "trade"
    return False      # open posities: koers komt gratis van DexScreener


SOL_USD_EST = {"v": 0.0}     # SOL-koers in dollars, afgeleid uit DexScreener (voor marktwaarde bij instap)


BLIND_AFTER = 180   # zoveel seconden zonder koers = "zonder verse koers" in het overzicht
LOW_LIQ = set()      # coins waarvan alleen een vrijwel lege pool over is (vaak gerugd)


def _best_prices(pairs, wanted):
    """Koers in SOL per coin, uit het paar met de meeste liquiditeit. Is er alleen een bijna lege pool of een
    paar tegen USDC, dan telt dat ook: anders blijft een gerugde coin op 1,0x staan en lijkt het geen verlies."""
    for p in pairs:
        if (p.get("quoteToken") or {}).get("address") == WSOL:
            try:
                if p.get("priceUsd") and float(p["priceNative"]) > 0:
                    SOL_USD_EST["v"] = float(p["priceUsd"]) / float(p["priceNative"])
            except (KeyError, TypeError, ValueError):
                pass
    best = {}
    for p in pairs:
        mint = (p.get("baseToken") or {}).get("address")
        if mint not in wanted or p.get("chainId") != "solana":
            continue
        try:
            if (p.get("quoteToken") or {}).get("address") == WSOL:
                price = float(p.get("priceNative") or 0)
            else:
                price = float(p.get("priceUsd") or 0) / SOL_USD_EST["v"] if SOL_USD_EST["v"] else 0
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        liq = float((p.get("liquidity") or {}).get("usd") or 0)
        if not liq and p.get("dexId") in ("pumpfun", "pumpswap", "moonshot", "launchlab"):
            # bonding curve: DexScreener geeft daar vaak geen liquiditeit. Een pumpswap-pool zonder liquiditeit en
            # zonder handel in het laatste uur is leeggehaald (BJSZG8 24-12: leek 131x, niemand kon verkopen)
            h1 = (p.get("txns") or {}).get("h1")
            leeg = p.get("dexId") == "pumpswap" and h1 is not None and not (h1.get("buys") or h1.get("sells"))
            liq = 0 if leeg else 600
        if mint not in best or liq > best[mint][0]:
            best[mint] = (liq, price)
    for m, (liq, _) in best.items():
        (LOW_LIQ.add if liq < 500 else LOW_LIQ.discard)(m)
    return {m: v[1] for m, v in best.items()}


PUMP_FLOOR = 1e-8                 # SOL per token; een pump.fun-coin begint op ~2,8e-8 en kan door zijn vaste pool niet lager dan ~1,5e-8
MAX_FIRST_2X = 10                 # in één meting van onder 2x naar boven 10x: de instap- of verkoopkoers was fout


def impossible_price(mint, p):
    return bool(p) and mint.endswith("pump") and p < PUMP_FLOOR


def drop_impossible(got):
    """Koers van een verkeerd paar weglaten, zodat de volgende bron het kan proberen."""
    return {m: p for m, p in got.items() if not impossible_price(m, p)}


def void_bad_prices(t):
    """Opties met een onmogelijke instap- of verkoopkoers tellen niet mee."""
    if impossible_price(t["mint"], t.get("entry")):
        if t.get("status") in ("open", "dicht"):
            t["status"], t["reden"] = "ongeldig", "onmogelijke instapkoers"
        for k in "BEIKJQ":
            if isinstance(t.get(k), dict):
                t[k]["status"] = "ongeldig"
    for k in "DG":
        o = t.get(k)
        if isinstance(o, dict) and (impossible_price(t["mint"], o.get("entry"))
                                    or o.get("status") == "dicht" and (o.get("x") or 0) > MAX_FIRST_2X):
            o["status"], o["reden"] = "ongeldig", "koers klopte niet"


def check_rest(t):
    """Biedt Jupiter voor de rest minder dan een derde van wat de bot zag? Boek dan de echte prijs."""
    r = t.get("ECHT") or {}
    if r.get("rest") is None or t.get("rest_ok") or t.get("status") == "ongeldig":
        return
    t["rest_ok"] = True
    for k in "IKJ":
        o = t.get(k)
        if not isinstance(o, dict) or o.get("status") != "dicht" or not o.get("half") \
                or not (o.get("reden") or "").startswith("rest verkocht"):
            continue
        x = r["rest"] / (0.5 * TRADE_SOL)
        if x < (o.get("x") or 0) / 3:
            print(f"[{t['mint'][:8]} optie {k}: rest op {o['x']}x, Jupiter gaf {x:.2f}x; echte prijs geboekt]")
            o["x"] = round(x, 3)
            o["pnl"] = round(0.5 * TRADE_SOL * (o["half"] - 1) + 0.5 * TRADE_SOL * (x - 1) - 2 * FEE_SOL, 4)
            o["reden"] = "rest verkocht, echte Jupiter-prijs"


def dexscreener_prices(mints, rpc_url=None):
    """Koersen van tot 30 coins in één verzoek (DexScreener staat ~300 verzoeken per minuut toe)."""
    out = {}
    mints = list(dict.fromkeys(mints))
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            # /tokens/v1 geeft paren per token; /latest/dex/tokens kapt af op ~30 paren in totaal
            r = urllib.request.Request(f"https://api.dexscreener.com/tokens/v1/solana/{','.join(chunk)}",
                                       headers={"User-Agent": "insiders-live"})
            pairs = json.load(urllib.request.urlopen(r, timeout=15))
            if isinstance(pairs, dict):
                pairs = pairs.get("pairs") or []
        except Exception as e:
            print(f"[DexScreener batch fout: {type(e).__name__}]")
            continue
        got = drop_impossible(_best_prices(pairs, set(chunk)))
        PRICE_SOURCE.update(dict.fromkeys(got, "DexScreener"))
        out.update(got)
        time.sleep(0.3)
    for naam, bron in (("blockchain", lambda ms: chainprice.chain_prices(ms, rpc_url) if rpc_url else {}),
                       ("GeckoTerminal", chainprice.gecko_prices), ("Jupiter", jupiter_prices)):
        missing = [m for m in mints if m not in out]
        if not missing:
            break
        got = drop_impossible(bron(missing))
        PRICE_SOURCE.update(dict.fromkeys(got, naam))
        for m in got:      # zonder bekende liquiditeit telt zo'n koers wel als verlies, maar nooit als winst
            thin = naam == "Jupiter" or (naam == "GeckoTerminal" and m in chainprice.THIN)
            (LOW_LIQ.add if thin else LOW_LIQ.discard)(m)
        out.update(got)
    return out


# nagekeken met taak=verkoopcheck: pool leeg en geen handel meer, terwijl de getoonde koers torenhoog bleef
LEEGGEHAALD = {"BJSZG8Hq1gwsLhULMjrvkjbwuEBiQAQkxHRcJ7g4s9AL"}
Q_X, Q_DEEL = (3.0, 4.0), 0.75    # optie Q (Rus 24-12): 75% op 3x, de rest op 4x
MIN_MC_USD = 500                 # een launch begint op een paar duizend dollar; lager = koers van een lege of verkeerde pool
MAX_MC_USD = 300e6                # boven $300M marktwaarde (bij 1 mld tokens) is een koers vrijwel zeker fout
JUP_PAUSE = {"until": 0.0}
JUP_MAX_WAIT = 30                 # een offerte die later komt telt niet mee
PRICE_SOURCE = {}                 # mint -> wie de laatste koers gaf, voor het logboek


def fix_entry(t):
    """Vergelijk onze instapprijs met wat Jupiter op dat moment echt gaf (0,25 SOL -> tokens) en herstel grove fouten.
    Werkt twee kanten op en kijkt alleen naar de instap, nooit naar de uitkomst, zodat de cijfers er niet mooier van worden."""
    r = t.get("ECHT") or {}
    if not r.get("tokens") or not t.get("entry") or t.get("instap_ok") or t.get("status") == "ongeldig":
        return
    t["instap_ok"] = True
    real = TRADE_SOL / (r["tokens"] / 1e6)
    ratio = real / t["entry"]
    if (r.get("impact_in") or 0) > 0.3:        # pool zo leeg dat 0,25 SOL de prijs zelf wegdrukt: niet te kopen
        why = "pool te leeg om te kopen"
    elif 1 / 3 <= ratio <= 3 or (not t["mint"].endswith("pump") and 1 / 3 <= ratio * 1000 <= 3):
        return                                 # klopt (of een token met 9 decimalen; pump.fun heeft er altijd 6)
    elif t.get("geijkt") or t.get("dex_checked"):
        why = "koersbron klopt niet"           # de koers die we volgen is zelf fout: elke volgende stand is onzin
    else:
        why = "instapprijs klopte niet"
    print(f"[{t['mint'][:8]}: {why}, bot {t['entry']:.3g} tegen Jupiter {real:.3g} SOL]")
    if why != "instapprijs klopte niet" and t["status"] in ("open", "dicht"):
        t["status"], t["reden"] = "ongeldig", why
    for k in "BDEGIKJQ":
        o = t.get(k)
        if not isinstance(o, dict):
            continue
        if t["status"] == "ongeldig" or (k not in "DG" and (o.get("status") == "dicht" or o.get("half"))):
            o["status"] = "ongeldig"           # al verkocht tegen een foute prijs
        elif k not in "DG" and o.get("status") == "open":
            o["x"] = o["peak"] = 1.0           # er is nog geen koers gemeten, alleen de instap was fout
            o.pop("low", None)
    if t["status"] != "ongeldig":
        t["entry"] = real


def check_sale(t):
    """Zegt de bot '2x', maar geeft Jupiter voor de helft van de tokens minder dan een derde daarvan? Dan was die koers
    niet te krijgen. Boek dan wat je echt had gekregen (winst of verlies), in plaats van de trade weg te laten."""
    r, o = t.get("ECHT") or {}, t.get("K") or t.get("I") or {}
    if r.get("helft") is None or not o.get("half") or t.get("verkoop_ok") or t.get("status") == "ongeldig":
        return
    t["verkoop_ok"] = True
    if r["helft"] >= 0.5 * TRADE_SOL * o["half"] / 3:
        return
    x = r["helft"] / (0.5 * TRADE_SOL)
    print(f"[{t['mint'][:8]}: bot zag {o['half']}x, Jupiter gaf {x:.2f}x; echte prijs geboekt]")
    for k in "BEIKJQ":
        if isinstance(t.get(k), dict) and (t[k].get("half") or t[k].get("status") == "dicht" and (t[k].get("x") or 0) >= 2):
            t[k].update(status="dicht", x=round(x, 3), peak=round(x, 3), half=None,
                        pnl=round(TRADE_SOL * (x - 1) - 2 * FEE_SOL, 4), reden="echte Jupiter-prijs, koers van de site klopte niet")
            t[k].pop("pnl_half", None)


def void_if_no_launch(t):
    """Bestaande tokens met weinig stuks (instap al boven MAX_MC_USD bij 1 mld stuks) zijn geen memecoin-launch.
    Kijkt alleen naar de instapprijs, nooit naar winst of verlies, zodat dit de cijfers niet mooier maakt."""
    sol = SOL_USD_EST.get("v") or 0
    if not sol or not t.get("entry"):
        return False
    mc = t["entry"] * 1e9 * sol
    laag = mc < MIN_MC_USD and not t.get("instap_ok")      # instap van een lege pool (572YL5 24-12: $8, daarna '1450x')
    if mc <= MAX_MC_USD and not laag:
        return False
    if t["status"] in ("open", "dicht"):
        t["status"], t["reden"] = "ongeldig", "onmogelijk lage instapkoers" if laag else "geen launch (bestaand token)"
    for k in "BDEGIKJQ":
        if isinstance(t.get(k), dict):
            t[k]["status"] = "ongeldig"
    print(f"[{t['mint'][:8]} telt niet mee: " + ("instapkoers onmogelijk laag]" if laag else "geen launch maar een bestaand token]"))
    return True


def jupiter_prices(mints):
    """Reserve: Jupiter-koersen (ook voor jonge pump.fun-coins die DexScreener mist), omgerekend naar SOL."""
    out = {}
    if time.time() < JUP_PAUSE["until"]:
        return out
    for i in range(0, len(mints), 49):
        chunk = mints[i:i + 49]
        try:
            r = urllib.request.Request("https://lite-api.jup.ag/price/v3?ids=" + ",".join(chunk + [WSOL]),
                                       headers={"User-Agent": "insiders-live"})
            d = json.load(urllib.request.urlopen(r, timeout=15)) or {}
        except Exception as e:
            print(f"[Jupiter-koers fout: {type(e).__name__} {getattr(e, 'code', '')}; 2 min pauze]")
            JUP_PAUSE["until"] = time.time() + 120
            break
        try:
            sol = float((d.get(WSOL) or {}).get("usdPrice") or 0) or SOL_USD_EST.get("v") or 0
        except (TypeError, ValueError):
            sol = SOL_USD_EST.get("v") or 0
        if not sol:
            continue
        SOL_USD_EST["v"] = sol
        for m in chunk:
            try:
                usd = float((d.get(m) or {}).get("usdPrice") or 0)
            except (TypeError, ValueError):
                continue
            if usd > 0:
                out[m] = usd / sol
                PRICE_SOURCE[m] = "Jupiter"
        time.sleep(0.3)
    return out


JUP_QUOTE = "https://lite-api.jup.ag/swap/v1/quote"


def jupiter_quote(input_mint, output_mint, amount):
    """Wat levert een echte swap nu op? (gratis Jupiter-API, geen sleutel; alleen een offerte, er wordt niets gekocht)."""
    try:
        q = urllib.parse.urlencode({"inputMint": input_mint, "outputMint": output_mint, "amount": int(amount),
                                    "slippageBps": 1500, "restrictIntermediateTokens": "true"})
        r = urllib.request.Request(f"{JUP_QUOTE}?{q}", headers={"User-Agent": "insiders-live"})
        d = json.load(urllib.request.urlopen(r, timeout=10))
        return {"out": int(d["outAmount"]), "impact": float(d.get("priceImpactPct") or 0)}
    except Exception as e:
        print(f"[Jupiter-offerte mislukt: {type(e).__name__}]")
        return None


def dexscreener_price(mint):
    """Koers in SOL per token van het drukste SOL-paar (gratis, geen Helius-credits)."""
    try:
        r = urllib.request.Request(f"https://api.dexscreener.com/latest/dex/tokens/{mint}",
                                   headers={"User-Agent": "insiders-live"})
        pairs = json.load(urllib.request.urlopen(r, timeout=10)).get("pairs") or []
    except Exception:
        return None
    best = None
    for p in pairs:
        if p.get("chainId") != "solana" or (p.get("quoteToken") or {}).get("address") != WSOL:
            continue
        if (p.get("baseToken") or {}).get("address") != mint or not p.get("priceNative"):
            continue
        liq = float((p.get("liquidity") or {}).get("usd") or 0)
        try:
            if p.get("priceUsd") and float(p["priceNative"]) > 0:
                SOL_USD_EST["v"] = float(p["priceUsd"]) / float(p["priceNative"])
        except (TypeError, ValueError):
            pass
        if liq < 500:
            continue          # heel dunne pools geven onzinkoersen (jonge pump.fun-coins hebben maar ~$1-3k, die tellen wel)
        if not best or liq > best[0]:
            best = (liq, float(p["priceNative"]))
    return best[1] if best else None


# ---------------------------------------------------------------- de bot

J_STOP = 0.8                # optie J (nieuw): alles verkopen als de koers 20% onder onze instap zakt (vóór 2x)
M_MC = (8000, 80000)       # optie M (extra, 23-12): als I, maar alleen instap tussen deze marktwaardes (dollars)
M_SINCE = 1798052400       # 23-12 20:00 NL: telt alleen nieuwe trades, want de grens is uit oudere trades gekozen
L_MAX_MC = 30000            # optie L: alleen instappen onder deze marktwaarde (dollars)
BAD_PRICE_MINTS = {"DpJseKaR6C5yKyGr35E37X5koRKWL2opiTsCauJwjoWe",
                   "MxRRudmZRoiL1VLHvnvBVq6Red9B4GJRWw4hZSUNfWz"}   # 23-12: foute koers (1230x), niet meetellen
MAX_HOLD_B = 24 * 3600      # optie B: wachten tot de groep de coin laat bonden (Rus 19-12)
D_SOLD = 0.75               # optie D: pas kopen als de DEV (maker van de coin) 75% van zijn tokens verkocht heeft (Rus 19-12)
D_WATCH = 6 * 3600          # zo lang na het signaal wachten we op die verkoop
MAX_FOLLOW_PER_MAKER = 25
MAX_FOLLOW_DIENST = 50      # bundel-diensten: tot 50 verse wallets tegelijk (Rus 19-12: werkend gaat voor zuinig)
DIENST_SHARE = 0.9          # alleen bij bijna volle uurlimiet diensten overslaan
BRON_MAX_MC = 30_000        # Rus 25-12: "na 30k zijn we absoluut laat": boven deze marktwaarde kopen we geen bron meer na
BLIJFT_ZO = ("K9nnvP",)     # Rus 25-12: "deze mag wel blijven zoals ie is": geen grens en alleen groepjes volgen
LOS_MAX_TX = 10             # een los gevulde wallet die na zoveel transacties nog niets kocht, is geen launch-wallet (als bij P)
LOS_MIN_SOL = 0.1           # Rus 25-12: "0,1 sol is genoeg": vanaf dit bedrag volgen we een wallet die geld kreeg van een bron
P_MIN_SOL = LOS_MIN_SOL             # optie P: kreeg een wallet minstens zoveel van een bron, dan volgen we die ook even
P_FOLLOW = 15               # optie P: hooguit zoveel van zulke wallets per bron, de nieuwste eerst
WS_DELEN = 5                # Helius: max 1.000 abonnementen per verbinding. Tot 25-12 stond alles op 1 verbinding (1.670): de rest viel stil weg
R_DELEN = 3                 # optie R: makers op eigen verbindingen
LP_REDEN = "LP niet geburnd of gelockt"
QUICK_LAG = 45              # optie N/O: traders verkopen vaak binnen een minuut, later instappen zegt niets
MAX_LAG = 120               # later dan 2 min na de maker is niet meer onze strategie


def now_ok(t, now):
    """Optie D alleen voor signalen van de laatste 10 min en niet voor oude/ongeldige trades."""
    return now - t["t_signal"] <= 1800 and t["status"] not in ("ongeldig",)
MAX_SIGNALS_10MIN_DEV = 10  # devs en groepen launchen soms 3+ coins tegelijk (WALTER-dev)
I_SINCE = 1797747600         # optie I telt pas vanaf 20-12 06:20 UTC (07:20 NL): oudere trades niet meetellen
K_MIN_TREND = 2              # optie K: groep zat al in 2+ trend-coins
TRAIL_I = 0.6               # optie I: rest verkopen als hij 40% onder zijn top zakt
MUTE_FOR = 3600             # stilzetten duurt een uur
MAX_SIGNALS_10MIN_DIENST = 25  # bundel-diensten (Axiom e.d.): bundel = signaal (Rus 19-12), alleen bij echte storm stil
MUTE_FOR_DIENST = 900          # en dan maar 15 minuten
MAX_SIGNALS_10MIN = 3       # meer signalen van één maker in 10 min = handelsbot, geen launch-groep   # bundel-diensten vullen honderden wallets per dag


class Live:
    def __init__(self, key, data_dir="data", repo_dir=".", gh_token=None, gh_repo="Rustem38/insiders-bot",
                 clock=time.time):
        self.key, self.data_dir, self.repo_dir = key, data_dir, repo_dir
        self.gh_token, self.gh_repo, self.clock = gh_token, gh_repo, clock
        self.rpc_url = f"https://mainnet.helius-rpc.com/?api-key={key}"
        self.wss_url = f"wss://mainnet.helius-rpc.com/?api-key={key}"
        self.path = f"{data_dir}/live_state.json"
        st = json.load(open(self.path)) if os.path.exists(self.path) else {}
        for k, v in (("follow", {}), ("transfers", {}), ("signals", []), ("trades", []), ("rpc", []), ("narug", {}), ("nawin", {}),
                     ("started", int(clock()))):
            st.setdefault(k, v)
        for t in st["trades"]:     # winnende opties vanaf nu volgen (piek na onze verkoop)
            for k in ("B", "D", "E"):
                o = t.get(k) or {}
                if o.get("status") == "dicht" and (o.get("x") or 0) >= 2 and t["mint"] not in st["nawin"]:
                    e = o.get("entry") or t.get("entry")
                    if e:
                        st["nawin"][t["mint"]] = {"t0": clock(), "entry": e, "opt": k, "x_out": o["x"],
                                                  "high": None, "nu": None, "laat": True}
        for t in st["trades"]:     # trades van vóór 19-12 09:35 met prijsfout (bronnen niet geijkt)
            r = t.get("ECHT") or {}
            if t.get("instap_ok") and r.get("tokens") and t.get("entry") \
                    and TRADE_SOL / (r["tokens"] / 1e6) / t["entry"] > 3:
                t.pop("instap_ok")     # tot 23-12 19:45 ging een 1000x te lage instap door voor 'andere decimalen'
            fix_entry(t)
            check_sale(t)
            check_rest(t)
            void_bad_prices(t)
            for k in "IKJ":            # top boven 2x zonder verkoop kan niet: restje van een herstelde instap
                o = t.get(k)
                if isinstance(o, dict) and o.get("status") == "open" and not o.get("half") and (o.get("peak") or 0) > 2:
                    o["peak"] = max(1.0, o.get("x") or 1.0)
            if t.get("status") == "dicht" and not t.get("dex_checked") and t.get("x") is not None \
                    and (t["x"] > 20 or t["x"] < 0.1) and t.get("t_out", 0) - t.get("t_in", 0) < 3600:
                t["status"], t["reden"] = "ongeldig", "prijsfout (meetbronnen niet geijkt)"
                t.pop("pnl", None)
            if t.get("status") == "dicht" and (t.get("pnl") or 0) < 0 and t.get("entry") \
                    and clock() - t.get("t_out", 0) < 24 * 3600 and t["mint"] not in st["narug"]:
                st["narug"][t["mint"]] = {"t0": t.get("t_out"), "entry": t["entry"], "x_out": t.get("x"),
                                          "geijkt": bool(t.get("dex_checked")),
                                          "low": None, "high": None, "nu": None}
            b = t.get("B") or {}
            if b.get("status") == "dicht" and (t.get("status") == "ongeldig" or (not t.get("dex_checked")
                                                                              and (b.get("x") or 0) > 20)):
                b["status"], b["reden"] = "ongeldig", "prijsfout (meetbronnen niet geijkt)"
                b.pop("pnl", None)
            if t["mint"].endswith("BAGS"):          # bags-coins doen niet mee (Rus 19-12)
                for k in ("B", "D", "E"):
                    if (t.get(k) or {}).get("status") in ("open", "volgt", "koop", "dev zoeken"):
                        t[k]["status"] = "uitgesloten"
                if t.get("status") in ("open", "wacht"):
                    t["status"], t["reden"] = "uitgesloten", "bags-coin"
            if t.get("status") == "open" and (t.get("lag_s") or 0) > MAX_LAG:
                t["status"], t["reden"] = "gemist", f"te laat ({t['lag_s']:.0f} s na de maker)"
                t.pop("B", None)
            if "I" not in t and (t.get("E") or {}).get("status") == "open":
                t["I"] = {"status": "open", "x": t["E"].get("x"), "peak": t["E"].get("peak", 1.0)}
            if "E" not in t and (t.get("status") == "open" or (t.get("B") or {}).get("status") == "open"):
                src = t if t.get("status") == "open" else t["B"]
                t["E"] = {"status": "open", "x": src.get("x"), "peak": src.get("peak", 1.0)}
            if t.get("status") == "open" and "B" not in t:   # optie B ook voor posities die al openstonden
                t["B"] = {"status": "open", "x": t.get("x"), "peak": t.get("peak", 1.0)}
        for t in st.get("trades", []):
            if t.get("mint") in BAD_PRICE_MINTS:
                for k in "DEGIK":
                    if isinstance(t.get(k), dict) and t[k].get("status") in ("open", "dicht"):
                        t[k]["status"] = "ongeldig"
        self.st = st
        self.makers = set()
        self.subs = {}          # (deel, sub id) -> adres
        self.watching = set()   # adressen met een abonnement
        self.last_price_fetch = defaultdict(float)
        self.ws = None
        self.wss = {}           # deel -> open verbinding
        self._req = 0
        self._pending = {}

    # -- credits
    def cap(self):
        """Limiet per uur: data/live_config.json (uit de repo, door Claude aan te passen) gaat voor."""
        try:
            return int(json.load(open(f"{self.data_dir}/live_config.json"))["max_credits_per_hour"])
        except Exception:
            return MAX_RPC_PER_HOUR

    def _budget_ok(self):
        now = self.clock()
        self.st["rpc"] = [t for t in self.st["rpc"] if now - t < 3600]
        return len(self.st["rpc"]) < self.cap()

    def rpc(self, method, params, cost=1):
        if not self._budget_ok():
            return None
        self.st["rpc"].extend([self.clock()] * cost)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        for i in range(4):
            with _RATE:
                time.sleep(TEMPO)
            try:
                r = urllib.request.Request(self.rpc_url, data=body, headers={"Content-Type": "application/json"})
                return json.load(urllib.request.urlopen(r, timeout=15)).get("result")
            except urllib.error.HTTPError as e:
                time.sleep(2 ** i if e.code == 429 else 1)
            except Exception:
                time.sleep(1)
        return None

    def lookup_dev(self, t):
        """Optie D: zoek de maker van de coin (afzender van de eerste tx) en hoeveel hij nog heeft (~12 credits)."""
        r = self.rpc("getTransactionsForAddress", [t["mint"], {"transactionDetails": "signatures", "sortOrder": "asc",
                                                               "limit": 1, "filters": {"status": "succeeded"}}], cost=10)
        sigs = [x["signature"] for x in (r or {}).get("data", [])]
        tx = self.get_tx(sigs[0]) if sigs else None
        if not tx:
            d = t.setdefault("D", {})
            d["pogingen"] = d.get("pogingen", 0) + 1
            # geen credits of tijdelijke fout: later opnieuw (tot 30 min na het signaal)
            d["status"] = "dev zoeken" if self.clock() - t["t_signal"] < 1800 and d["pogingen"] < 10 else "dev onbekend"
            return
        dev = _keys(tx)[0]
        first = swap_of(tx, mint=t["mint"], wallet=dev)
        bought = first["tokens"] if first and first["side"] == "buy" else 0.0
        res = self.rpc("getTokenAccountsByOwner", [dev, {"mint": t["mint"]}, {"encoding": "jsonParsed"}]) or {}
        bal = sum(float(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0)
                  for a in res.get("value", []))
        if not bought and bal == 0:
            t["D"]["leeg"] = True     # dev heeft niets (meer): telt als 'alles verkocht'
            bought = 1.0
        elif not bought:
            bought = bal          # dev kocht niet in de eerste tx: vanaf nu meten
        self.d_dev_found(t, dev, bought, bal, self.clock())

    def get_tx(self, sig):
        if not hasattr(self, "_txcache"):
            self._txcache = {}
        if sig in self._txcache:        # zelfde tx via twee abonnementen: één keer ophalen
            return self._txcache[sig]
        if len(self._txcache) > 2000:
            self._txcache.clear()
        if not self._budget_ok():
            return None
        self.st["rpc"].append(self.clock())
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTransaction",
                           "params": [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1,
                                            "commitment": "confirmed"}]}).encode()
        for i in range(5):
            with _RATE:
                time.sleep(TEMPO)
            try:
                r = urllib.request.Request(self.rpc_url, data=body, headers={"Content-Type": "application/json"})
                js = json.load(urllib.request.urlopen(r, timeout=15))
                res = js.get("result")
                if res:
                    self._txcache[sig] = res
                    return res
                if js.get("error"):     # bv. rate limit als JSON-fout met status 200
                    if (js["error"] or {}).get("code") == -32015:   # tx-versie niet ondersteund: opnieuw proberen helpt niet
                        print(f"getTransaction {sig[:8]}: {str(js['error'].get('message'))[:80]}")
                        return None
                    wait = 2 ** i
                    if i == 0:
                        print(f"getTransaction fout {sig[:8]}: {str(js['error'])[:120]}")
                else:
                    wait = 1.0 * (i + 1)    # tx kan net nog niet beschikbaar zijn
            except urllib.error.HTTPError as e:
                wait = 2 ** i if e.code == 429 else 1
                print(f"getTransaction: {e.code} {'te veel verzoeken, wacht ' + str(wait) + ' s' if e.code == 429 else e.reason}")
            except Exception as e:
                wait = 1
                print("getTransaction fout:", e)
            time.sleep(wait)
        print(f"tx {sig[:8]} niet opgehaald na 5 pogingen (~15 s)")
        return None

    # -- makers
    def load_makers(self):
        ms, self.kind = set(), {}
        # bronnen die we bewust uitzetten ("# UIT ..." in financiers.txt) mag de jacht niet terugzetten
        off = set()
        # uit.txt wordt alleen met de hand gewijzigd: de geplande scan schrijft financiers.txt en wiste daar 24-12 22 regels
        up = f"{self.data_dir}/uit.txt"
        if os.path.exists(up):
            off.update(re.findall(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b", open(up).read()))
        fp = f"{self.data_dir}/financiers.txt"
        if os.path.exists(fp):
            for line in open(fp):
                if line.lstrip("# ").upper().startswith("UIT"):
                    off.update(re.findall(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b", line))
        self.off = off
        for p in (f"{self.data_dir}/financiers.txt", f"{self.data_dir}/hunt_makers.txt"):
            if not os.path.exists(p):
                continue
            for line in open(p):
                a = line.split("#")[0].strip()
                if a and a not in off:
                    ms.add(a)
                    note = line.split("#", 1)[1].lower() if "#" in line else ""
                    self.kind[a] = ("trend" if note.strip().startswith("trend:") else "caller" if "caller" in note else "sniper" if "sniper" in note else
                                    "dienst" if "bundel-dienst" in note else "groep" if "groep" in note else "dev" if "dev" in note or "maker" in note
                                    else "overig")
        self.makers = ms
        self.traders = {}        # optie N: adres -> naam
        tp = f"{self.data_dir}/traders.txt"
        if os.path.exists(tp):
            for line in open(tp):
                a, _, naam = line.partition("#")
                if a.strip():
                    self.traders[a.strip()] = naam.strip() or a.strip()[:6]
        return ms

    def wanted(self):
        now = self.clock()
        # tussen 01:45 en 02:10 op 25-12 kwamen er ook pool-adressen op deze lijst (geen "puur"): die laten we los
        self.st["follow"] = {w: v for w, v in self.st["follow"].items()
                             if (v.get("puur") or not 1798159500 <= v["since"] <= 1798162200) and now - v["since"] <= FOLLOW_FOR and v["maker"] in self.makers}
        open_mints = {t["mint"] for t in self.st["trades"] if t["status"] in ("wacht", "open")}
        # een verse wallet die al gekocht heeft, gaf zijn signaal: niet meer apart volgen (scheelt credits;
        # verkopen van de groep zien we via het abonnement op de coin zelf)
        muted = self.muted_now()
        live = {t["mint"] for t in self.st["trades"] if t["status"] in ("wacht", "open")
                or (t.get("G") or {}).get("status") == "open"}     # optie G: blijven kijken of de groep verkoopt
        devs = {t["D"]["dev"] for t in self.st["trades"]
                if (t.get("D") or {}).get("status") == "volgt" and t["D"].get("dev")}
        fresh = {w for w, v in self.st["follow"].items() if v["maker"] not in muted
                 and (not v.get("bought") or v["bought"] in live)}
        return (self.makers - set(muted)) | fresh | open_mints | devs | set(getattr(self, "traders", {})) | self.p_wanted(now)

    # -- gebeurtenissen (puur, zonder netwerk: getest)
    def on_tx(self, addr, tx):
        """Verwerk een tx die bij abonnement 'addr' hoort."""
        now = self.clock()
        ts = tx.get("blockTime") or int(now)
        trade = self.lopend(addr)
        if trade:
            return self._on_coin_tx(trade, tx, now)
        if addr in getattr(self, "traders", {}):
            self.on_trader(addr, swap_of(tx, wallet=addr), ts, now)
        self.on_top10(addr, tx, ts, now)
        for t in self.st["trades"]:          # optie D: verkoopt de dev van een coin die we volgen?
            d = t.get("D") or {}
            if d.get("dev") == addr and d.get("status") == "volgt":
                s = swap_of(tx, mint=t["mint"], wallet=addr)
                if s:
                    self.d_dev_swap(t, s["side"], s["tokens"], now)
        if addr in self.makers:
            for m in created_mints(tx):
                self.signal(addr, m, "maker maakte de coin", ts)
            tr = self.st["transfers"].setdefault(addr, [])
            for dest, sol in sol_transfers_from(tx, addr):
                tr.append([ts, dest, sol])
            self.st["transfers"][addr] = [x for x in tr if now - x[0] <= FOLLOW_FOR][-300:]
            # Rus 25-12: "1 keer is genoeg": elke wallet die SOL van een bron krijgt, niet alleen groepjes van 3 of meer
            los = {d for t0, d, sol in tr if t0 == ts and sol >= LOS_MIN_SOL and d not in KNOWN_EXCHANGES
                   and pure_transfer(tx) and not addr.startswith(BLIJFT_ZO)}
            for w in los | find_fresh_groups(self.st["transfers"][addr], int(now)):
                if w not in self.st["follow"] and w not in self.makers and w not in getattr(self, "off", ()):
                    self.st["follow"][w] = {"maker": addr, "since": now, "puur": True}
                    print(f"volg verse wallet {w[:6]} van maker {addr[:6]}")
                    mine = sorted((v["since"], x) for x, v in self.st["follow"].items()
                                  if v["maker"] == addr and not v.get("bought"))
                    cap_f = MAX_FOLLOW_DIENST if self.kind.get(addr) == "dienst" else MAX_FOLLOW_PER_MAKER
                    for _, x in mine[:-cap_f]:   # drukke bundel-dienst: alleen de nieuwste
                        del self.st["follow"][x]
        maker = addr if addr in self.makers else (self.st["follow"].get(addr) or {}).get("maker")
        s = swap_of(tx, wallet=addr)
        if maker and maker != addr:
            for m in created_mints(tx):      # de gevulde wallet maakt zelf de coin
                self.st["follow"][addr].setdefault("bought", m)
                self.signal(maker, m, "verse wallet maakte de coin", ts)
            if not (s and s["side"] == "buy") and self.tel_los(addr):
                return
        if s and maker:
            if s["side"] == "buy":
                f = self.st["follow"].get(addr)
                if f is not None:
                    if f.get("bought"):
                        return            # alleen de EERSTE koop van een verse wallet is de launch
                    f["bought"] = s["mint"]
                if self.signal(maker, s["mint"], "maker kocht" if addr == maker else "verse wallet kocht", ts):
                    self.st["trades"][-1]["maker_px"] = s["price"]     # wat betaalde hij zelf? (kosten van onze vertraging)
                    self.te_duur(self.st["trades"][-1], s["price"])
            else:
                for t in self.st["trades"]:
                    if t["mint"] == s["mint"] and t["maker"] == maker:
                        if "maker_uit" not in t:       # zijn eerste verkoop, alleen om te meten
                            t["maker_uit"], t["maker_uit_t"] = s["price"], round(now)
                        if (t.get("G") or {}).get("status") == "open":
                            self._close_g(t, "bundel/groep verkoopt", now)
                        if t["status"] in ("wacht", "open"):
                            self._close(t, "maker-groep verkoopt", now)

    def d_dev_found(self, t, dev, bought, balance, now):
        """Optie D: dev van de coin bekend. bought = tokens die hij kocht, balance = wat hij nu nog heeft."""
        d = t.setdefault("D", {})
        d.update(dev=dev, status="volgt", **{"in": float(bought), "out": max(0.0, float(bought) - float(balance))})
        print(f"OPTIE D {t['mint'][:8]}: dev {dev[:6]} kocht {bought:,.0f}, heeft nog {balance:,.0f}")
        self._d_check(t, now)

    def d_dev_swap(self, t, side, tokens, now):
        d = t["D"]
        d["in" if side == "buy" else "out"] += tokens
        self._d_check(t, now)

    def _d_check(self, t, now):
        d = t["D"]
        if d["status"] == "volgt" and d["in"] > 0 and d["out"] / d["in"] >= D_SOLD:
            d["status"], d["t_trigger"] = "koop", now
            print(f"OPTIE D {t['mint'][:8]}: dev verkocht {d['out'] / d['in']:.0%} van zijn tokens, nu kopen")

    def d_price(self, t, price, now):
        d = t.get("D") or {}
        if not price or (d.get("status") not in ("koop", "open") and (t.get("G") or {}).get("status") != "open"):
            return
        if d["status"] == "koop":
            if not self.lp_mag(t, "D"):
                return
            d.update(status="open", entry=price * (1 + SLIPPAGE), t_in=now, x=1.0, peak=1.0)
            # optie G (idee Rus 19-12): instap als D, maar geen stop-loss; verkopen zodra de bundel/groep verkoopt
            if "G" not in self.WEG:
                t["G"] = {"status": "open", "entry": d["entry"], "t_in": now, "x": 1.0, "peak": 1.0}
            print(f"OPTIE D PAPER KOOP {t['mint'][:8]} na de verkoop van de groep")
            return
        x = price * (1 - SLIPPAGE) / d["entry"]
        g = t.get("G") or {}
        if g.get("status") == "open":
            g["x"], g["peak"] = round(x, 3), max(g["peak"], round(x, 3))
            if x >= TAKE_PROFIT:
                self._close_g(t, f"{TAKE_PROFIT}x gehaald", now)
                void_bad_prices(t)
            elif now - g["t_in"] >= MAX_HOLD_B:
                self._close_g(t, "24 uur voorbij", now)
        if d.get("status") != "open":
            return
        d["x"], d["peak"] = round(x, 3), max(d["peak"], round(x, 3))
        why = (f"{TAKE_PROFIT}x gehaald" if x >= TAKE_PROFIT else "stop-loss" if x <= STOP_LOSS
               else "24 uur voorbij" if now - d["t_in"] >= MAX_HOLD_B else None)
        if why:
            d["status"], d["reden"] = "dicht", why
            d["t_uit"] = now
            d["pnl"] = round(TRADE_SOL * (x - 1) - 2 * FEE_SOL, 4)
            print(f"OPTIE D VERKOOP {t['mint'][:8]} {d['x']}x: {why} ({d['pnl']:+} SOL)")
            void_bad_prices(t)

    def muted_now(self):
        """Stilgezette makers; na een uur mogen ze weer (een dev kan in golven launchen)."""
        m = self.st.setdefault("muted", {})
        now = self.clock()
        good = self.good_sources()[0]
        for k in [k for k in m if any(k.startswith(g) for g in good)]:
            del m[k]          # bewezen winstgevende bronnen (optie H) nooit stilzetten
        for k in [k for k, t in m.items()
                  if now - t > (MUTE_FOR_DIENST if getattr(self, "kind", {}).get(k) == "dienst" else MUTE_FOR)]:
            del m[k]
            print(f"maker {k[:6]} weer actief na stilzetten")
        return m

    def signal(self, maker, mint, how, first_ts):
        if mint in SKIP_MINTS or maker in self.muted_now() or mint.endswith("BAGS"):
            return False      # bags-coins volgen we niet (Rus 19-12)
        now = self.clock()
        recent = [x for x in self.st["signals"] if x["maker"] == maker and now - x["t"] <= 600]
        k = getattr(self, "kind", {}).get(maker)
        limit = (MAX_SIGNALS_10MIN_DEV if k in ("dev", "groep") else MAX_SIGNALS_10MIN_DIENST if k == "dienst"
                 else MAX_SIGNALS_10MIN)
        if len(recent) >= limit:
            # te druk: dit is een handelsbot, geen groep die af en toe launcht -> automatisch stil
            self.st["muted"][maker] = now
            for t in self.st["trades"]:
                if t["maker"] == maker and t["status"] == "wacht":
                    t["status"], t["reden"] = "gemist", "maker te druk (stilgezet)"
            print(f"maker {maker[:6]} stilgezet: {len(recent)} signalen in 10 min (handelsbot)")
            return False
        if any(s["mint"] == mint for s in self.st["signals"]):
            # extra optie C (Rus 19-12): na een rug koopt de groep soms opnieuw vanaf de bodem
            old = next((t for t in self.st["trades"] if t["mint"] == mint and t["status"] == "dicht"
                        and (t.get("pnl") or 0) < 0 and not t.get("herkocht")), None)
            if not old or now - old.get("t_out", now) > 24 * 3600:
                return False
            old["herkocht"] = True
            how = "opnieuw na rug: " + how
        self.st["signals"].append({"t": now, "maker": maker, "mint": mint, "how": how, "first": first_ts})
        self.st["trades"].append({"mint": mint, "maker": maker, "how": how, "t_signal": now, "first": first_ts,
                                  "status": "wacht", "x": None,
                                  "bron": getattr(self, "kind", {}).get(maker, "overig")})
        print(f"SIGNAAL {mint[:8]} van maker {maker[:6]} ({how}), {now - first_ts:.1f} s na zijn tx")
        return True

    def tel_los(self, addr):
        """Tel de transacties van een gevulde wallet; kocht hij na LOS_MAX_TX nog niets, dan laten we hem los."""
        f = self.st["follow"].get(addr)
        if not f or f.get("bought"):
            return False
        f["n"] = f.get("n", 0) + 1
        if f["n"] < LOS_MAX_TX:
            return False
        del self.st["follow"][addr]
        return True

    @staticmethod
    def te_duur(t, price):
        """Is de coin al boven BRON_MAX_MC, dan kopen we de bron niet meer na (Rus 25-12)."""
        mc = (price or 0) * 1e9 * (SOL_USD_EST.get("v") or 0)
        if mc <= BRON_MAX_MC or t["maker"].startswith(BLIJFT_ZO):
            return False
        t["status"], t["reden"] = "gemist", f"te duur (${mc:,.0f}, max ${BRON_MAX_MC:,})"
        print(f"{t['mint'][:8]} niet gekocht: {t['reden']}")
        return True

    # Rus 26-12 17:47: op elkaar lijkende opties eruit. Ze openen niets meer en staan niet meer in het rapport; wat nog
    # open stond loopt af. "I" loopt onzichtbaar door: H en de uurrondes (2 van de 8) rekenen met die trades.
    WEG = frozenset("GIJKLMQ")

    # -- Rus 26-12 16:59: alleen nog coins waarvan de LP geburnd of gelockt is, in alle opties (zie lpveilig.py)
    lp_plicht = True

    @property
    def lp(self):
        if "_lp" not in self.__dict__:
            self._lp = lpveilig.Wacht(self.st.setdefault("lp", {}), self.snel_rpc)
        return self._lp

    def snel_rpc(self, method, params):
        """Buiten de gedeelde wachtrij: hier wacht een koop op."""
        self.st["rpc"].append(self.clock())
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        r = json.load(urllib.request.urlopen(urllib.request.Request(self.rpc_url, data=body, headers={"Content-Type": "application/json"}), timeout=10))
        if "error" in r:
            raise RuntimeError(str(r["error"])[:120])
        return r.get("result")

    def lp_mag(self, t, optie=None):
        """Mag deze koop door? Nog niet nagekeken = wachten. Niet veilig = de koop vervalt (bij optie "D" alleen die optie)."""
        ok = True if not self.lp_plicht else self.lp.mag(t["mint"], self.clock())
        if ok is False:
            o = t[optie] if optie else t
            o["status"], o["reden"] = "gemist", LP_REDEN
            print(f"OPTIE {optie or t.get('opt') or 'I'} {t['mint'][:8]}: {LP_REDEN}, niet kopen")
        return bool(ok)

    def lp_wachtend(self):
        """Coins waarvoor nu een koop klaarstaat of zo klaar kan staan."""
        ts = self.st["trades"]
        uit = [t["mint"] for t in ts if t["status"] == "wacht" or (t.get("D") or {}).get("status") == "koop"]
        for j in self.st.get("jtrades", []) + self.extra_trades() + self.st.get("ttrades", []) + self.st.get("utrades", []) + self.st.get("vtrades", []) + self.st.get("wtrades", []):
            if j["status"] == "wacht":
                uit.append(j["mint"])
        return uit

    async def _lp_lus(self):
        while True:
            try:
                self.lp.onthoud(await asyncio.to_thread(self.lp.kijk, self.lp_wachtend(), self.clock()))
            except Exception as e:
                print(f"FOUT in LP-controle (gaat door, tot die tijd geen koop): {type(e).__name__}: {str(e).replace(self.key, '***')}")
                await asyncio.sleep(2)
            await asyncio.sleep(0.5)

    def _on_coin_tx(self, t, tx, now):
        s = swap_of(tx, mint=t["mint"])
        if not s:
            return
        if s["side"] == "sell" and "maker_uit" not in t and (s["wallet"] in self.makers or s["wallet"] in self.st["follow"]):
            t["maker_uit"], t["maker_uit_t"] = s["price"], round(now)     # zijn eerste verkoop, alleen om te meten
        if t["status"] == "wacht":
            if now < t["t_signal"] + EXEC_DELAY:
                return                       # deze swap was er eerder dan wij konden zijn
            if now - t["first"] > MAX_LAG:
                t["status"], t["reden"] = "gemist", f"te laat ({now - t['first']:.0f} s na de maker)"
                return
            if self.te_duur(t, s["price"]) or not self.lp_mag(t):
                return
            t["entry"] = s["price"] * (1 + SLIPPAGE)
            t["grens"] = True         # gekocht onder de regel van BRON_MAX_MC
            t["t_in"] = now
            t["lag_s"] = round(now - t["first"], 1)
            t["status"], t["x"], t["peak"] = "open", 1.0, 1.0
            # extra optie B (Rus 19-12): NIET verkopen als de dev verkoopt, alleen 2x / 0,6x / 24 uur
            t["B"] = {"status": "open", "x": 1.0, "peak": 1.0}
            # extra optie E (19-12): zoals B maar ZONDER stop-loss: na een dump komt vaak nog een run (FYoP8i)
            t["E"] = {"status": "open", "x": 1.0, "peak": 1.0}
            # extra optie I (20-12, fibonacci liep na onze 2x door naar 14x): helft verkopen op 2x,
            # de rest laten lopen tot hij 40% onder zijn top zakt (of 24 uur)
            t["I"] = {"status": "open", "x": 1.0, "peak": 1.0}
            # extra optie K (20-12, Rus: coins vinden VOORDAT ze de 5m-trend halen): alleen kopen als deze groep
            # al eerder coins in de 5m-trend had (geleerd door de jacht); verkopen als optie I
            if "K" not in self.WEG and self.trend_score(t["maker"]) >= K_MIN_TREND:
                t["K"] = {"status": "open", "x": 1.0, "peak": 1.0, "score": self.trend_score(t["maker"])}
                # optie J (nieuw, Rus 23-12): als K, maar met stop-loss (winnaars stijgen meteen na onze instap)
                t["J"] = {"status": "open", "x": 1.0, "peak": 1.0}
            self.jup_queue().append(("koop", t, time.time()))      # van elke trade, niet alleen optie K
            print(f"PAPER KOOP {t['mint'][:8]} {t['lag_s']} s na de maker")
            return
        if (s["wallet"] in self.makers or s["wallet"] in self.st["follow"]) and s["side"] == "sell":
            self.update_price(t, s["price"], now)
            return self._close(t, "maker-groep verkoopt", now)
        self.update_price(t, s["price"], now)

    def update_price(self, t, price, now, source="swap"):
        b = t.get("B") or {}
        e = t.get("E") or {}
        i = t.get("I") or {}
        k = t.get("K") or {}
        jj = t.get("J") or {}
        q = self.open_q(t)
        if not price or (t["status"] != "open" and b.get("status") != "open" and e.get("status") != "open"
                         and i.get("status") != "open" and k.get("status") != "open" and jj.get("status") != "open"
                         and q.get("status") != "open"):
            return
        if source != "dex" and not t.get("dex_checked"):
            return      # swap-prijzen pas vertrouwen als de instap op DexScreener is geijkt (fout H3efhQ 19-12)
        if source == "dex" and not t.get("dex_checked"):
            t["dex_checked"] = True
            ratio = price / (t["entry"] / (1 + SLIPPAGE))
            sol = SOL_USD_EST.get("v") or 0
            entry_ok = sol and t["entry"] * 1e9 * sol < 10e6
            if ratio < 1 / 3 and entry_ok:
                # instapprijs past bij een launch: dan is dit een echte rug vlak na onze koop, geen meetfout.
                # Opnieuw ijken zou het verlies laten verdwijnen.
                print(f"snelle rug bij {t['mint'][:8]}: eerste koers {ratio:.2f}x van onze instap, telt als verlies")
            elif ratio > 3 and t.get("instap_ok"):
                # onze instap is al bevestigd door Jupiter: dan klopt de koers van de site niet
                print(f"[{t['mint'][:8]}: koers van de site {ratio:.1f}x boven de echte instap, telt niet mee]")
                t["status"], t["reden"] = "ongeldig", "koersbron klopt niet"
                for o in (b, e, i, k, jj, q):
                    if o:
                        o["status"] = "ongeldig"
                return
            elif ratio > 3 or ratio < 1 / 3:   # bronnen meten anders: instap opnieuw ijken op DexScreener
                if t.get("grens") and self.te_duur(t, price):         # bij nader inzien was hij al te duur: deze koop telt nergens mee
                    t["status"] = "ongeldig"
                    for o in (b, e, i, k, jj, q):
                        if o:
                            o["status"] = "ongeldig"
                    return
                print(f"prijsbronnen verschillen ({ratio:.2f}x) bij {t['mint'][:8]}: instap geijkt op DexScreener")
                t["entry"] = price * (1 + SLIPPAGE)
                t["geijkt"] = True
                t["x"] = t["peak"] = round((1 - SLIPPAGE) / (1 + SLIPPAGE), 3)
                for o in (b, e, i, k, jj, q):
                    if o:
                        o["x"] = o["peak"] = t["x"]
                return
        x = price * (1 - SLIPPAGE) / t["entry"]
        if b.get("status") == "open":
            b["x"] = round(x, 3)
            b["peak"] = max(b.get("peak", 1.0), round(x, 3))
            if x >= TAKE_PROFIT:
                self._close_b(t, f"{TAKE_PROFIT}x gehaald", now)
            elif x <= STOP_LOSS:
                self._close_b(t, "stop-loss", now)
        if e.get("status") == "open":
            e["x"], e["peak"] = round(x, 3), max(e.get("peak", 1.0), round(x, 3))
            e["low"] = min(e.get("low", 1.0), round(x, 3))
            if x >= TAKE_PROFIT:
                self._close_opt(t, "E", f"{TAKE_PROFIT}x gehaald", now)
        self.q_price(t, q, x, now)
        for key, o in (("I", i), ("K", k), ("J", jj)):
            if o.get("status") != "open":
                continue
            if key == "J" and not o.get("half") and x <= J_STOP:
                o["x"], o["low"] = round(x, 3), min(o.get("low", 1.0), round(x, 3))
                self._close_i(t, f"stop-loss op {J_STOP}x", now, "J")
                continue
            o["x"], o["peak"] = round(x, 3), max(o.get("peak", 1.0), round(x, 3))
            o["low"] = min(o.get("low", 1.0), round(x, 3))
            if not o.get("half") and x >= TAKE_PROFIT:
                o["half"] = round(x, 3)
                o["t_half"] = round(now)      # om te zien of lang wachten iets oplevert
                if key == "K" or (key == "I" and not t.get("K")):
                    self.jup_queue().append(("helft", t, time.time()))
                o["pnl_half"] = round(0.5 * TRADE_SOL * (x - 1), 4)
                print(f"OPTIE {key} {t['mint'][:8]}: helft verkocht op {x:.2f}x, rest loopt door")
            elif o.get("half") and x <= TRAIL_I * o["peak"]:
                self._close_i(t, f"rest verkocht: {int((1 - TRAIL_I) * 100)}% onder de top ({o['peak']}x)", now, key)
        if t["status"] != "open":
            return
        t["x"] = round(x, 3)
        t["peak"] = max(t.get("peak", 1.0), round(x, 3))
        if x >= TAKE_PROFIT:
            self._close(t, f"{TAKE_PROFIT}x gehaald", now)
        elif x <= STOP_LOSS:
            self._close(t, "stop-loss", now)

    def narug_price(self, mint, price, now):
        """Na een verliestrade 24 uur de koers volgen: komt de coin terug vanaf de bodem?"""
        r = self.st["narug"].get(mint)
        if not r or not price:
            return
        x = price / r["entry"]
        r["nu"] = round(x, 3)
        if r["low"] is None or x < r["low"]:
            r["low"], r["high"] = round(x, 4), round(x, 4)    # nieuwe bodem: herstel opnieuw meten
        elif x > (r["high"] or 0):
            r["high"] = round(x, 4)
            low = max(r["low"], 1e-4)      # leeggetrokken pool: bodem is afgerond 0
            if r["high"] / low >= 2 and not r.get("gemeld"):
                r["gemeld"] = True
                print(f"TERUGKEER {mint[:8]}: {r['high'] / low:.1f}x vanaf de bodem na de rug")

    def tick(self):
        now = self.clock()
        for t in self.st["trades"]:
            d = t.get("D") or {}
            if d.get("status") == "koop" and now - d.get("t_trigger", now) > 600:
                d["status"] = "geen koers (coin dood)"     # 10 min geen DexScreener-koers: niemand handelt
            if d.get("status") == "volgt" and now - t["t_signal"] > D_WATCH:
                d["status"] = "dev verkocht niet"
            if (t.get("E") or {}).get("status") == "open" and now - t["t_in"] >= MAX_HOLD_B:
                self._close_opt(t, "E", "24 uur voorbij", now)
            if (t.get("Q") or {}).get("status") == "open" and now - t["t_in"] >= MAX_HOLD_B:
                self._close_q(t, "24 uur voorbij")
            for key in ("I", "K", "J"):
                if (t.get(key) or {}).get("status") == "open" and now - t["t_in"] >= MAX_HOLD_B:
                    self._close_i(t, "24 uur voorbij", now, key)
            if (t.get("B") or {}).get("status") == "open" and now - t["t_in"] >= MAX_HOLD_B:
                self._close_b(t, "24 uur voorbij", now)
            if t["status"] == "open" and now - t["t_in"] >= MAX_HOLD:
                self._close(t, "2 uur voorbij", now)
            elif t["status"] == "wacht" and now - t["t_signal"] >= 600:
                t["status"], t["reden"] = "gemist", "geen swap binnen 10 min"

    def _close(self, t, why, now):
        if t["status"] == "wacht":
            t["status"], t["reden"] = "gemist", why + " (voor onze koop)"
            return
        t["status"], t["reden"], t["t_out"] = "dicht", why, now
        t["pnl"] = round(TRADE_SOL * ((t["x"] or 0) - 1) - 2 * FEE_SOL, 4)
        print(f"PAPER VERKOOP {t['mint'][:8]} {t['x']}x: {why} ({t['pnl']:+} SOL)")
        if t["pnl"] < 0 and t.get("entry"):
            self.st["narug"][t["mint"]] = {"t0": now, "entry": t["entry"], "x_out": t["x"],
                                           "geijkt": bool(t.get("dex_checked")),
                                           "low": None, "high": None, "nu": None}

    def _nawin(self, t, k, o, now):
        e = o.get("entry") or t.get("entry")
        if (o.get("x") or 0) >= 2 and e and t["mint"] not in self.st.setdefault("nawin", {}):
            self.st["nawin"][t["mint"]] = {"t0": now, "entry": e, "opt": k, "x_out": o["x"],
                                           "high": None, "nu": None}

    def nawin_price(self, mint, price):
        r = self.st.get("nawin", {}).get(mint)
        if not r or not price:
            return
        x = price / r["entry"]
        r["nu"] = round(x, 3)
        r["high"] = round(max(r["high"] or 0, x), 3)

    def _close_opt(self, t, k, why, now):
        o = t[k]
        o["status"], o["reden"] = "dicht", why
        o["pnl"] = round(TRADE_SOL * ((o["x"] or 0) - 1) - 2 * FEE_SOL, 4)
        self._nawin(t, k, o, now)
        print(f"OPTIE {k} {t['mint'][:8]} {o['x']}x: {why} ({o['pnl']:+} SOL)")

    @staticmethod
    def i_value(o):
        """Optie I: waarde nu (dicht = vast, open = tegen de koers van nu)."""
        if not o or o.get("status") not in ("open", "dicht"):
            return 0.0
        if o["status"] == "dicht":
            return o.get("pnl", 0)
        x = o.get("x") or 0
        if o.get("half"):
            return o.get("pnl_half", 0) + 0.5 * TRADE_SOL * (x - 1) - 2 * FEE_SOL
        return TRADE_SOL * (x - 1) - 2 * FEE_SOL

    def _close_i(self, t, why, now, key="I"):
        o = t[key]
        o["status"], o["reden"] = "dicht", why
        if key == "K" or (key == "I" and not t.get("K")):
            self.jup_queue().append(("rest", t, time.time()))
        x = o["x"] or 0
        if o.get("half"):
            o["pnl"] = round(o.get("pnl_half", 0) + 0.5 * TRADE_SOL * (x - 1) - 2 * FEE_SOL, 4)
        else:
            o["pnl"] = round(TRADE_SOL * (x - 1) - 2 * FEE_SOL, 4)
        print(f"OPTIE {key} {t['mint'][:8]} {x}x: {why} ({o['pnl']:+} SOL)")

    # -- optie Q (Rus 24-12): bij wallets waarvan de pool na de stijging meestal wordt leeggehaald 75% verkopen op 3x en
    # de rest op 4x. Instap als I; alleen de wallets uit live_config "optie_q", alleen trades vanaf "vanaf".
    def q_conf(self):
        try:
            c = json.load(open(f"{self.data_dir}/live_config.json")).get("optie_q") or {}
        except Exception:
            c = {}
        return c.get("wallets", []), float(c.get("vanaf", 0))

    def open_q(self, t):
        if "Q" not in self.WEG and "Q" not in t and (t.get("I") or {}).get("status") == "open":
            wallets, vanaf = self.q_conf()
            if t["maker"] in wallets and t["t_signal"] >= vanaf:
                t["Q"] = {"status": "open", "x": 1.0, "peak": 1.0}
        return t.get("Q") or {}

    def q_price(self, t, q, x, now):
        if q.get("status") != "open":
            return
        q["x"], q["peak"] = round(x, 3), max(q.get("peak", 1.0), round(x, 3))
        if not q.get("half") and x >= Q_X[0]:
            q["half"], q["t_half"] = round(x, 3), round(now)
            q["pnl_half"] = round(Q_DEEL * TRADE_SOL * (x - 1), 4)
            print(f"OPTIE Q {t['mint'][:8]}: 75% verkocht op {x:.2f}x, rest wacht op {Q_X[1]:g}x")
        if q.get("half") and x >= Q_X[1]:
            self._close_q(t, f"rest verkocht op {x:.2f}x")

    @staticmethod
    def q_value(q):
        if q.get("status") == "dicht":
            return q.get("pnl", 0)
        rest = (1 - Q_DEEL if q.get("half") else 1) * TRADE_SOL
        return q.get("pnl_half", 0) + rest * ((q.get("x") or 0) - 1) - 2 * FEE_SOL

    def _close_q(self, t, why):
        q = t["Q"]
        q["pnl"] = round(self.q_value(q), 4)
        q["status"], q["reden"] = "dicht", why
        print(f"OPTIE Q {t['mint'][:8]} {q['x']}x: {why} ({q['pnl']:+} SOL)")

    def q_lines(self, trades):
        wallets, _ = self.q_conf()
        if not wallets or "Q" in self.WEG:
            return []
        qs = [(t["maker"], t["Q"]) for t in trades if (t.get("Q") or {}).get("status") in ("open", "dicht")]
        vals = [self.q_value(q) for _, q in qs]
        out = [f"- Q (75% verkopen op 3x, rest op 4x): {sum(vals):+.2f} SOL · {len(qs)} trades · "
               f"{sum(1 for _, q in qs if q.get('half'))} haalden 3x · {sum(1 for _, q in qs if q['peak'] >= Q_X[1])} haalden 4x · "
               f"W {sum(1 for v in vals if v > 0.01)} / V {sum(1 for v in vals if v < -0.01)}"]
        per = {w: [v for (m, _), v in zip(qs, vals) if m == w] for w in wallets}
        return out + ["  - Q per wallet: " + " · ".join(f"{w[:6]} {sum(v):+.2f} ({len(v)})" for w, v in per.items())]

    def _close_g(self, t, why, now):
        g = t["G"]
        g["status"], g["reden"] = "dicht", why
        g["pnl"] = round(TRADE_SOL * ((g["x"] or 0) - 1) - 2 * FEE_SOL, 4)
        self._nawin(t, "G", g, now)
        print(f"OPTIE G {t['mint'][:8]} {g['x']}x: {why} ({g['pnl']:+} SOL)")

    def _close_b(self, t, why, now):
        b = t["B"]
        b["status"], b["reden"] = "dicht", why
        b["pnl"] = round(TRADE_SOL * ((b["x"] or 0) - 1) - 2 * FEE_SOL, 4)
        self._nawin(t, "B", b, now)
        print(f"OPTIE B (dev-verkoop negeren) {t['mint'][:8]} {b['x']}x: {why} ({b['pnl']:+} SOL)")

    def _per_maker_rows(self, trades):
        def mtm(o):
            if not o:
                return 0.0
            if o["status"] == "dicht":
                return o.get("pnl", 0)
            if o["status"] == "open":
                return TRADE_SOL * ((o.get("x") or 0) - 1) - 2 * FEE_SOL
            return 0.0
        rows = {}
        for t in trades:
            if t["mint"].endswith("BAGS") or t["status"] == "ongeldig":
                continue
            r = rows.setdefault(t["maker"], {"n": 0, "e": 0.0, "e2": 0, "en": 0, "g": 0.0, "g2": 0, "gn": 0})
            r["n"] += 1
            for k in ("E", "G"):
                o = t.get(k)
                if o and o["status"] in ("open", "dicht"):
                    r[k.lower()] += mtm(o)
                    r[k.lower() + "n"] += 1
                    r[k.lower() + "2"] += (o.get("peak") or o.get("x") or 0) >= 2
        out = sorted(rows.items(), key=lambda kv: -(kv[1]["e"] + kv[1]["g"]))
        return [f"| {m[:6]} | {getattr(self, 'kind', {}).get(m, '')} | {r['n']} | {r['e']:+.2f} ({r['en']}) | "
                f"{r['e2']} van {r['en']} | {r['g']:+.2f} ({r['gn']}) | {r['g2']} van {r['gn']} |"
                for m, r in out] or ["| nog niets | | | | | | |"]

    def good_sources(self):
        """Optie H: alleen bronnen die Claude/Rus als winstgevend aanwijzen (data/live_config.json).
        Telt alleen trades NA het moment van aanwijzen, zodat het geen terugkijken is."""
        try:
            c = json.load(open(f"{self.data_dir}/live_config.json"))
            return [str(x) for x in c.get("goede_bronnen", [])], float(c.get("goede_bronnen_vanaf", 0))
        except Exception:
            return [], 0.0

    def option_h_lines(self, trades):
        """Optie H bovenaan het rapport: per winnende bron, alleen trades van ná het aanwijzen.
        Een bron die eruit gaat houdt zijn oude trades in de telling; anders zou weghalen de winst mooier maken."""
        good, since = self.good_sources()
        if not good:
            return []
        try:
            c = json.load(open(f"{self.data_dir}/live_config.json"))
        except Exception:
            c = {}
        since2, start, stop = c.get("goede_bronnen_vanaf2", 0), c.get("bron_vanaf", {}), c.get("bron_tot", {})
        allen = good + [b for b in stop if b not in good]
        out = []
        if since2:
            rows, tot, n_all, n2_all = [], 0.0, 0, 0
            for b in allen:
                t0, t1 = max(since2, start.get(b[:6], 0)), stop.get(b, 1e12)
                if t1 <= t0:
                    continue
                os_ = [t["I"] for t in trades if t["maker"].startswith(b) and t0 <= t.get("t_signal", 0) < t1
                       and t["status"] != "ongeldig" and not t["mint"].endswith("BAGS")
                       and (t.get("I") or {}).get("status") in ("open", "dicht")]
                v = sum(self.i_value(o) for o in os_)
                n2 = sum(1 for o in os_ if (o.get("peak") or 0) >= 2)
                tot, n_all, n2_all = tot + v, n_all + len(os_), n2_all + n2
                rows.append((v, f"- {b[:6]}: {v:+.2f} SOL ({len(os_)} trades, {n2} haalden 2x)"
                                + (" · eruit gehaald, oude trades tellen nog mee" if b in stop else "")))
            out += [f"**WINNENDE BRONNEN (optie H): {tot:+.2f} SOL** als je nu alles verkoopt · {n_all} trades · "
                    f"{n2_all} haalden 2x",
                    f"(helft op 2x, rest laten lopen; alleen trades van na het aanwijzen, vanaf "
                    f"{time.strftime('%d-%m %H:%M', time.gmtime(since2 + 3600))} NL)",
                    *[r for _, r in sorted(rows, key=lambda r: -r[0])], ""]
        return out if since2 and since2 <= since else out + self._h_lines(trades, allen, since)

    def overview_lines(self, trades, since):
        """Eén regel per optie, allemaal op dezelfde manier geteld, zodat ze eerlijk te vergelijken zijn."""
        good = self.good_sources()[0]
        try:       # weggehaalde bronnen: trades van vóór het weghalen blijven meetellen; nieuwe tellen pas vanaf het aanwijzen
            c = json.load(open(f"{self.data_dir}/live_config.json"))
        except Exception:
            c = {}
        start, stop = c.get("bron_vanaf", {}), c.get("bron_tot", {})
        in_h = lambda t: any(t["maker"].startswith(g) and t.get("t_signal", 0) >= start.get(g[:6], 0) for g in good) or \
            any(t["maker"].startswith(b) and t.get("t_signal", 0) < end for b, end in stop.items())
        early = [t for t in trades if (self.entry_mc(t) or 1e12) < L_MAX_MC]
        mid = [t for t in trades if t.get("t_signal", 0) >= M_SINCE and M_MC[0] <= (self.entry_mc(t) or 0) < M_MC[1]]
        rows = [("H", "alleen gekozen bronnen", "I", [t for t in trades if in_h(t)]),
                ("K", "groepen uit de trend", "K", trades), ("L", "K, instap onder $30K", "K", early),
                ("M", "I, instap $8K-$80K", "I", mid),
                ("J", "K met stop-loss", "J", trades), ("I", "alle bronnen, helft op 2x", "I", trades),
                ("E", "alle bronnen, alles op 2x", "E", trades), ("D", "kopen na dev-verkoop", "D", trades),
                ("G", "D, verkopen met de groep", "G", trades)]
        out = [f"**ALLES OP NUL SINDS {time.strftime('%d-%m %H:%M', time.gmtime(since + 3600))} NL**" if since else "**OVERZICHT**",
               "(als je nu alles verkoopt; W = trades op winst, V = op verlies)"]
        for naam, uitleg, key, ts in rows:
            if naam in self.WEG:
                continue
            os_ = [t[key] for t in ts if isinstance(t.get(key), dict) and t[key].get("status") in ("open", "dicht")]
            vals = [self.i_value(o) for o in os_]
            out.append(f"- {naam} ({uitleg}): {sum(vals):+.2f} SOL · {len(os_)} trades · "
                       f"{sum(1 for o in os_ if (o.get('peak') or 0) >= TAKE_PROFIT)} haalden 2x · "
                       f"W {sum(1 for v in vals if v > 0.01)} / V {sum(1 for v in vals if v < -0.01)}")
        out += self.n_lines() + self.o_lines() + self.p_lines() + self.q_lines(trades) + self.r_lines() + self.optie_t.regels() + self.optie_u.regels() + self.optie_v.regels() + self.optie_w.regels() + self.optie_x.regels()
        now = self.clock() if trades else 0
        blind = sum(1 for t in trades if (t.get("I") or {}).get("status") == "open"
                    and now - max(t.get("px_t") or 0, t.get("t_in") or 0) > BLIND_AFTER)
        n_open = sum(1 for t in trades if (t.get("I") or {}).get("status") == "open")
        return out + [f"Open trades zonder verse koers (langer dan {BLIND_AFTER // 60} min): {blind} van {n_open}" + (" (hun stand staat stil en kan dus nog veranderen)"
                                                              if blind else ""), ""]

    def _h_lines(self, trades, good, since):
        if not good:
            return []
        sel = [t for t in trades if t.get("t_signal", 0) >= since and t["status"] != "ongeldig"
               and not t["mint"].endswith("BAGS") and any(t["maker"].startswith(g) for g in good)]

        def mtm(o):
            if not o:
                return 0.0
            if o["status"] == "dicht":
                return o.get("pnl", 0)
            if o["status"] == "open":
                if o.get("half"):
                    return (o.get("pnl_half") or TRADE_SOL / 2 * (o["half"] - 1)) + TRADE_SOL / 2 * ((o.get("x") or 0) - 1) - 2 * FEE_SOL
                return TRADE_SOL * ((o.get("x") or 0) - 1) - 2 * FEE_SOL
            return 0.0
        parts = []
        for k in ("E", "I", "G"):
            os_ = [t.get(k) for t in sel if t.get(k) and t[k]["status"] in ("open", "dicht")]
            n2 = sum(1 for o in os_ if (o.get("peak") or o.get("x") or 0) >= 2)
            parts.append(f"{k}: {sum(mtm(o) for o in os_):+.3f} SOL ({len(os_)} trades, {n2} haalden 2x)")
        return [f"**Optie H met terugkijken, te gunstig** ({', '.join(g[:6] for g in good)}; "
                f"telt vanaf {time.strftime('%m-%d %H:%M', time.gmtime(since))} UTC, als je nu alles verkoopt): "
                + " · ".join(parts), ""]

    # -- rapport
    def reset_since(self):
        """Opties D/E/G/I/J tellen opnieuw vanaf dit moment (Rus 23-12: alleen met de bronnen die nu nog aan staan)."""
        try:
            return float(json.load(open(f"{self.data_dir}/live_config.json")).get("opnieuw_vanaf", 0))
        except Exception:
            return 0.0

    def report(self):
        full = self.st["trades"]
        since = self.reset_since()
        trades = full = [t for t in full if t.get("t_signal", 0) >= since]     # Rus 23-12: alles op nul, ook K, L en H
        done = [t for t in trades if t["status"] == "dicht"]
        lags = [t["lag_s"] for t in trades if t.get("lag_s") is not None and t["status"] in ("open", "dicht")]
        pnl = sum(t["pnl"] for t in done)
        fmt = lambda ts: time.strftime("%m-%d %H:%M", time.gmtime(ts)) if ts else ""
        L = ["# Live-bot (testmodus, geen echt geld)", "",
             f"Bijgewerkt: {fmt(self.clock())} UTC · makers gevolgd: {len(self.makers)} · verse wallets: {len(self.st['follow'])}",
             f"Credits laatste uur: {len(self.st['rpc'])} (limiet {self.cap()}) · "
             f"overgeslagen (niet nodig): {self.st.get('skipped', 0)}"
             + (f" · stilgezet (te druk): {', '.join(m[:6] for m in self.st.get('muted', {}))}" if self.st.get("muted") else ""), "",
             *self.overview_lines(trades, since),
             *self.option_h_lines(full),
             f"Inzet {TRADE_SOL} SOL per trade. "
             + (f"Gemiddeld **{sum(lags) / len(lags):.1f} s** na de maker binnen." if lags else "")
             + " (Optie A, verkopen als de dev verkoopt, is uitgezet op verzoek van Rus.)", "",
             "Bron van de signalen bij optie E: " + (" · ".join(
                 f"{b}: {len(es)} trades, {sum(x['E']['pnl'] for x in es):+.3f} SOL"
                 for b in ("dev", "groep", "dienst", "caller", "sniper", "overig")
                 for es in [[t for t in trades if t.get("bron", "overig") == b
                             and (t.get("E") or {}).get("status") == "dicht"]] if es) or "nog geen afgesloten trades"), "",
             *([] if "G" in self.WEG else ["**Optie G, instap als D, geen stop-loss, verkopen zodra de bundel/groep verkoopt** (of 2x / 24 uur): " + (lambda gs: (
                 f"{len([x for x in gs if x['status'] == 'dicht'])} afgesloten, "
                 f"{sum(x.get('pnl', 0) for x in gs if x['status'] == 'dicht'):+.3f} SOL · "
                 f"{len([x for x in gs if x['status'] == 'open'])} open") if gs else "nog niets")(
                 [t["G"] for t in trades if t.get("G")]), ""]),
             "**Optie E, instap bij het signaal, zonder stop-loss** (alleen 2x / 24 uur; optie B is uitgezet op verzoek van Rus): " + (lambda es: (
                 f"{len([x for x in es if x['status'] == 'dicht'])} afgesloten, "
                 f"{sum(x.get('pnl', 0) for x in es if x['status'] == 'dicht'):+.3f} SOL · "
                 f"{len([x for x in es if x['status'] == 'open'])} open" if es else "nog niets"))(
                 [t["E"] for t in trades if t.get("E")]), "",
             "**Optie D, pas kopen als de dev 75% van zijn tokens verkocht heeft** (daarna 2x / 0,6x / 24 uur): " + (lambda ds: (
                 f"{len([d for d in ds if d['status'] == 'dicht'])} afgesloten, "
                 f"{sum(d.get('pnl', 0) for d in ds if d['status'] == 'dicht'):+.3f} SOL · "
                 f"{len([d for d in ds if d['status'] == 'open'])} open · "
                 f"{len([d for d in ds if d['status'] == 'volgt'])} wachten op verkoop dev" if ds else "nog niets"))(
                 [t["D"] for t in trades if t.get("D")]), "",
             "**Als je nu alles verkoopt** (afgesloten + open trades tegen de koers van nu, eerlijkste vergelijking): "
             + " · ".join(f"{k}: {v:+.3f} SOL" for k, v in (
                 (k, sum((o.get("pnl", 0) if o["status"] == "dicht" else
                          (TRADE_SOL * ((o.get("x") or 0) - 1) - 2 * FEE_SOL) if o["status"] == "open" else 0)
                         for o in [t.get(k) for t in trades if t.get(k)]))
                 for k in ("D", "E", "G") if k not in self.WEG)), "",
             *([] if "I" in self.WEG else [(lambda os_: f"**Optie I, helft verkopen op 2x, rest loopt tot 40% onder de top** (instap als E, "
                          f"geen stop-loss, max 24 uur): als je nu alles verkoopt "
                          f"**{sum(self.i_value(o) for o in os_):+.3f} SOL** · {len(os_)} trades · "
                          f"{sum(1 for o in os_ if o.get('half'))} haalden 2x · "
                          f"beste: {max([o.get('peak', 0) for o in os_] or [0])}x")(
                 [t["I"] for t in trades if t.get("I") and t["I"].get("status") in ("open", "dicht")
                  and t.get("t_signal", 0) >= I_SINCE]), ""]),
             *([] if "K" in self.WEG else self.k_lines(full)),
             *([] if "J" in self.WEG else self.jnew_lines(trades)),
             *(self.hunter.report_lines() if getattr(self, "hunter", None) else []),
             "**Per bron (maker), als je nu alles verkoopt** (beste bovenaan):",
             "| Maker | Soort | Signalen | Optie E SOL | E 2x gehaald | Optie G SOL | G 2x gehaald |",
             "| --- | --- | --- | --- | --- | --- | --- |",
             *self._per_maker_rows(full), "",
             "**Winnaars na onze verkoop op 2x gevolgd** (24 uur, x t.o.v. onze instap):",
             *([f"- {m[:6]} (optie {r['opt']}): verkocht op {r['x_out']}x, piek daarna {r['high']}x, nu {r['nu']}x"
                + (" (piek pas gemeten vanaf 19-12 avond)" if r.get("laat") else "")
                if r.get("high") else f"- {m[:6]} (optie {r['opt']}): nog geen koers"
                for m, r in self.st.get("nawin", {}).items() if r.get("t0", 0) >= since] or ["- nog niets"]), "",
             "**Na de rug gevolgd** (24 uur, x t.o.v. onze instap; herstel = hoogste na bodem / bodem):",
             *([f"- {m[:6]}: verkocht op {r['x_out']}x, bodem {r['low']}x, nu {r['nu']}x, herstel "
                f"{(r['high'] / r['low']):.1f}x vanaf bodem" + ("" if r.get("geijkt", True) else " (instap niet geijkt, kan afwijken)")
                if r.get('low') else f"- {m[:6]}: nog geen koers"
                for m, r in self.st["narug"].items() if r.get("t0", 0) >= since] or ["- nog niets"]), "",
             "| Coin | Maker | Signaal | Hoe | Na maker | x (A) | Piek | Status (A) | Reden (A) | SOL (A) | Optie B | Optie D (dev) | Optie E |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for t in reversed([t for t in trades if not t["mint"].endswith("BAGS")][-60:]):
            L.append(f"| [{t['mint'][:6]}…](https://dexscreener.com/solana/{t['mint']}) | {t['maker'][:6]} ({t.get('bron', '')}) | "
                     f"{fmt(t['t_signal'])} | {t['how']} | {t.get('lag_s', '')} s | {t.get('x') or ''} | "
                     f"{t.get('peak', '')} | {t['status']} | {t.get('reden', '')} | {t.get('pnl', '')} | "
                     + (lambda b: f"{b.get('status')} {b.get('x')}x {b.get('reden', '')} {b.get('pnl', '')}" if b else "")(t.get("B"))
                     + " | " + (lambda d: (f"dev {d['dev'][:6]} verkocht {d['out'] / d['in']:.0%} · " if d.get("dev") and d.get("in") else
                                           f"dev {d['dev'][:6]} (geen koop gezien) · " if d.get("dev") else "")
                                + f"{d.get('status', '')} {str(d['x']) + 'x' if d.get('x') else ''} {d.get('pnl', '')}"
                                if d else "")(t.get("D"))
                     + " | " + (lambda e: f"{e.get('status')} {e.get('x')}x {e.get('reden', '')} {e.get('pnl', '')}" if e else "")(t.get("E"))
                     + " |")
        return "\n".join(L) + "\n"

    def save(self):
        os.makedirs(self.data_dir, exist_ok=True)
        # dumps in één keer is vele malen sneller dan json.dump; zolang dit loopt staan alle verbindingen stil
        s = json.dumps(self.st)
        with open(self.path + ".nieuw", "w") as f:
            f.write(s)
        os.replace(self.path + ".nieuw", self.path)
        open(f"{self.data_dir}/LIVE.md", "w").write(self.report())

    def publish(self):
        """Zet LIVE.md in branch 'live' van de repo (alleen met GH_TOKEN)."""
        if not self.gh_token:
            return
        api = f"https://api.github.com/repos/{self.gh_repo}"
        h = {"Authorization": f"Bearer {self.gh_token}", "Accept": "application/vnd.github+json",
             "User-Agent": "insiders-live"}

        def call(method, url, body=None):
            r = urllib.request.Request(url, method=method, headers=h,
                                       data=json.dumps(body).encode() if body is not None else None)
            try:
                return json.load(urllib.request.urlopen(r, timeout=20))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                raise
        try:
            if not call("GET", f"{api}/git/ref/heads/live"):
                main = call("GET", f"{api}/git/ref/heads/main")
                call("POST", f"{api}/git/refs", {"ref": "refs/heads/live", "sha": main["object"]["sha"]})
            cur = call("GET", f"{api}/contents/data/LIVE.md?ref=live")
            body = {"message": "Live-bot: rapport", "branch": "live",
                    "content": base64.b64encode(self.report().encode()).decode()}
            if cur:
                body["sha"] = cur["sha"]
            call("PUT", f"{api}/contents/data/LIVE.md", body)
        except Exception as e:
            print("publiceren mislukt:", e)

    # -- websocket
    async def _subscribe(self, addr):
        self._req += 1
        self._pending[self._req] = addr
        self.watching.add(addr)
        await self.wss[ws_deel(addr)].send(json.dumps({"jsonrpc": "2.0", "id": self._req, "method": "logsSubscribe",
                                                       "params": [{"mentions": [addr]}, {"commitment": "confirmed"}]}))

    async def _unsubscribe(self, addr):
        for (deel, sid), a in list(self.subs.items()):
            if a == addr:
                self._req += 1
                await self.wss[deel].send(json.dumps({"jsonrpc": "2.0", "id": self._req, "method": "logsUnsubscribe",
                                                      "params": [sid]}))
                del self.subs[deel, sid]
        self.watching.discard(addr)

    async def _sync_subs(self, deel=None):
        """Abonnementen bijwerken op de open verbindingen (of alleen op dit deel)."""
        want = self.wanted()
        mag = lambda a: ws_deel(a) in self.wss and deel in (None, ws_deel(a))      # noqa: E731
        for a in want - self.watching:
            if mag(a) and a not in self.watching:      # een andere ronde kan hem net gedaan hebben
                await self._subscribe(a)
        for a in self.watching - want:
            if mag(a):
                await self._unsubscribe(a)

    def _op_antwoord(self, deel, msg):
        """Antwoord op een abonnement-verzoek. Een geweigerd adres proberen we bij de volgende ronde opnieuw."""
        addr = self._pending.pop(msg["id"])
        if isinstance(msg.get("result"), int):
            self.subs[deel, msg["result"]] = addr
        elif msg.get("error"):
            self.watching.discard(addr)
            self.geweigerd = getattr(self, "geweigerd", 0) + 1
            if self.geweigerd in (1, 100, 1000):
                print(f"abonnement geweigerd ({self.geweigerd}x, {len(self.subs)} gelukt): {str(msg['error'])[:150]}")

    async def _luister(self, deel):
        """Eén van de WS_DELEN verbindingen: elk adres hoort bij een vast deel, zodat geen verbinding boven de 1.000 komt."""
        import websockets   # alleen op de server nodig (pip install websockets)
        fout = 0
        while True:
            try:
                async with websockets.connect(self.wss_url, ping_interval=30, ping_timeout=120, max_size=None) as ws:
                    self.subs = {k: a for k, a in self.subs.items() if k[0] != deel}
                    self._pending = {i: a for i, a in self._pending.items() if ws_deel(a) != deel}
                    self.watching = {a for a in self.watching if ws_deel(a) != deel}
                    self.wss[deel] = self.ws = ws
                    await self._sync_subs(deel)
                    print(f"verbonden (deel {deel + 1} van {WS_DELEN}), {len(self.watching)} abonnementen")
                    fout = 0
                    async for raw in ws:
                        msg = json.loads(raw)
                        if "id" in msg and msg["id"] in self._pending:
                            self._op_antwoord(deel, msg)
                            continue
                        if msg.get("method") != "logsNotification":
                            continue
                        p = msg["params"]
                        addr = self.subs.get((deel, p["subscription"]))
                        v = p["result"]["value"]
                        if addr and not v.get("err"):
                            asyncio.create_task(self._handle(addr, v["signature"], v.get("logs")))
                    raise ConnectionError("verbinding gesloten")
            except Exception as e:
                self.wss.pop(deel, None)
                self.ws = next(iter(self.wss.values()), None)
                fout += 1
                wait = min(120, 5 * 2 ** min(fout - 1, 5))
                print(f"websocket deel {deel + 1} weg, opnieuw verbinden over {wait} s:", e)
                await asyncio.sleep(wait)

    def lopend(self, mint):
        """De lopende trade in deze coin. Via een index: dit wordt ~300 keer per seconde gevraagd, en elke keer
        alle trades langslopen hield de processor zo bezig dat verbindingen wegvielen (27-12)."""
        ts = self.st["trades"]
        ix = getattr(self, "_per_mint", None)
        if ix is None or ix["lijst"] is not ts or len(ts) < ix["n"] or (ix["n"] and ts[ix["n"] - 1] is not ix["laatste"]):
            ix = self._per_mint = {"lijst": ts, "n": 0, "laatste": None, "bij": {}}
        for t in ts[ix["n"]:] if len(ts) > ix["n"] else ():
            ix["bij"].setdefault(t["mint"], []).append(t)
            ix["n"], ix["laatste"] = ix["n"] + 1, t
        return next((t for t in ix["bij"].get(mint, ()) if t["status"] in ("wacht", "open")), None)

    def role_of(self, addr):
        trade = self.lopend(addr)
        if trade:
            return trade["status"]
        if addr in self.makers or addr in self.p_bronnen():
            return "maker"
        return "follow"

    async def _handle(self, addr, sig, logs=None):
        f = self.st["follow"].get(addr)
        if f and self.kind.get(f["maker"]) == "dienst" and len(self.st["rpc"]) >= DIENST_SHARE * self.cap():
            self.st["skipped"] = self.st.get("skipped", 0) + 1    # credits eerst voor groepen en devs
            return
        if logs is not None and not needs_tx(self.role_of(addr), log_kind(logs)):
            self.st["skipped"] = self.st.get("skipped", 0) + 1
            self.tel_los(addr)
            return
        t0 = time.monotonic()
        self._bezig = getattr(self, "_bezig", 0) + 1
        try:
            tx = await asyncio.to_thread(self.get_tx, sig)
        finally:
            self._bezig -= 1
        duur = time.monotonic() - t0
        if duur > 4 and t0 - getattr(self, "_traag_t", -999) > 120:
            self._traag_t = t0
            print(f"TRAAG: transactie ophalen duurde {duur:.1f} s, nog {self._bezig} in de rij")
        if tx:
            self.on_tx(addr, tx)
            for j in self.__dict__.pop("_quick", []):
                asyncio.create_task(self.quick(j))
            await self._sync_subs()

    def status_page(self):
        up = int(self.clock() - self.st.get("started", self.clock()))
        conn = "verbonden" if self.ws else "NIET verbonden"
        body = (f"<h2>Live-bot: {conn}</h2><p>Draait {up // 3600} u {up % 3600 // 60} min · "
                f"{len(self.watching)} abonnementen</p><pre>{html.escape(self.report())}</pre>"
                f"<h3>Laatste meldingen</h3><pre>{html.escape(chr(10).join(LOG))}</pre>")
        return ("<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                "<meta http-equiv=refresh content=30><title>Live-bot</title>"
                "<style>pre{white-space:pre-wrap;font-size:13px}</style><body style='font-family:sans-serif;margin:12px'>" + body).encode()

    @staticmethod
    def entry_mc(t):
        """Marktwaarde in dollars bij onze instap (pump.fun: 1 miljard tokens)."""
        if t.get("entry_mc"):
            return t["entry_mc"]
        if t.get("entry") and SOL_USD_EST["v"]:
            return round(t["entry"] / (1 + SLIPPAGE) * 1e9 * SOL_USD_EST["v"])
        return None

    def data_json(self):
        """Alles wat Claude nodig heeft om mee te zoeken (geen geheimen: alleen publieke adressen en papertrades)."""
        h = getattr(self, "hunter", None)
        hs = h.st if h else {}
        keep = ("mint", "maker", "how", "t_signal", "status", "x", "peak", "lag_s", "reden", "pnl", "entry", "t_in", "geijkt", "dex_checked", "px_t",
                "maker_px", "maker_uit", "maker_uit_t")
        trades = [{**{k: t.get(k) for k in keep}, "entry_mc": self.entry_mc(t), "REAL": t.get("ECHT"),
                   **{o: {kk: (t.get(o) or {}).get(kk) for kk in ("status", "x", "peak", "low", "pnl", "half", "t_half", "reden",
                                                          "entry", "t_in", "t_trigger", "t_uit")}
                      for o in ("D", "E", "G", "I", "K", "J", "Q") if t.get(o)}}
                  for t in self.st["trades"][-40000:]]
        out = {"t": int(self.clock()), "connected": bool(self.ws), "makers": len(self.makers),
               "kind": self.kind, "muted": self.st.get("muted", {}), "report": self.report(),
               "sol_usd": SOL_USD_EST["v"], "log": list(LOG_LONG), "trades": trades, "jtrades": self.st.get("jtrades", []),
               "ntrades": self.st.get("ntrades", [])[-40000:], "otrades": self.st.get("otrades", [])[-40000:],
               "rtrades": self.st.get("rtrades", [])[-40000:], "strades": self.st.get("strades", [])[-40000:], "ttrades": self.st.get("ttrades", [])[-40000:],
               "utrades": self.st.get("utrades", [])[-40000:], "ukijkt": self.optie_u.reden, "vtrades": self.st.get("vtrades", [])[-40000:], "wtrades": self.st.get("wtrades", [])[-40000:], "xtrades": self.st.get("xtrades", [])[-40000:], "xstarts": self.st.get("xstarts", {}), "wgezien": self.st.get("wgezien", {}), "wvers": self.st.get("wvers", {}), "vkijkt": self.st.get("vkijkt", {}), "rwatch": self.st.get("rwatch", {}),
               "ptrades": self.st.get("ptrades", [])[-40000:], "top10": self.top10.st if getattr(self, "top10", None) else {},
               "hunt": {k: hs.get(k) for k in ("seen", "hits", "funders", "dests", "added", "geld_added", "bundles")}}
        txt = json.dumps(out)
        for sec in _SECRETS:
            if sec:
                txt = txt.replace(sec, "***")
        return txt.encode()

    def start_status_server(self):
        bot = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith("/data.json"):
                    data = bot.data_json()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                data = bot.status_page()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        try:
            srv = ThreadingHTTPServer(("0.0.0.0", STATUS_PORT), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            print(f"statuspagina op poort {STATUS_PORT}")
        except OSError as e:
            print("statuspagina niet gestart:", e)

    def _head(self):
        r = subprocess.run(["git", "-C", self.repo_dir, "rev-parse", "HEAD"], capture_output=True, text=True)
        return r.stdout.strip()

    async def _housekeeping(self):
        last_pull = last_pub = 0
        while True:
            await asyncio.sleep(30)
            now = self.clock()
            if now - last_pull >= REPO_REFRESH:
                last_pull = now
                before = self._head()
                await asyncio.to_thread(subprocess.run, ["git", "-C", self.repo_dir, "pull", "-q"], capture_output=True)
                try:
                    self.load_makers()
                except Exception as e:
                    print(f"FOUT bij makers laden: {e}")
                if before and self._head() != before and self._code_changed(before):
                    print("nieuwe code binnengehaald, herstart")
                    self.save()
                    os._exit(3)          # systemd start de bot opnieuw met de nieuwe code
            try:
                self.tick()
            except Exception as e:
                print(f"FOUT in tick (gaat door): {type(e).__name__}: {e}")
            if self.ws:
                try:
                    await self._sync_subs()
                except Exception as e:
                    print("abonnementen bijwerken mislukt:", e)
            try:
                self.save()
                if now - last_pub >= PUBLISH_EVERY:
                    last_pub = now
                    await asyncio.to_thread(self.publish)
            except Exception as e:
                print(f"FOUT bij opslaan/publiceren (gaat door): {type(e).__name__}: {e}")

    def _code_changed(self, before):
        r = subprocess.run(["git", "-C", self.repo_dir, "diff", "--name-only", before, "HEAD"],
                           capture_output=True, text=True)
        return any(f.endswith(".py") for f in r.stdout.split())

    async def _prices(self):
        """Lus die nooit mag stoppen: een fout in één ronde wordt gemeld en de volgende ronde gaat door
        (19-12: lus viel stil -> trades bleven op 'wacht' en optie D zocht geen devs meer)."""
        n = 0
        while True:
            await asyncio.sleep(10)
            n += 1
            try:
                await self._prices_round(n)
            except Exception as e:
                import traceback
                print(f"FOUT in koerslus (gaat door): {type(e).__name__}: {e} | "
                      + traceback.format_exc().strip().splitlines()[-3][:160])

    def drop_mint(self, mint):
        """Coin met een ontspoorde koers (of een bestaand token): nergens meer meetellen en niet meer opvragen.
        Voorzichtig gekozen: ook winst die er al op stond vervalt, want of die te verkopen was is niet te controleren."""
        for t in self.st["trades"]:
            if t["mint"] == mint:
                if t["status"] in ("wacht", "open", "dicht"):
                    t["status"], t["reden"] = "ongeldig", "koers ontspoord of geen launch"
                for k in "BDEGIKJQ":
                    if isinstance(t.get(k), dict):
                        t[k]["status"] = "ongeldig"
        for j in self.st.get("jtrades", []):
            if j["mint"] == mint:
                j["status"] = "ongeldig"
        for j in self.extra_trades():
            if j["mint"] == mint:
                j["status"] = "ongeldig"
        for lijst in ("narug", "nawin"):
            self.st.get(lijst, {}).pop(mint, None)

    def sane_price(self, mint, p, now=None):
        """Koers-sprongen van meer dan 10x tussen twee metingen (~10 s) zijn bijna altijd een fout
        (ander paar, foute decimalen). Zo'n sprong telt pas als de volgende meting hem bevestigt."""
        if not p:
            return None
        now = now or self.clock()
        sol = SOL_USD_EST.get("v") or 0
        if sol and p * 1e9 * sol > MAX_MC_USD:      # onmogelijk hoge marktwaarde = foute koers
            self.drop_mint(mint)
            print(f"[koers {mint[:8]} genegeerd: marktwaarde ${p * 1e9 * sol / 1e6:,.0f}M kan niet, bron {PRICE_SOURCE.get(mint, 'onbekend')}]")
            return None
        mem = self.__dict__.setdefault("_px", {})
        last = mem.get(mint)
        src = PRICE_SOURCE.get(mint)
        if last and src in ("GeckoTerminal", "Jupiter") and p > 3 * last["p"]:
            return None        # een reservebron kijkt soms naar een andere pool: zo'n sprong omhoog geloven we niet
        if last and (p > 10 * last["p"] or p < last["p"] / 10):
            pend = last.get("pending")
            if pend and abs(p / pend - 1) <= 0.3 and now - last.get("pt", 0) >= 8:
                mem[mint] = {"p": p}
                return p
            last["pending"], last["pt"] = p, now
            print(f"[koers {mint[:8]} sprong {p / last['p']:.1f}x genegeerd tot bevestiging, bron {PRICE_SOURCE.get(mint, 'onbekend')}]")
            return None
        mem[mint] = {"p": p}
        return p

    async def dex(self, mint):
        b = getattr(self, "_batch", None)
        if b is not None:          # deze ronde al in één keer opgehaald; niet gevonden = geen bruikbaar paar
            return self.sane_price(mint, b.get(mint))
        return self.sane_price(mint, await asyncio.to_thread(dexscreener_price, mint))

    def _round_mints(self):
        ms = [j["mint"] for j in self.st.get("jtrades", []) if j["status"] in ("wacht", "open")]
        ms += [j["mint"] for j in self.extra_trades() if j["status"] in ("wacht", "open")]
        ms += list(self.st.get("narug", {})) + list(self.st.get("nawin", {}))
        ms += [t["mint"] for t in self.st["trades"] if t["status"] in ("wacht", "open")
               or any((t.get(k) or {}).get("status") in ("open", "koop") for k in "BDEGIKJQ")]
        return ms

    def jup_queue(self):
        return self.__dict__.setdefault("_jq", [])

    def _jup_process(self):
        """Echte offertes van Jupiter voor optie K: bij instap (SOL -> tokens) en bij elke verkoop (tokens -> SOL)."""
        lam = int(TRADE_SOL * 1e9)
        for t in [t for t in self.st["trades"] if t.pop("jup_wacht", False)]:
            self.jup_queue().append(("koop", t, time.time()))
        q, self._jq = self.jup_queue(), []
        for kind, t, asked in q[:40]:      # de trade zelf, niet de coin: één coin kan meerdere trades hebben
            mint, r = t["mint"], t.setdefault("ECHT", {})
            if time.time() - asked > JUP_MAX_WAIT:
                r.setdefault(kind, None)   # te laat gevraagd: de prijs van nu hoort niet bij dit moment
                continue
            if kind == "koop" and "tokens" not in r:
                qt = jupiter_quote(WSOL, mint, lam)
                if qt:
                    r.update(tokens=qt["out"], impact_in=qt["impact"])
                    fix_entry(t)
            elif kind in ("helft", "rest") and r.get("tokens") and kind not in r:
                amt = r["tokens"] // 2 if (kind == "helft" or "helft" in r) else r["tokens"]
                qt = jupiter_quote(mint, WSOL, amt)
                r[kind] = (qt["out"] / 1e9) if qt else None
                if qt:
                    r["impact_" + kind] = qt["impact"]
                    check_sale(t)
                    check_rest(t)
            time.sleep(1.1)              # gratis Jupiter: ~1 verzoek per seconde
        self._jq.extend(q[40:])

    @staticmethod
    def real_value(t):
        """Optie K met echte Jupiter-prijzen: alleen voor afgesloten trades waarvan alle offertes bekend zijn."""
        r, k = t.get("ECHT") or {}, t.get("K") or {}
        if k.get("status") != "dicht" or not r.get("tokens"):
            return None
        if k.get("half"):
            if r.get("helft") is None or r.get("rest") is None:
                return None
            return r["helft"] + r["rest"] - TRADE_SOL - 3 * FEE_SOL
        if r.get("rest") is None:
            return None
        return r["rest"] - TRADE_SOL - 2 * FEE_SOL

    def real_lines(self, trades):
        rs = [(t, self.real_value(t)) for t in trades if t.get("ECHT")]
        done = [(t, v) for t, v in rs if v is not None]
        if not rs:
            return []
        paper = sum(t["K"].get("pnl", 0) for t, v in done)
        imp = [t["ECHT"]["impact_in"] for t, _ in rs if t["ECHT"].get("impact_in") is not None]
        return [f"**Optie K met echte prijzen (Jupiter-offertes, testmodus)**: {len(done)} afgesloten trades: "
                f"**{sum(v for _, v in done):+.3f} SOL** echt tegen {paper:+.3f} SOL op papier "
                f"(vooral winnaars: verliezers sluiten bij K pas na 24 uur, dus dit is géén totale winst) · "
                f"gemiddelde koersimpact bij instap {100 * sum(imp) / len(imp):.1f}%" if imp else
                f"**Optie K met echte prijzen (Jupiter-offertes)**: nog geen offertes binnen", ""]

    async def _jup_bg(self):
        try:
            await asyncio.to_thread(self._jup_process)
        except Exception as e:
            print(f"[Jupiter: {type(e).__name__}: {e}]")

    async def quick(self, j):
        """Optie N/O: koers meteen ophalen, niet wachten op de koersronde (die duurt lang met ~1000 open trades)."""
        for wait in (EXEC_DELAY + 0.1, 3, 5, 8):
            await asyncio.sleep(wait)
            try:
                got = await asyncio.to_thread(dexscreener_prices, [j["mint"]], self.rpc_url)
                self.n_price(j, self.sane_price(j["mint"], got.get(j["mint"])), self.clock())
            except Exception as e:
                print(f"[optie {j.get('opt', 'N')} {j['mint'][:8]}: {type(e).__name__}: {e}]")
            if j["status"] not in ("wacht", "open") or (j["status"] == "open" and ("maker_uit" not in j or "x_uit" in j)):
                return

    async def _prices_round(self, n):
        if self.jup_queue() or any(t.get("jup_wacht") for t in self.st["trades"][-50:]):
            # apart, want 40 offertes duren ~45 s en zolang stonden alle koersen stil (24-12: optie N kocht 49-95 s te laat)
            if not getattr(self, "_jup_task", None) or self._jup_task.done():
                self._jup_task = asyncio.create_task(self._jup_bg())
        self._batch = await asyncio.to_thread(dexscreener_prices, self._round_mints(), self.rpc_url)
        for j in [j for j in self.st.get("jtrades", []) if j["status"] in ("wacht", "open")]:
            try:
                p = await self.dex(j["mint"])
                self.j_price(j, p, self.clock())
            except Exception as e:
                print(f"[optie J {j['mint'][:8]}: {e}]")
            await asyncio.sleep(0)
        for j in [j for j in self.extra_trades() if j["status"] in ("wacht", "open")]:
            try:
                self.n_price(j, await self.dex(j["mint"]), self.clock())
            except Exception as e:
                print(f"[optie {j.get('opt', 'N')} {j['mint'][:8]}: {type(e).__name__}: {e}]")
            await asyncio.sleep(0)
        if True:
            if n % 6 == 0:            # elke minuut: coins die na een rug gevolgd worden
                now = self.clock()
                for m in list(self.st["narug"]):
                    if now - self.st["narug"][m]["t0"] > 24 * 3600:
                        self.st["narug"][m]["klaar"] = True
                        continue
                    p = await self.dex(m)
                    self.narug_price(m, p, now)
                    await asyncio.sleep(0)
                for m in list(self.st.get("nawin", {})):
                    r = self.st["nawin"].get(m)
                    if not r:
                        continue
                    if r.get("klaar") or now - r["t0"] > 24 * 3600:
                        r["klaar"] = True
                        continue
                    p = await self.dex(m)
                    self.nawin_price(m, p)
                    await asyncio.sleep(0)
            if n % 3 == 0:            # elke 30 s: dev opzoeken voor nieuwe signalen (optie D)
                for t in [t for t in self.st["trades"] if now_ok(t, self.clock())
                          and (t.get("D") or {"status": "dev zoeken"})["status"] == "dev zoeken"]:
                    t.setdefault("D", {"status": "dev zoeken"})
                    try:
                        await asyncio.to_thread(self.lookup_dev, t)
                    except Exception as e:
                        t["D"]["pogingen"] = t["D"].get("pogingen", 0) + 1
                        if t["D"]["pogingen"] >= 5:
                            t["D"]["status"] = "dev niet gevonden"
                        print(f"dev zoeken {t['mint'][:8]} fout: {type(e).__name__}: {e}")
            for t in [t for t in self.st["trades"] if t["status"] == "wacht"
                      and self.clock() - t["t_signal"] >= EXEC_DELAY + 10]:
                # nog geen swap van een ander gezien: instap op de koers van DexScreener
                p = await self.dex(t["mint"])
                if p and t["mint"] not in LOW_LIQ and t["status"] == "wacht" and self.clock() - t["first"] <= MAX_LAG \
                        and not self.te_duur(t, p) and self.lp_mag(t):
                    now = self.clock()
                    t.update(entry=p * (1 + SLIPPAGE), t_in=now, lag_s=round(now - t["first"], 1), status="open",
                             x=1.0, peak=1.0, dex_checked=True, instap_bron="DexScreener", grens=True,
                             B={"status": "open", "x": 1.0, "peak": 1.0}, E={"status": "open", "x": 1.0, "peak": 1.0},
                             I={"status": "open", "x": 1.0, "peak": 1.0}, jup_wacht=True,
                             **({"K": {"status": "open", "x": 1.0, "peak": 1.0, "score": self.trend_score(t["maker"])},
                                 "J": {"status": "open", "x": 1.0, "peak": 1.0}}
                                if "K" not in self.WEG and self.trend_score(t["maker"]) >= K_MIN_TREND else {}))
                    print(f"PAPER KOOP {t['mint'][:8]} {t['lag_s']} s na de maker (koers DexScreener)")
            for t in [t for t in self.st["trades"]
                      if t["status"] == "open" or (t.get("B") or {}).get("status") == "open"
                      or (t.get("E") or {}).get("status") == "open" or (t.get("I") or {}).get("status") == "open"
                      or (t.get("Q") or {}).get("status") == "open"
                      or (t.get("K") or {}).get("status") == "open" or (t.get("J") or {}).get("status") == "open"
                      or (t.get("D") or {}).get("status") in ("koop", "open") or (t.get("G") or {}).get("status") == "open"]:
                try:
                    if void_if_no_launch(t):
                        continue
                    price = await self.dex(t["mint"])
                    if price:
                        t["px_t"] = round(self.clock())
                    if price and t["mint"] in LOW_LIQ and price > (t.get("entry") or 0):
                        continue      # winst in een lege pool kun je niet verkopen: niet meetellen
                    self.update_price(t, price, self.clock(), source="dex")
                    self.d_price(t, price, self.clock())
                except Exception as e:
                    print(f"koers {t['mint'][:8]} fout: {type(e).__name__}: {e}")
                await asyncio.sleep(0)

    # -- optie J (20-12): kopen als een coin in de 5m-trend komt EN zijn bundel van een gevolgde groep is.
    # De trend is het filter: de groep koopt in veel coins, maar alleen een deel loopt. Verkoop als optie I.
    def open_j(self, mint, via):
        js = self.st.setdefault("jtrades", [])
        if "J" in self.WEG or mint.endswith("BAGS") or any(j["mint"] == mint for j in js):
            return
        js.append({"mint": mint, "via": via, "t_signal": self.clock(), "status": "wacht", "x": None, "peak": None})
        print(f"OPTIE J: {mint[:8]} in de 5m-trend met bundel van {', '.join(v[:6] for v in via[:3])}, kopen")

    def j_price(self, j, price, now):
        if not price:
            return
        if j["status"] == "wacht":
            if self.lp_mag(j):
                j.update(status="open", entry=price * (1 + SLIPPAGE), t_in=now, x=1.0, peak=1.0)
            return
        if j["status"] != "open":
            return
        x = price * (1 - SLIPPAGE) / j["entry"]
        j["x"], j["peak"] = round(x, 3), max(j["peak"], round(x, 3))
        if not j.get("half") and x >= TAKE_PROFIT:
            j["half"], j["pnl_half"] = round(x, 3), round(0.5 * TRADE_SOL * (x - 1), 4)
            print(f"OPTIE J {j['mint'][:8]}: helft verkocht op {x:.2f}x, rest loopt door")
        elif j.get("half") and x <= TRAIL_I * j["peak"]:
            self._close_j(j, f"rest verkocht {int((1 - TRAIL_I) * 100)}% onder de top ({j['peak']}x)")
        elif now - j["t_in"] >= MAX_HOLD_B:
            self._close_j(j, "24 uur voorbij")

    def _close_j(self, j, why):
        j["status"], j["reden"] = "dicht", why
        j["pnl"] = round(self.i_value({**j, "status": "open"}), 4)
        print(f"OPTIE J {j['mint'][:8]} {j['x']}x: {why} ({j['pnl']:+} SOL)")

    # -- optie N (24-12): meekopen met bekende winstgevende traders uit data/traders.txt. Eigen lijst (st["ntrades"]),
    # zodat de cijfers van de andere opties er niet door veranderen. Verkoop als optie I.
    def on_trader(self, addr, s, ts, now):
        if not s:
            return
        ns = self.st.setdefault("ntrades", [])
        if s["side"] == "sell":
            for j in ns:
                if j["mint"] == s["mint"] and j["maker"] == addr and "maker_uit" not in j:
                    j["maker_uit"], j["maker_uit_t"] = s["price"], round(now)
                    if j["status"] == "open":
                        self.__dict__.setdefault("_quick", []).append(j)
            return
        if (s["mint"] in SKIP_MINTS or s["mint"].endswith("BAGS") or now - ts > QUICK_LAG
                or any(j["mint"] == s["mint"] for j in ns)):
            return            # elke coin één keer: de eerste trader telt
        ns.append({"mint": s["mint"], "maker": addr, "maker_px": s["price"], "first": ts, "t_signal": now,
                   "status": "wacht", "x": None, "peak": None})
        self.__dict__.setdefault("_quick", []).append(ns[-1])
        print(f"OPTIE N: {self.traders[addr]} kocht {s['mint'][:8]}, meekopen")

    def n_price(self, j, price, now):
        if j["status"] == "wacht":
            if now - j["first"] > QUICK_LAG:
                j["status"], j["reden"] = "gemist", "geen koers binnen de tijd"
            elif price and j["mint"] not in LOW_LIQ and now >= j["t_signal"] + EXEC_DELAY:
                # de prijs van de trader staat op de blockchain: wijkt de site meer dan 3x af, dan klopt de koers niet
                if j.get("maker_px") and not 1 / 3 <= price / j["maker_px"] <= 3:
                    j["status"], j["reden"] = "ongeldig", "koersbron klopt niet"
                    return
                if (j.get("opt") == "P" and self.te_duur(j, price)) or not self.lp_mag(j):
                    return
                j.update(status="open", entry=price * (1 + SLIPPAGE), t_in=now, lag_s=round(now - j["first"], 1),
                         x=1.0, peak=1.0)
                void_if_no_launch(j)
            return
        if j["status"] != "open":
            return
        if j["mint"] in LEEGGEHAALD:      # rest onverkoopbaar: verlies boeken, de nep-top telt niet mee
            j["x"], j["peak"], j["px_t"] = 0.0, j.get("half") or 1.0, round(now)
            return self._close_n(j, "pool leeggehaald, rest niets waard")
        if price and not (j["mint"] in LOW_LIQ and price > j["entry"]):      # winst in een lege pool is niet te verkopen
            x = price * (1 - SLIPPAGE) / j["entry"]
            j["px_t"] = round(now)
            j["x"], j["peak"] = round(x, 3), max(j["peak"], round(x, 3))
            if "maker_uit" in j and "x_uit" not in j:
                j["x_uit"] = round(x, 3)          # alleen meten: wat had tegelijk verkopen met de trader gegeven?
            if not j.get("half") and x >= TAKE_PROFIT:
                if x > 10:
                    j["status"], j["reden"] = "ongeldig", "sprong boven 10x"
                    return
                j["half"], j["pnl_half"], j["t_half"] = round(x, 3), round(0.5 * TRADE_SOL * (x - 1), 4), round(now)
                print(f"OPTIE {j.get('opt', 'N')} {j['mint'][:8]}: helft verkocht op {x:.2f}x, rest loopt door")
            elif j.get("half") and x <= TRAIL_I * j["peak"]:
                return self._close_n(j, f"rest verkocht {int((1 - TRAIL_I) * 100)}% onder de top ({j['peak']}x)")
        if now - j["t_in"] >= MAX_HOLD_B:
            self._close_n(j, "24 uur voorbij")

    def _close_n(self, j, why):
        j["pnl"] = round(self.i_value(j), 4)
        j["status"], j["reden"] = "dicht", why
        print(f"OPTIE {j.get('opt', 'N')} VERKOOP {j['mint'][:8]} {j['x']}x: {why} ({j['pnl']:+} SOL)")

    def n_lines(self):
        namen = getattr(self, "traders", {})
        ns = [j for j in self.st.get("ntrades", []) if j["status"] in ("open", "dicht") and j.get("lag_s", 0) <= QUICK_LAG
              and j.get("t_signal", 0) >= self.reset_since()]
        if not namen and not ns:
            return []
        vals = [self.i_value(j) for j in ns]
        out = [f"- N (meekopen met top-traders): {sum(vals):+.2f} SOL · {len(ns)} trades · "
               f"{sum(1 for j in ns if j['peak'] >= TAKE_PROFIT)} haalden 2x · "
               f"W {sum(1 for v in vals if v > 0.01)} / V {sum(1 for v in vals if v < -0.01)}"]
        per = {}
        for j, v in zip(ns, vals):
            per.setdefault(j["maker"], []).append(v)
        if per:
            out.append("  - N per trader: " + " · ".join(
                f"{namen.get(m, m[:6])} {sum(v):+.2f} ({len(v)})" for m, v in sorted(per.items(), key=lambda z: -sum(z[1]))))
        uit = [TRADE_SOL * (j["x_uit"] - 1) - 2 * FEE_SOL for j in ns if "x_uit" in j]
        if uit:
            out.append(f"  - N, als we tegelijk met de trader hadden verkocht: {sum(uit):+.2f} SOL over {len(uit)} trades")
        return out

    # -- optie O (24-12): naar de coin kijken in plaats van naar de wallet, zie coinwatch.py. Eigen lijst st["otrades"].
    def dev_sold(self, mint):
        """Heeft de dev minstens D_SOLD van zijn tokens verkocht? Onbekend telt als nee."""
        t = {"mint": mint, "t_signal": self.clock(), "D": {"status": "dev zoeken"}}
        self.lookup_dev(t)
        return t["D"]["status"] == "koop"

    def open_o(self, c):
        os_ = self.st.setdefault("otrades", [])
        if c["mint"] in SKIP_MINTS or c["mint"].endswith("BAGS") or any(j["mint"] == c["mint"] for j in os_):
            return
        now = self.clock()
        os_.append({**c, "opt": "O", "first": now, "t_signal": now, "status": "wacht", "x": None, "peak": None})
        print(f"OPTIE O: {c['mint'][:8]} leeft na {c['leeftijd'] // 60} min nog (${c['mc']:,}, {c['kopers']} kopers in 5 min, "
              "dev verkocht), kopen")
        return True

    def o_lines(self):
        os_ = [j for j in self.st.get("otrades", []) if j["status"] in ("open", "dicht") and j.get("t_signal", 0) >= self.reset_since()]
        vals = [self.i_value(j) for j in os_]
        kijkt = sum(1 for w in self.st.get("owatch", {}).values() if not w.get("af"))
        return [f"- O (coin leeft na 10-30 min, dev verkocht): {sum(vals):+.2f} SOL · {len(os_)} trades · "
                f"{sum(1 for j in os_ if j['peak'] >= TAKE_PROFIT)} haalden 2x · "
                f"W {sum(1 for v in vals if v > 0.01)} / V {sum(1 for v in vals if v < -0.01)} · {kijkt} coins in de gaten"]

    # -- optie P (idee Rus 24-12): de groepen achter de top 10 van de 24-uurs-trend, zie top10.py. Eigen lijst st["ptrades"].
    def extra_trades(self):
        return self.st.get("ntrades", []) + self.st.get("otrades", []) + self.st.get("ptrades", []) + self.st.get("rtrades", []) \
            + self.st.get("strades", [])

    def p_bronnen(self):
        t = getattr(self, "top10", None)
        return t.st["bron"] if t else {}

    def p_wanted(self, now):
        """Bronnen die nog mogen kopen, plus de wallets die zij net geld gaven."""
        t = getattr(self, "top10", None)
        if not t:
            return set()
        ps = self.st.get("ptrades", [])
        per = t.per_bron(ps)
        koopt = {a for a in list(t.st["bron"]) if t.mag_kopen(a, per.get(a, []), self.i_value)}
        f = self.st["pfollow"] = {w: v for w, v in self.st.get("pfollow", {}).items()
                                  if now - v["since"] <= FOLLOW_FOR and v["maker"] in koopt}
        return koopt | set(f)

    def on_top10(self, addr, tx, ts, now):
        f = self.st.setdefault("pfollow", {})
        bron = addr if addr in self.p_bronnen() else (f.get(addr) or {}).get("maker")
        if not bron:
            return
        s = swap_of(tx, wallet=addr)
        gemaakt = created_mints(tx)
        for m in gemaakt:
            self.open_p(bron, m, "maakte de coin", s["price"] if s and s["mint"] == m else None, ts, now)
        if s and s["side"] == "buy" and s["mint"] not in gemaakt:
            self.open_p(bron, s["mint"], "kocht" if addr == bron else "nieuwe wallet kocht", s["price"], ts, now)
        if addr != bron:
            f[addr]["n"] = f[addr].get("n", 0) + 1
            if (s and s["side"] == "buy") or gemaakt or f[addr]["n"] >= 10:
                del f[addr]              # signaal gegeven, of te druk voor een verse launch-wallet
            return
        for dest, sol in sol_transfers_from(tx, addr) if pure_transfer(tx) else ():
            if sol >= P_MIN_SOL and dest not in f and dest not in KNOWN_EXCHANGES and dest not in self.p_bronnen() \
                    and dest not in self.top10.st["uit"] and not self.top10.st["dienst"].get(dest):
                f[dest] = {"maker": bron, "since": now}
                for _, w in sorted((v["since"], w) for w, v in f.items() if v["maker"] == bron)[:-P_FOLLOW]:
                    del f[w]

    def open_p(self, bron, mint, how, prijs, ts, now):
        ps = self.st.setdefault("ptrades", [])
        mc = (prijs or 0) * 1e9 * (SOL_USD_EST.get("v") or 0)
        if (mint in SKIP_MINTS or mint.endswith("BAGS") or now - ts > QUICK_LAG or mc > BRON_MAX_MC
                or any(j["mint"] == mint for j in ps) or not self.top10.mag_kopen(bron, ps, self.i_value)):
            return False
        ps.append({"mint": mint, "maker": bron, "opt": "P", "how": how, "maker_px": prijs, "first": ts, "t_signal": now,
                   "status": "wacht", "x": None, "peak": None})
        self.__dict__.setdefault("_quick", []).append(ps[-1])
        print(f"OPTIE P: bron {bron[:6]} {how} {mint[:8]}, meekopen")
        return True

    def p_lines(self):
        t = getattr(self, "top10", None)
        ps = [j for j in self.st.get("ptrades", []) if j["status"] in ("open", "dicht") and j.get("t_signal", 0) >= self.reset_since()]
        if not t and not ps:
            return []
        vals = [self.i_value(j) for j in ps]
        out = [f"- P (groepen achter de top 10 van de 24-uurs-trend): {sum(vals):+.2f} SOL · {len(ps)} trades · "
               f"{sum(1 for j in ps if j['peak'] >= TAKE_PROFIT)} haalden 2x · "
               f"W {sum(1 for v in vals if v > 0.01)} / V {sum(1 for v in vals if v < -0.01)}"]
        if t:
            out.append(f"  - P: {sum(1 for c in list(t.st['coins'].values()) if c['wie'])} top 10-coins nagetrokken · "
                       f"{len(t.st['bron'])} wallets gevolgd · "
                       f"{sum(1 for b in list(t.st['bron'].values()) if len(b['coins']) > 1)} zaten achter 2 of meer top 10-coins · "
                       f"{len(t.st['uit'])} afgevallen (geen 2 keer 2x in 8 trades en niet in de plus, onthouden)")
        per = {}
        for j, v in zip(ps, vals):
            per.setdefault(j["maker"], []).append(v)
        if per:
            out.append("  - P per bron (beste eerst): " + " · ".join(
                f"{m[:6]} {sum(v):+.2f} ({len(v)})" for m, v in sorted(per.items(), key=lambda z: -sum(z[1]))[:8]))
        return out

    # -- optie R (Rus 25-12): meekopen als de maker zijn eigen coin bijkoopt, zie makerkoop.py. Eigen lijst st["rtrades"].
    def on_maker(self, addr, tx, ts, now):
        w = self.st.get("rwatch", {})
        for mint in makerkoop.makers(w).get(addr, []):
            s = swap_of(tx, mint=mint, wallet=addr)
            if makerkoop.is_bijkoop(s) and now - ts <= QUICK_LAG:
                opties = [o for o, k in (("R", "af"), ("S", "af_s")) if not w[mint].get(k)]
                for o in opties:
                    w[mint]["af" if o == "R" else "af_s"] = "bijkoop gezien"
                self.__dict__.setdefault("_rkoop", []).append((mint, addr, s, ts, opties))

    def open_r(self, mint, maker, s, ts, erin, eruit, opt="R"):
        """R: alleen als de maker nog niets van deze coin verkocht. S: verkopen maakt niet uit. Geen grens op de marktwaarde: bijkopen komt pas laat."""
        rs = self.st.setdefault("rtrades" if opt == "R" else "strades", [])
        if mint in SKIP_MINTS or mint.endswith("BAGS") or any(j["mint"] == mint for j in rs):
            return None
        if opt == "R" and eruit > 0:
            print(f"optie R: maker {maker[:6]} koopt {mint[:8]} bij, maar verkocht er al voor {eruit:.2f} SOL van, niet kopen")
            return None
        rs.append({"mint": mint, "maker": maker, "opt": opt, "how": f"maker kocht {s['sol']:.2f} SOL bij", "maker_px": s["price"],
                   "maker_in": round(erin, 2), "maker_uit_sol": round(eruit, 2), "first": ts, "t_signal": self.clock(),
                   "status": "wacht", "x": None, "peak": None})
        print(f"OPTIE {opt}: maker {maker[:6]} koopt {mint[:8]} bij ({s['sol']:.2f} SOL), meekopen")
        return rs[-1]

    def r_lines(self):
        if "rwatch" not in self.st:
            return []
        out = []
        for lijst, kop in (("rtrades", "- R (maker koopt zijn eigen coin bij, nog niets verkocht)"),
                           ("strades", "- S (2e inkoop van de maker, verkocht of niet)")):
            rs = [j for j in self.st.get(lijst, []) if j["status"] in ("open", "dicht")]
            vals = [self.i_value(j) for j in rs]
            out.append(f"{kop}: {sum(vals):+.2f} SOL · {len(rs)} trades · "
                       f"{sum(1 for j in rs if j['peak'] >= TAKE_PROFIT)} haalden 2x · "
                       f"W {sum(1 for v in vals if v > 0.01)} / V {sum(1 for v in vals if v < -0.01)} · "
                       f"{len(makerkoop.makers(self.st['rwatch']))} makers gevolgd")
        return out

    @property
    def optie_t(self):
        if "_optie_t" not in self.__dict__:
            self._optie_t = Startkoop(self, TRADE_SOL, FEE_SOL)
        return self._optie_t

    @property
    def optie_w(self):
        if "_optie_w" not in self.__dict__:
            self._optie_w = Volumestart(self, TRADE_SOL, FEE_SOL)
        return self._optie_w

    @property
    def optie_x(self):
        if "_optie_x" not in self.__dict__:
            self._optie_x = Groepstart(self, TRADE_SOL, FEE_SOL)
        return self._optie_x

    @property
    def optie_v(self):
        if "_optie_v" not in self.__dict__:
            self._optie_v = Vroegebots(self, TRADE_SOL, FEE_SOL)
        return self._optie_v

    @property
    def optie_u(self):
        if "_optie_u" not in self.__dict__:
            from .hunt import GT
            from .sources import _get
            self._optie_u = Coinstrategie(self, FEE_SOL, lambda pad: _get(GT + pad),
                                          lambda paren: (coinwatch._json("https://api.dexscreener.com/latest/dex/pairs/solana/" + ",".join(paren)) or {}).get("pairs") or [])
        return self._optie_u

    def log(self, regel):
        print(regel)

    async def _makers_zoeken(self):
        from .sources import HeliusSource
        h = self.rh = HeliusSource(self.key)
        dienst = {}
        await asyncio.sleep(120)
        while True:
            try:
                now = self.clock()
                gezien = {j["mint"]: j["t_signal"] for j in self.st.get("otrades", [])[-400:]}
                if getattr(self, "hunter", None):
                    gezien.update(dict(self.hunter.st["seen"]))
                if getattr(self, "top10", None):
                    gezien.update({m: c["t"] for m, c in list(self.top10.st["coins"].items())})
                watch = {m: dict(w) for m, w in self.st.get("rwatch", {}).items()}     # kopie: st wordt intussen gebruikt
                await asyncio.to_thread(makerkoop.bijwerken, watch, gezien, h, dienst, now)
                for m, w in self.st.get("rwatch", {}).items():
                    for k in ("af", "af_s"):
                        if w.get(k) and m in watch:
                            watch[m][k] = w[k]          # bijkoop gezien terwijl we makers opzochten
                self.st["rwatch"] = watch
            except Exception as e:
                print(f"FOUT in optie R (gaat door): {type(e).__name__}: {e}")
            await asyncio.sleep(120)

    async def _makers_volgen(self, deel):
        """Eigen verbinding, los van de andere opties: Helius staat 1.000 abonnementen per verbinding toe."""
        import websockets
        while True:
            try:
                async with websockets.connect(self.wss_url, ping_interval=30, ping_timeout=120, max_size=None) as ws:
                    nr, vraagt, subs, volgt = 0, {}, {}, set()
                    while True:
                        want = {a for a in makerkoop.makers(self.st.get("rwatch", {})) if ws_deel(a, R_DELEN) == deel}
                        for a in want - volgt:
                            nr += 1
                            vraagt[nr] = a
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": nr, "method": "logsSubscribe",
                                                      "params": [{"mentions": [a]}, {"commitment": "confirmed"}]}))
                        for sid in [i for i, a in subs.items() if a not in want]:
                            nr += 1
                            await ws.send(json.dumps({"jsonrpc": "2.0", "id": nr, "method": "logsUnsubscribe", "params": [sid]}))
                            del subs[sid]
                        volgt = want
                        tot = time.monotonic() + 15
                        while time.monotonic() < tot:
                            try:
                                msg = json.loads(await asyncio.wait_for(ws.recv(), max(0.1, tot - time.monotonic())))
                            except asyncio.TimeoutError:
                                break
                            if msg.get("id") in vraagt:
                                a = vraagt.pop(msg["id"])
                                if isinstance(msg.get("result"), int):
                                    subs[msg["result"]] = a
                                else:
                                    volgt.discard(a)       # volgende ronde opnieuw proberen
                            elif msg.get("method") == "logsNotification":
                                v = msg["params"]["result"]["value"]
                                a = subs.get(msg["params"]["subscription"])
                                if a and not v.get("err") and log_kind(v.get("logs") or []) in ("trade", "create"):
                                    asyncio.create_task(self._maker_tx(a, v["signature"]))
            except Exception as e:
                print(f"optie R: verbinding {deel} weg, opnieuw over 15 s: {type(e).__name__}: {e}")
                await asyncio.sleep(15)

    async def _maker_tx(self, addr, sig):
        tx = await asyncio.to_thread(self.get_tx, sig)
        if tx:
            now = self.clock()
            self.on_maker(addr, tx, tx.get("blockTime") or int(now), now)

    async def _makers_kopen(self):
        while True:
            await asyncio.sleep(0.5)
            while self.__dict__.get("_rkoop"):
                mint, maker, s, ts, opties = self._rkoop.pop(0)
                try:
                    born = self.st["rwatch"][mint]["born"]
                    erin, eruit, eerder = await asyncio.to_thread(makerkoop.saldo, self.rh, maker, mint, born, ts)
                    for o in opties:
                        if o == "S" and not eerder:
                            self.st["rwatch"][mint].pop("af_s", None)     # dit was pas zijn eerste inkoop: op de tweede wachten
                            continue
                        j = self.open_r(mint, maker, s, ts, max(erin, s["sol"]), eruit, o)
                        if j:
                            asyncio.create_task(self.quick(j))
                except Exception as e:
                    if mint in self.st["rwatch"]:
                        for o in opties:
                            self.st["rwatch"][mint].pop("af" if o == "R" else "af_s", None)       # niet kunnen controleren: de volgende bijkoop telt
                    print(f"FOUT in optie R {mint[:8]} (gaat door): {type(e).__name__}: {e}")

    async def _top10(self):
        from .hunt import Hunter
        from .sources import HeliusSource
        from .top10 import Top10
        h = HeliusSource(self.key)
        self.top10 = Top10(h, data_dir=self.data_dir)
        uitstroom = Hunter(h, data_dir=self.data_dir).outflows_cheap
        await asyncio.sleep(30)
        while True:
            try:
                await asyncio.to_thread(self.top10.step, uitstroom)
                self.top10.opruimen(self.st.get("ptrades", []), self.i_value)
            except Exception as e:
                print(f"FOUT in top 10 (gaat door): {type(e).__name__}: {e}")
            await asyncio.sleep(120)

    async def _watch_coins(self):
        from .hunt import GT
        from .sources import _get
        await asyncio.sleep(90)
        while True:
            try:
                now = self.clock()
                extra = {t["mint"]: t["t_signal"] for t in self.st["trades"][-400:]
                         if now - t["t_signal"] < coinwatch.MAX_AGE and not t["mint"].endswith("BAGS")}
                watch = {m: dict(w) for m, w in self.st.get("owatch", {}).items()}     # kopie: st wordt intussen bewaard
                found = await asyncio.to_thread(coinwatch.step, watch, extra,
                                                lambda path: _get(GT + path), self.dev_sold, now)
                self.st["owatch"] = watch
                for c in found:
                    if self.open_o(c):
                        asyncio.create_task(self.quick(self.st["otrades"][-1]))
            except Exception as e:
                print(f"FOUT in optie O (gaat door): {type(e).__name__}: {e}")
            await asyncio.sleep(100)

    def trend_score(self, maker):
        """In hoeveel 5m-trend-coins zat deze groep (bundel betaald, geld ontvangen of in de bundel)?"""
        h = getattr(self, "hunter", None)
        if not h:
            return 0
        ms = set(h.st["funders"].get(maker, [])) | set(h.st["dests"].get(maker, []))
        ms |= {x["mint"] for x in h.st["hits"] if maker in x["via"]}
        return len(ms)

    def k_lines(self, trades):
        ks = [t["K"] for t in trades if t.get("K") and t["K"]["status"] in ("open", "dicht")]
        h = getattr(self, "hunter", None)
        top = []
        if h:
            top = sorted(((self.trend_score(m), m) for m in self.makers), reverse=True)[:8]
        return [f"**Optie K, vroeg kopen bij groepen die al {K_MIN_TREND}+ keer in de 5m-trend zaten** (instap bij hun "
                f"koop, ruim vóór de trend; helft op 2x, rest tot 40% onder de top): als je nu alles verkoopt "
                f"**{sum(self.i_value(k) for k in ks):+.3f} SOL** · {len(ks)} trades · "
                f"{sum(1 for k in ks if k.get('half'))} haalden 2x",
                "Groepen met de meeste trend-coins: " + (", ".join(f"{m[:6]} ({n})" for n, m in top if n) or "nog geen"),
                ""] + self.l_lines(trades) + self.real_lines(trades)

    def l_lines(self, trades):
        """Optie L (23-12): optie K, maar alleen trades met instap onder $30K marktwaarde (echt vroeg)."""
        ls = [t["K"] for t in trades if t.get("K") and t["K"]["status"] in ("open", "dicht")
              and (self.entry_mc(t) or 1e12) < L_MAX_MC]
        if not ls:
            return []
        return [f"**Optie L, als K maar alleen instap onder ${L_MAX_MC // 1000}K marktwaarde** (echt vroeg): "
                f"als je nu alles verkoopt **{sum(self.i_value(k) for k in ls):+.3f} SOL** · {len(ls)} trades · "
                f"{sum(1 for k in ls if k.get('half'))} haalden 2x", ""]

    def jnew_lines(self, trades):
        js = [t["J"] for t in trades if t.get("J") and t["J"]["status"] in ("open", "dicht")]
        stops = sum(1 for o in js if (o.get("reden") or "").startswith("stop-loss"))
        return [f"**Optie J (nieuw 23-12), als K maar met stop-loss op {J_STOP}x** (vroeg kopen bij trend-bewezen groepen; "
                f"onder {J_STOP}x alles verkopen, anders helft op 2x en rest tot 40% onder de top): als je nu alles verkoopt "
                f"**{sum(self.i_value(o) for o in js):+.3f} SOL** · {len(js)} trades · "
                f"{sum(1 for o in js if o.get('half'))} haalden 2x · {stops} keer stop-loss", ""]

    def j_lines(self):
        js = [j for j in self.st.get("jtrades", []) if j["status"] in ("open", "dicht")
              and j.get("t_signal", 0) >= self.reset_since()]
        if not self.st.get("jtrades"):
            return []
        tot = sum(self.i_value(j) for j in js)
        best = sorted(js, key=lambda j: -(j.get("peak") or 0))[:5]
        return [f"**Optie J, kopen als een coin de 5m-trend haalt én de bundel van een gevolgde groep is** "
                f"(helft op 2x, rest tot 40% onder de top, max 24 uur): als je nu alles verkoopt **{tot:+.3f} SOL** · "
                f"{len(js)} trades · {sum(1 for j in js if j.get('half'))} haalden 2x",
                *[f"- {j['mint'][:8]} via {', '.join(v[:6] for v in j['via'][:3])}: nu {j['x']}x, top {j['peak']}x"
                  for j in best], ""]

    async def _hunt(self):
        """Jacht op de 5m-trend (Rus 20-12): nieuwe trend-coins nasporen, groepen vinden."""
        from .hunt import Hunter
        from .sources import HeliusSource
        from . import sources
        # ~190 verzoeken per coin: voor 100 coins per uur (Rus 26-12) zijn er ruim 5 per seconde nodig. Betaald plan: 50/s.
        sources.THROTTLE = 0.1
        self.hunter = Hunter(HeliusSource(self.key), data_dir=self.data_dir)
        await asyncio.sleep(60)
        while True:
            try:
                before = len(self.hunter.st["hits"])
                n = await asyncio.to_thread(self.hunter.step, set(self.makers))
                if n:
                    self.load_makers()
                for h in self.hunter.st["hits"][before:]:
                    self.open_j(h["mint"], h["via"])
            except Exception as e:
                print(f"FOUT in jacht (gaat door): {e}")
            await asyncio.sleep(120)

    async def run(self):
        _SECRETS[:] = [self.key, self.gh_token]
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(WERKERS))
        from . import wachter
        self._hartslag = asyncio.create_task(wachter.hartslag(print))
        self.start_status_server()
        self.load_makers()
        print(f"Live-bot gestart: {len(self.makers)} makers, limiet {self.cap()} credits/uur")
        asyncio.create_task(self._housekeeping())
        asyncio.create_task(self._lp_lus())
        asyncio.create_task(self._prices())
        asyncio.create_task(self._hunt())
        asyncio.create_task(self._watch_coins())
        asyncio.create_task(self._top10())
        asyncio.create_task(self._makers_zoeken())
        asyncio.create_task(self._makers_kopen())
        asyncio.create_task(self.optie_t.volg())
        asyncio.create_task(self.optie_v.volg())
        asyncio.create_task(self.optie_w.volg())
        asyncio.create_task(self.optie_x.volg())
        asyncio.create_task(self.optie_u.zoeken())
        asyncio.create_task(self.optie_u.volgen())
        for deel in range(R_DELEN):
            asyncio.create_task(self._makers_volgen(deel))
        await asyncio.gather(*(self._luister(deel) for deel in range(WS_DELEN)))


def main(data_dir="data", repo_dir="."):
    key = os.environ.get("HELIUS_API_KEY")
    if not key:
        raise SystemExit("HELIUS_API_KEY ontbreekt")
    bot = Live(key, data_dir=data_dir, repo_dir=repo_dir, gh_token=os.environ.get("GH_TOKEN") or None)
    asyncio.run(bot.run())
