#!/usr/bin/env bash
# Idempotent Google Cloud Run + Workload Identity Federation + Secret Manager setup
# for CodeSentinel (run in Google Cloud Shell: https://shell.cloud.google.com).
#
# Usage:
#   bash scripts/gcp-setup.sh
#   bash scripts/gcp-setup.sh --dry-run

set -euo pipefail

DRY_RUN=false
for arg in "$@"; do
  case "$arg" in
    --dry-run|-n)
      DRY_RUN=true
      ;;
    --help|-h)
      echo "Usage: bash scripts/gcp-setup.sh [--dry-run]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

GITHUB_REPO="shubhranshumohanty2005-art/CodeSentinel"
REGION="asia-south1"
AR_REPO="codesentinel"
SA_NAME="github-deployer"
POOL_NAME="github-pool"
PROVIDER_NAME="github-provider"

run_cmd() {
  if [ "$DRY_RUN" = true ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

echo "=== CodeSentinel GCP Setup (region=$REGION, repo=$GITHUB_REPO, dry_run=$DRY_RUN) ==="

DEFAULT_PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
read -r -p "GCP Project ID [${DEFAULT_PROJECT}]: " GCP_PROJECT_ID
GCP_PROJECT_ID="${GCP_PROJECT_ID:-$DEFAULT_PROJECT}"
if [ -z "$GCP_PROJECT_ID" ]; then
  echo "Error: GCP_PROJECT_ID is required." >&2
  exit 1
fi

read -r -p "Firebase Project ID [${GCP_PROJECT_ID}]: " FIREBASE_PROJECT_ID
FIREBASE_PROJECT_ID="${FIREBASE_PROJECT_ID:-$GCP_PROJECT_ID}"

DEFAULT_RTDB="https://${FIREBASE_PROJECT_ID}-default-rtdb.firebaseio.com"
read -r -p "Firebase RTDB URL [${DEFAULT_RTDB}]: " FIREBASE_RTDB_URL
FIREBASE_RTDB_URL="${FIREBASE_RTDB_URL:-$DEFAULT_RTDB}"

run_cmd gcloud config set project "$GCP_PROJECT_ID" >/dev/null

if [ "$DRY_RUN" = true ]; then
  PROJECT_NUMBER="PROJECT_NUMBER"
else
  PROJECT_NUMBER="$(gcloud projects describe "$GCP_PROJECT_ID" --format='value(projectNumber)')"
fi

SA_EMAIL="${SA_NAME}@${GCP_PROJECT_ID}.iam.gserviceaccount.com"
COMPUTE_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

echo ""
echo "1) Enabling required Google Cloud APIs..."
run_cmd gcloud services enable \
  run.googleapis.com \
  artifactregistry.googleapis.com \
  secretmanager.googleapis.com \
  iam.googleapis.com \
  iamcredentials.googleapis.com \
  cloudresourcemanager.googleapis.com \
  sts.googleapis.com

echo ""
echo "2) Ensuring Artifact Registry repository '$AR_REPO' in '$REGION'..."
if [ "$DRY_RUN" = true ] || ! gcloud artifacts repositories describe "$AR_REPO" --location="$REGION" >/dev/null 2>&1; then
  run_cmd gcloud artifacts repositories create "$AR_REPO" \
    --repository-format=docker \
    --location="$REGION" \
    --description="CodeSentinel container images"
else
  echo "   Artifact Registry repo '$AR_REPO' already exists."
fi

echo ""
echo "3) Ensuring deployer service account '$SA_EMAIL' & IAM roles..."
if [ "$DRY_RUN" = true ] || ! gcloud iam service-accounts describe "$SA_EMAIL" >/dev/null 2>&1; then
  run_cmd gcloud iam service-accounts create "$SA_NAME" \
    --display-name="CodeSentinel GitHub Actions Deployer"
else
  echo "   Service account '$SA_EMAIL' already exists."
fi

for role in \
  roles/run.admin \
  roles/artifactregistry.writer \
  roles/secretmanager.secretAccessor \
  roles/iam.serviceAccountUser; do
  run_cmd gcloud projects add-iam-policy-binding "$GCP_PROJECT_ID" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="$role" \
    --condition=None >/dev/null
done

# Grant Cloud Run runtime service account access to Secret Manager secrets
run_cmd gcloud projects add-iam-policy-binding "$GCP_PROJECT_ID" \
  --member="serviceAccount:${COMPUTE_SA}" \
  --role="roles/secretmanager.secretAccessor" \
  --condition=None >/dev/null

echo ""
echo "4) Ensuring Workload Identity Pool & GitHub OIDC Provider..."
if [ "$DRY_RUN" = true ] || ! gcloud iam workload-identity-pools describe "$POOL_NAME" --location="global" >/dev/null 2>&1; then
  run_cmd gcloud iam workload-identity-pools create "$POOL_NAME" \
    --location="global" \
    --display-name="GitHub Actions Pool"
else
  echo "   Workload Identity Pool '$POOL_NAME' already exists."
fi

if [ "$DRY_RUN" = true ] || ! gcloud iam workload-identity-pools providers describe "$PROVIDER_NAME" \
  --location="global" --workload-identity-pool="$POOL_NAME" >/dev/null 2>&1; then
  run_cmd gcloud iam workload-identity-pools providers create-oidc "$PROVIDER_NAME" \
    --location="global" \
    --workload-identity-pool="$POOL_NAME" \
    --display-name="GitHub OIDC Provider" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="google.subject=assertion.sub,attribute.actor=assertion.actor,attribute.repository=assertion.repository,attribute.repository_owner=assertion.repository_owner" \
    --attribute-condition="assertion.repository == '${GITHUB_REPO}'"
else
  echo "   Workload Identity Provider '$PROVIDER_NAME' already exists."
fi

WIF_MEMBER="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_NAME}/attribute.repository/${GITHUB_REPO}"
run_cmd gcloud iam service-accounts add-iam-policy-binding "$SA_EMAIL" \
  --role="roles/iam.workloadIdentityUser" \
  --member="$WIF_MEMBER" >/dev/null

upsert_secret_value() {
  local name="$1"
  local value="$2"
  if [ -z "$value" ]; then
    echo "   Skipped '$name' (blank input)."
    return 0
  fi
  if [ "$DRY_RUN" = true ]; then
    echo "[dry-run] upsert secret '$name'"
    return 0
  fi
  if ! gcloud secrets describe "$name" >/dev/null 2>&1; then
    gcloud secrets create "$name" --replication-policy="automatic" >/dev/null
  fi
  printf '%s' "$value" | gcloud secrets versions add "$name" --data-file=- >/dev/null
  echo "   Stored new version for secret '$name'."
}

upsert_secret_file() {
  local name="$1"
  local filepath="$2"
  if [ -z "$filepath" ]; then
    echo "   Skipped '$name' (blank path)."
    return 0
  fi
  if [ "$DRY_RUN" = true ]; then
    echo "[dry-run] upsert secret '$name' from file '$filepath'"
    return 0
  fi
  if [ ! -f "$filepath" ]; then
    echo "   Warning: file '$filepath' not found; skipping '$name'." >&2
    return 0
  fi
  if ! gcloud secrets describe "$name" >/dev/null 2>&1; then
    gcloud secrets create "$name" --replication-policy="automatic" >/dev/null
  fi
  gcloud secrets versions add "$name" --data-file="$filepath" >/dev/null
  echo "   Stored new version for secret '$name' from file."
}

echo ""
echo "5) Creating/updating Secret Manager secrets (press Enter to skip any already-populated secret):"
for secret_name in \
  DJANGO_SECRET_KEY \
  FIELD_ENCRYPTION_KEY \
  REDIS_URL \
  GITHUB_CLIENT_ID \
  GITHUB_CLIENT_SECRET \
  NVIDIA_API_KEY \
  GEMINI_API_KEY \
  GROQ_API_KEY; do
  read -r -s -p "   Enter $secret_name (hidden): " secret_val
  echo ""
  upsert_secret_value "$secret_name" "$secret_val"
  unset secret_val
done

read -r -p "   Path to Firebase Admin SDK JSON file in Cloud Shell (or Enter to paste hidden JSON): " fb_path
if [ -n "$fb_path" ]; then
  upsert_secret_file "FIREBASE_ADMIN_SDK_JSON" "$fb_path"
else
  read -r -s -p "   Enter single-line FIREBASE_ADMIN_SDK_JSON (hidden, or Enter to skip): " fb_json
  echo ""
  upsert_secret_value "FIREBASE_ADMIN_SDK_JSON" "$fb_json"
  unset fb_json
fi

WIF_PROVIDER="projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_NAME}/providers/${PROVIDER_NAME}"

echo ""
echo "=== Setup Complete ==="
echo "Paste these values into your local .env.deploy file (never commit it), then run .\\scripts\\setup-github-vars.ps1:"
echo ""
echo "GCP_PROJECT_ID=${GCP_PROJECT_ID}"
echo "GCP_WIF_PROVIDER=${WIF_PROVIDER}"
echo "GCP_WIF_SERVICE_ACCOUNT=${SA_EMAIL}"
echo "FIREBASE_PROJECT_ID=${FIREBASE_PROJECT_ID}"
echo "FIREBASE_RTDB_URL=${FIREBASE_RTDB_URL}"
