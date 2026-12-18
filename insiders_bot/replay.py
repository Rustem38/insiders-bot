"""Testmodus voor GitHub Actions: trades achteraf naspelen met ECHTE swapprijzen.

GitHub Actions draait niet elke 30 seconden, dus we kunnen niet 'live' kopen. In plaats daarvan:
elke ronde (bv. elke 3 uur) kijken we wat de gevolgde wallets kochten, en spelen we na wat er
gebeurd was als wij DELAY seconden later hadden gekocht. De prijzen komen uit de echte swaps
van dat token. Zo is de test even eerlijk als live meekopen, zonder echt geld.

Prijs van een swap = SOL / tokens. Swaps kleiner dan MIN_SWAP_SOL negeren we (te veel ruis).
"""
import json
import os
import time

from .paper import Settings

DELAY = 30            # wij kopen 30 s na de insider (AANNAME: realistische reactietijd van een bot)
MIN_SWAP_SOL = 0.05


def prices(swaps):
    return [(s.timestamp, s.sol_amount / s.token_amount, s) for s in swaps
            if s.token_amount > 0 and s.sol_amount >= MIN_SWAP_SOL]


def simulate(pos, swaps, st, now):
    """Werkt één positie bij. pos is een dict; swaps van het token oud->nieuw vanaf de insiderkoop."""
    series = prices(swaps)
    ins_in = sum(s.sol_amount for s in swaps if s.wallet == pos["wallet"] and s.side == "buy")
    ins_out = sum(s.sol_amount for s in swaps if s.wallet == pos["wallet"] and s.side == "sell")
    pos["insider_x"] = round(ins_out / ins_in, 3) if ins_in else None
    if pos.get("entry_price") is None:
        for ts, p, _ in series:
            if ts >= pos["insider_ts"] + DELAY:
                pos["entry_ts"], pos["entry_price"] = ts, p * (1 + st.slippage)
                break
        else:
            return pos  # nog geen prijs na onze vertraging
    entry, insider_sold_at = pos["entry_price"], None
    for ts, p, s in series:
        if ts <= pos["entry_ts"]:
            continue
        if s.wallet == pos["wallet"] and s.side == "sell" and insider_sold_at is None:
            insider_sold_at = ts
        x = p / entry
        reason = None
        if x >= st.take_profit:
            reason = f"take profit {x:.1f}x"
        elif x <= st.stop_loss:
            reason = f"stop-loss {x:.2f}x"
        elif st.follow_sell and insider_sold_at and ts >= insider_sold_at + DELAY:
            reason = "insider verkocht"
        elif ts - pos["entry_ts"] > st.max_hold_h * 3600:
            reason = "maximale looptijd"
        pos["last_price"] = p
        if reason:
            exit_p = p * (1 - st.slippage)
            proceeds = st.buy_sol * exit_p / entry - st.fee_sol
            pos.update(status="dicht", exit_ts=ts, exit_price=exit_p, reason=reason,
                       our_x=round(proceeds / (st.buy_sol + st.fee_sol), 3),
                       pnl_sol=round(proceeds - st.buy_sol - st.fee_sol, 4))
            return pos
    if now - pos["entry_ts"] > st.max_hold_h * 3600 and pos.get("last_price"):
        exit_p = pos["last_price"] * (1 - st.slippage)
        proceeds = st.buy_sol * exit_p / entry - st.fee_sol
        pos.update(status="dicht", exit_ts=now, exit_price=exit_p, reason="maximale looptijd (geen swaps meer)",
                   our_x=round(proceeds / (st.buy_sol + st.fee_sol), 3),
                   pnl_sol=round(proceeds - st.buy_sol - st.fee_sol, 4))
    return pos


def load(path):
    if os.path.exists(path):
        return json.load(open(path))
    return {"seen": {}, "positions": [], "started": int(time.time())}


def run_round(src, wallets, state, st=None, now=None, first_lookback_h=6):
    st, now = st or Settings(), now or int(time.time())
    open_mints = {p["mint"] for p in state["positions"] if p["status"] != "dicht"}
    for w in wallets:
        try:
            swaps = src.swaps_for_address(w, limit=50)
        except Exception as e:
            print(f"[fout bij {w[:6]}: {e}]")
            continue
        seen = state["seen"].get(w)
        for s in swaps:  # nieuwste eerst
            if s.signature == seen:
                break
            if seen is None and s.timestamp < now - first_lookback_h * 3600:
                break
            if s.wallet == w and s.side == "buy" and s.mint not in open_mints and s.token_amount:
                n_open = sum(p["status"] != "dicht" for p in state["positions"])
                if n_open >= st.max_open:
                    continue
                state["positions"].append(dict(mint=s.mint, wallet=w, insider_ts=s.timestamp, signature=s.signature,
                                               insider_price=s.sol_amount / s.token_amount, status="open",
                                               entry_price=None))
                open_mints.add(s.mint)
                print(f"Nieuwe insiderkoop: {w[:6]}… koopt {s.mint[:8]}… voor {s.sol_amount:.2f} SOL")
        if swaps:
            state["seen"][w] = swaps[0].signature
    for pos in state["positions"]:
        if pos["status"] == "dicht":
            continue
        try:
            simulate(pos, src.swaps_after(pos["mint"], pos["insider_ts"]), st, now)
        except Exception as e:
            print(f"[fout bij naspelen {pos['mint'][:8]}: {e}]")
    return state


def report(state, st=None):
    st = st or Settings()
    closed = [p for p in state["positions"] if p["status"] == "dicht"]
    opened = [p for p in state["positions"] if p["status"] != "dicht" and p.get("entry_price")]
    pnl = sum(p["pnl_sol"] for p in closed)
    wins = sum(p["pnl_sol"] > 0 for p in closed)
    days = (time.time() - state.get("started", time.time())) / 86400
    ins = [p["insider_x"] for p in closed if p.get("insider_x")]
    lines = [
        "# Testrapport insiders bot (geen echt geld)", "",
        f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · test loopt {days:.1f} dagen", "",
        "| | |", "| --- | --- |",
        f"| Afgesloten trades | {len(closed)} (winst {wins}, verlies {len(closed) - wins}) |",
        f"| Open trades | {len(opened)} |",
        f"| Winst/verlies | {pnl:+.3f} SOL bij {st.buy_sol} SOL per trade |",
        f"| Gem. onze x | {(sum(p['our_x'] for p in closed) / len(closed)) if closed else 0:.2f}x |",
        f"| Gem. insider x | {(sum(ins) / len(ins)) if ins else 0:.2f}x |",
        f"| Test geslaagd? | {'JA' if closed and pnl > 0 else 'NEE / nog niet'} (doel: winst na kosten, min. 50 trades) |",
        "", "## Laatste trades", "",
        "| Token | Insider | Reden | Onze x | Insider x | Winst SOL |", "| --- | --- | --- | --- | --- | --- |",
    ]
    for p in sorted(closed, key=lambda p: p["exit_ts"], reverse=True)[:30]:
        lines.append(f"| [{p['mint'][:6]}…](https://dexscreener.com/solana/{p['mint']}) | "
                     f"[{p['wallet'][:6]}…](https://solscan.io/account/{p['wallet']}) | {p['reason']} | "
                     f"{p['our_x']}x | {p.get('insider_x') or '?'}x | {p['pnl_sol']:+.4f} |")
    return "\n".join(lines) + "\n"
