"""Financiers in de gaten houden (idee: hetzelfde team financiert vlak voor elke launch verse wallets).

data/financiers.txt: één adres per regel (# = opmerking). Per run kijken we naar hun nieuwe transacties
(goedkoop: 1 credit voor de lijst, 100 per 100 nieuwe transacties) en noteren naar wie ze SOL stuurden.
Uitkomst: data/FINANCIERS.md (nieuwste eerst)."""
import json
import os
import time

from .sources import _get

MIN_SOL = 0.05


def _read(path):
    if not os.path.exists(path):
        return []
    out = []
    for line in open(path):
        a = line.split("#")[0].strip()
        if a:
            out.append((a, line.split("#", 1)[1].strip() if "#" in line else ""))
    return out


def watch(helius, data_dir="data"):
    fins = _read(f"{data_dir}/financiers.txt")
    if not fins:
        return
    state_path = f"{data_dir}/financiers_state.json"
    state = json.load(open(state_path)) if os.path.exists(state_path) else {"last": {}, "events": []}
    for addr, note in fins:
        try:
            page = helius._rpc("getSignaturesForAddress", [addr, {"limit": 100}])
        except Exception as e:
            print(f"[financier {addr[:6]}: {e}]")
            continue
        last = state["last"].get(addr)
        new = []
        for x in page:
            if x["signature"] == last:
                break
            if not x.get("err"):
                new.append(x["signature"])
        if page:
            state["last"][addr] = page[0]["signature"]
        if last is None:
            new = new[:20]   # eerste keer: alleen de recentste bekijken
        if not new:
            continue
        txs = _get(f"{helius.BASE}/transactions?api-key={helius.key}", body={"transactions": new}) or []
        n = 0
        for tx in txs:
            for t in tx.get("nativeTransfers") or []:
                sol = float(t.get("amount") or 0) / 1e9
                if t.get("fromUserAccount") == addr and t.get("toUserAccount") != addr and sol >= MIN_SOL:
                    state["events"].append({"t": int(tx.get("timestamp") or 0), "van": addr, "note": note,
                                            "naar": t.get("toUserAccount"), "sol": round(sol, 3),
                                            "sig": tx.get("signature", "")})
                    n += 1
        print(f"financier {addr[:6]}: {len(new)} nieuwe transacties, {n} keer SOL verstuurd")
    seen, events = set(), []
    for e in sorted(state["events"], key=lambda e: -e["t"]):
        if e["sig"] + e["naar"] not in seen:
            seen.add(e["sig"] + e["naar"])
            events.append(e)
    state["events"] = events[:500]
    json.dump(state, open(state_path, "w"), indent=1)

    def link(a):
        return f"[{a[:6]}…{a[-4:]}](https://solscan.io/account/{a})"
    L = ["# Financiers in de gaten", "", f"Bijgewerkt: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}", "",
         "Wallets die bundel-wallets van meerdere stijgers financierden. Stuurt zo'n financier SOL naar verse "
         "wallets, dan komt er mogelijk een nieuwe launch aan.", "",
         "| Financier | Waarom | Tijd (UTC) | Stuurde SOL naar | SOL |", "| --- | --- | --- | --- | --- |"]
    L += [f"| {link(e['van'])} | {e['note']} | {time.strftime('%m-%d %H:%M', time.gmtime(e['t']))} | {link(e['naar'])} "
          f"| {e['sol']} |" for e in state["events"][:60]] or ["| nog niets gezien | | | | |"]
    open(f"{data_dir}/FINANCIERS.md", "w").write("\n".join(L) + "\n")
