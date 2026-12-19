# Insiders bot (Solana) – eerste versie

De bot doet **geen echte trades** en vraagt **nooit** om private keys. Automatisch kopen kan alleen als **papertrading**: gesimuleerd, met echte prijzen, zonder geld.

## Hoe het werkt
1. **Winnaars**: jij geeft een lijst tokens die fors gestegen zijn (`winners.txt`).
2. **Scan**: per token haalt de bot alle swaps op (Helius) en kijkt wie er heel vroeg kocht
   (eerste 50 kopers of eerste 30 min).
3. **Score** per wallet: hoe vaak vroeg bij een winnaar (45%), hoe vroeg (30%), gerealiseerde winst/ROI (25%).
   Minimaal 2 winnaars nodig. Bots (>300 swaps) krijgen strafpunten; snipers in de eerste seconde worden gemarkeerd.
4. **Watch**: de beste wallets komen in `watchlist.txt`; de bot meldt elke nieuwe koop/verkoop
   (scherm, optioneel Telegram) met links naar Solscan en DexScreener.

## Op GitHub (automatisch)
1. Maak een gratis key op https://dashboard.helius.dev.
2. Zet hem in deze repo onder **Settings > Secrets and variables > Actions > New repository secret**, naam `HELIUS_API_KEY`.
3. De bot draait dan vanzelf:
   - elke 3 uur: zoekt hard gestegen Solana-tokens (pump.fun en andere), haalt de vroegste kopers op, controleert hun hele geschiedenis
     (elke trade 3x of meer, bundel-wallets eerst, geen volume-bots of kopen onder 0,05 SOL) en zet de goedgekeurde wallets in `data/watchlist.txt`;
   - daarna in dezelfde run een testronde. Nieuwe kopen van die wallets worden nagespeeld met de echte swapprijzen, alsof wij 30 seconden
     later hadden meegekocht.
4. Resultaten: `data/WALLETS.md` (gevonden wallets) en `data/RAPPORT.md` (testresultaat).
Handmatig starten: tab **Actions > insiders-bot > Run workflow**.

## Starten op je eigen computer
```bash
python3 insiders.py demo                     # test met nepdata, geen key nodig
export HELIUS_API_KEY=...                    # gratis: https://dashboard.helius.dev
cp winners.example.txt winners.txt           # vul 10-30 token mints in
python3 insiders.py scan winners.txt         # -> kandidaten.csv + watchlist.txt
python3 insiders.py watch watchlist.txt      # meldingen van nieuwe trades
```
Telegram (optioneel): zet `TELEGRAM_BOT_TOKEN` en `TELEGRAM_CHAT_ID`.
Alleen Python 3 nodig, geen extra pakketten.

## Papertrading (automatisch meekopen, zonder echt geld)
```bash
python3 insiders.py demo-paper               # test met nepprijzen
python3 insiders.py paper watchlist.txt      # live meldingen + gesimuleerd meekopen
python3 insiders.py paper-report             # stand: saldo, winst, winrate
```
Werking: koopt een gevolgde wallet een token, dan 'koopt' de bot virtueel `--buy-sol` (standaard 0,25 SOL)
tegen de **huidige** DexScreener-prijs plus 3% slippage en een fee. Verkopen gebeurt bij `--take-profit` (2x),
`--stop-loss` (0,6 = -40%), na `--max-hold-h` (24 uur) of als de insider zelf verkoopt.
Alles komt in `paper_trades.csv`; de stand in `paper_state.json` (blijft bewaard tussen sessies).
Voorbeeld: `python3 insiders.py paper watchlist.txt --buy-sol 0.1 --take-profit 3 --stop-loss 0.5`

Waarom geen devnet? Op devnet bestaan de echte tokens, pools en insiders niet, dus daar kun je de
strategie niet testen. Devnet is alleen nuttig om later de code te testen die echt een transactie verstuurt.

## Live-bot op een eigen server

Snel reageren (binnen ~1 seconde) op launches van makers: zie [deploy/SERVER.md](deploy/SERVER.md).

## Aannames / beperkingen
- Helius geeft swaps **nieuwste eerst**; voor grote tokens moet je ver terugbladeren (`--pages`) om de vroegste kopers te zien.
- Winst = alleen gerealiseerde SOL uit verkopen; nog vastgehouden tokens tellen niet.
- Koop/verkoop wordt afgeleid uit token- en SOL-transfers van de fee payer; exotische routes kunnen gemist worden.
- Insiders gebruiken vaak meerdere wallets en wisselen ze; een hoge score is een **kandidaat**, geen bewijs.
- Papertrading is optimistisch: echte fills bij kleine memecoins kunnen slechter zijn, en sommige tokens kun je niet verkopen (honeypot).
- Tegen de tijd dat je een melding ziet, is de prijs vaak al gestegen. Meekopen blijft risico.
