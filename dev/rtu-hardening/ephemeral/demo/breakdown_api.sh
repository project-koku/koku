#!/bin/bash
# The cost breakdown API (ported from #6102) for one project and month, as JSON through the gateway,
# logged in as the demo user. VIEW=flat (default) or VIEW=tree.
#   NS=<namespace> [PROJECT=London] [CLUSTER=rtu-cluster-a] [START=2026-10-01] [END=2026-10-31] [VIEW=tree] \
#     dev/rtu-hardening/ephemeral/demo/breakdown_api.sh | python3 -m json.tool
set -euo pipefail
NS=${NS:?set NS to the namespace}
HOST=$(oc --context eph -n "$NS" get routes -o jsonpath="{.items[*].spec.host}" | tr " " "\n" | grep -v -- "-auth\." | grep "^ee-" | head -1)
GW=https://$HOST
KC=https://${HOST/.apps./-auth.apps.}
PW=$(oc --context eph -n "$NS" get secret "env-$NS-keycloak" -o jsonpath='{.data.defaultPassword}' | base64 -d)
TOKEN=$(curl -s "$KC/auth/realms/redhat-external/protocol/openid-connect/token" \
    -d grant_type=password -d client_id=cloud-services -d username="${USER_NAME:-rtu-demo}" --data-urlencode "password=$PW" \
    | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
# PROJECT=all: the whole cluster. The tree view needs it: the nodes above the leaves (total_cost, project,
# overhead, ...) belong to the cluster, not to a project, so a project filter leaves the tree without a root.
project_filter="&filter%5Bproject%5D=${PROJECT:-London}"
[[ "${PROJECT:-London}" == "all" ]] && project_filter=""
curl -s -H "Authorization: Bearer $TOKEN" \
    "$GW/api/cost-management/v1/breakdown/openshift/cost/?filter%5Bcluster%5D=${CLUSTER:-rtu-cluster-a}${project_filter}&start_date=${START:-2026-10-01}&end_date=${END:-2026-10-31}&filter%5Bresolution%5D=${RESOLUTION:-monthly}&view=${VIEW:-flat}&limit=${LIMIT:-100}"
