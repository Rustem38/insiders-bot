"""Op welke uren is een wallet actief? (`activiteit [wallet ...]`, zonder wallets: de bronnen van optie H)

Telt transacties per uur (Nederlandse tijd, UTC+1) over de laatste dagen via getSignaturesForAddress
(1 verzoek per 1000 transacties). Uitkomst: data/ACTIVITEIT.md en data/activiteit.json.
"""
import json
import time
import urllib.request
from collections import Counter

TZ = 3600       # wintertijd
DAYS = 7


def signatures(key, wallet, since, pages=15):
    out, before = [], None
    for _ in range(pages):
        opt = {"limit": 1000}
        if before:
            opt["before"] = before
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getSignaturesForAddress", "params": [wallet, opt]}).encode()
        req = urllib.request.Request(f"https://mainnet.helius-rpc.com/?api-key={key}", data=body,
                                     headers={"Content-Type": "application/json"})
        rows = json.load(urllib.request.urlopen(req, timeout=30)).get("result") or []
        out += [(r["blockTime"], bool(r.get("err"))) for r in rows if r.get("blockTime") and r["blockTime"] >= since]
        if len(rows) < 1000 or rows[-1].get("blockTime", 0) < since:
            return out, True
        before = rows[-1]["signature"]
        time.sleep(0.2)
    return out, False


def by_hour(times):
    """uur -> (aantal transacties, op hoeveel verschillende dagen)"""
    n, days = Counter(), {}
    for t in times:
        h = (t + TZ) // 3600 % 24
        n[h] += 1
        days.setdefault(h, set()).add((t + TZ) // 86400)
    return {h: (n[h], len(days[h])) for h in n}


def run(key, wallets, data_dir="data", now=None):
    now = now or time.time()
    hm = lambda t: time.strftime("%d-%m %H:%M", time.gmtime(t + TZ))
    lines, data = ["# Actieve uren per wallet (Nederlandse tijd)", "", f"Gemaakt {hm(now)}, laatste {DAYS} dagen. "
                   "Per uur: aantal transacties, tussen haakjes op hoeveel dagen.", ""], {}
    for w in wallets:
        try:
            sig, full = signatures(key, w, now - DAYS * 86400)
        except Exception as e:
            lines += [f"## {w}", f"- fout: {type(e).__name__}", ""]
            continue
        ts = [t for t, err in sig if not err]
        h = by_hour(ts)
        data[w] = {"n": len(ts), "volledig": full, "eerste": min(ts, default=None), "laatste": max(ts, default=None),
                   "uren": h, "per_dag": Counter(time.strftime("%d-%m", time.gmtime(t + TZ)) for t in ts)}
        lines += [f"## {w}", f"- {len(ts)} transacties" + ("" if full else " (drukker dan we uitlezen: alleen het laatste deel)"),
                  f"- van {hm(min(ts))} tot {hm(max(ts))}" if ts else "- niets",
                  "- " + " · ".join(f"{k:02d}u {h[k][0]} ({h[k][1]}d)" for k in sorted(h)),
                  "- per dag: " + ", ".join(f"{k} {v}" for k, v in sorted(data[w]["per_dag"].items())), ""]
    open(f"{data_dir}/ACTIVITEIT.md", "w").write("\n".join(lines) + "\n")
    json.dump(data, open(f"{data_dir}/activiteit.json", "w"))
    print("\n".join(lines))
