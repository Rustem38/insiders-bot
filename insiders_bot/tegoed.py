"""Wat zegt Helius zelf als hij weigert (429)? Tegoed op, te veel per seconde of te veel verbindingen.
Een handvol verzoeken; de sleutel komt nooit in de uitvoer."""
import asyncio
import json
import urllib.error
import urllib.request

PROEF = [("getSlot", []), ("getMultipleAccounts", [["11111111111111111111111111111111"]]),
         ("getSignaturesForAddress", ["TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM", {"limit": 1}])]


def netjes(tekst, key):
    return str(tekst).replace(key, "***")[:300]


def vraag(key, method, params):
    r = urllib.request.Request(f"https://mainnet.helius-rpc.com/?api-key={key}", headers={"Content-Type": "application/json"},
                               data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
    try:
        a = urllib.request.urlopen(r, timeout=20)
    except urllib.error.HTTPError as e:
        a = e
    except Exception as e:
        return netjes(f"{type(e).__name__}: {e}", key)
    kop = {k: v for k, v in a.headers.items() if "limit" in k.lower() or "retry" in k.lower() or "credit" in k.lower()}
    return netjes(f"{a.code} {kop} {a.read().decode(errors='replace')}", key)


async def verbinding(key):
    import websockets
    try:
        async with websockets.connect(f"wss://mainnet.helius-rpc.com/?api-key={key}", open_timeout=15) as ws:
            await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "slotSubscribe"}))
            return netjes(await asyncio.wait_for(ws.recv(), 15), key)
    except Exception as e:
        r = getattr(e, "response", None)
        return netjes(f"{type(e).__name__}: {e} {getattr(r, 'body', b'') or b''}", key)


def toon(key):
    for _ in range(3):
        for m, p in PROEF:
            print("HELIUS", m, vraag(key, m, p))
        print("HELIUS websocket", asyncio.run(verbinding(key)))
