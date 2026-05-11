#!/usr/bin/env bash
# One-shot setup for running the benchmark from inside WSL Ubuntu 24.04.
# Run with:  bash scripts/setup_wsl.sh
# Will sudo several times; you'll be prompted for your password.

set -euo pipefail

PROJECT_DIR="/mnt/c/Users/Zhifei Dou/Desktop/NL2RepoBench_SynergySpec"
SYNERGYSPEC_DIR="/mnt/c/Users/Zhifei Dou/Desktop/SynergySpec"

echo "==> 1/6 apt update + base packages"
sudo apt-get update -y
sudo apt-get install -y docker.io python3 python3-pip python3-venv curl ca-certificates

echo "==> 2/6 add user to docker group (takes effect after re-login or 'newgrp docker')"
sudo usermod -aG docker "$USER"

echo "==> 3/6 start docker daemon"
# WSL Ubuntu 24.04 enables systemd by default; fall back to service if not
if command -v systemctl >/dev/null && systemctl is-system-running --quiet 2>/dev/null; then
  sudo systemctl enable --now docker
else
  sudo service docker start
fi
sleep 2
sudo docker version | head -10

echo "==> 4/6 install Node.js LTS via NodeSource (needed for synergyspec + claude CLI)"
if ! command -v node >/dev/null; then
  curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
  sudo apt-get install -y nodejs
fi
node --version
npm --version

echo "==> 5/6 install Claude Code CLI globally"
if ! command -v claude >/dev/null; then
  sudo npm install -g @anthropic-ai/claude-code
fi
claude --version || true

echo "==> 6/6 Python venv + project deps"
cd "$PROJECT_DIR"
if [ ! -d .venv ]; then
  python3 -m venv .venv
fi
# shellcheck disable=SC1091
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

echo
echo "Done. To activate the venv in a new WSL shell:"
echo "  cd \"$PROJECT_DIR\""
echo "  source .venv/bin/activate"
echo
echo "Sanity checks (run after re-opening WSL so the docker group takes effect):"
echo "  docker ps"
echo "  claude --version"
echo "  node \"$SYNERGYSPEC_DIR/bin/synergyspec.js\" --version"
echo "  python --version"
echo
echo "Next: log in to claude (one-time, opens browser):  claude   then /login"
echo "      log in to anthropic via env var instead:     export ANTHROPIC_API_KEY=sk-ant-..."
