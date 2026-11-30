# RTU demo queries (ephemeral)

For a namespace set up with `deploy.sh` and `testdata.sh` (test org `7654321`, clusters `rtu-cluster-a` and `rtu-cluster-b`). `NS` is the namespace.

## Before a demo: check, and restore if the namespace was reset

**The namespace's databases are not persistent.** When the cluster recreates their pods (node recycling; on 2026-11-30 between 01:00 and 04:40 UTC it recreated almost every pod in `ephemeral-grnfft`), `koku-db`, Keycloak's database, sources and Unleash come back empty. Symptoms: **the `rtu-demo` login fails** (the user is gone), or the login works but **the app shows no data** (no tenant), or the breakdown is empty (no RTU flag). The images (koku, UI) are in the deployments and survive; so does the namespace reservation.

```bash
oc --context eph whoami || ~/bin/oc-token.sh eph --setup-context   # refresh the eph login if it expired
NS=ephemeral-grnfft dev/rtu-hardening/ephemeral/demo/restore.sh status    # expiry, images, login, tenant, data; changes nothing
NS=ephemeral-grnfft dev/rtu-hardening/ephemeral/demo/restore.sh restore   # restore what is missing (~15 min with the data)
```

`restore` recreates the `rtu-demo` user in org `7654321` with the namespace's default password, sets the Keycloak SSO session lifetime to 60 days (default: 30 min idle, 10 h max), turns the RTU flag on, and, if the tenant or its data is missing, registers the two clusters, the price list and cost models, uploads the nise data (previous month's 1st to today), waits until RTU and the breakdown table hold both clusters for both months, and prints the demo numbers. Every step skips what exists, so it is safe to rerun. Checked 2026-11-30: full restore after the reset (about 10 min to the data, then processing), and a rerun on the restored namespace (no changes, numbers only).

