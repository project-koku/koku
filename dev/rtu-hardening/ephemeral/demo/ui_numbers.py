"""The numbers the cost management UI shows, fetched as the UI does: Keycloak login, then the gateway.

    NS=<namespace> python3 dev/rtu-hardening/ephemeral/demo/ui_numbers.py [USER] [MONTH] [CLUSTER]

USER defaults to rtu-demo, MONTH to 2026-10, CLUSTER to rtu-cluster-a. Prints the per-cluster totals
(Explorer, grouped by cluster) and the cluster's projects with their cost split (Explorer, grouped by
project; a project's details page shows the same split). Reads the Keycloak password from the namespace
secret (keycloak_user.py); never prints it.
"""
import calendar
import datetime
import json
import os
import sys
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import keycloak_user as kc  # noqa: E402

USER = sys.argv[1] if len(sys.argv) > 1 else "rtu-demo"
MONTH = sys.argv[2] if len(sys.argv) > 2 else "2026-10"
CLUSTER = sys.argv[3] if len(sys.argv) > 3 else "rtu-cluster-a"


def login():
    form = urllib.parse.urlencode(
        {
            "grant_type": "password",
            "client_id": "cloud-services",
            "username": USER,
            "password": kc.secret("defaultPassword"),
        }
    ).encode()
    url = f"{kc.kc_url()}/auth/realms/{kc.REALM}/protocol/openid-connect/token"
    with urllib.request.urlopen(urllib.request.Request(url, data=form, method="POST"), timeout=60) as resp:
        return json.loads(resp.read())["access_token"]


def report(token, **params):
    gateway = kc.kc_url().replace("-auth.apps.", ".apps.")
    year, month = (int(part) for part in MONTH.split("-"))
    # The report rejects an end date in the future: the current month ends today.
    end = min(datetime.date(year, month, calendar.monthrange(year, month)[1]), datetime.date.today())
    params.update(
        {
            "start_date": f"{MONTH}-01",
            "end_date": end.isoformat(),
            "filter[resolution]": "monthly",
            "limit": "100",
        }
    )
    url = f"{gateway}/api/cost-management/v1/reports/openshift/costs/?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(
        urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}), timeout=120
    ) as resp:
        return json.loads(resp.read())


def values(data, group):
    for day in data.get("data", []):
        for entry in day.get(group, []):
            yield from entry.get("values", [])


def amount(value, *path):
    for key in path:
        value = (value or {}).get(key)
    return (value or {}).get("value", 0) if isinstance(value, dict) else (value or 0)


token = login()
print(f"== Explorer, grouped by cluster, {MONTH}")
for value in values(report(token, **{"group_by[cluster]": "*"}), "clusters"):
    print(f"  {value['cluster']:<16} {amount(value, 'cost', 'total'):>12,.2f}")

print(f"\n== Explorer, grouped by project, {CLUSTER}, {MONTH} (top 12)")
print(f"  {'project':<28} {'own':>11} {'platform':>10} {'worker':>10} {'gpu':>10} {'with dist.':>11}")
rows = sorted(
    values(
        report(token, **{"group_by[project]": "*", "filter[cluster]": CLUSTER, "order_by[cost]": "desc"}), "projects"
    ),
    key=lambda v: -amount(v, "cost", "total"),
)
for value in rows[:12]:
    cost = value.get("cost", {})
    # cost.total is the project's own cost; cost.distributed adds what distribution moved to it (or off it).
    print(
        f"  {value['project']:<28} {amount(cost, 'total'):>11,.2f} {amount(cost, 'platform_distributed'):>10,.2f}"
        f" {amount(cost, 'worker_unallocated_distributed'):>10,.2f}"
        f" {amount(cost, 'gpu_unallocated_distributed'):>10,.2f} {amount(cost, 'distributed'):>11,.2f}"
    )
