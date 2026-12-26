"""Optie R (idee van 25-12, keuze van Rus: "bij de eerste bijkoop"): meekopen als de maker zijn eigen coin bijkoopt.

Voorbeeld is TAPP (2DJHA6): de maker dumpte niet, maar stopte 139 SOL terug in zijn coin.
1. Van elke coin die de bot al ziet (5m-trend, top 10, optie O) zoeken we de maker op en volgen we zijn wallet een dag.
2. Koopt hij zijn eigen coin bij, dan kijken we of hij er sinds de launch nog niets van verkocht.
   Optie S (Rus 26-12): zelfde signaal, maar verkopen maakt niet uit; wel moet het minstens zijn tweede inkoop zijn.
3. Zo ja: meteen meekopen, zonder grens op de marktwaarde (eigen lijst st["rtrades"], verkopen als optie I).
"""
from .groups import KNOWN_EXCHANGES, MIN_BUY, is_service
from .top10 import MAX_AGE

KIJKEN = 24 * 3600          # zo lang blijven we een maker volgen, gelijk aan de langste trade
PER_RONDE = 20              # makers opzoeken per ronde, zodat de live-bot ruimte houdt


def oorsprong(h, mint):
    """(maker, moment van maken) uit de allereerste transactie van de coin."""
    sigs = h.oldest_signatures(mint, 1)
    tx = h._rpc("getTransaction", [sigs[0], {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}]) if sigs else None
    if not tx:
        return None, 0
    k = tx["transaction"]["message"]["accountKeys"][0]
    return (k["pubkey"] if isinstance(k, dict) else k), tx.get("blockTime") or 0


def bijwerken(watch, gezien, h, dienst, now, log=print):
    """watch = {mint: {"maker", "born", "t"}}; gezien = {mint: moment}. Makers opzoeken van coins die nieuw zijn."""
    for m in [m for m, w in watch.items() if now - w["t"] > KIJKEN]:
        del watch[m]
    n = 0
    for m, t in sorted(gezien.items(), key=lambda kv: -kv[1]):
        if m in watch or now - t > KIJKEN or n >= PER_RONDE:
            continue
        n += 1
        try:
            maker, born = oorsprong(h, m)
            goed = maker and now - born <= MAX_AGE and maker not in KNOWN_EXCHANGES and not is_service(h, maker, dienst)
        except Exception as e:
            log(f"[optie R {m[:8]}: maker zoeken mislukt: {type(e).__name__}]")
            continue
        watch[m] = {"maker": maker if goed else None, "born": born, "t": t}
    return n


def makers(watch):
    """{maker: [coins]} van wie we nog op een bijkoop wachten, voor optie R ("af") of optie S ("af_s")."""
    out = {}
    for m, w in list(watch.items()):
        if w["maker"] and not (w.get("af") and w.get("af_s")):
            out.setdefault(w["maker"], []).append(m)
    return out


def saldo(h, maker, mint, born, ts=None):
    """(SOL erin, SOL eruit, aantal kopen vóór ts) van de maker in zijn eigen coin sinds de launch."""
    r = h._rpc("getTransactionsForAddress", [maker, {"transactionDetails": "signatures", "sortOrder": "asc", "limit": 1000,
                                                      "filters": {"status": "succeeded", "blockTime": {"gte": born}}}])
    if r is None:
        raise RuntimeError("geen antwoord")
    sw = [s for s in h.parse_signatures([x["signature"] for x in r.get("data", [])], focus=mint) if s.wallet == maker]
    return (sum(s.sol_amount for s in sw if s.side == "buy"), sum(s.sol_amount for s in sw if s.side == "sell"),
            sum(1 for s in sw if s.side == "buy" and ts and s.timestamp < ts))


def is_bijkoop(s):
    return bool(s) and s["side"] == "buy" and s["sol"] >= MIN_BUY
