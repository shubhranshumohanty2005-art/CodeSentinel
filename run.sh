#!/usr/bin/env bash
set -euo pipefail

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  cat <<'EOF'
Usage: ./run.sh [docker compose up options...]

Starts CodeSentinel (frontend + backend + redis) using Docker Compose.
Examples:
  ./run.sh        # Build and start in foreground
  ./run.sh -d     # Build and start in detached mode
EOF
  exit 0
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

if ! command -v docker >/dev/null 2>&1; then
  echo "Error: Docker CLI not found. Install Docker Desktop or Docker Engine first." >&2
  exit 1
fi

if ! docker compose version >/dev/null 2>&1; then
  echo "Error: Docker Compose v2 ('docker compose') is required." >&2
  exit 1
fi

echo "============================================================"
echo "  CodeSentinel - Starting all services..."
echo "============================================================"

if [ ! -f .env ]; then
  echo "Warning: .env not found. Copy .env.example to .env and configure your keys." >&2
fi

if [ ! -f backend/firebase-service-account.json ]; then
  echo "Warning: backend/firebase-service-account.json not found." >&2
  echo "         Firebase Auth/Firestore features require a service account JSON." >&2
fi

echo "Starting Docker Compose (frontend + backend + redis)..."
echo "  Frontend:    http://localhost:5173"
echo "  Backend API: http://localhost:8000/api"
echo ""

exec docker compose up --build "$@"
