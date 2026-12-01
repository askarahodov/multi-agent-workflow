#!/usr/bin/env bash
# Isolated live Keycloak acceptance, never a deployment command.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
test "${CI:-}" = true
root="$(cd "$(dirname "$0")/.." && pwd)"
export MAW_IAM_TEST_DIR="$(mktemp -d "$RUNNER_TEMP/maw-iam-XXXXXX")"
dir="$MAW_IAM_TEST_DIR"
container="maw-iam-ci-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
backend_pid=
frontend_pid=
cleanup() {
  if [ -n "$frontend_pid" ]; then kill "$frontend_pid" 2>/dev/null || true; fi
  if [ -n "$backend_pid" ]; then kill "$backend_pid" 2>/dev/null || true; fi
  docker rm -f "$container" >/dev/null 2>&1 || true
  rm -rf -- "$dir"
}
trap cleanup EXIT
export MAW_IAM_ALICE_PASSWORD="$(openssl rand -hex 24)"
export MAW_IAM_BOB_PASSWORD="$(openssl rand -hex 24)"
export ADMIN_API_KEYS="$(openssl rand -hex 32)"
export AUTH_ENABLED=true READ_API_KEYS= WRITE_API_KEYS=
export ORCH_DATABASE_URL="sqlite+aiosqlite:///$dir/iam.db"
export ORCH_STREAM_TICKETS_ENABLED=1 ORCH_PROJECT_IAM_ENABLED=1 ORCH_RECOVER_ON_STARTUP=0
export ORCH_STREAM_TICKET_DATABASE="$dir/tickets.db"
export ORCH_OIDC_ISSUER=https://127.0.0.1:18443/realms/maw-ci
export ORCH_OIDC_AUDIENCE=maw-orchestration ORCH_OIDC_JWKS_FILE="$dir/jwks.json"
export VITE_IAM_SSO_ISSUER="$ORCH_OIDC_ISSUER" VITE_IAM_SSO_CLIENT_ID=maw-browser
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=127.0.0.1 \
  -addext subjectAltName=IP:127.0.0.1 -keyout "$dir/tls.key" -out "$dir/tls.crt" >/dev/null 2>&1
python "$root/scripts/iam_sso_ci.py" prepare
# Only mount disposable realm/certificate files into the unprivileged container.
chmod 755 "$dir"
chmod 644 "$dir/tls.key" "$dir/tls.crt" "$dir/realm.json"
chmod 600 "$dir/snapshot.json" "$dir/iam.db"
docker run -d --name "$container" -p 127.0.0.1:18443:8443 \
  -v "$dir/realm.json:/opt/keycloak/data/import/maw-ci-realm.json:ro" \
  -v "$dir/tls.crt:/tmp/maw-ci.crt:ro" -v "$dir/tls.key:/tmp/maw-ci.key:ro" \
  quay.io/keycloak/keycloak:26.4.7 start-dev --import-realm \
  --hostname=https://127.0.0.1:18443 --https-certificate-file=/tmp/maw-ci.crt \
  --https-certificate-key-file=/tmp/maw-ci.key >/dev/null
ready=0
for attempt in $(seq 1 90); do
  if curl --silent --fail --cacert "$dir/tls.crt" "$ORCH_OIDC_ISSUER/protocol/openid-connect/certs" > "$dir/public.json"; then
    ready=1
    break
  fi
  sleep 2
done
test "$ready" = 1 || { echo "Keycloak failed readiness"; exit 1; }
python - <<'PY'
import json, os
from pathlib import Path
p = Path(os.environ["MAW_IAM_TEST_DIR"])
keys = json.loads((p / "public.json").read_text())["keys"]
# Trust only this disposable IdP's public signing keys, not its encryption keys.
keys = [{k: entry[k] for k in ("kid", "kty", "alg", "use", "n", "e")}
        for entry in keys if entry.get("use") == "sig" and entry.get("alg") == "RS256"]
assert keys
(p / "jwks.json").write_text(json.dumps({"keys": keys}))
PY
python -m uvicorn orchestration_server.api:build_app --factory --host 127.0.0.1 --port 18080 --no-access-log > "$dir/backend.log" 2>&1 &
backend_pid=$!
ready=0
for attempt in $(seq 1 60); do
  if curl --silent --fail -H "X-API-Key: $ADMIN_API_KEYS" http://127.0.0.1:18080/api/v1/projects >/dev/null; then
    ready=1
    break
  fi
  sleep 1
done
test "$ready" = 1 || { echo "Orchestration API failed readiness"; exit 1; }
cd "$root/apps/frontend"
npm run build
node node_modules/vite/bin/vite.js preview --config iam-sso.vite.config.ts > "$dir/frontend.log" 2>&1 &
frontend_pid=$!
ready=0
for attempt in $(seq 1 60); do
  if curl --silent --fail --cacert "$dir/tls.crt" https://127.0.0.1:18444/ >/dev/null; then
    ready=1
    break
  fi
  sleep 1
done
test "$ready" = 1 || { echo "HTTPS frontend failed readiness"; exit 1; }
# No traces/screenshots or uploaded token-bearing artifacts.
npx playwright test --config iam-sso.playwright.config.ts
