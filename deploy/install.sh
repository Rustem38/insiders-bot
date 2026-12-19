#!/bin/bash
# Installeert de live-bot (testmodus) op een verse Ubuntu-server. Draai als root:
#   curl -fsSL https://raw.githubusercontent.com/Rustem38/insiders-bot/main/deploy/install.sh -o install.sh && bash install.sh
set -e
DIR=/opt/insiders-bot
echo "== Pakketten installeren"
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git python3 python3-venv >/dev/null
echo "== Code ophalen"
if [ -d "$DIR/.git" ]; then git -C "$DIR" pull -q; else git clone -q https://github.com/Rustem38/insiders-bot "$DIR"; fi
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q websockets
echo
if [ ! -f /etc/insiders-bot.env ]; then
  read -r -s -p "Plak je Helius API key en druk op Enter (je ziet niets, dat is normaal): " HK; echo
  read -r -s -p "GitHub-token voor het rapport (mag leeg, druk dan gewoon op Enter): " GT; echo
  umask 077
  printf 'HELIUS_API_KEY=%s\nGH_TOKEN=%s\nMAX_RPC_PER_HOUR=300\n' "$HK" "$GT" > /etc/insiders-bot.env
fi
chmod 600 /etc/insiders-bot.env
cat > /etc/systemd/system/insiders-live.service <<UNIT
[Unit]
Description=Insiders live-bot (testmodus)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$DIR
EnvironmentFile=/etc/insiders-bot.env
ExecStartPre=-/usr/bin/git -C $DIR pull -q
ExecStart=$DIR/.venv/bin/python -u insiders.py live
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now insiders-live >/dev/null 2>&1
systemctl restart insiders-live
sleep 5
echo
echo "== Status"
systemctl --no-pager --lines=8 status insiders-live || true
echo
IP=$(curl -fsS -4 https://api.ipify.org 2>/dev/null || hostname -I | cut -d' ' -f1)
echo "Klaar. Statuspagina: http://$IP:8080   ·  logboek: journalctl -u insiders-live -f"
