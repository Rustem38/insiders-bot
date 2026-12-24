"""Databronnen. Alleen publieke, read-only API's.

- Helius (gratis API key op helius.dev): geparste swap-transacties per adres.
- DexScreener (geen key): tokeninfo, prijs, aanmaaktijd van de pool.

AANNAME: Helius' 'enhanced transactions' endpoint geeft voor swaps
tokenTransfers + nativeTransfers terug; daaruit leiden we koop/verkoop af.
"""
import json
import time
import urllib.request

from .models import Swap

WSOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
# Stablecoin-trades rekenen we om naar SOL met de SOL-prijs van nu (AANNAME: benadering).
SOL_USD = {"price": 0.0}
# Adressen die nooit als 'insider' tellen (programma's, pools, aggregators).
IGNORE = {
    WSOL,
    "11111111111111111111111111111111",
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",  # Raydium AMM
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",   # pump.fun
}


# Teller voor Helius-credits (gratis plan: 1M per maand). Enhanced API = 100, getTransactionsForAddress = 10,
# overige standaard RPC = 1 credit per verzoek.
CREDITS = {"enhanced": 0, "rpc": 0, "gtfa": 0}


def credits_used():
    return CREDITS["enhanced"] * 100 + CREDITS["gtfa"] * 10 + CREDITS["rpc"]


def _count(url, body):
    if "api.helius.xyz" in url:
        CREDITS["enhanced"] += 1
    elif "helius-rpc.com" in url:
        CREDITS["gtfa" if (body or {}).get("method") == "getTransactionsForAddress" else "rpc"] += 1


THROTTLE = 0.0     # min. seconden tussen Helius-verzoeken (de jacht op de server zet dit, zodat de live-bot ruimte houdt)
_last = [0.0]
_lock = __import__("threading").Lock()


