"""Papertrading: doet alsof we meekopen, met echte prijzen maar zonder echt geld.

Er wordt niets on-chain verstuurd en er is geen wallet of private key nodig.
Elke gesimuleerde trade gaat naar paper_trades.csv, de stand naar paper_state.json.

AANNAMES:
- prijs = DexScreener priceNative (in SOL) van de grootste pool; alleen pools met SOL als quote;
- we rekenen een vaste slippage + fee per trade, zodat de test niet te rooskleurig is;
- vertraging: echte meldingen komen pas na een poll-ronde, dus we kopen tegen de prijs van DAT moment,
  niet tegen de prijs die de insider betaalde. Dat is bewust: zo zie je het echte nadeel.
"""
import csv
import json
import os
import time
from dataclasses import asdict, dataclass, field

STATE_FILE = "paper_state.json"
LOG_FILE = "paper_trades.csv"


@dataclass
class Settings:
    start_sol: float = 10.0       # virtueel startsaldo
    buy_sol: float = 0.25         # inleg per trade
    max_open: int = 10            # max aantal open posities
    take_profit: float = 2.0      # Rus 19-12: regel is nu 2x, wij verkopen op 2x vanaf onze eigen instap
    stop_loss: float = 0.6        # verkopen bij -40%
    max_hold_h: float = 24.0      # na 24 uur sowieso verkopen
    follow_sell: bool = True      # verkopen als de insider verkoopt
    min_liquidity_usd: float = 10_000
    slippage: float = 0.03        # 3% slechter dan de getoonde prijs
    fee_sol: float = 0.002        # netwerk- + priority fee per trade


@dataclass
class Position:
    mint: str
    symbol: str
    wallet: str          # welke insider we volgden
    entry_price: float   # SOL per token
    tokens: float
    cost_sol: float
    opened: float
    insider_entry: float = 0.0   # prijs (SOL per token) die de insider betaalde


@dataclass
class Book:
    cash: float
    open: dict = field(default_factory=dict)   # mint -> Position
    realized: float = 0.0
    wins: int = 0
    losses: int = 0
    ours_mult: list = field(default_factory=list)     # onze x per afgesloten trade
    insider_mult: list = field(default_factory=list)  # x van de insider op hetzelfde moment


