#!/usr/bin/env bash
# Full local & pre-release verification suite for CodeSentinel.
# Runs independent checks in parallel, then builds and verifies the Docker
# Compose stack with backend tests and all 7 mocked Playwright E2E scripts.
#
# Usage:
#   bash scripts/verify-all.sh

set -euo pipefail

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  echo "Usage: bash scripts/verify-all.sh"
  exit 0
elif [ "$#" -gt 0 ]; then
  echo "Unknown option: $1" >&2
  exit 1
fi

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

if [ -z "${PYTHON:-}" ]; then
  if command -v python >/dev/null 2>&1 && python -c "import sys; sys.exit(0 if sys.version_info[0] == 3 else 1)" 2>/dev/null; then
    PYTHON="python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON="python3"
  else
    echo "Error: Python 3 is required on PATH." >&2
    exit 1
  fi
fi

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/codesentinel-verify.XXXXXX")"
SUITE_START="$(date +%s)"
DOCKER_STARTED=false
OVERALL_STATUS=0

STEP_IDS=()
STEP_LABELS=()
PARALLEL_PIDS=()
PARALLEL_IDS=()
PARALLEL_LABELS=()

print_summary() {
  local suite_end total_dur id label rc dur status_text
  local passed=0 failed=0 total="${#STEP_IDS[@]}"

  suite_end="$(date +%s)"
  total_dur="$((suite_end - SUITE_START))"

  echo ""
  echo "========================================================================"
  echo "CodeSentinel Verification Summary"
  echo "========================================================================"
  printf '%-36s %-8s %-10s %s\n' "Step" "Status" "Duration" "Exit"
  echo "------------------------------------------------------------------------"

  for i in "${!STEP_IDS[@]}"; do
    id="${STEP_IDS[$i]}"
    label="${STEP_LABELS[$i]}"
    rc="$(cat "${TMP_DIR}/${id}.rc" 2>/dev/null || echo "-")"
    dur="$(cat "${TMP_DIR}/${id}.time" 2>/dev/null || echo "-")"
    if [ "$rc" = "0" ]; then
      status_text="PASS"
      passed=$((passed + 1))
    elif [ "$rc" = "-" ]; then
      status_text="ABORT"
      failed=$((failed + 1))
    else
      status_text="FAIL"
      failed=$((failed + 1))
    fi
    if [ "$dur" != "-" ]; then
      dur="${dur}s"
    fi
    printf '%-36s %-8s %-10s %s\n' "$label" "$status_text" "$dur" "$rc"
  done

  echo "------------------------------------------------------------------------"
  if [ "$OVERALL_STATUS" -eq 0 ] && [ "$failed" -eq 0 ]; then
    echo "Overall: PASS (${passed}/${total} steps passed in ${total_dur}s)"
  else
    echo "Overall: FAIL (${passed}/${total} steps passed, ${failed} failed in ${total_dur}s)"
  fi
  echo "========================================================================"
}

cleanup() {
  local exit_code=$?
  trap - EXIT INT TERM

  if [ "$OVERALL_STATUS" -eq 0 ] && [ "$exit_code" -ne 0 ]; then
    OVERALL_STATUS="$exit_code"
  fi

  if [ "$DOCKER_STARTED" = true ]; then
    echo ""
    echo ">>> Cleaning up Docker Compose stack..."
    docker compose down --remove-orphans || true
    DOCKER_STARTED=false
  fi

  print_summary

  if [ -d "$TMP_DIR" ]; then
    rm -rf "$TMP_DIR"
  fi
  exit "$OVERALL_STATUS"
}
trap cleanup EXIT INT TERM

