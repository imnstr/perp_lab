#!/usr/bin/env bash
# One-shot installer для чистого Ubuntu/Debian VPS.
# Usage на VPS:
#   curl -fsSL https://raw.githubusercontent.com/YOUR_REPO/perp_lab/main/deploy/install.sh | bash
# или:
#   git clone YOUR_REPO ~/perp_lab && cd ~/perp_lab && bash deploy/install.sh

set -e

echo "[INSTALL] perp_lab deploy script"

# Проверяем docker
if ! command -v docker &> /dev/null; then
    echo "[INSTALL] installing Docker..."
    curl -fsSL https://get.docker.com | sudo sh
    sudo usermod -aG docker "$USER"
    echo "[INSTALL] Docker installed. Logout+login once to apply group changes."
fi

if ! docker compose version &> /dev/null; then
    echo "[INSTALL] installing docker-compose plugin..."
    sudo apt-get update
    sudo apt-get install -y docker-compose-plugin
fi

# Путь к проекту — текущая директория если запущен из git clone
PROJECT_DIR="${PROJECT_DIR:-$(pwd)}"
cd "$PROJECT_DIR"

# .env
if [[ ! -f .env ]]; then
    cp .env.example .env
    echo "[INSTALL] Created .env from .env.example. Edit it to set Telegram tokens if needed."
fi

# Директории для volumes
mkdir -p logs research/data/ticks backups config_history backtest_results

# Build + run
echo "[INSTALL] building image..."
docker compose build

echo "[INSTALL] starting services..."
docker compose up -d

sleep 5

echo ""
echo "===== STATUS ====="
docker compose ps
echo ""
echo "===== LOGS (last 10 lines) ====="
docker compose logs --tail=10
echo ""
echo "===== DONE ====="
echo "Web UI: http://$(hostname -I | awk '{print $1}'):8787"
echo ""
echo "Useful commands:"
echo "  docker compose logs -f trader       # live trader logs"
echo "  docker compose logs -f collector    # live collector logs"
echo "  docker compose restart trader       # restart just trader"
echo "  docker compose down                 # stop everything"
echo "  docker compose up -d                # start everything"
