#!/usr/bin/env bash
# Pattern installer for a rented server (VPS) running Ubuntu 24.04 or Debian 12.
#
#   sudo ./deploy/setup.sh
#
# What it does, in order:
#   1. installs Python, nginx and certbot
#   2. creates a 'pattern' system user and copies the app to /opt/pattern
#   3. builds the Python environment
#   4. runs the setup questions (names, login, API key, lean or full, extras)
#   5. configures nginx for your domain and offers an HTTPS certificate
#   6. installs and starts the 'pattern' service
#
# Before running it: point your domain's DNS at this server, and allow ports
# 22, 80 and 443 through the firewall. See docs/deployment/VPS_SETUP_GUIDE.md.
#
# Safe to run again (for example after downloading a newer version): it keeps
# /opt/pattern/.env and /opt/pattern/data.
set -euo pipefail

APP_DIR=/opt/pattern
SRC="$(cd "$(dirname "$0")/.." && pwd)"

say() { printf '%s\n' "$*"; }

if [ "$(id -u)" -ne 0 ]; then
    say "Run this with sudo:  sudo ./deploy/setup.sh"
    exit 1
fi

say "=== Pattern server setup ==="

# --- Domain -----------------------------------------------------------------
DOMAIN="${PATTERN_DOMAIN:-}"
while [ -z "$DOMAIN" ]; do
    read -r -p "Domain name for this server (for example pattern.example.org): " DOMAIN
    if ! printf '%s' "$DOMAIN" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9-]+)+$'; then
        say "  That does not look like a domain name (leave out https://)."
        DOMAIN=""
    fi
done

# --- System packages --------------------------------------------------------
say "Installing system packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3 python3-pip python3-venv rsync sqlite3 \
    nginx certbot python3-certbot-nginx

if ! python3 -c 'import sys; sys.exit(0 if (3, 11) <= sys.version_info[:2] <= (3, 13) else 1)'; then
    say "This system's Python is $(python3 --version 2>&1), but Pattern needs 3.11, 3.12 or 3.13."
    say "Ubuntu 24.04 and Debian 12 both ship a supported version."
    exit 1
fi

# --- Service user and files -------------------------------------------------
if ! id -u pattern >/dev/null 2>&1; then
    useradd --system --create-home --home-dir "$APP_DIR" --shell /bin/bash pattern
    say "Created the 'pattern' user."
fi

say "Copying the app to $APP_DIR ..."
mkdir -p "$APP_DIR"
# Settings and data in $APP_DIR are never overwritten or deleted.
rsync -a \
    --exclude='venv' --exclude='__pycache__' --exclude='.git' \
    --exclude='/.env' --exclude='/.env.bak' --exclude='/data' --exclude='/logs' \
    --exclude='/backups' \
    "$SRC/" "$APP_DIR/"
mkdir -p "$APP_DIR/data" "$APP_DIR/logs" "$APP_DIR/backups"
chown -R pattern:pattern "$APP_DIR"
chmod 750 "$APP_DIR"

# --- Python environment (as the pattern user) -------------------------------
say "Installing libraries. This downloads about 1 GB and takes several minutes."
sudo -u pattern -H bash -euo pipefail -c "
    cd '$APP_DIR'
    [ -x venv/bin/python ] || python3 -m venv venv
    venv/bin/python -m pip install --quiet --upgrade pip
    if ! venv/bin/python -c 'import torch' 2>/dev/null; then
        # CPU-only PyTorch: a server has no GPU, and the default build is
        # several GB larger.
        venv/bin/python -m pip install --quiet torch --index-url https://download.pytorch.org/whl/cpu \
            || echo '(CPU-only PyTorch was not available; using the standard build.)'
    fi
    venv/bin/python -m pip install --quiet -r requirements.txt
"

# --- Questions ----------------------------------------------------------------
if ! sudo -u pattern -H bash -c "cd '$APP_DIR' && exec venv/bin/python -m installer setup --where vps --domain '$DOMAIN'"; then
    say "Setup did not finish. Run this script again when ready."
    exit 1
fi
chmod 600 "$APP_DIR/.env"

# --- nginx ------------------------------------------------------------------
say "Configuring nginx for $DOMAIN ..."
NGINX_SITE=/etc/nginx/sites-available/pattern
if [ -f "$NGINX_SITE" ] && grep -q 'managed by Certbot' "$NGINX_SITE"; then
    say "  Keeping the existing nginx site (it already has a certificate)."
else
    sed "s/YOUR_DOMAIN/$DOMAIN/g" "$APP_DIR/deploy/nginx.conf" > "$NGINX_SITE"
fi
ln -sf "$NGINX_SITE" /etc/nginx/sites-enabled/pattern
rm -f /etc/nginx/sites-enabled/default
nginx -t
systemctl reload nginx

# --- Service ----------------------------------------------------------------
cp "$APP_DIR/deploy/pattern.service" /etc/systemd/system/pattern.service
systemctl daemon-reload
systemctl enable pattern >/dev/null
systemctl restart pattern
say "Starting Pattern (the first start downloads a small model and can take a few minutes)..."
STARTED=0
for _ in $(seq 1 90); do
    if curl -fsS -m 3 http://127.0.0.1:8080/health >/dev/null 2>&1; then STARTED=1; break; fi
    sleep 2
done
if [ "$STARTED" = "1" ]; then
    say "Pattern is running."
else
    say "Pattern has not answered yet. Check it with:  sudo journalctl -u pattern -n 50"
fi

# --- HTTPS ------------------------------------------------------------------
say ""
if grep -q 'managed by Certbot' "$NGINX_SITE"; then
    say "HTTPS is already set up."
else
    say "HTTPS needs $DOMAIN to already point at this server's address."
    read -r -p "Get the HTTPS certificate now? [Y/n]: " REPLY_HTTPS
    case "${REPLY_HTTPS:-y}" in
        [Yy]*)
            if certbot --nginx -d "$DOMAIN" --redirect; then
                say "HTTPS is set up."
            else
                say "The certificate request failed (usually DNS not pointing here yet)."
                say "Try again later with:  sudo certbot --nginx -d $DOMAIN --redirect"
            fi
            ;;
        *)
            say "Skipped. Until you run this, the site is plain HTTP and passwords travel unprotected:"
            say "  sudo certbot --nginx -d $DOMAIN --redirect"
            ;;
    esac
fi

say ""
say "=== Done ==="
say "Open:      https://$DOMAIN"
say "Logs:      sudo journalctl -u pattern -f"
say "Restart:   sudo systemctl restart pattern      (after editing $APP_DIR/.env)"
say "Check:     sudo -u pattern $APP_DIR/pattern doctor"
