"""Herkenning van kandidaat-insiders.

Idee: een echte insider koopt bij MEERDERE tokens die later hard stegen,
steeds heel vroeg, en verkoopt met winst. Eén keer geluk telt weinig.

Per 'winnaar-token' (een token waarvan we al weten dat het fors steeg):
  1. sorteer alle swaps op tijd;
  2. 'vroege koper' = koop binnen EARLY_WINDOW seconden na de eerste trade
     of bij de eerste EARLY_RANK unieke kopers;
  3. per wallet: inleg (SOL), opbrengst (SOL), positie in de rij.
Over alle winnaars samen krijgt een wallet een score.

AANNAMES (bewust simpel, aan te passen in config):
  - winst = gerealiseerde SOL uit verkopen; nog niet verkochte tokens tellen niet;
  - wallets met heel veel swaps per dag zijn waarschijnlijk bots/MEV;
  - kopen in dezelfde seconde als de eerste trade = 'sniper/bundel' (vaak
    de maker zelf), dit wordt gemarkeerd maar niet weggegooid.
"""
from collections import defaultdict
from dataclasses import dataclass, field

EARLY_WINDOW = 30 * 60   # 30 minuten
EARLY_RANK = 50          # of: bij de eerste 50 kopers
MIN_HITS = 2             # minimaal 2 winnaars vroeg gekocht
# Rus: insiders kopen meestal in onder $10k marktwaarde. Onder $10k = sterkste signaal (extra punten),
# $10k-$30k telt nog mee, boven $30k telt niet als insider-instap.
STRONG_ENTRY_MCAP = 10_000
MAX_ENTRY_MCAP = 30_000
MIN_BUY_SOL = 0.05       # kleinere kopen (stof, volume-bots) tellen niet als vroege koper
BOT_TRADES = 300         # meer swaps dan dit in de dataset = waarschijnlijk bot


@dataclass
class WalletStats:
    wallet: str
    hits: int = 0
    tokens: list = field(default_factory=list)
    sol_in: float = 0.0
    sol_out: float = 0.0
    ranks: list = field(default_factory=list)
    delays: list = field(default_factory=list)
    trades: int = 0
    sniper_hits: int = 0
    score: float = 0.0
    flags: list = field(default_factory=list)
    entry_mcaps: list = field(default_factory=list)

    @property
    def profit(self):
        return self.sol_out - self.sol_in

    @property
    def roi(self):
        return self.sol_out / self.sol_in if self.sol_in else 0.0


def analyse_token(swaps, mcap_factor=None, max_mcap=MAX_ENTRY_MCAP):
    """Geeft {wallet: dict(rank, delay, sol_in, sol_out, sniper, entry_mcap)} voor vroege kopers.

    mcap_factor = totale supply x SOL-prijs in USD. Dan is de marktwaarde bij een koop
    (SOL per token) x mcap_factor, en telt alleen een instap onder `max_mcap` als vroeg.
    Zonder mcap_factor vallen we terug op: eerste 50 kopers of eerste 30 minuten.
    AANNAME: we rekenen met de SOL-prijs van nu, niet die van het koopmoment.
    """
    swaps = sorted(swaps, key=lambda s: s.timestamp)
    if not swaps:
        return {}
    t0 = swaps[0].timestamp
    order, early = [], {}
    for s in swaps:
        if s.side == "buy" and s.wallet not in order and s.sol_amount >= MIN_BUY_SOL:
            order.append(s.wallet)
            rank, delay = len(order), s.timestamp - t0
            mcap = (s.sol_amount / s.token_amount) * mcap_factor if mcap_factor and s.token_amount else None
            is_early = mcap <= max_mcap if mcap is not None else (rank <= EARLY_RANK or delay <= EARLY_WINDOW)
            if is_early:
                early[s.wallet] = dict(rank=rank, delay=delay, sol_in=0.0, sol_out=0.0, sniper=delay <= 1,
                                       entry_mcap=mcap)
    for s in swaps:
        e = early.get(s.wallet)
        if e is None:
            continue
        if s.side == "buy":
            e["sol_in"] += s.sol_amount
        else:
            e["sol_out"] += s.sol_amount
    return early


