#!/bin/bash
# The costs report's split (own cost + distributed by type) for London, October, as JSON through the gateway.
set -euo pipefail
NS=${NS:?set NS to the namespace}
HOST=$(oc --context eph -n $NS get routes -o jsonpath="{.items[*].spec.host}" | tr " " "\n" | grep -v -- "-auth\." | grep "^ee-" | head -1)
GW=https://$HOST
KC=https://${HOST/.apps./-auth.apps.}
PW=$(oc --context eph -n $NS get secret env-$NS-keycloak -o jsonpath='{.data.defaultPassword}' | base64 -d)
TOKEN=$(curl -s "$KC/auth/realms/redhat-external/protocol/openid-connect/token" \
    -d grant_type=password -d client_id=cloud-services -d username=rtu-demo --data-urlencode "password=$PW" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
curl -s -H "Authorization: Bearer $TOKEN" \
    "$GW/api/cost-management/v1/reports/openshift/costs/?filter%5Bcluster%5D=rtu-cluster-a&filter%5Bproject%5D=${PROJECT:-London}&group_by%5Bproject%5D=${PROJECT:-London}&start_date=2026-10-01&end_date=2026-10-31&filter%5Bresolution%5D=monthly"
