"""Meeliften op nieuwe launches van makers (alleen testmodus, geen echt geld).

Idee (Rus, 18-12): een maker lanceert elke keer met VERSE wallets. Die zijn vooraf niet te vinden, maar
de maker wel. Werkwijze per run (elke 5-10 minuten):

1. Kijk naar nieuwe transacties van elke maker in data/financiers.txt (1 credit).
   - Maakt hij zelf een coin (CREATE)           -> launch-signaal met die coin.
   - Stuurt hij >= 3 verse wallets ongeveer hetzelfde bedrag binnen 30 minuten -> launch-signaal:
     die wallets komen op de volglijst (24 uur).
2. Volglijst-wallets: de eerste coin die ze kopen is de launch.
3. Papertrade: kopen tegen de koers van NU (dus met onze echte vertraging), verkopen op 2x,
   bij 0,6x, na 2 uur, of zodra de maker-wallets beginnen te verkopen (hij dumpt op de kopers).
4. Meten: hoeveel seconden na de eerste koop van de maker-wallets zaten wij erin.

Uitkomst: data/MAKERS.md en data/makers_state.json.
"""
import json
import os
import time
from collections import defaultdict

from .financiers import _read
from .sources import _get, parse_helius_swap

TAKE_PROFIT = 2.0
STOP_LOSS = 0.6
MAX_HOLD = 2 * 3600
TRADE_SOL = 0.25
FEE_SOL = 0.002
SLIPPAGE = 0.03
FRESH_WINDOW = 30 * 60
FOLLOW_FOR = 24 * 3600
MIN_FUND_SOL = 0.5


def _new_sigs(helius, addr, last, limit=50):
    page = helius._rpc("getSignaturesForAddress", [addr, {"limit": limit}]) or []
    new = []
    for x in page:
        if x["signature"] == last:
            break
        if not x.get("err"):
            new.append(x["signature"])
    return (page[0]["signature"] if page else last), (new if last else new[:10])


def _txs(helius, sigs):
    out = []
    for i in range(0, len(sigs), 100):
        out += _get(f"{helius.BASE}/transactions?api-key={helius.key}", body={"transactions": sigs[i:i + 100]}) or []
    return out


def price_now(helius, mint):
    """Koers (SOL per token) van de laatste swap van een coin. 100 credits."""
    url = f"{helius.BASE}/addresses/{mint}/transactions?api-key={helius.key}&limit=20"
    for tx in _get(url) or []:
        for w in [tx.get("feePayer")] + [t.get("toUserAccount") for t in tx.get("tokenTransfers") or []]:
            s = parse_helius_swap(tx, wallet=w, focus=mint) if w else None
            if s and s.token_amount and s.sol_amount:
                return s.sol_amount / s.token_amount, int(tx.get("timestamp") or 0)
    return None, None


def find_fresh_groups(transfers, now):
    """transfers: [(t, wallet, sol)] van één maker. Groepjes van >= 3 wallets met ongeveer hetzelfde bedrag
    (±5%) binnen FRESH_WINDOW. Geeft de wallets terug."""
    recent = [x for x in transfers if now - x[0] <= FRESH_WINDOW and x[2] >= MIN_FUND_SOL]
    groups = defaultdict(set)
    for t, w, sol in recent:
        for t2, w2, sol2 in recent:
            if abs(sol - sol2) <= 0.05 * sol:
                groups[round(sol, 1)].add(w2)
    out = set()
    for ws in groups.values():
        if len(ws) >= 3:
            out |= ws
    return out


