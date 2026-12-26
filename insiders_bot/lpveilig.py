"""Kan iemand het geld uit de pool halen? (Rus 26-12 16:59: alleen nog coins waarvan de LP geburnd of gelockt is)

Veilig is bewezen op de blockchain, niet aan het adres te zien (ook nepcoins eindigen op "pump"):
- Pump.fun: de coin heeft een bonding curve van Pump.fun zelf. Die kan niemand leeghalen, en bij de overstap naar
  PumpSwap wordt de LP automatisch geburnd.
- LaunchLab (Raydium): idem, met een eigen curve.
- Eigen pool op PumpSwap: alleen als alle LP-tokens geburnd zijn.
Al het andere telt als niet veilig, ook een slot bij een andere dienst dat we niet kunnen nakijken.
Nagekeken op 346 leeggehaalde pools (24 t/m 26-12): 344 daarvan kwamen niet van een launchpad.
"""
import base64
import json
import urllib.request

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


def geburnd(rpc, pool):
    """PumpSwap-pool waarvan alle LP-tokens geburnd zijn: er is geld in gestort, maar er bestaat geen LP-token meer."""
    a = (rpc("getAccountInfo", [pool, {"encoding": "base64", "commitment": "confirmed"}]) or {}).get("value")
    if not a or a.get("owner") != PUMPSWAP:
        return False
    d = base64.b64decode(a["data"][0])
    s = ((rpc("getTokenSupply", [b58encode(d[107:139]), {"commitment": "confirmed"}]) or {}).get("value") or {}).get("amount")
    return s is not None and int(s) == 0 and int.from_bytes(d[203:211], "little") > 0


def hoofdpool(mint, haal=None):
    """Adres van de grootste pool volgens DexScreener, of None."""
    haal = haal or (lambda m: json.load(urllib.request.urlopen(urllib.request.Request(
        f"https://api.dexscreener.com/tokens/v1/solana/{m}", headers={"User-Agent": "insiders-bot/0.1"}), timeout=10)))
    ps = [p for p in haal(mint) or [] if (p.get("baseToken") or {}).get("address") == mint]
    return max(ps, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)["pairAddress"] if ps else None


class Wacht:
    """Houdt per coin bij of kopen mag. Onbekend = nog niet kopen. "Niet veilig" pas na POGINGEN keer kijken, want een
    coin van een seconde oud staat nog niet overal; launchpad-coins zijn meestal bij de eerste keer al bevestigd."""
    POGINGEN = 4
    OPNIEUW = 600          # een eigen pool kan later alsnog geburnd worden

    def __init__(self, st, rpc, pool=hoofdpool):
        self.st, self.rpc, self.pool, self.keer = st, rpc, pool, {}

    def bekend(self, mint, nu):
        r = self.st.get(mint)
        return r if r and (r["lp"] or nu - r["t"] <= self.OPNIEUW) else None

    def mag(self, mint, nu):
        r = self.bekend(mint, nu)
        return None if r is None else bool(r["lp"])

    def kijk(self, mints, nu):
        """Draait in een aparte thread en verandert self.st niet: het antwoord gaat via onthoud()."""
        ms, nieuw = [m for m in dict.fromkeys(mints) if not self.bekend(m, nu)], {}
        if not ms:
            return nieuw
        van = van_launchpad(self.rpc, ms)
        for m in ms:
            if m in van:
                nieuw[m] = {"lp": van[m], "t": round(nu)}
                self.keer.pop(m, None)
                continue
            self.keer[m] = self.keer.get(m, 0) + 1
            if self.keer[m] < self.POGINGEN:
                continue
            p = self.pool(m)
            self.keer.pop(m)
            nieuw[m] = {"lp": "geburnd" if p and geburnd(self.rpc, p) else "", "t": round(nu)}
        return nieuw

    def onthoud(self, nieuw):
        self.st.update(nieuw)
        for m in sorted(self.st, key=lambda m: self.st[m]["t"])[:-5000]:
            del self.st[m]
