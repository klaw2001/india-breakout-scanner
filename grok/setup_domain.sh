#!/usr/bin/env bash
# Put the dashboard on a domain with HTTPS:  https://ai-trader.shringar.co.in
#   bash grok/setup_domain.sh ai-trader.shringar.co.in [email-for-certificate-notices]
# Run AFTER grok/setup_server.sh. Needs: an A record for the domain pointing at this server, and ports 80
# and 443 open. Uses nginx (installs it if nothing is on port 80; adds a site if nginx is already there)
# and a free Let's Encrypt certificate that renews itself. Afterwards the app only listens on 127.0.0.1,
# so the bare :8090 address stops working and everyone uses the domain.
set -euo pipefail
DOMAIN="${1:?usage: bash grok/setup_domain.sh <domain> [email]}"
EMAIL="${2:-}"
PORT="${GROK_PORT:-8090}"
if [ "$(id -u)" -eq 0 ]; then SUDO=""; else SUDO="sudo"; fi
need() { command -v "$1" >/dev/null 2>&1; }

echo "1/5 DNS"
MYIP=$(curl -fsS -m 5 https://api.ipify.org || true)
DNSIP=$(getent ahostsv4 "$DOMAIN" | awk 'NR==1 {print $1}' || true)
echo "    this server: ${MYIP:-unknown}   $DOMAIN -> ${DNSIP:-not found}"
if [ -z "$DNSIP" ]; then
  echo "    $DOMAIN doesn't resolve yet. Add an A record: name 'ai-trader' (or the subdomain), value ${MYIP:-the IP of this server}, then wait a few minutes."; exit 1
fi
if [ -n "$MYIP" ] && [ "$DNSIP" != "$MYIP" ]; then
  echo "    $DOMAIN points to $DNSIP, not to this server ($MYIP). Change the A record to $MYIP and run this again."; exit 1
fi

echo "2/5 Web server on port 80"
ON80=$($SUDO ss -ltnp 2>/dev/null | awk '$4 ~ /:80$/' | grep -oE 'users:\(\("[^"]+' | head -1 | sed 's/users:(("//' || true)
case "${ON80:-none}" in
  none)  echo "    nothing on port 80: installing nginx + certbot"
         $SUDO apt-get update -qq && $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq nginx certbot python3-certbot-nginx >/dev/null ;;
  nginx) echo "    nginx already running: adding a site for $DOMAIN (other sites untouched)"
         need certbot || $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq certbot python3-certbot-nginx >/dev/null ;;
  *)     echo "    port 80 is used by '$ON80', not nginx. Point a site for $DOMAIN at http://127.0.0.1:$PORT in it,"
         echo "    or tell Claude which web server it is. Nothing was changed."; exit 1 ;;
esac

echo "3/5 nginx site"
SITE=/etc/nginx/sites-available/grok-$DOMAIN
$SUDO tee "$SITE" >/dev/null <<NGINX
server {
    listen 80;
    server_name $DOMAIN;
    location / {
        proxy_pass http://127.0.0.1:$PORT;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
}
NGINX
if [ -d /etc/nginx/sites-enabled ]; then
  $SUDO ln -sf "$SITE" /etc/nginx/sites-enabled/
else
  $SUDO cp "$SITE" /etc/nginx/conf.d/grok-"$DOMAIN".conf
fi
$SUDO nginx -t && $SUDO systemctl reload nginx

echo "4/5 HTTPS certificate (Let's Encrypt)"
if need ufw && $SUDO ufw status 2>/dev/null | grep -q "Status: active"; then $SUDO ufw allow 80/tcp >/dev/null; $SUDO ufw allow 443/tcp >/dev/null; fi
if [ -n "$EMAIL" ]; then MAIL=(-m "$EMAIL"); else MAIL=(--register-unsafely-without-email); fi
$SUDO certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos --redirect "${MAIL[@]}"

echo "5/5 App listens on 127.0.0.1 only"
if [ -f /etc/systemd/system/grok-web.service ]; then
  $SUDO sed -i -E "s#(-m grok\.web --port $PORT)( --host [0-9.]+)?#\1 --host 127.0.0.1#" /etc/systemd/system/grok-web.service
  $SUDO systemctl daemon-reload && $SUDO systemctl restart grok-web
fi
if need ufw && $SUDO ufw status 2>/dev/null | grep -q "$PORT/tcp"; then $SUDO ufw delete allow "$PORT"/tcp >/dev/null || true; fi
sleep 2
curl -fsS -m 10 "https://$DOMAIN/health" >/dev/null && echo "Done: https://$DOMAIN" \
  || echo "HTTPS check failed: make sure ports 80 and 443 are open in your VPS provider's firewall, then: curl -I https://$DOMAIN"
