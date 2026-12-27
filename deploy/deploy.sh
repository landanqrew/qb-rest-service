#!/usr/bin/env bash
# Build and deploy qb-service to Cloud Run.
#
# qb-service is the IAM-locked DATA API only (issue #52): it serves /v1/* and
# /readyz with QBSVC_ENABLE_ADMIN_ROUTES=false, so the browser OAuth admin
# surface (/admin/oauth/*) is NOT hosted here. OAuth bootstrap runs on the
# separate public qb-admin service — see deploy/qb-admin.deploy.sh and
# deploy/qb-admin-setup.md. Both services share the same image and token
# Secret Manager secret.
#
# Idempotent: re-running deploys a new revision. Routes 100% of traffic to the
# new revision once /healthz passes the startup probe.
#
# Required env vars (export before running, pass on the command line, or set
# ENV_FILE=.env.production / ENV_FILE=.env.sandbox so this script loads them):
#   GCP_PROJECT       GCP project ID hosting Cloud Run + Secret Manager
#   REALM_ID          Intuit realm (company) ID
#   SECRET_CLIENT_ID  Secret Manager secret containing Intuit OAuth client ID
#   SECRET_CLIENT_SECRET
#                     Secret Manager secret containing Intuit OAuth client secret
#   SECRET_TOKENS     Secret Manager secret containing rotated token JSON
#
# Optional:
#   REGION            Cloud Run region (default: us-central1)
#   SERVICE           Cloud Run service name (default: qb-service)
#   AR_REPO           Artifact Registry repo name (default: qb-service)
#   IMAGE_NAME        Artifact Registry image name (default: qb-service)
#   RUNTIME_SA        Runtime service account email (default:
#                       qb-service-runtime@${GCP_PROJECT}.iam.gserviceaccount.com)
#   INTUIT_ENV        "production" or "sandbox" (default: production). Sandbox
#                       points the QBO client at sandbox-quickbooks.api.intuit.com
#                       and must pair with the app's Development keys + a
#                       sandbox realm ID.
#
# Prerequisites (see deploy/iam-setup.md):
#   - Artifact Registry repo ${AR_REPO} exists in ${REGION}
#   - Runtime service account exists and has
#       roles/secretmanager.secretAccessor on ${SECRET_CLIENT_ID},
#       ${SECRET_CLIENT_SECRET}, and ${SECRET_TOKENS}
#   - ...and roles/secretmanager.secretVersionAdder + secretVersionManager on
#       ${SECRET_TOKENS} only (save new token versions, destroy old ones)
#   - Secrets ${SECRET_CLIENT_ID} and ${SECRET_CLIENT_SECRET} already populated
#   - Secret ${SECRET_TOKENS} exists (can be empty; bootstrapped via the qb-admin
#     service's /admin/oauth/start, not this IAM-locked data service)

set -euo pipefail

