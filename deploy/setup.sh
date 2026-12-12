#!/usr/bin/env bash
# Install the TDS agent on an Ubuntu/Debian VM as a systemd service.
# Run from the copied project folder:   sudo bash deploy/setup.sh
set -euo pipefail

APP=/opt/tds-agent
SANDBOX=/opt/tds-sandbox
AGENT_USER=tdsagent      # runs the service, owns the Telegram session
RUNNER_USER=tdsrunner    # runs the code the LLM writes; cannot read the session or .env
SRC="$(cd "$(dirname "$0")/.." && pwd)"

[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }

# Packages: Ubuntu/Debian (apt) or Oracle Linux/RHEL (dnf).
if command -v apt-get >/dev/null; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get install -y python3 python3-venv python3-pip git curl jq sqlite3 build-essential rsync
  PY=python3
elif command -v dnf >/dev/null; then
  dnf install -y python3.11 python3.11-pip git curl jq sqlite gcc rsync tar
  PY=python3.11
else
  echo "Unsupported OS: need apt or dnf"; exit 1
fi
$PY -c 'import sys; assert sys.version_info >= (3, 10), sys.version' \
  || { echo "Python 3.10+ needed; got $($PY -V)"; exit 1; }

# Micro instances have 1 GB RAM: add 2 GB swap so pip installs and pandas don't get killed.
if [ "$(swapon --show --noheadings | wc -l)" = 0 ]; then
  fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048
  chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

id -u "$AGENT_USER"  >/dev/null 2>&1 || useradd --system --create-home --shell /bin/bash "$AGENT_USER"
id -u "$RUNNER_USER" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$RUNNER_USER"
# Shared group so the agent can read what the code writes and vice versa (workspace only).
usermod -aG "$RUNNER_USER" "$AGENT_USER"

# App code + venv
mkdir -p "$APP"
rsync -a --delete --exclude .env --exclude data --exclude workspace --exclude .venv "$SRC"/ "$APP"/
$PY -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install -q --upgrade pip
"$APP/.venv/bin/pip" install -q --no-cache-dir -r "$APP/requirements.txt"
mkdir -p "$APP/data"
chown -R root:root "$APP"
chown -R "$AGENT_USER:$AGENT_USER" "$APP/data"
chmod 700 "$APP/data"

# Sandbox: its own venv and a shared workspace
mkdir -p "$SANDBOX/workspace"
[ -x "$SANDBOX/venv/bin/python" ] || $PY -m venv "$SANDBOX/venv"
"$SANDBOX/venv/bin/pip" install -q --upgrade pip
"$SANDBOX/venv/bin/pip" install -q --no-cache-dir pandas numpy requests httpx beautifulsoup4 lxml openpyxl scipy \
    matplotlib pillow duckdb python-dateutil pyyaml tabulate playwright opencv-python-headless
chown -R "$RUNNER_USER:$RUNNER_USER" "$SANDBOX"
chmod 2775 "$SANDBOX/workspace"

# Headless Chromium for Playwright, shared by the agent (GA6 chart) and the sandbox (any public page).
export PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
mkdir -p "$PLAYWRIGHT_BROWSERS_PATH"
if command -v apt-get >/dev/null; then
  "$APP/.venv/bin/python" -m playwright install-deps chromium
else
  dnf install -y nss atk at-spi2-atk cups-libs libdrm libXcomposite libXdamage libXrandr mesa-libgbm pango \
      alsa-lib libxkbcommon libXext libXfixes || echo "WARN: some Chromium libraries are missing; check selftest"
fi
"$APP/.venv/bin/python" -m playwright install chromium
# The sandbox's playwright may be a different version: let it fetch its own build into the same folder.
"$SANDBOX/venv/bin/python" -m playwright install chromium
chmod -R a+rX "$PLAYWRIGHT_BROWSERS_PATH"

# Let the agent run commands as the sandbox user, nothing else.
echo "$AGENT_USER ALL=($RUNNER_USER) NOPASSWD: ALL" > /etc/sudoers.d/tds-agent
chmod 440 /etc/sudoers.d/tds-agent
visudo -cf /etc/sudoers.d/tds-agent

# .env
if [ ! -f "$APP/.env" ]; then
  cp "$APP/.env.example" "$APP/.env"
else
  # Add settings introduced since the .env was made (existing values are kept).
  grep -E '^[A-Z0-9_]+=' "$APP/.env.example" | while IFS= read -r line; do
    grep -q "^${line%%=*}=" "$APP/.env" || { echo "$line" >> "$APP/.env"; echo "  .env: added ${line%%=*}"; }
  done
fi
sed -i "s|^DATA_DIR=.*|DATA_DIR=$APP/data|; s|^WORKSPACE_DIR=.*|WORKSPACE_DIR=$SANDBOX/workspace|; \
        s|^SANDBOX_USER=.*|SANDBOX_USER=$RUNNER_USER|; s|^SANDBOX_PYTHON=.*|SANDBOX_PYTHON=$SANDBOX/venv/bin/python|" "$APP/.env"
chown "root:$AGENT_USER" "$APP/.env"
chmod 640 "$APP/.env"

install -m 644 "$APP/deploy/tds-agent.service" /etc/systemd/system/tds-agent.service
systemctl daemon-reload
systemctl enable tds-agent >/dev/null

cat <<EOF

Installed. Next steps (see README):
  1. sudo nano $APP/.env                      # fill TG_API_ID, TG_API_HASH, LLM_API_KEY
  2. cd $APP && sudo -u $AGENT_USER .venv/bin/python -m agent.login
  3. sudo -u $AGENT_USER .venv/bin/python -m agent.list_chats     # then set TG_GROUP in .env
  4. sudo -u $AGENT_USER .venv/bin/python -m agent.selftest
  5. sudo systemctl start tds-agent && journalctl -u tds-agent -f
EOF
