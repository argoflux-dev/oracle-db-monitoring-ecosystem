#!/bin/bash
# Creates a read-only (Viewer) Grafana user, or updates its password if it already exists.
# Safe to run repeatedly. Used by the "grafana-init" service of docker-compose.yml.
set -euo pipefail

GRAFANA_URL="${GRAFANA_URL:-http://grafana:3000}"
ADMIN_USER="${GRAFANA_ADMIN_USER:-admin}"
: "${GRAFANA_ADMIN_PASSWORD:?GRAFANA_ADMIN_PASSWORD is not set}"
: "${GRAFANA_VIEWER_PASSWORD:?GRAFANA_VIEWER_PASSWORD is not set}"
VIEWER_LOGIN="${GRAFANA_VIEWER_LOGIN:-viewer}"

command -v curl >/dev/null || { echo "ERROR: curl is not available in this image" >&2; exit 1; }

# Escape backslash and double quote for JSON strings (newlines in passwords are not supported)
jesc() { printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'; }

BODY="$(mktemp)"
trap 'rm -f "$BODY"' EXIT

# api METHOD PATH [JSON]: prints the HTTP status code, the response body is stored in $BODY
api() {
  local method="$1" path="$2" data="${3:-}"
  if [ -n "$data" ]; then
    curl -sS -o "$BODY" -w '%{http_code}' --user "${ADMIN_USER}:${GRAFANA_ADMIN_PASSWORD}" \
      -X "$method" -H 'Content-Type: application/json' -d "$data" "${GRAFANA_URL}${path}"
  else
    curl -sS -o "$BODY" -w '%{http_code}' --user "${ADMIN_USER}:${GRAFANA_ADMIN_PASSWORD}" \
      -X "$method" "${GRAFANA_URL}${path}"
  fi
}
fail() { echo "ERROR: $1 (HTTP $2): $(cat "$BODY")" >&2; exit 1; }

echo "Waiting for Grafana at ${GRAFANA_URL} ..."
for _ in $(seq 1 60); do
  if curl -fsS -o /dev/null "${GRAFANA_URL}/api/health"; then break; fi
  sleep 2
done
curl -fsS -o /dev/null "${GRAFANA_URL}/api/health" || { echo "ERROR: Grafana did not become ready" >&2; exit 1; }

code="$(api GET "/api/users/lookup?loginOrEmail=${VIEWER_LOGIN}")"
case "$code" in
  200)
    id="$(grep -o '"id": *[0-9]*' "$BODY" | head -1 | grep -o '[0-9]*')"
    [ -n "$id" ] || fail "cannot read the user id" "$code"
    code="$(api PUT "/api/admin/users/${id}/password" "{\"password\":\"$(jesc "$GRAFANA_VIEWER_PASSWORD")\"}")"
    [ "$code" = 200 ] || fail "cannot update the password" "$code"
    echo "User '${VIEWER_LOGIN}' already exists: password updated"
    ;;
  404)
    code="$(api POST /api/admin/users \
      "{\"name\":\"$(jesc "$VIEWER_LOGIN")\",\"login\":\"$(jesc "$VIEWER_LOGIN")\",\"email\":\"$(jesc "$VIEWER_LOGIN")@localhost\",\"password\":\"$(jesc "$GRAFANA_VIEWER_PASSWORD")\"}")"
    [ "$code" = 200 ] || fail "cannot create the user" "$code"
    id="$(grep -o '"id": *[0-9]*' "$BODY" | head -1 | grep -o '[0-9]*')"
    [ -n "$id" ] || fail "cannot read the new user id" "$code"
    echo "User '${VIEWER_LOGIN}' created"
    ;;
  401|403)
    fail "the admin password was rejected. GRAFANA_ADMIN_PASSWORD only applies when the Grafana database is first created; for an existing volume change the password in Grafana" "$code" ;;
  *)
    fail "unexpected answer to the user lookup" "$code" ;;
esac

# Make sure the user is a Viewer in the main organisation (adds the membership if it is missing)
code="$(api PATCH "/api/orgs/1/users/${id}" '{"role":"Viewer"}')"
if [ "$code" = 404 ]; then
  code="$(api POST /api/orgs/1/users "{\"loginOrEmail\":\"$(jesc "$VIEWER_LOGIN")\",\"role\":\"Viewer\"}")"
fi
[ "$code" = 200 ] || fail "cannot set the Viewer role" "$code"
echo "User '${VIEWER_LOGIN}' has the Viewer role"
