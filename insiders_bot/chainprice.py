"""Koersen voor coins die DexScreener niet (meer) geeft.

1. Rechtstreeks van de blockchain: een pump.fun-coin die nog niet doorgestroomd is, heeft een 'bonding curve'-account
   met de voorraden SOL en tokens. Koers = virtuele SOL / virtuele tokens. Kost 1 RPC-verzoek per 100 coins.
2. GeckoTerminal: tot 30 coins per verzoek, zuinig gebruikt omdat de jacht dezelfde limiet deelt.
"""
import base64
import hashlib
import json
import time
import urllib.error
import urllib.request

PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
WSOL = "So11111111111111111111111111111111111111112"
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_P = 2 ** 255 - 19
_D = -121665 * pow(121666, _P - 2, _P) % _P
_pda = {}
THIN = set()        # coins waarvan GeckoTerminal geen of bijna geen liquiditeit meldt
MIN_RESERVE_USD = 500
_gecko = {"next": 0.0, "i": 0}


def b58decode(s):
    n = 0
    for c in s:
        n = n * 58 + _B58.index(c)
    return b"\0" * (len(s) - len(s.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")


def b58encode(b):
    n, out = int.from_bytes(b, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(b) - len(b.lstrip(b"\0"))) + out


def _on_curve(b):
    y = int.from_bytes(b, "little") & ((1 << 255) - 1)
    if y >= _P:
        return False
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    return x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1


def pda(seeds, program):
    for bump in range(255, -1, -1):
        h = hashlib.sha256(b"".join(seeds) + bytes([bump]) + b58decode(program) + b"ProgramDerivedAddress").digest()
        if not _on_curve(h):
            return b58encode(h)
    raise ValueError("geen PDA")


def curve_address(mint):
    if mint not in _pda:
        _pda[mint] = pda([b"bonding-curve", b58decode(mint)], PUMP)
    return _pda[mint]


def curve_price(raw):
    """SOL per token uit de account-gegevens; None als de curve klaar is (dan staat de koers op een beurs)."""
    if len(raw) < 49 or raw[48]:
        return None
    vtok, vsol = int.from_bytes(raw[8:16], "little"), int.from_bytes(raw[16:24], "little")
    return (vsol / 1e9) / (vtok / 1e6) if vtok and vsol else None


def chain_prices(mints, rpc_url):
    out = {}
    for i in range(0, len(mints), 100):
        chunk = mints[i:i + 100]
        try:
            body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getMultipleAccounts",
                               "params": [[curve_address(m) for m in chunk],
                                          {"encoding": "base64", "commitment": "confirmed"}]}).encode()
            r = urllib.request.Request(rpc_url, data=body, headers={"Content-Type": "application/json"})
            accs = ((json.load(urllib.request.urlopen(r, timeout=15)) or {}).get("result") or {}).get("value") or []
        except Exception as e:
            print(f"[blockchain-koers fout: {type(e).__name__} {getattr(e, 'code', '')}]")
            continue
        for m, a in zip(chunk, accs):
            if a and a.get("owner") == PUMP:
                p = curve_price(base64.b64decode(a["data"][0]))
                if p:
                    out[m] = p
    return out


def gecko_prices(mints, now=None):
    """Hooguit 1 verzoek per 30 s, 30 coins per keer, om de beurt."""
    now = now or time.time()
    if not mints or now < _gecko["next"]:
        return {}
    _gecko["next"] = now + 30
    start = _gecko["i"] % len(mints)
    chunk = (mints[start:] + mints[:start])[:29]
    _gecko["i"] = start + len(chunk)
    try:
        r = urllib.request.Request("https://api.geckoterminal.com/api/v2/simple/networks/solana/token_price/"
                                   + ",".join(chunk + [WSOL]) + "?include_total_reserve_in_usd=true",
                                   headers={"User-Agent": "insiders-live", "Accept": "application/json"})
        d = json.load(urllib.request.urlopen(r, timeout=15))
        px = d["data"]["attributes"]["token_prices"]
        reserve = d["data"]["attributes"].get("total_reserve_in_usd") or {}
        for m in chunk:
            (THIN.discard if float(reserve.get(m) or 0) >= MIN_RESERVE_USD else THIN.add)(m)
        sol = float(px.get(WSOL) or 0)
        return {m: float(px[m]) / sol for m in chunk if sol and px.get(m) and float(px[m]) > 0}
    except Exception as e:
        if getattr(e, "code", None) == 429:
            _gecko["next"] = now + 120
        print(f"[GeckoTerminal-koers fout: {type(e).__name__} {getattr(e, 'code', '')}]")
        return {}