start_parallel_step() {
  local id="$1"
  local label="$2"
  shift 2

  STEP_IDS+=("$id")
  STEP_LABELS+=("$label")

  (
    local t0 t1 rc
    t0="$(date +%s)"
    set +e
    "$@" >"${TMP_DIR}/${id}.log" 2>&1
    rc=$?
    set -e
    t1="$(date +%s)"
    printf '%s\n' "$rc" >"${TMP_DIR}/${id}.rc"
    printf '%s\n' "$((t1 - t0))" >"${TMP_DIR}/${id}.time"
    exit "$rc"
  ) &

  PARALLEL_PIDS+=("$!")
  PARALLEL_IDS+=("$id")
  PARALLEL_LABELS+=("$label")
}

wait_parallel_wave() {
  local failed=0
  local i pid id label rc dur

  for i in "${!PARALLEL_PIDS[@]}"; do
    pid="${PARALLEL_PIDS[$i]}"
    id="${PARALLEL_IDS[$i]}"
    label="${PARALLEL_LABELS[$i]}"
    rc=0
    if ! wait "$pid"; then
      rc=$?
    fi
    if [ -f "${TMP_DIR}/${id}.rc" ]; then
      rc="$(cat "${TMP_DIR}/${id}.rc")"
    fi
    dur="0"
    if [ -f "${TMP_DIR}/${id}.time" ]; then
      dur="$(cat "${TMP_DIR}/${id}.time")"
    fi

    if [ "$rc" -eq 0 ]; then
      printf '[PASS] %-36s (%ss)\n' "$label" "$dur"
    else
      printf '[FAIL] %-36s (exit %s, %ss)\n' "$label" "$rc" "$dur" >&2
      failed=1
    fi
  done

  if [ "$failed" -ne 0 ]; then
    echo "" >&2
    echo "=== Failed Parallel Check Logs ===" >&2
    for i in "${!PARALLEL_IDS[@]}"; do
      id="${PARALLEL_IDS[$i]}"
      label="${PARALLEL_LABELS[$i]}"
      rc="$(cat "${TMP_DIR}/${id}.rc" 2>/dev/null || echo 1)"
      if [ "$rc" -ne 0 ]; then
        echo "" >&2
        echo "--- ${label} (exit ${rc}) ---" >&2
        cat "${TMP_DIR}/${id}.log" >&2 || true
      fi
    done
    OVERALL_STATUS=1
    exit 1
  fi
}

run_seq_step() {
  local id="$1"
  local label="$2"
  shift 2

  STEP_IDS+=("$id")
  STEP_LABELS+=("$label")
  printf '\n>>> [%s] Starting...\n' "$label"

  local t0 t1 rc
  t0="$(date +%s)"
  set +e
  "$@" 2>&1 | tee "${TMP_DIR}/${id}.log"
  rc="${PIPESTATUS[0]}"
  set -e
  t1="$(date +%s)"

  printf '%s\n' "$rc" >"${TMP_DIR}/${id}.rc"
  printf '%s\n' "$((t1 - t0))" >"${TMP_DIR}/${id}.time"

  if [ "$rc" -ne 0 ]; then
    printf '[FAIL] %s (exit %s, %ss)\n' "$label" "$rc" "$((t1 - t0))" >&2
    OVERALL_STATUS="$rc"
    exit "$rc"
  fi
  printf '[PASS] %s (%ss)\n' "$label" "$((t1 - t0))"
}

wait_for_url() {
  local url="$1"
  local max_wait="${2:-45}"
  local elapsed=0
  while [ "$elapsed" -lt "$max_wait" ]; do
    if "$PYTHON" -c "import sys, urllib.request; opener = urllib.request.build_opener(urllib.request.ProxyHandler({})); opener.open(sys.argv[1], timeout=2)" "$url" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
    elapsed=$((elapsed + 1))
  done
  echo "Timed out after ${max_wait}s waiting for ${url}" >&2
  return 1
}

cmd_ruff() {
  "$PYTHON" -m ruff check backend
}

cmd_backend_tests() {
  "$PYTHON" backend/manage.py check && "$PYTHON" backend/manage.py test apps
}

cmd_frontend_lint() {
  npm --prefix frontend run lint
}

