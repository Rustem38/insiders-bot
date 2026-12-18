from dataclasses import dataclass


@dataclass
class Swap:
    """Een vereenvoudigde swap: een wallet koopt of verkoopt een token."""
    signature: str
    wallet: str
    mint: str          # token dat gekocht/verkocht wordt
    side: str          # "buy" of "sell"
    token_amount: float
    sol_amount: float  # SOL betaald (buy) of ontvangen (sell)
    timestamp: int     # unix seconden
