# RTU demo queries (ephemeral)

For a namespace set up with `deploy.sh` and `testdata.sh` (test org `7654321`, clusters `rtu-cluster-a` and `rtu-cluster-b`). `NS` is the namespace.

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
3. **A project's details page** (click `London`): the cost overview and the **Overhead cost breakdown** card split the 16,461.23. The tree shows the same split per rate:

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

The UI has no per-rate view yet: the breakdown API is #6102 and its UI COST-7321. Step 3's SQL is the per-rate view until then.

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
