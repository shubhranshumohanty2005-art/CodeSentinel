#!/usr/bin/env sh
# Configure Git to use the repository-tracked .githooks/ directory.

set -eu

REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null || true)
if [ -z "$REPO_ROOT" ]; then
  printf 'ERROR: Must be run inside a Git repository.\n' >&2
  exit 1
fi

cd "$REPO_ROOT"

if [ ! -f ".githooks/pre-commit" ]; then
  printf 'ERROR: .githooks/pre-commit not found in %s.\n' "$REPO_ROOT" >&2
  exit 1
fi

chmod +x .githooks/pre-commit 2>/dev/null || true
git config core.hooksPath .githooks

printf 'Configured git core.hooksPath -> .githooks\n'
if command -v gitleaks >/dev/null 2>&1; then
  printf 'Secret scanner: gitleaks detected (%s)\n' "$(command -v gitleaks)"
else
  printf 'Secret scanner: gitleaks not found on PATH; built-in Python/sh fallback active.\n'
  printf 'Optional: install gitleaks (https://github.com/gitleaks/gitleaks) for full rule parity.\n'
fi
