"""Volgt wallets en meldt NIEUWE trades. Voert zelf niets uit."""
import json
import os
import time
import urllib.request

STATE_FILE = "watch_state.json"


def notify(text):
    print(text, flush=True)
    # Optioneel: melding naar je eigen Telegram-bot (zet beide variabelen).
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if token and chat:
        data = json.dumps({"chat_id": chat, "text": text}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage",
                                     data=data, headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"[telegram mislukt: {e}]")


def format_swap(s, info=None):
    sym = (info or {}).get("symbol") or s.mint[:6]
    verb = "KOOPT" if s.side == "buy" else "VERKOOPT"
    t = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s.timestamp))
    return (f"[{t}] {s.wallet[:6]}…{s.wallet[-4:]} {verb} {sym} "
            f"voor {s.sol_amount:.3f} SOL\n  https://solscan.io/tx/{s.signature}\n"
            f"  https://dexscreener.com/solana/{s.mint}")


def poll_once(source, wallets, state, token_info=None):
    """Haalt per wallet de laatste swaps op en meldt alles na de laatst geziene."""
    new = []
    for w in wallets:
        swaps = source.swaps_for_address(w, limit=20)
        seen = state.get(w)
        fresh = []
        for s in swaps:  # nieuwste eerst
            if s.signature == seen:
                break
            fresh.append(s)
        if swaps:
            state[w] = swaps[0].signature
        if seen is None:
            continue  # eerste keer: alleen startpunt onthouden, geen oude meldingen
        for s in reversed(fresh):
            if s.wallet == w:
                info = token_info(s.mint) if token_info else None
                notify(format_swap(s, info))
                new.append(s)
    return new


def watch(source, wallets, interval=30, token_info=None, trader=None):
    state = json.load(open(STATE_FILE)) if os.path.exists(STATE_FILE) else {}
    print(f"Volg {len(wallets)} wallets, elke {interval}s. Ctrl+C om te stoppen.")
    while True:
        try:
            new = poll_once(source, wallets, state, token_info)
            if trader:
                for s in new:
                    trader.on_swap(s)
                trader.check_exits()
            json.dump(state, open(STATE_FILE, "w"))
        except Exception as e:
            print(f"[fout bij ophalen: {e}]")
        time.sleep(interval)