if [[ -n "${ENV_FILE:-}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
fi

GCP_PROJECT="${GCP_PROJECT:?GCP_PROJECT is required}"
REALM_ID="${REALM_ID:?REALM_ID is required}"
REGION="${REGION:-us-central1}"
INTUIT_ENV="${INTUIT_ENV:-production}"

# Fail before the build/deploy cycle on a bad value — Settings would reject
# it at container start (pattern ^(production|sandbox)$) after minutes of
# waiting on Cloud Build.
if [[ ! "${INTUIT_ENV}" =~ ^(production|sandbox)$ ]]; then
  echo "ERROR: INTUIT_ENV must be 'production' or 'sandbox', got: ${INTUIT_ENV}" >&2
  exit 1
fi

# Sandbox deploys to its own service so a sandbox rollout never overwrites the
# production revision. An explicit SERVICE always overrides this default.
if [[ "${INTUIT_ENV}" == "sandbox" ]]; then
  SERVICE="${SERVICE:-qb-service-sandbox}"
else
  SERVICE="${SERVICE:-qb-service}"
fi
AR_REPO="${AR_REPO:-qb-service}"
IMAGE_NAME="${IMAGE_NAME:-qb-service}"
RUNTIME_SA="${RUNTIME_SA:-qb-service-runtime@${GCP_PROJECT}.iam.gserviceaccount.com}"
SECRET_CLIENT_ID="${SECRET_CLIENT_ID:?SECRET_CLIENT_ID is required}"
SECRET_CLIENT_SECRET="${SECRET_CLIENT_SECRET:?SECRET_CLIENT_SECRET is required}"
SECRET_TOKENS="${SECRET_TOKENS:?SECRET_TOKENS is required}"

GIT_SHA="$(git rev-parse --short HEAD)"
IMAGE="${REGION}-docker.pkg.dev/${GCP_PROJECT}/${AR_REPO}/${IMAGE_NAME}:${GIT_SHA}"

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> Building image ${IMAGE}"
# cloudbuild.yaml forces BuildKit — the default --tag path uses the legacy
# Docker builder, which can't parse this Dockerfile (ARG in COPY --from,
# RUN --mount caches).
gcloud builds submit "${REPO_ROOT}" \
  --project="${GCP_PROJECT}" \
  --config="${REPO_ROOT}/cloudbuild.yaml" \
  --substitutions="_IMAGE=${IMAGE}"

DEPLOY_ARGS=(
  "${SERVICE}"
  --project="${GCP_PROJECT}"
  --region="${REGION}"
  --image="${IMAGE}"
  --platform=managed
  --no-allow-unauthenticated
  --service-account="${RUNTIME_SA}"
  --min-instances=0
  --concurrency=80
  --cpu=1
  --memory=512Mi
  --timeout=60
  --port=8080
  --execution-environment=gen2
  # Data API only: QBSVC_ENABLE_ADMIN_ROUTES=false keeps /admin/oauth/* off this
  # IAM-locked service (issue #52). No QBSVC_ADMIN_ALLOWLIST or
  # QBSVC_OAUTH_REDIRECT_URI here — those are admin-surface concerns owned by
  # qb-admin. `^|^` sets `|` as the delimiter so values can contain commas.
  "--set-env-vars=^|^QBSVC_ENABLE_ADMIN_ROUTES=false|QBSVC_TOKEN_BACKEND=secret_manager|QBSVC_GCP_PROJECT=${GCP_PROJECT}|QBSVC_REALM_ID=${REALM_ID}|QBSVC_SECRET_NAME_TOKENS=${SECRET_TOKENS}|QBSVC_INTUIT_ENVIRONMENT=${INTUIT_ENV}"
  --set-secrets="QBSVC_INTUIT_CLIENT_ID=${SECRET_CLIENT_ID}:latest,QBSVC_INTUIT_CLIENT_SECRET=${SECRET_CLIENT_SECRET}:latest"
)

echo "==> Deploying ${SERVICE} (IAM-locked data API; admin OAuth routes OFF)"
gcloud run deploy "${DEPLOY_ARGS[@]}"

URL="$(gcloud run services describe "${SERVICE}" \
  --project="${GCP_PROJECT}" --region="${REGION}" \
  --format='value(status.url)')"

echo
echo "Deployed: ${URL}"
echo "Next steps:"
# /readyz, not /healthz: Google's frontend intercepts the literal /healthz
# path on run.app domains (404 before the container sees it).
echo "  1. Verify: curl -H \"Authorization: Bearer \$(gcloud auth print-identity-token)\" ${URL}/readyz"
echo "     (503 NOT_AUTHENTICATED is expected until QuickBooks is connected.)"
echo "  2. Connect QuickBooks via the qb-admin service — this data service does"
echo "     NOT host the browser OAuth flow. Deploy it with deploy/qb-admin.deploy.sh"
echo "     and follow deploy/qb-admin-setup.md. Both services share ${SECRET_TOKENS},"
echo "     so a connect done on qb-admin is immediately visible here."
echo "  3. Point consuming app at both URLs:"
echo "       QB_SERVICE_URL=${URL}"
echo "       QB_OAUTH_START_URL=<qb-admin-url>/admin/oauth/start"