class PaperTrader:
    def __init__(self, settings=None, price_fn=None, now_fn=time.time, state_file=STATE_FILE, log_file=LOG_FILE):
        self.s = settings or Settings()
        self.price_fn = price_fn          # mint -> dict(price_sol, symbol, liquidity_usd, quote)
        self.now = now_fn
        self.state_file, self.log_file = state_file, log_file
        self.book = self._load()

    # ---------- opslag ----------
    def _load(self):
        if self.state_file and os.path.exists(self.state_file):
            d = json.load(open(self.state_file))
            b = Book(cash=d["cash"], realized=d["realized"], wins=d["wins"], losses=d["losses"],
                     ours_mult=d.get("ours_mult", []), insider_mult=d.get("insider_mult", []))
            b.open = {m: Position(**p) for m, p in d["open"].items()}
            return b
        return Book(cash=self.s.start_sol)

    def save(self):
        if not self.state_file:
            return
        d = asdict(self.book)
        json.dump(d, open(self.state_file, "w"), indent=1)

    def _log(self, action, pos, price, sol, reason, pnl=""):
        line = [time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.now())), action, pos.symbol, pos.mint,
                pos.wallet, f"{price:.10g}", f"{sol:.4f}", pnl, reason]
        print(f"[PAPER] {action} {pos.symbol} {sol:.3f} SOL ({reason}) {('winst/verlies ' + pnl + ' SOL') if pnl else ''}", flush=True)
        if not self.log_file:
            return
        new = not os.path.exists(self.log_file)
        with open(self.log_file, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["tijd", "actie", "symbool", "mint", "insider", "prijs_sol", "sol", "winst_sol", "reden"])
            w.writerow(line)

    # ---------- logica ----------
    def on_swap(self, swap):
        """Wordt aangeroepen voor elke nieuwe trade van een gevolgde wallet."""
        if swap.side == "buy":
            self._try_buy(swap)
        elif swap.side == "sell" and self.s.follow_sell and swap.mint in self.book.open:
            pos = self.book.open[swap.mint]
            if pos.wallet == swap.wallet:
                self._sell(pos, "insider verkoopt")
        self.save()

    def _try_buy(self, swap):
        b, s = self.book, self.s
        if swap.mint in b.open:
            return
        if len(b.open) >= s.max_open:
            return print(f"[PAPER] overgeslagen {swap.mint[:6]}: max {s.max_open} posities open")
        if b.cash < s.buy_sol + s.fee_sol:
            return print("[PAPER] overgeslagen: virtueel saldo op")
        info = self.price_fn(swap.mint) or {}
        price = info.get("price_sol") or 0
        if price <= 0 or (info.get("quote") not in (None, "SOL", "WSOL")):
            return print(f"[PAPER] overgeslagen {swap.mint[:6]}: geen SOL-prijs")
        if (info.get("liquidity_usd") or 0) < s.min_liquidity_usd:
            return print(f"[PAPER] overgeslagen {info.get('symbol')}: te weinig liquiditeit")
        fill = price * (1 + s.slippage)
        tokens = s.buy_sol / fill
        ins = swap.sol_amount / swap.token_amount if swap.token_amount else 0.0
        pos = Position(swap.mint, info.get("symbol") or swap.mint[:6], swap.wallet, fill, tokens,
                       s.buy_sol + s.fee_sol, self.now(), ins)
        b.cash -= pos.cost_sol
        b.open[swap.mint] = pos
        self._log("KOOP", pos, fill, s.buy_sol, f"volgt {swap.wallet[:6]}…")

    def _sell(self, pos, reason, price=None):
        b, s = self.book, self.s
        if price is None:
            price = (self.price_fn(pos.mint) or {}).get("price_sol") or 0
        fill = price * (1 - s.slippage)
        proceeds = max(pos.tokens * fill - s.fee_sol, 0)
        pnl = proceeds - pos.cost_sol
        b.cash += proceeds
        b.realized += pnl
        b.wins += pnl > 0
        b.losses += pnl <= 0
        del b.open[pos.mint]
        b.ours_mult.append(proceeds / pos.cost_sol)
        if pos.insider_entry:
            b.insider_mult.append(price / pos.insider_entry)
        self._log("VERKOOP", pos, fill, proceeds, reason, f"{pnl:+.4f}")

    def check_exits(self):
        """Elke ronde: take profit, stop-loss en maximale looptijd controleren."""
        for pos in list(self.book.open.values()):
            price = (self.price_fn(pos.mint) or {}).get("price_sol") or 0
            if price <= 0:
                continue
            mult = price / pos.entry_price
            if mult >= self.s.take_profit:
                self._sell(pos, f"take profit {mult:.1f}x", price)
            elif mult <= self.s.stop_loss:
                self._sell(pos, f"stop-loss {mult:.2f}x", price)
            elif self.now() - pos.opened > self.s.max_hold_h * 3600:
                self._sell(pos, "maximale looptijd", price)
        self.save()

    def report(self):
        b = self.book
        open_value = 0.0
        for pos in b.open.values():
            p = (self.price_fn(pos.mint) or {}).get("price_sol") or pos.entry_price
            open_value += pos.tokens * p
        total = b.cash + open_value
        n = b.wins + b.losses
        lines = [
            "=== Papertrading overzicht (geen echt geld) ===",
            f"Startsaldo:        {self.s.start_sol:.3f} SOL",
            f"Nu (cash + open):  {total:.3f} SOL  ({(total / self.s.start_sol - 1) * 100:+.1f}%)",
            f"Gerealiseerd:      {b.realized:+.3f} SOL",
            f"Afgesloten trades: {n}  (winst {b.wins}, verlies {b.losses}"
            + (f", winrate {b.wins / n * 100:.0f}%)" if n else ")"),
            f"Open posities:     {len(b.open)}",
        ]
        if b.ours_mult:
            lines.append(f"Gem. onze x:       {sum(b.ours_mult) / len(b.ours_mult):.2f}x")
        if b.insider_mult:
            lines.append(f"Gem. insider x:    {sum(b.insider_mult) / len(b.insider_mult):.2f}x (zelfde verkoopmoment)")
        lines.append("Test geslaagd?     " + ("JA, winst na kosten" if total > self.s.start_sol else "NEE, (nog) geen winst"))
        return "\n".join(lines)
