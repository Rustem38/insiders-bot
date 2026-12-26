"""Kan iemand het geld uit de pool halen? (Rus 26-12 16:59: alleen nog coins waarvan de LP geburnd of gelockt is)

Veilig is bewezen op de blockchain, niet aan het adres te zien (ook nepcoins eindigen op "pump"):
- Pump.fun: de coin heeft een bonding curve van Pump.fun zelf. Die kan niemand leeghalen, en bij de overstap naar
  PumpSwap wordt de LP automatisch geburnd.
- LaunchLab (Raydium): idem, met een eigen curve.
- Eigen pool op PumpSwap: alleen als de LP-tokens geburnd zijn.
Al het andere, ook als we het niet kunnen nakijken, telt als niet veilig.
"""
import base64

from .chainprice import PUMP, b58decode, b58encode, pda

WSOL = "So11111111111111111111111111111111111111112"
LAUNCHLAB = "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj"
PUMPSWAP = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"


def curves(mint):
    m = b58decode(mint)
    return (pda([b"bonding-curve", m], PUMP), PUMP), (pda([b"pool", m, b58decode(WSOL)], LAUNCHLAB), LAUNCHLAB)


def van_launchpad(rpc, mints):
    """{mint: "Pump.fun" of "LaunchLab"} voor coins die echt op die launchpad begonnen. Per 50 coins 1 verzoek."""
    uit = {}
    for i in range(0, len(mints), 50):
        deel = mints[i:i + 50]
        adr = [c for m in deel for c in curves(m)]
        r = rpc("getMultipleAccounts", [[a for a, _ in adr], {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0},
                                                              "commitment": "confirmed"}])
        if not r or len(r.get("value") or []) != len(adr):
            raise RuntimeError("geen antwoord")
        for n, v in enumerate(r["value"]):
            if v and v.get("owner") == adr[n][1]:
                uit[deel[n // 2]] = ("Pump.fun", "LaunchLab")[n % 2]
    return uit


def lp_van(rpc, mint):
    """PumpSwap-pools van een coin: [{"pool", "maker", "lp_mint", "gestort", "over"}]. over = LP-tokens die nog bestaan."""
    out = []
    for offset in (43, 75):
        for a in rpc("getProgramAccounts", [PUMPSWAP, {"encoding": "base64", "commitment": "confirmed",
                                                       "filters": [{"memcmp": {"offset": offset, "bytes": mint}}]}]) or []:
            d = base64.b64decode(a["account"]["data"][0])
            lp = b58encode(d[107:139])
            s = ((rpc("getTokenSupply", [lp, {"commitment": "confirmed"}]) or {}).get("value") or {}).get("amount")
            out.append({"pool": a["pubkey"], "maker": b58encode(d[11:43]), "lp_mint": lp,
                        "gestort": int.from_bytes(d[203:211], "little"), "over": None if s is None else int(s)})
    return out
