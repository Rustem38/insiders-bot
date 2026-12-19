# Live-bot op je eigen server

De bot staat altijd aan en hoort binnen ongeveer 1 seconde dat een dev iets doet. Alleen testmodus: hij koopt niets echt en heeft geen private keys.

## Installeren (eenmalig, ~3 minuten)

1. Zet de app **Termius** op je telefoon (gratis), of gebruik de **Console** van de server bij Hetzner.
2. Maak verbinding: host = het IP-adres van je server, gebruiker = `root`, wachtwoord = uit de mail van Hetzner. De eerste keer vraagt hij om een nieuw wachtwoord.
3. Plak dit en druk op Enter:

```
curl -fsSL https://raw.githubusercontent.com/Rustem38/insiders-bot/main/deploy/install.sh -o install.sh && bash install.sh
```

4. Plak je Helius-key als daarom gevraagd wordt. De GitHub-token mag je leeg laten (zie onder).

## Handig

- Statuspagina in je browser: http://IP-ADRES:8080 (ververst elke 30 s)
- Meekijken: `journalctl -u insiders-live -f`
- Rapport: `cat /opt/insiders-bot/data/LIVE.md`
- Stoppen: `systemctl stop insiders-live` · weer starten: `systemctl start insiders-live`
- Bijwerken naar de nieuwste code: `bash install.sh` (nogmaals)

## Rapport automatisch op GitHub (optioneel)

Dan kan Claude meekijken. Maak op GitHub een **fine-grained token**: Settings → Developer settings → Personal access tokens → Fine-grained → alleen repository `insiders-bot`, recht **Contents: Read and write**. Zet hem op de server met:

```
nano /etc/insiders-bot.env      # achter GH_TOKEN= plakken, opslaan met Ctrl+O, Enter, Ctrl+X
systemctl restart insiders-live
```

Het rapport komt dan elke 15 minuten in de branch `live`: data/LIVE.md.

## Credits

De bot gebruikt hooguit 300 Helius-credits per uur (± 215.000 per maand bij volle inzet; samen met de scans op GitHub blijft dat binnen het gratis tegoed). Aanpassen in `/etc/insiders-bot.env` (MAX_RPC_PER_HOUR).
