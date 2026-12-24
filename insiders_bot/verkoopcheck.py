"""Kun je deze coins echt verkopen? (`verkoopcheck <mint> ...`)

Kijkt per coin naar: het tokencontract (kan de maker tokens bevriezen, zit er een verkoopbelasting of een hook op),
hoeveel verschillende wallets er kochten en verkochten, en hoeveel kopers later ook echt verkochten.
Uitkomst: data/VERKOOPCHECK.md. Alleen de laatste transacties worden gelezen, dus het is een steekproef.
"""
import json
import time
import urllib.request
from collections import defaultdict

from .dumpers import all_swaps

RISKY = {"transferFeeConfig", "transferHook", "permanentDelegate", "defaultAccountState", "nonTransferable",
         "pausableConfig"}


def mint_info(helius, mint):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                       "params": [mint, {"encoding": "jsonParsed"}]}).encode()
    req = urllib.request.Request(f"https://mainnet.helius-rpc.com/?api-key={helius.key}", data=body,
                                 headers={"Content-Type": "application/json"})
    v = ((json.load(urllib.request.urlopen(req, timeout=20)) or {}).get("result") or {}).get("value") or {}
    data = v.get("data") if isinstance(v.get("data"), dict) else {}
    info = (data.get("parsed") or {}).get("info") or {}
    ext = {e.get("extension"): e.get("state") for e in info.get("extensions") or []}
    return {"program": data.get("program"), "freeze": info.get("freezeAuthority"), "mint_auth": info.get("mintAuthority"),
            "ext": ext}


def summarize(swaps):
    buy, sell = defaultdict(float), defaultdict(float)
    for s in swaps:
        (buy if s.side == "buy" else sell)[s.wallet] += s.sol_amount
    both = set(buy) & set(sell)
    top = sorted(sell.values(), reverse=True)
    return {"kopers": len(buy), "verkopers": len(sell), "kocht_en_verkocht": len(both),
            "sol_in": round(sum(buy.values()), 1), "sol_uit": round(sum(sell.values()), 1),
            "aandeel_top3": round(sum(top[:3]) / sum(top), 2) if sum(top) else None}


def pairs(mint):
    """Alle handelsparen volgens DexScreener: zo zie je of de bot en de grafiek naar dezelfde pool kijken."""
    req = urllib.request.Request(f"https://api.dexscreener.com/tokens/v1/solana/{mint}",
                                 headers={"User-Agent": "insiders-bot/0.1"})
    out = []
    for p in json.load(urllib.request.urlopen(req, timeout=20)) or []:
        out.append(f"{p.get('dexId')}/{(p.get('quoteToken') or {}).get('symbol')} {str(p.get('pairAddress'))[:8]} "
                   f"mc ${p.get('fdv')} liq ${(p.get('liquidity') or {}).get('usd')} "
                   f"24u {(p.get('txns') or {}).get('h24')} 1u {(p.get('txns') or {}).get('h1')}")
    return out


def path(swaps, n=12):
    """Koersverloop uit de swaps zelf (SOL per 1 mld tokens), n punten over de hele periode."""
    px = [(s.timestamp, s.sol_amount / s.token_amount * 1e9) for s in sorted(swaps, key=lambda s: s.timestamp)
          if s.token_amount and s.sol_amount > 0.01]
    step = max(1, len(px) // n)
    return " ".join(f"{time.strftime('%H:%M', time.gmtime(t))}={p:.0f}" for t, p in px[::step] + px[-1:])


def run(helius, mints, data_dir="data", pages=15):
    lines = ["# Verkoopcheck", "", f"Gemaakt {time.strftime('%d-%m %H:%M', time.gmtime())} UTC, laatste {pages * 100} "
             "transacties per coin.", ""]
    for m in mints:
        if len(mints) > 20:                # veel coins: alleen de pools, anders duurt het te lang
            try:
                lines += [f"## {m}", *[f"- paar: {p}" for p in pairs(m)], ""]
            except Exception as e:
                lines += [f"- fout: {type(e).__name__}", ""]
            time.sleep(0.25)
            continue
        try:
            i = mint_info(helius, m)
            sw = all_swaps(helius, m, pages)
            r = summarize(sw)
            span = f"{time.strftime('%d-%m %H:%M', time.gmtime(min(s.timestamp for s in sw)))} - " \
                   f"{time.strftime('%H:%M', time.gmtime(max(s.timestamp for s in sw)))} UTC" if sw else "geen swaps"
            risk = {k: i["ext"][k] for k in i["ext"] if k in RISKY}
            lines += [f"## {m}", f"- contract: {i['program']}, bevriezen door: {i['freeze'] or 'niemand'}, "
                      f"bijmaken door: {i['mint_auth'] or 'niemand'}",
                      f"- risico-uitbreidingen: {json.dumps(risk)[:600] if risk else 'geen'}",
                      f"- swaps: {len(sw)} ({span})", f"- {json.dumps(r)}", f"- verloop (SOL marktwaarde): {path(sw)}",
                      *[f"- paar: {p}" for p in pairs(m)], ""]
        except Exception as e:
            lines += [f"## {m}", f"- fout: {type(e).__name__}: {str(e)[:100].replace(helius.key or '~', '***')}", ""]
    with open(f"{data_dir}/VERKOOPCHECK.md", "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))