cmd_frontend_unit() {
  node --test frontend/src/utils/*.test.mjs
}

cmd_frontend_build() {
  npm --prefix frontend run build
}

cmd_firebase_rules() {
  env -u HTTP_PROXY -u HTTPS_PROXY -u http_proxy -u https_proxy NO_PROXY="127.0.0.1,localhost" \
    npx --yes firebase-tools emulators:exec --only firestore,database --project demo-codesentinel \
    "node --test --test-force-exit --test-timeout=20000 infra/rules.test.mjs"
}

cmd_npm_audit_frontend() {
  npm --prefix frontend audit --omit=dev
}

cmd_npm_audit_infra() {
  npm --prefix infra audit
}

cmd_pip_audit() {
  if command -v pip-audit >/dev/null 2>&1; then
    pip-audit -r backend/requirements.txt
  elif "$PYTHON" -m pip_audit --version >/dev/null 2>&1; then
    "$PYTHON" -m pip_audit -r backend/requirements.txt
  else
    echo "pip-audit not found on host PATH; falling back to Docker python:3.12-slim..."
    docker run --rm -i python:3.12-slim \
      sh -c 'cat > /tmp/requirements.txt && pip install --no-cache-dir -q pip-audit && pip-audit -r /tmp/requirements.txt' \
      < backend/requirements.txt
  fi
}

cmd_docker_up() {
  DOCKER_STARTED=true
  docker compose up -d
  wait_for_url "http://localhost:8000/api/health" 60
  wait_for_url "http://localhost:5173" 45
}

cmd_docker_backend_tests() {
  docker compose exec -T backend python manage.py check \
    && docker compose exec -T backend python manage.py test apps
}

echo "=== CodeSentinel Full Verification Suite ==="

if [ ! -d frontend/node_modules ]; then
  echo ">>> Installing frontend dependencies (frontend/node_modules missing)..."
  npm --prefix frontend ci
fi

if [ ! -d infra/node_modules ]; then
  echo ">>> Installing infra rules test dependencies (infra/node_modules missing)..."
  npm --prefix infra ci
fi

echo ""
echo ">>> Phase 1: Running independent checks in parallel..."
start_parallel_step "ruff" "Backend lint (ruff)" cmd_ruff
start_parallel_step "backend-tests" "Backend check & tests" cmd_backend_tests
start_parallel_step "frontend-lint" "Frontend lint (eslint)" cmd_frontend_lint
start_parallel_step "frontend-unit" "Frontend unit tests" cmd_frontend_unit
start_parallel_step "frontend-build" "Frontend build (vite)" cmd_frontend_build
start_parallel_step "firebase-rules" "Firebase rules emulator" cmd_firebase_rules
start_parallel_step "npm-audit-frontend" "npm audit (frontend prod)" cmd_npm_audit_frontend
start_parallel_step "npm-audit-infra" "npm audit (infra)" cmd_npm_audit_infra
start_parallel_step "pip-audit" "pip-audit (backend)" cmd_pip_audit

wait_parallel_wave

echo ""
echo ">>> Phase 2: Docker Compose rebuild, backend container tests & Playwright E2E..."
run_seq_step "docker-build" "Docker Compose build" docker compose build
run_seq_step "docker-up" "Docker Compose up & health wait" cmd_docker_up
run_seq_step "docker-backend" "Docker backend check & tests" cmd_docker_backend_tests

E2E_SCRIPTS=(
  "e2e-consent.mjs"
  "e2e-failures.mjs"
  "e2e-5ai-mock.mjs"
  "e2e-security-scan.mjs"
  "e2e-dep-health.mjs"
  "e2e-coverage-gap.mjs"
  "e2e-breaking-change.mjs"
)

for script in "${E2E_SCRIPTS[@]}"; do
  run_seq_step "${script%.mjs}" "Playwright ${script}" \
    node "scripts/${script}" --url "http://localhost:5173"
done