def run(helius, data_dir="data", now=None):
    now = now or int(time.time())
    makers = _read(f"{data_dir}/financiers.txt")
    path = f"{data_dir}/makers_state.json"
    st = json.load(open(path)) if os.path.exists(path) else {}
    st.setdefault("last", {}); st.setdefault("transfers", {}); st.setdefault("follow", {})
    st.setdefault("signals", []); st.setdefault("trades", []); st.setdefault("checks", 0)
    st["checks"] += 1

    def signal(maker, mint, how, first_ts):
        if any(s["mint"] == mint for s in st["signals"]):
            return
        st["signals"].append({"t": now, "maker": maker, "mint": mint, "how": how, "first_buy": first_ts})
        price, pts = price_now(helius, mint)
        if not price:
            return
        entry = price * (1 + SLIPPAGE)
        st["trades"].append({"mint": mint, "maker": maker, "t_in": now, "entry": entry, "status": "open",
                             "lag_s": (now - first_ts) if first_ts else None, "x": 1.0})
        print(f"PAPER KOOP {mint[:8]} (maker {maker[:6]}, {how}), {now - first_ts if first_ts else '?'} s na eerste koop")

    # 1. makers
    for maker, _ in makers:
        try:
            st["last"][maker], new = _new_sigs(helius, maker, st["last"].get(maker))
        except Exception as e:
            print(f"[maker {maker[:6]}: {e}]")
            continue
        if not new:
            continue
        if len(new) > 30:   # druk handelende wallet: te duur om alles te lezen, alleen de nieuwste 30
            new = new[:30]
        tr = st["transfers"].setdefault(maker, [])
        for tx in _txs(helius, new):
            ts = int(tx.get("timestamp") or 0)
            if tx.get("type") == "CREATE":
                skip = {"So11111111111111111111111111111111111111112", "pumpCmXqMfrsAkQ5r49WcJnRayYRqmXz6ae8H7H9Dfn"}
                mints = [t.get("mint") for t in tx.get("tokenTransfers") or [] if t.get("mint") and t.get("mint") not in skip]
                if mints:
                    signal(maker, mints[0], "maker maakte de coin", ts)
            for t in tx.get("nativeTransfers") or []:
                sol = float(t.get("amount") or 0) / 1e9
                if t.get("fromUserAccount") == maker and t.get("toUserAccount") not in (None, maker):
                    tr.append([ts, t["toUserAccount"], sol])
        st["transfers"][maker] = [x for x in tr if now - x[0] <= FOLLOW_FOR][-300:]
        for w in find_fresh_groups(st["transfers"][maker], now):
            if w not in st["follow"]:
                st["follow"][w] = {"maker": maker, "since": now, "last": None}
                print(f"volg verse wallet {w[:6]} van maker {maker[:6]}")

    # 2. verse wallets volgen
    sells = defaultdict(int)
    for w, f in list(st["follow"].items()):
        if now - f["since"] > FOLLOW_FOR:
            del st["follow"][w]
            continue
        try:
            f["last"], new = _new_sigs(helius, w, f["last"], limit=20)
        except Exception:
            continue
        if not new:
            continue
        for tx in _txs(helius, new):
            s = parse_helius_swap(tx, wallet=w)
            if not s:
                continue
            if s.side == "buy":
                signal(f["maker"], s.mint, "verse wallet van maker kocht", s.timestamp)
            else:
                sells[s.mint] += 1

    # 3. open papertrades bijwerken
    for tr in st["trades"]:
        if tr["status"] != "open":
            continue
        price, _ = price_now(helius, tr["mint"])
        if price:
            tr["x"] = price * (1 - SLIPPAGE) / tr["entry"]
        reason = ("2x gehaald" if tr["x"] >= TAKE_PROFIT else
                  "stop-loss" if tr["x"] <= STOP_LOSS else
                  "maker-wallets verkopen" if sells.get(tr["mint"]) else
                  "2 uur voorbij" if now - tr["t_in"] > MAX_HOLD else None)
        if reason:
            tr.update(status="dicht", t_out=now, reason=reason,
                      pnl=round(TRADE_SOL * tr["x"] - TRADE_SOL - FEE_SOL, 4))
            print(f"PAPER VERKOOP {tr['mint'][:8]}: {tr['x']:.2f}x ({reason})")

    json.dump(st, open(path, "w"), indent=1)
    write_report(st, f"{data_dir}/MAKERS.md")
    return st


def write_report(st, path):
    def link(a):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/account/{a})"

    def tm(t):
        return time.strftime("%m-%d %H:%M", time.gmtime(t)) if t else "-"
    closed = [t for t in st["trades"] if t["status"] == "dicht"]
    pnl = sum(t["pnl"] for t in closed)
    lags = [t["lag_s"] for t in st["trades"] if t.get("lag_s") is not None]
    L = ["# Meeliften op launches van makers (testmodus)", "",
         f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} · {st['checks']} controles", "",
         f"Regels: kopen bij launch-signaal ({TRADE_SOL} SOL, {int(SLIPPAGE * 100)}% slippage), verkopen op "
         f"{TAKE_PROFIT}x, bij {STOP_LOSS}x, na 2 uur, of zodra de maker-wallets verkopen.", "",
         f"**Resultaat:** {len(closed)} afgesloten, {pnl:+.3f} SOL. "
         f"Gemiddeld {sum(lags) / len(lags):.0f} s na de eerste koop van de maker." if lags else
         f"**Resultaat:** {len(closed)} afgesloten, {pnl:+.3f} SOL.", "",
         f"Volglijst: {len(st['follow'])} verse wallets.", "",
         "## Papertrades", "", "| Coin | Maker | Gekocht | Te laat | x | Status | Reden | SOL |",
         "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for t in sorted(st["trades"], key=lambda t: -t["t_in"])[:50]:
        L.append(f"| {link(t['mint'])} | {link(t['maker'])} | {tm(t['t_in'])} | "
                 f"{t['lag_s'] if t.get('lag_s') is not None else '?'} s | {t['x']:.2f}x | {t['status']} | "
                 f"{t.get('reason', '')} | {t.get('pnl', '')} |")
    if not st["trades"]:
        L.append("| nog geen launch gezien | | | | | | | |")
    L += ["", "## Launch-signalen", "", "| Tijd (UTC) | Maker | Coin | Hoe |", "| --- | --- | --- | --- |"]
    L += [f"| {tm(s['t'])} | {link(s['maker'])} | {link(s['mint'])} | {s['how']} |"
          for s in sorted(st["signals"], key=lambda s: -s["t"])[:30]] or ["| nog geen | | | |"]
    open(path, "w").write("\n".join(L) + "\n")
