"""Nepdata om de bot zonder API key te testen. 3 'insiders' zijn er bewust in gestopt."""
import random

from .models import Swap

INSIDERS = ["Insider1aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "Insider2bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "Insider3ccccccccccccccccccccccccccccccccccc"]


def make_demo(n_tokens=6, seed=7):
    rnd = random.Random(seed)
    retail = [f"Retail{i:04d}" + "x" * 32 for i in range(400)]
    data = {}
    for k in range(n_tokens):
        mint = f"WinnerToken{k}" + "m" * 30
        t0, swaps, sig = 1_766_000_000 + k * 86400, [], 0

        def add(w, side, sol, t):
            nonlocal sig
            sig += 1
            swaps.append(Swap(f"sig{k}_{sig}", w, mint, side, sol * 1e6, sol, t))
        # insiders kopen vroeg bij (bijna) elke winnaar en verkopen met flinke winst
        for w in INSIDERS:
            if rnd.random() < 0.85:
                buy = rnd.uniform(1, 5)
                add(w, "buy", buy, t0 + rnd.randint(5, 600))
                add(w, "sell", buy * rnd.uniform(4, 15), t0 + rnd.randint(3600, 20000))
        # gewone kopers, willekeurig en vaak later
        for _ in range(250):
            w = rnd.choice(retail)
            buy = rnd.uniform(0.1, 2)
            t = t0 + rnd.randint(0, 40000)
            add(w, "buy", buy, t)
            if rnd.random() < 0.5:
                add(w, "sell", buy * rnd.uniform(0.2, 3), t + rnd.randint(60, 5000))
        data[mint] = swaps
    return data


class DemoSource:
    """Speelt nieuwe trades na voor de watcher."""
    def __init__(self):
        self.calls = 0

    def swaps_for_address(self, address, limit=20):
        self.calls += 1
        n = self.calls // 2
        return [Swap(f"demo_{address[:8]}_{i}", address, "WinnerToken0" + "m" * 30,
                     "buy", 1e6, 2.5, 1_766_000_000 + i * 60) for i in range(n, -1, -1)][:limit]


def run_paper_demo(seed=3):
    """Simuleert 3 dagen: insiders kopen tokens, prijzen bewegen willekeurig."""
    from .paper import PaperTrader, Settings
    rnd = random.Random(seed)
    clock = [1_766_000_000.0]
    prices = {}

    def price_fn(mint):
        return {"price_sol": prices.get(mint, 0), "symbol": mint[:5], "quote": "SOL", "liquidity_usd": 50_000}

    t = PaperTrader(Settings(), price_fn, now_fn=lambda: clock[0], state_file=None, log_file=None)
    n = 0
    for step in range(72):                     # 72 uur, elk uur een ronde
        clock[0] += 3600
        for m in prices:                       # prijzen: veel ruis, af en toe een pump of dump
            r = rnd.random()
            prices[m] *= 3.0 if r < 0.05 else 0.4 if r < 0.12 else rnd.uniform(0.85, 1.2)
        if step % 4 == 0:                      # een insider koopt een nieuw token
            n += 1
            mint = f"TOK{n:02d}" + "z" * 38
            prices[mint] = rnd.uniform(1e-6, 1e-4)
            t.on_swap(Swap(f"s{n}", INSIDERS[n % 3], mint, "buy", 1e6, 2, int(clock[0])))
        if step % 7 == 0 and t.book.open:      # soms verkoopt een insider
            pos = rnd.choice(list(t.book.open.values()))
            t.on_swap(Swap(f"x{step}", pos.wallet, pos.mint, "sell", 1e6, 2, int(clock[0])))
        t.check_exits()
    print()
    print(t.report())