**Login.** `https://<gateway route>/openshift/cost-management` (for `ephemeral-grnfft`: <https://ee-a79eqenq.apps.crc-eph.r9lp.p1.openshiftapps.com/openshift/cost-management>), user `rtu-demo`, the namespace's default password:

```bash
oc --context eph -n $NS get secret env-$NS-keycloak -o jsonpath='{.data.defaultPassword}' | base64 -d | pbcopy   # or: bonfire namespace describe $NS
```

**Reservation.** `bonfire namespace extend $NS --duration 335h` (bonfire rejects 14 days or more per call; run it with a kubeconfig holding only the `eph` context, as `deploy.sh` does, since bonfire has no `--context`). The reservation is separate from the database resets: a namespace can keep its reservation and lose its data.

**Numbers after a restore.** Cluster totals are the same on every restore (October 104,863.78 per cluster: they come from the price list's rates). Per-project splits move by a few cents to a few dollars, because nise generates random usage and distribution follows usage: London, October, cluster A was 16,461.23 before the reset and 16,462.74 after; both clusters 32,925.10 and 32,925.94. Compare a project's breakdown with the costs report of the same restore, not with the figures below.

```bash
NS=ephemeral-xxxxxx
DB=$(oc --context eph -n $NS get pods -o name | grep '/koku-db-' | head -1)

# 1. The three layers per cluster and month: RTU rows and cost, daily summary cost model cost, breakdown tree
oc --context eph -n $NS exec -i "$DB" -- psql -d koku < dev/rtu-hardening/ephemeral/demo/layers.sql

# 2. What users see: the OCP costs report API (runs in the toolbox pod, x-rh-identity of the test org)
oc --context eph -n $NS exec -i rtu-toolbox -- python3 - < dev/rtu-hardening/ephemeral/demo/costs_api.py

# 3. Per rate: RTU against the breakdown leaves (cluster A, October)
oc --context eph -n $NS exec -i "$DB" -- psql -d koku < dev/rtu-hardening/ephemeral/demo/breakdown_gap.sql
```

`dev/rtu-hardening/ephemeral/testdata.sh verify` shows the tenant, the latest migration, the `rates_to_usage` constraints, RTU rows per source and month, and `rate_id` on distributed rows.

## UI

The cost management UI runs in the namespace when it is deployed with `FRONTENDS=true` (as in COST-4041); the default Keycloak user `jdoe` is in org `12345`, so a user in the data's org is needed:

```bash
FRONTENDS=true SOURCES_BYPASS_RBAC=true KONFLUX_PR=6425 dev/rtu-hardening/ephemeral/deploy.sh deploy
NS=$NS python3 dev/rtu-hardening/ephemeral/keycloak_user.py create rtu-demo 7654321
```

Then open `https://<gateway route>/openshift/cost-management` (`bonfire namespace describe $NS` prints the route) and log in as `rtu-demo` with the namespace's default password (also from `bonfire namespace describe`). The UI shows the OpenShift cost views; the cost breakdown has no API on this branch yet (#6102), so the breakdown tree is SQL only (`layers.sql`).

Checked 2026-11-28 in `ephemeral-grnfft`: 9 frontends deployed (50 of 200 pods, no memory quota in the namespace), login as `rtu-demo` through Keycloak and the costs report through the gateway return the demo's 104,863.78 per cluster for October.

### UI walkthrough: from a screen to the rates behind it

Each screen's numbers come from the costs report, which reads the daily summary that RTU fills; the cost breakdown tree (SQL) shows the per-rate rows behind the same number. `ui_numbers.py` prints what the screens show, fetched the way the UI does (Keycloak login as `rtu-demo`, then the gateway):

```bash
NS=$NS python3 dev/rtu-hardening/ephemeral/demo/ui_numbers.py rtu-demo 2026-10 rtu-cluster-a
```

1. **Explorer, group by cluster, October** (`/openshift/cost-management/explorer`): `rtu-cluster-a` and `rtu-cluster-b` each **104,863.78**. That is the breakdown tree's root (`layers.sql`), and the sum of `rates_to_usage` for the cluster.
2. **Explorer, group by project, cluster A**: the projects' own cost. With **Cost distribution** set to "Distribute through cost models", a project's cost also holds what distribution moved to it. `llm-training` 27,541.43 own, 32,066.99 with distribution; `London` 10,347.85 / 16,461.23. The platform and unallocated namespaces (`GPU unallocated` 9,166.67 own, `Worker unallocated` 4,530.85, `Platform unallocated` 3,789.19) come to 0.00 with distribution: their cost is now the projects'.
3. **A project's details page**: **OpenShift** in the navigation (`/openshift/cost-management/ocp`), group by **Project**, date range **Last month** (October), click **London**. That opens `/ocp/breakdown?group_by[project]=London&id=London` on the **Cost Overview** tab; its cost breakdown card is a **Sankey diagram** (own cost into usage and markup, overhead into platform, worker and GPU distributed), with the **Overhead cost breakdown** card next to it. Together they split the 16,461.23. The tree shows the same split per rate:

   ```bash
   oc --context eph -n $NS exec -i "$DB" -- psql -d koku -v project="'London'" -v cluster="'RTU cluster A'" \
     -v month="'2026-10-01'" < dev/rtu-hardening/ephemeral/demo/project_breakdown.sql
   ```

   | London, October | UI (costs report) | Breakdown tree |
   |---|---|---|
   | Own cost | 10,347.85 | `project.*` leaves: 10,347.85 (10 rates; the GPU monthly tag rate 10,000.00) |
   | Platform distributed | 74.80 | `overhead.platform_distributed.*`: 74.80 (8 rates) |
   | Worker distributed | 38.58 | `overhead.worker_distributed.*`: 38.58 (7 rates, two negative) |
   | GPU distributed | 6,000.00 | `overhead.gpu_distributed.*`: 6,000.00 |
   | With distribution | 16,461.23 | 16,461.23 |

4. **November** (current month): the GPU distribution has not run yet (it runs for a complete month, on the 2nd of the next one), so `GPU unallocated` still holds its 8,402.78 in the UI and is a project leaf in the tree; both still add up to the cluster's 95,631.91.

**Where RTU shows.** The screens show the same numbers as without RTU: RTU changes how costs are computed and stored (one `rates_to_usage` row per rate, project, node and day, distributed rows included), not what the existing pages display. Equal totals are the point to show in the UI; the new information, the split by rate, is in the database until the breakdown has an API and a page.

**The breakdown API** (ported from #6102 onto this branch, with the totals and tree fixed): the per-rate split as JSON, through the gateway as `rtu-demo`:

```bash
NS=$NS PROJECT=London VIEW=tree dev/rtu-hardening/ephemeral/demo/breakdown_api.sh | python3 -m json.tool   # one project
NS=$NS PROJECT=all VIEW=tree dev/rtu-hardening/ephemeral/demo/breakdown_api.sh | python3 -m json.tool      # the cluster
```

It calls `GET /api/cost-management/v1/breakdown/openshift/cost/?filter[cluster]=rtu-cluster-a&filter[project]=London&start_date=2026-10-01&end_date=2026-10-31&filter[resolution]=monthly&view=tree` (without `filter[project]` for the cluster); `VIEW=flat` gives the rows instead of the tree. Checked 2026-11-29 (image `pr-6425-db423e2`): the tree's root and `meta.total` are London 16,461.23 (project 10,347.85, overhead 6,113.38), cluster A 104,863.78 for October and 95,631.91 for November, cluster B 104,863.78: the same as the costs report and RTU.

**Depth and currency** (image `pr-6425-7dbd10b`, checked 2026-11-29, London, October, both clusters): `filter[max_depth]=2` returns the root (32,925.10) with `project` 20,695.74 and `overhead` 12,229.36 and nothing below; `max_depth=4` 22 of the 38 nodes, same sums; the flat view with `max_depth=3` 7 rows, each path once; `filter[depth]` with `view=tree` is a 400. `currency=EUR`: root and `meta.total` 30,080.77 (project 18,907.87), equal to the costs report in EUR (own 18,907.87, with distribution 30,080.77).

**The Cost details tab (UI).** A koku-ui demo build adds a **Cost details** tab to a project's, cluster's, or node's breakdown page: the tree above as an expandable table (one row per rate under each level, cost and share of the total). Branch `mpovolny/cost-breakdown-tree` on `martinpovolny/koku-ui`, draft [project-koku/koku-ui#5890](https://github.com/project-koku/koku-ui/pull/5890) (`[DO NOT MERGE]`, image builds only; [COST-7321](https://redhat.atlassian.net/browse/COST-7321)). Deploy it with the koku image:

```bash
FRONTENDS=true SOURCES_BYPASS_RBAC=true UI_IMAGE_TAG=on-pr-<koku-ui commit> KONFLUX_PR=6425 dev/rtu-hardening/ephemeral/deploy.sh deploy
```

Then OpenShift, group by Project, **Last month**, a project, tab **Cost details**. Checked 2026-11-29 (koku `pr-6425-db423e2`, UI `on-pr-0d36a920`): the tab's query (`time_scope_value=-2`, monthly, `view=tree`, no cluster filter, as the page) gives London 32,925.10 and llm-training 64,287.97 at the root, equal to the costs report with distribution for the same projects (both clusters have them).

**Not in the UI yet.** The design (`docs/architecture/cost-breakdown/api-and-frontend.md`, "Tab Restructuring") keeps the Sankey unchanged (it reads the costs report totals) and adds a breakdown table next to it (widget `costBreakdownTable`, flat or tree, PatternFly `TreeView`), fed by the breakdown API: the API is #6102 (draft), the UI [COST-7321](https://redhat.atlassian.net/browse/COST-7321) (Backlog, no branch yet), both under the epic [COST-7249](https://redhat.atlassian.net/browse/COST-7249). Step 3's SQL is that table until then. The Explorer has stacked bars only.

**Prior art: a vibe-coded prototype of the breakdown, February 2026** (about 9 months before this demo), API and UI tree table: [`pgarciaq/koku@pgarciaq-prd04-cost-breakdown-tabletree`](https://github.com/pgarciaq/koku/tree/pgarciaq-prd04-cost-breakdown-tabletree) (last commit `a34bc81b4`, 2026-02-25, "document Cost Details tree table in PRD, DD, and test plan"; an earlier branch without the tree table: `pgarciaq-prd04-cost-breakdown`) and [`pgarciaq/koku-ui@pgarciaq-prd04-cost-breakdown-ui-tabletree`](https://github.com/pgarciaq/koku-ui/tree/pgarciaq-prd04-cost-breakdown-ui-tabletree) (last commit `a7b90913b`, 2026-02-26, "respect costDistribution in Cost Details tree table").

## Result after the fix (2026-11-28, `ephemeral-grnfft`, image `pr-6425-33c4f65`)

| | October | November (to the 28th) |
|---|---|---|
| RTU rows per cluster | 23,622 | 21,140 |
| RTU cost = daily summary cost = costs API total | 104,863.78 | 95,631.91 |
| Cost breakdown root, both clusters | **104,863.78** | **95,631.91** |

Both months add up to the cent. In November the GPU distribution has not run yet (it runs only for a complete month, on the 2nd of the next one), so `GPU unallocated` is a project leaf (`gpu_cost_per_month-Infrastructure-nvidia`, 8,402.78); in October it was distributed and is overhead.

Fixed on the branch by `Include monthly rates in the OCP cost breakdown`, `Count the net distributed cost of projects in the OCP cost breakdown` and `Keep undistributed source namespaces in the OCP cost breakdown` (tests: `TestBreakdownMonthlyRatesRTU`; rules: `docs/architecture/cost-breakdown/sql-pipeline.md`, "What the tree counts"). Intermediate result with only the first two (`pr-6425-e014047`): November 87,229.13, short by that GPU cost.

## Result before the fix (image `pr-6425-3468c5e`)

| | October | November (to the 28th) |
|---|---|---|
| Cost breakdown total (`total_cost` root), cluster A | 60,789.67 | 46,375.23 |

The cost breakdown did not add up to the cluster's cost. `reporting_ocp_cost_breakdown_p.sql` takes rows with a `monthly_cost_type` only for their positive `distributed_cost` (step 2), and excludes them from the project leaves (step 1, `monthly_cost_type IS NULL`). `monthly_cost_type` holds both distribution types (`platform_distributed`, ...) and real monthly costs (`Node`, `Cluster`, `PVC`, `OCP_VM`, `Tag`), so the own cost of every monthly rate never reaches the breakdown (cluster A, October: 76,238.07, of which the GPU monthly tag rate is 55,053.57), and neither do the negative rows distribution writes for the cost it moves. Same SQL on `main` (since #6163) and in #6102; RTU flag only. With monthly rates included, a second error showed (root 119,941.43): overhead summed every positive distributed row, including rows on the source namespaces and without the negative rows on projects.