def rank_wallets(swaps_by_token, min_hits=MIN_HITS, mcap_factors=None):
    stats, trade_count = {}, defaultdict(int)
    for mint, swaps in swaps_by_token.items():
        for s in swaps:
            trade_count[s.wallet] += 1
        for w, e in analyse_token(swaps, (mcap_factors or {}).get(mint)).items():
            st = stats.setdefault(w, WalletStats(w))
            st.hits += 1
            st.tokens.append(mint)
            st.sol_in += e["sol_in"]
            st.sol_out += e["sol_out"]
            st.ranks.append(e["rank"])
            st.delays.append(e["delay"])
            st.sniper_hits += e["sniper"]
            if e.get("entry_mcap") is not None:
                st.entry_mcaps.append(e["entry_mcap"])
    result = []
    n_tokens = max(len(swaps_by_token), 1)
    for st in stats.values():
        if st.hits < min_hits:
            continue
        st.trades = trade_count[st.wallet]
        avg_rank = sum(st.ranks) / len(st.ranks)
        coverage = st.hits / n_tokens                       # hoe vaak er vroeg bij
        earliness = 1 / (1 + avg_rank / 10)                 # vroeger = hoger
        profit_factor = min(max(st.roi - 1, 0), 20) / 20    # 0..1, ROI begrensd op 21x
        strong = sum(1 for m in st.entry_mcaps if m < STRONG_ENTRY_MCAP)
        bonus = 15 * strong / len(st.entry_mcaps) if st.entry_mcaps else 0   # tot 15 extra punten
        st.score = round(100 * (0.45 * coverage + 0.30 * earliness + 0.25 * profit_factor) + bonus, 1)
        if strong:
            st.flags.append(f"{strong}x instap onder $10k")
        if st.trades > BOT_TRADES:
            st.flags.append("waarschijnlijk bot")
            st.score *= 0.3
        if st.sniper_hits >= 2:
            st.flags.append("sniper/bundel")
        if st.sol_out == 0:
            st.flags.append("nog niets verkocht")
        result.append(st)
    return sorted(result, key=lambda s: s.score, reverse=True)


# ---------------- Regels van Rus (2026-12-18) ----------------
# 1. ELKE trade van een wallet moet minimaal 100% winst zijn (2x of meer; Rus 19-12, was 3x). Eén trade eronder = geen insider.
# 2. Een token dat langer dan 7 dagen wordt vastgehouden zonder 2x te halen, telt als verliestrade.
# 3. Focus op bundel-wallets: kopen in (bijna) hetzelfde blok als de eerste trade van een token.
MIN_MULT = 2.0
HOLD_DAYS = 7
BUNDLE_SECONDS = 2      # AANNAME: binnen 2 seconden na de eerste trade ~ zelfde of volgend blok


def trades_per_token(swaps):
    """Groepeert de swaps van één wallet per token: inleg, opbrengst, laatste activiteit."""
    per = {}
    for s in swaps:
        t = per.setdefault(s.mint, dict(sol_in=0.0, sol_out=0.0, tok_in=0.0, tok_out=0.0, first=s.timestamp, last=s.timestamp))
        t["first"], t["last"] = min(t["first"], s.timestamp), max(t["last"], s.timestamp)
        if s.side == "buy":
            t["sol_in"] += s.sol_amount
            t["tok_in"] += s.token_amount
        else:
            t["sol_out"] += s.sol_amount
            t["tok_out"] += s.token_amount
    return per


