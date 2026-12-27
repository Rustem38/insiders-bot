"""Onderzoek (27-12, vraag van Rus): de hele geschiedenis van een wallet, compact bewaard. Alleen lezen, niets kopen.

Per transactie de netto verandering van SOL en elke token (ook USDC/USDT), dus ook trades via apps die in dollars
afrekenen, plus gewone overboekingen met de tegenpartij. Uitkomst: data/walletdiep/<wallet>.json.gz.
(`walletdiep <wallet ...>`; `wallet:20` leest hooguit 20 pagina's van 100 transacties.)
"""
import gzip
import json
import os
from concurrent.futures import ThreadPoolExecutor

from .connecties import history

PAGES = 80


def compact(tx, w):
    sol, tok = 0.0, {}
    for a in tx.get("accountData") or []:
        if a.get("account") == w:
            sol += (a.get("nativeBalanceChange") or 0) / 1e9
        for t in a.get("tokenBalanceChanges") or []:
            if t.get("userAccount") == w:
                r = t["rawTokenAmount"]
                tok[t["mint"]] = tok.get(t["mint"], 0) + float(r["tokenAmount"]) / 10 ** r["decimals"]
    over = [[n.get("fromUserAccount"), n.get("toUserAccount"), "SOL", n["amount"] / 1e9] for n in tx.get("nativeTransfers") or []
            if w in (n.get("fromUserAccount"), n.get("toUserAccount")) and (n.get("amount") or 0) >= 1e7]
    over += [[n.get("fromUserAccount"), n.get("toUserAccount"), n.get("mint"), n.get("tokenAmount")] for n in tx.get("tokenTransfers") or []
             if w in (n.get("fromUserAccount"), n.get("toUserAccount"))]
    return {"t": tx.get("timestamp"), "s": tx.get("signature"), "type": tx.get("type"), "bron": tx.get("source"), "betaler": tx.get("feePayer"),
            "fout": bool(tx.get("transactionError")), "sol": round(sol, 6), "tok": {m: v for m, v in tok.items() if v}, "over": over[:12]}


def run(helius, wallets, data_dir="data"):
    os.makedirs(f"{data_dir}/walletdiep", exist_ok=True)

    def een(x):
        w, _, n = x.partition(":")
        txs = history(helius, w, int(n or PAGES))
        with gzip.open(f"{data_dir}/walletdiep/{w}.json.gz", "wt") as f:
            json.dump([compact(t, w) for t in txs], f)
        print(f"{w}: {len(txs)} transacties")
    with ThreadPoolExecutor(4) as ex:
        list(ex.map(een, wallets))
