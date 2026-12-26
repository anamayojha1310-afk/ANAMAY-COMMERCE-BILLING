#!/bin/bash
# Ubuntu VPS par: sudo bash setup_server.sh bill.tumharadomain.com
set -e
[ -n "$1" ] || { echo "Domain likho"; exit 1; }
read -rsp "App password (kam se kam 10 akshar, bina space/quote): " PW; echo
[ ${#PW} -ge 10 ] || { echo "Password chhota hai"; exit 1; }
read -rsp "Admin panel password (12+ characters, no space or quote): " AP; echo
[ ${#AP} -ge 12 ] || { echo "Admin password is too short"; exit 1; }
apt update && apt install -y python3 caddy
mkdir -p /opt/billing && cp billing_app.py /opt/billing/
(umask 077; printf 'PORT=8800\nDOMAIN=%s\nAPP_PASSWORD=%s\nADMIN_PASSWORD=%s\n' "$1" "$PW" "$AP" > /etc/billing.env)
cat > /etc/systemd/system/billing.service <<UNIT
[Unit]
After=network.target
[Service]
WorkingDirectory=/opt/billing
EnvironmentFile=/etc/billing.env
ExecStart=/usr/bin/python3 billing_app.py
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
printf '%s {\n    reverse_proxy 127.0.0.1:8800\n}\n' "$1" > /etc/caddy/Caddyfile
systemctl daemon-reload
systemctl enable billing
systemctl restart billing caddy
echo "Ho gaya: https://$1  (Sign up mein setup code = yahi password)"
