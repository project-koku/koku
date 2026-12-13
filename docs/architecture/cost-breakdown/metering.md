# Metering on rates_to_usage (COST-7529)

**Jira**: [COST-7529](https://redhat.atlassian.net/browse/COST-7529) "Metering" (Feature). Related:
[COST-2105](https://redhat.atlassian.net/browse/COST-2105) (PRD04, this breakdown),
[COST-4415](https://redhat.atlassian.net/browse/COST-4415) (breakdown per cloud service),
[COST-8022](https://redhat.atlassian.net/browse/COST-8022) (AI Grid PoC, depends on COST-7529).
**Status**: design agreed with product (Pau Garcia Quiles) on 2026-11-30. In progress on the branch
(2026-12-13): migration `0358` adds the columns (M1); every rate writer stores `metric`,
`metered_quantity` and `rate_value`: usage rates (M2) and the monthly, tag, VM, GPU and project
writers (M3), and rates of 0 write rows on the RTU path (M4), tested in
`masu/test/database/test_rtu_metering.py` (each writer, and a whole cost model run with `ONPREM=True`
and `False`). The breakdown carries the metering on its project leaves, with `unit` and `rate_value`
in the API (M5; `0359` adds the breakdown's `rate_value`, to be folded into `0358`). Capacity in the
API is not done yet (M5b). Product answered units, capacity and zero rates on
2026-12-08 (see "Decisions"); tiered rates decided 2026-12-13; COST-4415 scope is still open.
**Branch**: `mpovolny/rtu-hardening` (plan in `dev/rtu-hardening/rtu-race-map.md`, "COST-7529 metering").

## The requirement

Service providers bill their tenants with their own tools (Lago, Monetize360, Zuora). From Cost
Management they need **metering**: how much of each price list item a tenant consumed, for example
effective CPU core-hours, not only the cost. "Metering" means the price list's units, which Cost
Management derives from raw (Prometheus) metrics. Wherever the API returns a cost it should also
return:

- **metered use**, per price list entry;
- **capacity** of the resource;
- **rate**, if any;
- **cost**.

Many such users set no rates (rate 0), so their costs are zero. "Price list" becomes a misleading
name for "the list of things to meter, optionally with a price".

## Why rates_to_usage

`rates_to_usage` (RTU) already has the granularity metering needs: one row per price list rate,
cluster, node, project (and PVC, VM, labels) and day, written by the cost model run. It stores the
cost and the CPU and memory capacity. Today it does **not** store:

1. **The metered quantity.** Each insert computes the quantity and keeps only its product with the
   rate, e.g. `b.cpu_usage_hours * rn.default_rate`
   ([`insert_usage_rates_to_usage.sql`](../../../koku/masu/database/sql/openshift/cost_model/usage_rates/insert_usage_rates_to_usage.sql#L207-L368)).
2. **The rate applied.** Only `rate_id`, a link to the current price list row; a later price change
   or a deleted rate loses the price a row was computed with.
3. **Rows for rates of 0.** The API accepts them (tiered rate values must be nonnegative,
   [`serializers.py`](../../../koku/cost_models/serializers.py#L102-L106)), but the pipeline drops
   them: `default_rate != 0` in the usage insert
   ([L186-L193](../../../koku/masu/database/sql/openshift/cost_model/usage_rates/insert_usage_rates_to_usage.sql#L186-L193)),
   `if not rate: return` for monthly rates
   ([`ocp_report_db_accessor.py`](../../../koku/masu/database/ocp_report_db_accessor.py#L1269-L1271)).

The table is empty in production (the RTU flag is off), so new columns need no backfill now; after
the flag is on, every tenant's history would have to be recomputed.

## Design

### Definitions

- **Meter**: a price list rate (`metric`, cost type Infrastructure or Supplementary, tag key and
  value for tag rates). Its identity in RTU is `custom_name` plus `metric`.
- **Unit**: the metric's existing unit, `label_measurement_unit` in
  [`api/metrics/constants.py`](../../../koku/api/metrics/constants.py#L114-L285): `core-hours`,
  `GiB-hours`, `GiB-month`, `node-month`, `core-month`, `cluster-month`, `cluster-hour`,
  `pvc-month`, `vm-month`, `vm-hour`, `project-month`, `gpu-month`. No new units.
- **Metered quantity**: the amount of the meter's unit attributed to the row (project, node, day).
  **Invariant**: for every non-distributed, non-markup row,
  `calculated_cost = metered_quantity × rate_value` (up to rounding).
- **Rate value**: the price list's rate **as entered** (per month for monthly rates, not the
  per-day amortized value), in the cost model's currency.

The invariant fixes the meaning of monthly quantities: a monthly rate is amortized per day in
Python ([`get_amortized_monthly_cost_model_rate`](../../../koku/masu/processor/ocp/ocp_cost_model_cost_updater.py#L334)),
and the SQL multiplies a usage share by that daily rate
([`monthly_cost_cluster_and_node_rtu.sql`](../../../koku/masu/database/sql/openshift/cost_model/monthly_cost_cluster_and_node_rtu.sql#L39-L53)).
So a project that used 25 % of a node for one day of a 30-day month metered
`0.25 / 30 = 0.00833` node-months. Summed over a month and over all projects, a node's quantity is
1 node-month (for the days it existed).

### Schema (one migration, its own PR)

| Table | Column | Type | Filled for |
|---|---|---|---|
| `rates_to_usage` | `metric` | text, nullable | every row from a price list rate (unit and meter identity survive rate deletion) |
| `rates_to_usage` | `metered_quantity` | decimal(33,15), nullable | usage, monthly, tag, VM, GPU, project rows; NULL for distributed and markup rows |
| `rates_to_usage` | `rate_value` | decimal(33,15), nullable | the same rows |
| `reporting_ocp_cost_breakdown_p` | `metric`, `metered_quantity`, `rate_value` | as above | per-rate project leaves; NULL on inner nodes (they mix units). `rate_value` is NULL when the leaf's rows have different rates |

Nullable, no defaults: safe for the previous release's inserts (repo migration rule). On the
partitioned parents the columns propagate to the partitions.

### Pipeline

| Writer | Templates | Quantity (in the rate's unit) |
|---|---|---|
| Usage rates | `sql/.../usage_rates/insert_usage_rates_to_usage.sql` | the `base` CTE's column already multiplied by the rate: `cpu_usage_hours`, `cpu_request_hours`, `cpu_effective_hours`, `mem_*_hours`, `storage_*_months`, `node_alloc_basis`, `cluster_alloc_basis` (core-hours); `cluster_hourly_*_fraction` (cluster-hours) |
| Monthly node, cluster, node-core | `sql/.../monthly_cost_cluster_and_node_rtu.sql` | the usage share times `1 / days_in_month` (node-, cluster-, core-months) |
| Monthly PVC, PVC by tag | `sql/.../monthly_cost_persistentvolumeclaim*_rtu.sql` | `1 / pvc_count / days_in_month` pvc-months |
| Monthly VM | `sql/.../monthly_cost_virtual_machine_rtu.sql` | vm-months per day |
| Tag usage rates | `sql/.../*_tag_rates_rtu.sql` (4) | the tagged usage (`usage` column) in the metric's unit |
| Tag node, node-core, PVC | `sql/.../node_cost_by_tag_rtu.sql`, `monthly_cost_persistentvolumeclaim_by_tag_rtu.sql` | quantity and rate CASE statements built in Python next to the cost CASE, with the same conditions (`_build_node_tag_metering_case_statements`, `_build_volume_tag_metering_case_statements`): node- or core-months (allocated and unallocated), core-hours, pvc-months |
| VM hourly, VM core, project, GPU | `trino_sql/` and `self_hosted_sql/` `hourly_*_rtu.sql`, `monthly_vm_core*_rtu.sql`, `monthly_project_tag_based_rtu.sql`, `monthly_cost_gpu_rtu.sql` (9 + 9, kept in sync) | `vm_interval_hours` (vm-hours), cores x hours (core-hours), cores / days (core-months), 1 / nodes in the namespace / days (project-months), GPU-days x MIG slice share / days or unused slice-hours / (hours in month x slices per GPU) (gpu-months). The GPU cost rounds rate / days to 9 places, so it matches the product to about 1e-9 |
| Distribution (5 templates), markup | `distribute_cost/*_rtu.sql`, `insert_markup_rates_to_usage.sql` | NULL: they move or add cost; the source rows carry the metering |

The aggregation to the daily summary sums costs only and is unchanged.

### Zero rates

On the RTU path a rate of 0 produces rows with `metered_quantity`, `rate_value = 0` and
`calculated_cost = 0`:

- drop the `!= 0` filter and the `if not rate` / `if rate is None` early returns **on the RTU path
  only** (the legacy path writes the daily summary directly and stays as it is). Implemented
  2026-12-13: `insert_usage_rates_to_usage.sql` keeps rates of 0; `_update_monthly_cost` applies a
  monthly rate of 0 when no nonzero rate exists for the metric (a nonzero rate still wins,
  Infrastructure first); an explicit tag default of 0 is metered, which needs `has_default` on the
  tag defaults because their `default_value` is 0 also when no default is set;
- the daily summary aggregation (`aggregate_rates_to_daily_summary.sql`) skips rows with
  `rate_value = 0`, so the daily summary has the same rows and costs with or without zero rates.
  Distribution needed no change: its templates already drop zero results (`total_rate_cost > 0`,
  `!= 0` on the inserted cost). `ZeroRateWholeRunTest` runs a cost model with and without two zero
  rates, distribution included, and compares the daily summary and the distributed rows;
- no separate "metering only" mode: multiplying by zero costs nothing measurable next to the
  insert itself. If sizing (work map S8) shows otherwise, revisit.

Zero-rate rows add volume only for tenants who configure zero rates, proportional to the number of
such rates. They count toward the RTU sizing before the prod flag.

### API

- **Breakdown API** (`GET /breakdown/openshift/cost/`): leaves gain `metric`, `unit`,
  `metered_quantity` and `rate_value`; inner nodes have none (mixed units). `rate_value` is
  converted to the requested currency like the costs (`exchange_rate`). Zero-cost leaves are listed
  (they are the point for metering users); `filter[max_depth]` is unaffected. Only project usage
  leaves are metered: distributed (overhead) and markup leaves have no metering. A leaf's
  `rate_value` is null when its rows had different rates: a tag rate's values, or a rate changed
  within the date bucket; `metered_quantity` is still the bucket's sum. Implemented 2026-12-13 (the
  unit comes from `COST_MODEL_METRIC_MAP`).
- **Capacity**: required for every dimension (product, 2026-12-08). RTU stores node and cluster CPU
  and memory capacity today; storage, GPU and VM capacity are added in increments (see "Decisions").
- **OpenAPI** (`docs/specs/openapi.json`) and the QE plan (`docs/tests/COST-7249/`) updated with the
  fields.

### Feature flag

All changes are on the RTU path, which the RTU flag
(`cost-management.backend.cost_breakdown_rates_to_usage`) already gates and which is off in stage
and production. No new flag; the legacy path is untouched.

## Out of scope (follow-ups)

- **Metering export** for billing tools (a flat per-project, per-meter, per-day feed or CSV): after
  the API fields exist and a consumer (AI Grid, COST-8022) defines the format.
- **UI**: a quantity column in the Cost details table (koku-ui#5890 demo; COST-7321).
- **Renaming "price list"**: product and UI wording.
- **Raw cloud cost per service** (COST-4415): not a cost model rate, no metering.

## Decisions (product, 2026-12-08)

Answers from Pau Garcia Quiles; the PRD sections to cite are "Monthly dimensions meter fractions of
the monthly unit" (metering layer), the capacity bullet in "OpenShift coverage", and the extended
"Metering without rates" property.

1. **Units and monthly quantities**: fractions of the monthly unit, spread over the days of the period
   and over consumers by usage; one unit per dimension, clearly labeled. This is now the PRD
   requirement (the 0.25 / 30 = 0.0083 node-months example is in it). Billing tools checked by
   product accept it: FOCUS allows Node-Months, Zuora's unit of measure is free-form, Lago and
   OpenMeter accept either, AWS EBS bills prorated GB-months. Monetize360 is unverified (no docs
   access). If a consumer asks for node-hours, they can be derived from the per-day rows.
2. **Capacity**: required for all dimensions, not only CPU and memory: storage (provisioned GiB per
   PVC), GPU (count and memory), VMs (instance type vCPUs and memory; requests and limits for
   custom-sized VMs). The order of increments is ours to propose. Proposed order, by how close the
   source data is:
   - CPU and memory: already on RTU (`node_capacity_*`, `cluster_capacity_*`); exposed in the API
     with the other dimensions (M5b), since the breakdown needs capacity columns for all of them.
   - Storage: `persistentvolumeclaim_capacity_gigabyte` is in the daily summary; storage and PVC rows
     copy it.
   - GPU: `memory_capacity_gb` and the GPU count are in `reporting_ocp_gpu_summary_p`; the GPU
     writers copy them.
   - VMs: vCPUs and memory exist only in the Trino VM report (`populate_vm_tmp_table_with_vm_report.sql`),
     not in a PostgreSQL summary; needs a pipeline change on both SQL paths. Last.
3. **Objects present part of a month**: keep the existing proration (Martin). A node added on the 20th
   of a 30-day month meters 11/30 node-months, matching its cost.
4. **Zero rates**: shown by default in the breakdown, quantity shown, cost 0, never as missing data or
   an error; the metering-only use case depends on it. A filter that hides them is fine as a view
   control, not as the default. The RTU-only change above is consistent with this.

5. **Tiered rates**: no tiers for now (Martin, 2026-12-13). The API accepts several tiers with usage
   ranges, but both cost paths charge only the first tier's value (`cost_model_db_accessor.py`
   `price_list` reads `Rate.default_rate`, which `extract_default_rate` in `rate_sync.py` fills from
   the first tier); tier handling was removed in 2020 (#1828). In production no cost model or price
   list has a rate with more than one tier (the history has a little old data in one tenant); the UI
   edits only the first tier. Metering uses the rate that is charged.
   Evidence, history and the production query: [tiered-rates.md](./tiered-rates.md).

## Open questions

1. Raw cloud cost per service in the breakdown (COST-4415): first release or follow-up.

## Verification

- **Invariant test** over every row a cost model run writes: `calculated_cost = metered_quantity x
  rate_value` for non-distributed, non-markup rows, on both SQL paths (`ONPREM=True` and `False`).
- Per writer: the quantity equals the usage the reports show for the same project and day (for
  example the CPU report's effective core-hours).
- A price list with a rate of 0: rows exist, quantity set, cost 0, no distributed rows from them,
  daily summary unchanged.
- Ephemeral demo: add a zero-rate meter to the demo price list, compare quantities with the usage
  reports (`dev/rtu-hardening/ephemeral/demo/`).
