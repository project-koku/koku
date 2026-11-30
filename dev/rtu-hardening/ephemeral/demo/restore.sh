#!/usr/bin/env bash
#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
# Check and restore the RTU demo in an ephemeral namespace.
#
# The namespace's databases (koku-db, keycloak-db, sources, Unleash) are not persistent. When the
# cluster recreates their pods (node recycling, seen 2026-11-30 01:00-04:40 UTC), they come back empty:
# no test tenant or data, no rtu-demo user (failed login), no RTU flag. The images (koku, UI) are in the
# deployments and survive. This script finds what is missing and restores it, using the same steps as
# the first setup (deploy.sh flag, keycloak_user.py, testdata.sh).
#
# Usage, from the koku repository root:
#   NS=ephemeral-xxxxxx dev/rtu-hardening/ephemeral/demo/restore.sh status    # what is there; changes nothing
#   NS=ephemeral-xxxxxx dev/rtu-hardening/ephemeral/demo/restore.sh restore   # restore what is missing
#
# Environment: NS (required), DEMO_USER (default rtu-demo), RTU_ORG_ID (default 7654321),
# SESSION_DAYS (default 60: Keycloak SSO session lifetime, so the demo login does not expire after 10 h).
# A full data restore takes about 15 minutes (upload about 5, processing the rest).
set -euo pipefail

NS="${NS:?set NS to the namespace}"
DEMO_USER="${DEMO_USER:-rtu-demo}"
ORG_ID="${RTU_ORG_ID:-7654321}"
SCHEMA="org${ORG_ID}"
SESSION_DAYS="${SESSION_DAYS:-60}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
export NS RTU_ORG_ID="${ORG_ID}"

oc() { command oc --context "${OC_CONTEXT:-eph}" "$@"; }
db() {
    local pod
    pod="$(oc -n "${NS}" get pods -o name | grep '/koku-db-' | head -1)"
    oc -n "${NS}" exec "${pod}" -- psql -d koku -At -c "$1" 2>/dev/null
}

# Source-months (2 clusters x 2 months = 4 when complete) in rates_to_usage and in the breakdown table.
source_months() {
    db "SELECT (SELECT count(DISTINCT (source_uuid, date_trunc('month', usage_start))) FROM ${SCHEMA}.rates_to_usage)
        || ' ' || (SELECT count(DISTINCT (source_uuid, date_trunc('month', usage_start)))
                   FROM ${SCHEMA}.reporting_ocp_cost_breakdown_p);" || echo "0 0"
}

tenant_exists() {
    [ "$(db "SELECT count(*) FROM pg_namespace WHERE nspname = '${SCHEMA}';")" = "1" ]
}

status() {
    echo "namespace ${NS}, expires $(oc get namespacereservation -o json | python3 -c "
import json, sys
print(next((r['status'].get('expiration') for r in json.load(sys.stdin)['items']
            if r.get('status', {}).get('namespace') == '${NS}'), 'unknown'))")"
    echo "koku image: $(oc -n "${NS}" get deploy koku-api-reads -o jsonpath='{.spec.template.spec.containers[0].image}')"
    echo "UI image:   $(oc -n "${NS}" get frontend cost-management -o jsonpath='{.spec.image}')"
    python3 "${HERE}/keycloak_user.py" check-login "${DEMO_USER}" || true
    if tenant_exists; then
        echo "tenant ${SCHEMA}: present; source-months RTU / breakdown (4 4 when complete): $(source_months)"
    else
        echo "tenant ${SCHEMA}: MISSING (koku-db was reset)"
    fi
}

wait_for_data() {
    local got
    for _ in $(seq 1 90); do
        got="$(source_months)"
        echo "$(date -u +%H:%M:%S) source-months RTU / breakdown: ${got}"
        [ "${got}" = "4 4" ] && return 0
        sleep 60
    done
    echo "timed out waiting for 4 source-months; check the koku workers and 'testdata.sh verify'" >&2
    return 1
}

restore() {
    # Keycloak: the user and the session lifetime (both lost with keycloak-db).
    if ! python3 "${HERE}/keycloak_user.py" check-login "${DEMO_USER}"; then
        python3 "${HERE}/keycloak_user.py" create "${DEMO_USER}" "${ORG_ID}"
    fi
    python3 "${HERE}/keycloak_user.py" session-lifetime "${SESSION_DAYS}"
    # Unleash: the RTU flag (idempotent; lost with the Unleash database).
    "${HERE}/deploy.sh" flag
    # koku: tenant, sources, cost models, data. Each step skips what exists.
    if tenant_exists && [ "$(source_months)" = "4 4" ]; then
        echo "tenant ${SCHEMA} has its data; nothing to upload"
    else
        for step in toolbox sources cost-models upload; do
            echo "=== ${step} $(date -u +%H:%M:%S)"
            "${HERE}/testdata.sh" "${step}"
        done
        wait_for_data
        "${HERE}/testdata.sh" verify
    fi
    echo "=== demo numbers (rtu-demo through the gateway)"
    python3 "${HERE}/demo/ui_numbers.py" "${DEMO_USER}" \
        "$(python3 -c 'import datetime as d; t = d.date.today().replace(day=1) - d.timedelta(days=1); print(t.strftime("%Y-%m"))')" \
        rtu-cluster-a
}

case "${1:-}" in
status) status ;;
restore) restore ;;
*)
    sed -n '/^# Usage/,/^# A full/p' "$0"
    exit 1
    ;;
esac
