"""Hulpmiddel: laat per wallet zien welke transacties de parser niet of als 0 SOL leest."""
import json
import sys
from collections import Counter

from .connecties import history
from .sources import HeliusSource, parse_helius_swap


def main(key, wallets):
    for w in wallets:
        c, ex = Counter(), {}
        for t in history(HeliusSource(key), w, 4):
            s = parse_helius_swap(t, wallet=w)
            k = ("fout" if t.get("transactionError") else f"{s.side}{'0' if s.sol_amount <= 0.001 else ''}" if s else "geen",
                 t.get("type"), t.get("source"))
            c[k] += 1
            if k[0] in ("geen", "sell0", "buy0") and k not in ex:
                ex[k] = {"sig": t["signature"], "tok": [(x.get("mint", "")[:8], x.get("fromUserAccount") == w, x.get("toUserAccount") == w, x.get("tokenAmount"))
                         for x in t.get("tokenTransfers") or []][:8],
                         "sol": [a["nativeBalanceChange"] / 1e9 for a in t.get("accountData") or [] if a.get("account") == w],
                         "tokbal": [(b.get("mint", "")[:8], b.get("userAccount") == w, b.get("rawTokenAmount")) for a in t.get("accountData") or []
                                    for b in a.get("tokenBalanceChanges") or []][:8]}
        print("==", w)
        for k, n in c.most_common(14):
            print(n, k, json.dumps(ex.get(k)) if k in ex else "")


if __name__ == "__main__":
    import os
    main(os.environ["HELIUS_API_KEY"], sys.argv[1:])