def strict_check(wallet_swaps, now, min_mult=MIN_MULT, hold_days=HOLD_DAYS, peak_fn=None):
    """Past de regel 'elke trade >= 3x' toe op de volledige geschiedenis van één wallet.

    Geeft (ok, samenvatting). Per token:
      - verkocht en opbrengst/inleg >= 3        -> 'winst'
      - verkocht of >7 dagen oud, en < 3x        -> 'verlies'  (wallet valt af)
      - jonger dan 7 dagen en nog geen 3x        -> 'open'     (telt nog niet)
    Tokens die de wallet kreeg zonder te kopen (airdrop, transfer) worden overgeslagen.

    Idee van Rus: een insider koopt op $6-7k; de coin haalt daarna vaak $50-60k, ook als hij zelf
    eerder verkoopt. Daarom telt ook: de coin haalde na zijn instap 3x of meer (piek). peak_fn(mint, ts)
    geeft die piek-x, of None als onbekend. We stoppen bij het eerste echte verlies (scheelt API-verzoeken).
    """
    res = {"winst": 0, "verlies": 0, "open": 0, "onbekend": 0, "multiples": [], "fout_token": None, "detail": []}
    for mint, t in trades_per_token(wallet_swaps).items():
        if t["sol_in"] <= 0:
            continue
        mult = t["sol_out"] / t["sol_in"]
        fully_sold = t["tok_in"] > 0 and t["tok_out"] >= 0.95 * t["tok_in"]
        old = now - t["first"] > hold_days * 86400
        peak = None
        if mult < min_mult and peak_fn and res["verlies"] == 0:
            peak = peak_fn(mint, t["first"])
        res["detail"].append([mint, round(t["sol_in"], 3), round(t["sol_out"], 3), round(mult, 2), fully_sold,
                              round(peak, 2) if peak else None])
        if mult >= min_mult or (peak or 0) >= min_mult:
            res["winst"] += 1
            res["multiples"].append(max(mult, peak or 0))
        elif peak_fn and peak is None and res["verlies"] == 0:
            res["onbekend"] += 1
        elif fully_sold or old:
            res["verlies"] += 1
            res["fout_token"] = res["fout_token"] or mint
        else:
            res["open"] += 1
    # Volume-bot: koopt en verkoopt hetzelfde token steeds opnieuw rond dezelfde prijs.
    n_tok = len(res["detail"]) or 1
    flat = sum(1 for d in res["detail"] if 0.9 <= d[3] <= 1.1)
    res["volume_bot"] = len(wallet_swaps) / n_tok >= 10 and flat / n_tok >= 0.5
    # Pas goedkeuren als ALLE trades bekend zijn: een onbekende piek kan ook een verlies zijn.
    ok = res["verlies"] == 0 and res.get("onbekend", 0) == 0 and res["winst"] >= MIN_HITS and not res["volume_bot"]
    return ok, res


def bundle_wallets(swaps_by_token, seconds=BUNDLE_SECONDS):
    """{wallet: aantal tokens waar hij binnen `seconds` na de eerste trade kocht}."""
    hits = defaultdict(int)
    for swaps in swaps_by_token.values():
        if not swaps:
            continue
        t0 = min(s.timestamp for s in swaps)
        for w in {s.wallet for s in swaps if s.side == "buy" and s.timestamp - t0 <= seconds}:
            hits[w] += 1
    return dict(hits)


def co_buy_groups(swaps_by_token, seconds=BUNDLE_SECONDS, min_tokens=2):
    """Wallets die bij meerdere stijgers binnen `seconds` na elkaar kochten = waarschijnlijk één eigenaar.

    Idee van Rus: een bekende wallet koopt in een bundel samen met zijn verborgen insider-wallets.
    Geeft een lijst groepen: (wallets, aantal gedeelde tokens), grootste eerst.
    """
    pair = defaultdict(set)
    for mint, swaps in swaps_by_token.items():
        buys = sorted((s for s in swaps if s.side == "buy" and s.sol_amount >= MIN_BUY_SOL), key=lambda s: s.timestamp)
        for i, a in enumerate(buys):
            for b in buys[i + 1:]:
                if b.timestamp - a.timestamp > seconds:
                    break
                if a.wallet != b.wallet:
                    pair[tuple(sorted((a.wallet, b.wallet)))].add(mint)
    # paren met genoeg gedeelde tokens samenvoegen tot groepen
    parent = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    shared = defaultdict(set)
    for (a, b), mints in pair.items():
        if len(mints) >= min_tokens:
            parent[find(a)] = find(b)
    for (a, b), mints in pair.items():
        if len(mints) >= min_tokens:
            shared[find(a)] |= mints
    groups = defaultdict(set)
    for w in list(parent):
        groups[find(w)].add(w)
    return sorted(((sorted(ws), len(shared[r])) for r, ws in groups.items() if len(ws) > 1),
                  key=lambda g: (g[1], len(g[0])), reverse=True)
