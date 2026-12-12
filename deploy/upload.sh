#!/usr/bin/env bash
# Copy the agent to your VM and run the installer there (macOS / Linux).
#   ./deploy/upload.sh VM_IP [SSH_KEY] [SSH_USER]
#   ./deploy/upload.sh 1.2.3.4 ~/.ssh/my_vm_key            # Ubuntu (user "ubuntu")
#   ./deploy/upload.sh 1.2.3.4 ~/.ssh/my_vm_key opc        # Oracle Linux
# Re-run it any time to push code updates (keeps .env, the Telegram session and state on the VM).
set -euo pipefail

IP="${1:?usage: deploy/upload.sh VM_IP [SSH_KEY] [SSH_USER]}"
KEY="${2:-$HOME/.ssh/id_rsa}"
USER_="${3:-ubuntu}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TGZ="$(mktemp -t tds-agent.XXXXXX).tgz"

# Never ship secrets or local state.
tar --exclude=.venv --exclude=./data --exclude=./workspace --exclude=.env --exclude=__pycache__ \
    --exclude='*.session' --exclude='*.session-journal' --exclude=.git -czf "$TGZ" -C "$ROOT" .
echo "Bundle: $TGZ ($(du -k "$TGZ" | cut -f1) KB)"

scp -i "$KEY" "$TGZ" "$USER_@$IP:~/tds-agent.tgz"
ssh -i "$KEY" -t "$USER_@$IP" \
  "rm -rf ~/tds-agent && mkdir -p ~/tds-agent && tar xzf ~/tds-agent.tgz -C ~/tds-agent && sudo bash ~/tds-agent/deploy/setup.sh"
rm -f "$TGZ"
