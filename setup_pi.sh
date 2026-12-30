#!/bin/bash

set -euo pipefail
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ ! -f "$ROOT_DIR/.env" ]; then
  echo "Missing $ROOT_DIR/.env — copy .env.example to .env and fill in your settings first."
  exit 1
fi

if [ -f "$ROOT_DIR/env.sh" ]; then
  . "$ROOT_DIR/env.sh"
  load_dotenv_safe "$ROOT_DIR/.env"
fi

PI_USER="${PI_USER:-$USER}"
PROJECT_DIR="${PROJECT_DIR:-$ROOT_DIR}"
DASHBOARD_PORT="${DASHBOARD_PORT:-8443}"

echo "[1/6] Making service scripts executable..."
chmod +x "$PROJECT_DIR"/dashboard/*.sh "$PROJECT_DIR"/PRL_Weather_Adapter/*.sh "$PROJECT_DIR"/PRL_News_Scraper/*.sh

echo "[2/6] Setting up Python virtual environments..."
if [ ! -d "$PROJECT_DIR/venv" ]; then
  python3 -m venv "$PROJECT_DIR/venv"
fi
"$PROJECT_DIR/venv/bin/pip" install --upgrade pip >/dev/null
"$PROJECT_DIR/venv/bin/pip" install -r "$PROJECT_DIR/dashboard/requirements.txt"

if [ ! -d "$PROJECT_DIR/news_venv" ]; then
  python3 -m venv "$PROJECT_DIR/news_venv"
fi
"$PROJECT_DIR/news_venv/bin/pip" install --upgrade pip >/dev/null
"$PROJECT_DIR/news_venv/bin/pip" install -r "$PROJECT_DIR/PRL_News_Scraper/requirements.txt"

echo "[3/6] Ensuring self-signed TLS certificate exists..."
if [ ! -f "$PROJECT_DIR/dashboard/key.pem" ] || [ ! -f "$PROJECT_DIR/dashboard/cert.pem" ]; then
  openssl req -x509 -newkey rsa:2048 -nodes \
    -keyout "$PROJECT_DIR/dashboard/key.pem" \
    -out "$PROJECT_DIR/dashboard/cert.pem" \
    -days 3650 \
    -subj "/CN=$(hostname).local"
fi

echo "[4/6] Installing systemd services & nginx reverse proxy..."
sudo tee /etc/systemd/system/dashboard.service >/dev/null <<EOF
[Unit]
Description=HillView Signage Dashboard Backend
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$PI_USER
WorkingDirectory=$PROJECT_DIR/dashboard
ExecStart=$PROJECT_DIR/dashboard/start.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/weather-adapter.service >/dev/null <<EOF
[Unit]
Description=Weather & Sky Local Adapter
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$PI_USER
WorkingDirectory=$PROJECT_DIR/PRL_Weather_Adapter
ExecStart=$PROJECT_DIR/PRL_Weather_Adapter/start.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo tee /etc/systemd/system/news-scraper.service >/dev/null <<EOF
[Unit]
Description=News Scraper Service
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$PI_USER
WorkingDirectory=$PROJECT_DIR/PRL_News_Scraper
ExecStart=$PROJECT_DIR/PRL_News_Scraper/start.sh
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

if command -v nginx >/dev/null 2>&1; then
  sudo tee /etc/nginx/sites-available/dashboard >/dev/null <<EOF
server {
    listen 80;
    server_name _;
    return 301 https://\$host\$request_uri;
}

server {
    listen 443 ssl;
    server_name _;

    ssl_certificate $PROJECT_DIR/dashboard/cert.pem;
    ssl_certificate_key $PROJECT_DIR/dashboard/key.pem;
    client_max_body_size 150M;

    location / {
        proxy_pass https://127.0.0.1:$DASHBOARD_PORT;
        proxy_ssl_verify off;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;
    }
}
EOF
  sudo ln -sf /etc/nginx/sites-available/dashboard /etc/nginx/sites-enabled/dashboard
  sudo rm -f /etc/nginx/sites-enabled/default
  sudo nginx -t && sudo systemctl enable --now nginx
fi

mkdir -p "$HOME/.config/autostart"
cat > "$HOME/.config/autostart/kiosk.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Signage Kiosk
Exec=$PROJECT_DIR/dashboard/kiosk.sh
X-GNOME-Autostart-enabled=true
EOF

echo "[5/6] Configuring Wi-Fi list, optional Ethernet static IP, and non-forwarding safety..."
PRIMARY_WIFI_SSID=""
for i in $(seq 1 10); do
  ssid_var="WIFI_${i}_SSID"
  pass_var="WIFI_${i}_PASSWORD"
  prio_var="WIFI_${i}_PRIORITY"
  ssid="${!ssid_var:-}"
  pass="${!pass_var:-}"
  prio="${!prio_var:-10}"
  if [ -n "$ssid" ]; then
    [ -z "$PRIMARY_WIFI_SSID" ] && PRIMARY_WIFI_SSID="$ssid"
    if nmcli -t -f NAME connection show | grep -Fxq "$ssid"; then
      sudo nmcli connection modify "$ssid" \
        wifi-sec.key-mgmt wpa-psk \
        wifi-sec.psk "$pass" \
        connection.autoconnect yes \
        connection.autoconnect-retries 0 \
        connection.autoconnect-priority "$prio" \
        ipv4.dns-priority 50
    else
      sudo nmcli connection add type wifi ifname wlan0 con-name "$ssid" ssid "$ssid" \
        wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$pass" \
        connection.autoconnect yes connection.autoconnect-retries 0 \
        connection.autoconnect-priority "$prio" ipv4.dns-priority 50
    fi
  fi
done

if [ "${WIFI_DISABLE_POWERSAVE:-true}" = "true" ]; then
  printf "[connection]\nwifi.powersave = 2\n" | sudo tee /etc/NetworkManager/conf.d/wifi-powersave-off.conf >/dev/null
fi

if [ -n "$PRIMARY_WIFI_SSID" ]; then
  sudo tee /etc/systemd/system/wifi-watchdog.service >/dev/null <<EOF
[Unit]
Description=Reconnect primary Wi-Fi if dropped
After=NetworkManager.service

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'nmcli -t -f DEVICE,STATE dev | grep -q "^wlan0:connected$" && exit 0; nmcli radio wifi on; sleep 2; nmcli connection up "$PRIMARY_WIFI_SSID"'
EOF
  sudo tee /etc/systemd/system/wifi-watchdog.timer >/dev/null <<'EOF'
[Unit]
Description=Periodic Wi-Fi reconnect watchdog

[Timer]
OnBootSec=90s
OnUnitActiveSec=2min
Unit=wifi-watchdog.service

[Install]
WantedBy=timers.target
EOF
  sudo systemctl enable --now wifi-watchdog.timer
fi

ETH_CONN="${ETH_CONNECTION_NAME:-Wired connection 1}"
if [ -n "${ETH_IPV4_CIDR:-}" ] && nmcli -t -f NAME connection show | grep -Fxq "$ETH_CONN"; then
  NEVER_DEF="no"
  [ "${ETH_NEVER_DEFAULT:-true}" = "true" ] && NEVER_DEF="yes"
  sudo nmcli connection modify "$ETH_CONN" \
    ipv4.method manual \
    ipv4.addresses "$ETH_IPV4_CIDR" \
    ipv4.gateway "${ETH_GATEWAY:-}" \
    ipv4.dns "${ETH_DNS:-}" \
    ipv4.ignore-auto-dns yes \
    ipv4.never-default "$NEVER_DEF" \
    ipv4.dns-priority 500 \
    connection.autoconnect yes
fi

echo "net.ipv4.ip_forward = 0" | sudo tee /etc/sysctl.d/99-no-forward.conf >/dev/null
sudo sysctl -w net.ipv4.ip_forward=0 >/dev/null

echo "[6/6] Enabling dashboard services (and Ollama thermal quota if installed)..."
if systemctl list-unit-files | grep -q "^ollama\.service"; then
  sudo mkdir -p /etc/systemd/system/ollama.service.d
  sudo tee /etc/systemd/system/ollama.service.d/thermal.conf >/dev/null <<EOF
[Service]
Nice=15
CPUQuota=${OLLAMA_CPU_QUOTA:-160%}
Environment="OLLAMA_NUM_PARALLEL=1"
Environment="OLLAMA_MAX_LOADED_MODELS=1"
Environment="OLLAMA_KEEP_ALIVE=45s"
EOF
  if [ "${LLM_ENABLED:-true}" = "true" ]; then
    sudo systemctl enable --now ollama.service
  fi
fi

sudo systemctl daemon-reload
sudo systemctl enable --now weather-adapter.service news-scraper.service dashboard.service

echo "Setup complete! Visit https://$(hostname).local/admin (default login: ${ADMIN_DEFAULT_USER:-admin} / ${ADMIN_DEFAULT_PASSWORD:-ChangeMe123!})"
