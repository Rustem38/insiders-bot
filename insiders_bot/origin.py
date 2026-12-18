"""Herkomst: hoe kwam een wallet aan zijn tokens van een coin? Gekocht (swap) of toegestuurd (en door wie)?"""
import time

from .sources import _get, parse_helius_swap


def run(helius, wallet, mint, pages=5):
    before, rows = None, []
    for _ in range(pages):
        url = f"{helius.BASE}/addresses/{wallet}/transactions?api-key={helius.key}&limit=100"
        if before:
            url += f"&before={before}"
        txs = _get(url) or []
        if not txs:
            break
        for tx in txs:
            tt = [t for t in tx.get("tokenTransfers") or [] if t.get("mint") == mint]
            if not tt:
                continue
            s = parse_helius_swap(tx, wallet=wallet, focus=mint)
            ts = time.strftime("%H:%M:%S", time.gmtime(int(tx.get("timestamp") or 0)))
            if s:
                rows.append(f"{ts} {s.side} {s.token_amount/1e6:.2f}M tokens voor {s.sol_amount:.2f} SOL ({tx.get('source')})")
            else:
                for t in tt:
                    if t.get("toUserAccount") == wallet:
                        rows.append(f"{ts} ONTVANGEN {float(t.get('tokenAmount') or 0)/1e6:.2f}M van {t.get('fromUserAccount')} (type {tx.get('type')}, {tx.get('source')})")
                    elif t.get("fromUserAccount") == wallet:
                        rows.append(f"{ts} VERSTUURD {float(t.get('tokenAmount') or 0)/1e6:.2f}M naar {t.get('toUserAccount')} (type {tx.get('type')})")
        before = txs[-1].get("signature")
        if len(txs) < 100:
            break
    print(f"== herkomst {wallet[:6]} in {mint[:6]}")
    for r in reversed(rows):
        print("  " + r)