def _get(url, retries=3, body=None):
    _count(url, body)
    if THROTTLE and "helius" in url:
        with _lock:
            wait = _last[0] + THROTTLE - time.time()
            if wait > 0:
                time.sleep(wait)
            _last[0] = time.time()
    for i in range(retries):
        try:
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(url, data=data, headers={"User-Agent": "insiders-bot/0.1",
                                                                  "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read())
        except Exception as e:
            if i == retries - 1:
                raise
            time.sleep((10 if "429" in str(e) else 1.5) * (i + 1))


# Tokens die in pump.fun-transacties naast de echte koop/verkoop meelopen
SIDE_MINTS = {"pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"}


def parse_helius_swap(tx, wallet=None, focus=None):
    """Zet één Helius enhanced transaction om naar een Swap (of None).

    wallet: bekijk de transactie vanuit deze wallet. Nodig voor wallets van de pump.fun-app en andere
    apps waar iemand anders de fee betaalt: dan is de feePayer niet de koper.
    """
    sponsored = wallet is not None and wallet != tx.get("feePayer")
    wallet = wallet or tx.get("feePayer")
    if not wallet or wallet in IGNORE:
        return None
    tokens_in, tokens_out = {}, {}
    for t in tx.get("tokenTransfers", []):
        mint, amt = t.get("mint"), float(t.get("tokenAmount") or 0)
        if mint in SIDE_MINTS and mint != focus:
            continue   # PUMP-token: bijwerk (beloning) in nieuwe pump.fun-transacties, geen eigen trade
        if t.get("toUserAccount") == wallet:
            tokens_in[mint] = tokens_in.get(mint, 0) + amt
        elif t.get("fromUserAccount") == wallet:
            tokens_out[mint] = tokens_out.get(mint, 0) + amt
    sol = 0.0  # netto SOL voor de wallet (negatief = betaald)
    # Voorkeur: de echte saldoverandering van de wallet (accountData). Pump.fun en andere programma's
    # betalen SOL bij een verkoop vaak uit zonder 'nativeTransfer', die zouden we anders missen.
    acct = next((a for a in tx.get("accountData", []) if a.get("account") == wallet), None)
    if acct is not None and acct.get("nativeBalanceChange") is not None:
        sol = (float(acct["nativeBalanceChange"]) + (0 if sponsored else float(tx.get("fee") or 0))) / 1e9
    for n in ([] if acct is not None else tx.get("nativeTransfers", [])):
        lamports = float(n.get("amount") or 0) / 1e9
        if n.get("toUserAccount") == wallet:
            sol += lamports
        if n.get("fromUserAccount") == wallet:
            sol -= lamports
    wsol = tokens_in.pop(WSOL, 0) - tokens_out.pop(WSOL, 0)
    if acct is not None and acct.get("nativeBalanceChange") is not None and any(a.get("tokenBalanceChanges") for a in tx["accountData"]):
        # Tijdelijk ingepakte SOL zit al in het SOL-saldo; de overboeking ook meetellen zou de trade verdubbelen (fout tot 24-12).
        # Alleen wat echt in zijn eigen WSOL-rekening bij- of afging telt extra.
        wsol = sum(float((b.get("rawTokenAmount") or {}).get("tokenAmount") or 0) / 1e9 for a in tx["accountData"]
                   for b in a.get("tokenBalanceChanges") or [] if b.get("mint") == WSOL and b.get("userAccount") == wallet)
    sol += wsol
    usd = tokens_in.pop(USDC, 0) + tokens_in.pop(USDT, 0) - tokens_out.pop(USDC, 0) - tokens_out.pop(USDT, 0)
    if usd and SOL_USD["price"] > 0:
        sol += usd / SOL_USD["price"]
    base = dict(signature=tx.get("signature", ""), wallet=wallet, timestamp=int(tx.get("timestamp") or 0))
    if focus:
        # We kijken naar één coin: andere tokens in dezelfde transactie (bijv. pump.fun-hulptokens) negeren
        fin, fout = tokens_in.get(focus, 0), tokens_out.get(focus, 0)
        if fin > fout and sol < 0:
            return Swap(mint=focus, side="buy", token_amount=fin - fout, sol_amount=-sol, **base)
        if fout > fin and sol > 0:
            return Swap(mint=focus, side="sell", token_amount=fout - fin, sol_amount=sol, **base)
        return None
    if tokens_in and not tokens_out:
        mint, amt = max(tokens_in.items(), key=lambda kv: kv[1])
        return Swap(mint=mint, side="buy", token_amount=amt, sol_amount=abs(min(sol, 0)), **base)
    if tokens_out and not tokens_in:
        mint, amt = max(tokens_out.items(), key=lambda kv: kv[1])
        return Swap(mint=mint, side="sell", token_amount=amt, sol_amount=max(sol, 0), **base)
    return None


def parse_batch(txs, focus=None):
    """Swaps uit een reeks transacties. Met focus (de coin die we bekijken) zoeken we ook de koper
    als iemand anders de fee betaalde; adressen die in heel veel transacties de coin geven of krijgen
    (de pool / bonding curve) tellen niet als koper."""
    from collections import Counter
    freq = Counter()
    if focus:
        for tx in txs:
            seen = set()
            for t in tx.get("tokenTransfers") or []:
                if t.get("mint") == focus:
                    seen |= {t.get("toUserAccount"), t.get("fromUserAccount")}
            freq.update(a for a in seen if a)
    pools = {a for a, c in freq.items() if c >= max(3, len(txs) * 0.25)}
    out = []
    for tx in txs:
        if not (tx.get("type") == "SWAP" or tx.get("tokenTransfers")):
            continue
        sw = parse_helius_swap(tx, focus=focus)
        if not sw and focus:
            cands = []
            for t in tx.get("tokenTransfers") or []:
                if t.get("mint") == focus:
                    cands += [t.get("toUserAccount"), t.get("fromUserAccount")]
            for w in dict.fromkeys(c for c in cands if c and c not in pools and c != tx.get("feePayer")):
                sw = parse_helius_swap(tx, wallet=w, focus=focus)
                if sw:
                    break
        if sw and sw.wallet not in pools:
            out.append(sw)
    return out


class HeliusSource:
    BASE = "https://api.helius.xyz/v0"

    def __init__(self, api_key):
        self.key = api_key

    def swaps_for_address(self, address, limit=100, pages=1, before=None):
        """Swaps waarbij `address` betrokken is (wallet of token mint), nieuwste eerst.
        Geen type=SWAP-filter: pump.fun-kopen worden door Helius niet altijd als SWAP gelabeld."""
        out = []
        for _ in range(pages):
            url = f"{self.BASE}/addresses/{address}/transactions?api-key={self.key}&limit={limit}"
            if before:
                url += f"&before={before}"
            txs = _get(url)
            if not txs:
                break
            for tx in txs:
                s = parse_helius_swap(tx)
                if (s is None or s.wallet != address) and tx.get("feePayer") != address:
                    s2 = parse_helius_swap(tx, wallet=address)   # fee door een ander betaald (app-wallet)
                    s = s2 or s
                if s:
                    out.append(s)
            before = txs[-1].get("signature")
        return out


    # ---- vroegste swaps van een token ----
    def _rpc(self, method, params):
        r = _get(f"https://mainnet.helius-rpc.com/?api-key={self.key}",
                 body={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if "error" in r:
            raise RuntimeError(r["error"])
        return r["result"]

    def token_supply(self, mint):
        """Totale supply (in hele tokens) via standaard RPC: 1 credit."""
        return float(self._rpc("getTokenSupply", [mint])["value"]["uiAmount"] or 0)

    def top_holders(self, mint, n=20):
        """Eigenaren (wallets) van de grootste tokenrekeningen, direct van de blockchain.
        Pools, bonding curves en andere programma-adressen vallen af: alleen gewone wallets."""
        accts = self._rpc("getTokenLargestAccounts", [mint])["value"][:n]
        addrs = [a["address"] for a in accts]
        info = self._rpc("getMultipleAccounts", [addrs, {"encoding": "jsonParsed"}])["value"]
        owners = []
        for a, i in zip(accts, info):
            try:
                owners.append((i["data"]["parsed"]["info"]["owner"], float(a.get("uiAmount") or 0)))
            except Exception:
                pass
        if not owners:
            return []
        oinfo = self._rpc("getMultipleAccounts", [[o for o, _ in owners], {"encoding": "base64"}])["value"]
        system = "11111111111111111111111111111111"
        return [o for (o, _), i in zip(owners, oinfo)
                if o not in IGNORE and (i is None or i.get("owner") == system)]

    def funder(self, wallet, max_pages=5):
        """Wie stuurde deze wallet zijn eerste SOL? Standaard RPC (ca. 1 credit per verzoek).
        Geeft None als de wallet meer dan max_pages x 1000 transacties heeft (dan is het begin te ver weg)."""
        quick = self.oldest_signatures(wallet, 1)
        if quick:
            oldest = quick[0]
            max_pages = 0
        else:
            before, oldest = None, None
        for _ in range(max_pages):
            params = {"limit": 1000}
            if before:
                params["before"] = before
            page = self._rpc("getSignaturesForAddress", [wallet, params])
            if not page:
                break
            oldest, before = page[-1]["signature"], page[-1]["signature"]
            if len(page) < 1000:
                break
        else:
            if max_pages:
                self.funder_why = "meer dan %d transacties" % (max_pages * 1000)
                return None
        if not oldest:
            self.funder_why = "geen transacties"
            return None
        tx = self._rpc("getTransaction", [oldest, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}])
        if not tx:
            return None
        ixs = list(tx["transaction"]["message"]["instructions"])
        for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
            ixs += inner.get("instructions", [])
        for ix in ixs:
            p = ix.get("parsed") if isinstance(ix, dict) else None
            if isinstance(p, dict) and p.get("type") in ("transfer", "transferWithSeed", "createAccount") \
                    and (p.get("info") or {}).get("destination", (p.get("info") or {}).get("newAccount")) == wallet:
                return p["info"].get("source")
        self.funder_why = "eerste transactie is geen SOL-storting: " + ",".join(
            str((ix.get("parsed") or {}).get("type") if isinstance(ix.get("parsed"), dict) else ix.get("program", "?"))
            for ix in ixs[:6])
        return None

    def parse_signatures(self, sigs, focus=None):
        out = []
        for i in range(0, len(sigs), 100):
            txs = _get(f"{self.BASE}/transactions?api-key={self.key}", body={"transactions": sigs[i:i + 100]}) or []
            out += parse_batch(txs, focus)
        return out

    def oldest_signatures(self, address, n=300):
        """Oudste transacties direct (Helius getTransactionsForAddress, sortOrder asc, 10 credits).
        Geeft None als dit plan de methode niet heeft; dan bladeren we terug zoals voorheen."""
        try:
            r = self._rpc("getTransactionsForAddress", [address, {
                "transactionDetails": "signatures", "sortOrder": "asc", "limit": min(n, 1000),
                "filters": {"status": "succeeded"}}])
            return [x["signature"] for x in (r or {}).get("data", [])][:n]
        except Exception as e:
            if not getattr(self, "_gtfa_warned", False):
                print(f"[getTransactionsForAddress niet beschikbaar: {e}]")
                self._gtfa_warned = True
            return None

    def debug_oldest(self, mint, n=20):
        """Laat zien wat voor transacties de eerste zijn (als er geen swaps uit komen)."""
        try:
            sigs = self.oldest_signatures(mint, n) or []
            print(f"  {len(sigs)} oudste handtekeningen")
            txs = _get(f"{self.BASE}/transactions?api-key={self.key}", body={"transactions": sigs[:n]}) or []
            for tx in txs[:n]:
                tt = tx.get("tokenTransfers") or []
                print(f"  {tx.get('timestamp')} {tx.get('type')} {tx.get('source')} fee={tx.get('feePayer','')[:6]}"
                      f" mints={sorted({t.get('mint','')[:6] for t in tt})}")
        except Exception as e:
            print(f"  debug fout: {e}")

    def earliest_swaps(self, mint, n=300, max_pages=30):
        oldest = self.oldest_signatures(mint, n)
        if oldest:
            return sorted(self.parse_signatures(oldest, focus=mint), key=lambda s: s.timestamp)
        return self._earliest_swaps_paged(mint, n, max_pages)

    def _earliest_swaps_paged(self, mint, n=300, max_pages=30):
        """Bladert terug naar de allereerste transacties van een token en parseert de oudste `n`.
        AANNAME: met 30 pagina's van 1000 handtekeningen bereiken we bij de meeste memecoins het begin."""
        sigs, before = [], None
        for _ in range(max_pages):
            params = {"limit": 1000}
            if before:
                params["before"] = before
            page = self._rpc("getSignaturesForAddress", [mint, params])
            if not page:
                break
            sigs.extend(x["signature"] for x in page if not x.get("err"))
            if len(sigs) > 400:
                sigs = sigs[-400:]   # alleen de oudste bewaren, scheelt geheugen
            before = page[-1]["signature"]
            if len(page) < 1000:
                break
        else:
            print(f"[{mint[:8]}: begin niet bereikt na {max_pages} pagina's]")
        oldest = list(reversed(sigs))[:n]
        return sorted(self.parse_signatures(oldest, focus=mint), key=lambda s: s.timestamp)

    def swaps_after(self, mint, since_ts, max_pages=5):
        """Alle swaps van een token vanaf `since_ts` (oud naar nieuw), voor het naspelen van een trade."""
        out, before = [], None
        for _ in range(max_pages):
            url = f"{self.BASE}/addresses/{mint}/transactions?api-key={self.key}&limit=100"
            if before:
                url += f"&before={before}"
            txs = _get(url) or []
            if not txs:
                break
            for tx in txs:
                sw = parse_helius_swap(tx)
                if sw:
                    out.append(sw)
            before = txs[-1].get("signature")
            if (txs[-1].get("timestamp") or 0) < since_ts:
                break
        return sorted([s for s in out if s.timestamp >= since_ts], key=lambda s: s.timestamp)


class DexScreenerSource:
    BASE = "https://api.dexscreener.com"

    def pair_base(self, pair):
        """Coin (mint) van een pool-adres, of None als het geen pool is."""
        try:
            pairs = (_get(f"{self.BASE}/latest/dex/pairs/solana/{pair}") or {}).get("pairs") or []
        except Exception:
            return None
        return ((pairs[0].get("baseToken") or {}).get("address")) if pairs else None

    def token_info(self, mint):
        """Grootste Solana-pool van een token: prijs, aanmaaktijd, symbool."""
        pairs = _get(f"{self.BASE}/tokens/v1/solana/{mint}") or []
        if not pairs:
            return None
        p = max(pairs, key=lambda x: (x.get("liquidity") or {}).get("usd") or 0)
        return {
            "symbol": p.get("baseToken", {}).get("symbol"),
            "price_usd": float(p.get("priceUsd") or 0),
            "price_sol": float(p.get("priceNative") or 0),  # prijs in SOL (quote is meestal SOL)
            "quote": p.get("quoteToken", {}).get("symbol"),
            "liquidity_usd": (p.get("liquidity") or {}).get("usd") or 0,
            "created_ms": p.get("pairCreatedAt"),
            "fdv": p.get("fdv"),
        }

    def recent_solana_tokens(self):
        """Mints van recente/gepromote Solana-tokens (profielen + boosts)."""
        mints = []
        for q in ("pump", "pumpfun", "sol meme", "bonk", "cat", "dog", "ai"):
            try:
                for p in (_get(f"{self.BASE}/latest/dex/search?q={q.replace(' ', '%20')}") or {}).get("pairs", []):
                    if p.get("chainId") == "solana":
                        mints.append(p.get("baseToken", {}).get("address"))
            except Exception:
                pass
        for path in ("/token-profiles/latest/v1", "/token-boosts/latest/v1", "/token-boosts/top/v1"):
            try:
                for t in _get(self.BASE + path) or []:
                    if t.get("chainId") == "solana" and t.get("tokenAddress"):
                        mints.append(t["tokenAddress"])
            except Exception:
                pass
        return [m for m in dict.fromkeys(mints) if m]

    def pairs_bulk(self, mints):
        """Pool-info voor maximaal 30 mints per verzoek."""
        out = {}
        for i in range(0, len(mints), 30):
            for p in _get(f"{self.BASE}/tokens/v1/solana/{','.join(mints[i:i + 30])}") or []:
                m = p.get("baseToken", {}).get("address")
                liq = (p.get("liquidity") or {}).get("usd") or 0
                if m and liq >= ((out.get(m) or {}).get("liquidity") or {}).get("usd", 0):
                    out[m] = p
        return out


class GeckoTerminalSource:
    """GeckoTerminal (CoinGecko): gratis, geen key, ca. 30 verzoeken per minuut."""
    BASE = "https://api.geckoterminal.com/api/v2/networks/solana"

    def mints(self, pages=3):
        out = []
        # 'duration=5m' = trending van de laatste 5 minuten (vergelijkbaar met DexScreener 5M-trending)
        paths = [f"/trending_pools?duration=5m&page={p}" for p in range(1, pages + 1)]
        paths += [f"/trending_pools?duration=1h&page={p}" for p in range(1, 2)]
        paths += [f"/new_pools?page={p}" for p in range(1, pages + 1)]
        paths += [f"/pools?sort=h24_volume_usd_desc&page={p}" for p in range(1, 2)]
        for path in paths:
            try:
                for pool in (_get(self.BASE + path) or {}).get("data", []):
                    tid = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id", "")
                    if tid.startswith("solana_"):
                        out.append(tid[len("solana_"):])
            except Exception as e:
                print(f"[GeckoTerminal {path}: {e}]")
            time.sleep(6)  # gratis limiet is krap: liever langzaam dan geblokkeerd (429)
        return list(dict.fromkeys(out))


class PeakFinder:
    """Hoogste koers van een coin na een bepaald moment, uit 5-minuten-candles van GeckoTerminal.
    Verzoeken-budget per run, want de gratis limiet is ca. 30 per minuut. Resultaten worden gecachet."""
    BASE = "https://api.geckoterminal.com/api/v2/networks/solana"

    def __init__(self, cache, budget=80, window_h=48):
        self.cache, self.budget, self.window = cache, budget, window_h * 3600

    def _call(self, path):
        if self.budget <= 0:
            raise RuntimeError("budget op")
        self.budget -= 1
        for attempt in range(3):
            time.sleep(4)   # ruim onder ~30 per minuut blijven
            try:
                return _get(self.BASE + path, retries=1)
            except Exception as e:
                if "429" not in str(e) or attempt == 2:
                    raise
                print("[GeckoTerminal 429: 65 s wachten]")
                time.sleep(65)   # limiet is per minuut: daarna weer vrij

    def __call__(self, mint, ts):
        key = f"{mint}:{ts // 300}"
        if key in self.cache:
            return self.cache[key]
        try:
            pool = self.cache.get(f"pool:{mint}")
            if not pool:
                pools = (self._call(f"/tokens/{mint}/pools?page=1") or {}).get("data", [])
                if not pools:
                    self.cache[key] = None
                    return None
                pool = pools[0]["attributes"]["address"]
                self.cache[f"pool:{mint}"] = pool   # pool-adres verandert niet: 1 verzoek minder per keer
            end = min(ts + self.window, int(time.time()))
            data = self._call(f"/pools/{pool}/ohlcv/minute?aggregate=5&limit=1000&currency=usd&token=base"
                              f"&before_timestamp={end}")
            candles = sorted(((data or {}).get("data") or {}).get("attributes", {}).get("ohlcv_list") or [])
        except Exception as e:
            print(f"[piek {mint[:8]}: {e}]")
            return None   # niet cachen: volgende run opnieuw
        peak = peak_from_candles(candles, ts)
        self.cache[key] = peak
        return peak


def peak_from_candles(candles, ts):
    """candles = [[t, open, high, low, close, vol], ...] oplopend. Piek-x = hoogste high na instap / instapprijs."""
    entry = next((c for c in candles if c[0] <= ts < c[0] + 300), None) \
        or next((c for c in candles if c[0] >= ts), None)
    if not entry or not entry[1]:
        return None
    high = max((c[2] for c in candles if c[0] >= entry[0]), default=0)
    return high / entry[1] if high else None


class PumpFunSource:
    """Pump.fun's eigen (onofficiële) API. Kan zonder waarschuwing veranderen of blokkeren."""
    BASE = "https://frontend-api-v3.pump.fun"

    def mints(self):
        out = []
        for q in ("sort=market_cap&order=DESC", "sort=last_trade_timestamp&order=DESC",
                  "sort=created_timestamp&order=DESC"):
            for off in (0, 50):
                try:
                    data = _get(f"{self.BASE}/coins?offset={off}&limit=50&{q}&includeNsfw=false")
                    for c in data if isinstance(data, list) else (data or {}).get("coins", []):
                        if c.get("mint"):
                            out.append(c["mint"])
                except Exception as e:
                    print(f"[pump.fun {q}: {e}]")
                    break
        return list(dict.fromkeys(out))
