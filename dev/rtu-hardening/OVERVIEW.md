# RTU branch overview

Branch `mpovolny/rtu-hardening`, state of 2027-01-02. Draft PR
[#6425](https://github.com/project-koku/koku/pull/6425) exists for image builds and CI only and is
not meant to be merged; the work reaches `main` as the separate PRs in
[Deployment plan](#deployment-plan).

- [Summary](#summary)
- [How it works](#how-it-works)
- [What is on the branch](#what-is-on-the-branch)
- [What is missing](#what-is-missing)
- [Decisions (ADR)](#decisions-adr)
- [Deployment plan](#deployment-plan)
- [Evidence](#evidence)
- [Where to find more](#where-to-find-more)

## Summary

`rates_to_usage` (RTU) stores the cost of every price list rate per day, project, node and cluster.
Without it, Cost Management can show what a project costs, but not which rate the cost comes from.
The table and a first version of its pipeline are already on `main`, behind a flag that is off.

The branch adds three things:

1. **Hardening**: deleting rates, cost models, sources or old data no longer breaks or blocks a
   running cost calculation. This replaces the unmerged locking PRs from the
   [COST-7249](https://redhat.atlassian.net/browse/COST-7249) audit.
2. **Cost breakdown API**: `GET /breakdown/openshift/cost/` returns the cost per rate, as a flat list
   or a tree.
3. **Metering** ([COST-7529](https://redhat.atlassian.net/browse/COST-7529)): each rate also shows the
   quantity it was applied to, its unit and the rate, including rates of 0.

| Area | Code | Tested | On `main` |
|---|---|---|---|
| Hardening | Done | Unit, ephemeral | Partly: the fixes that do not depend on RTU |
| Breakdown API | Done | Unit, ephemeral, on-prem lab | No |
| Metering | Done, except capacity | Unit, ephemeral, on-prem lab | No |
| Capacity next to metering | Not designed in detail | No | No |

**Flag**: `cost-management.backend.cost_breakdown_rates_to_usage` is off in stage and does not exist
in production (checked 2027-01-02). While it is off, no tenant writes `rates_to_usage`.

**Main open points**: the PRs are not cut yet, the branch conflicts with `main` in two files, RTU has
no QE capacity, and the table has not been sized for production.

## How it works

### Cost model run

`update_cost_model_costs` decides once per run whether to use RTU. With the flag on, each rate's cost
goes to `rates_to_usage` first, and the daily summary that existing reports read is filled from it.

```mermaid
flowchart TD
    T["update_cost_model_costs"] --> L["Lock: provider + billing month"]
    L --> F{"RTU flag on?"}
    F -- "no" --> OLD["Legacy path: no per-rate rows"]
    OLD --> DS
    F -- "yes" --> W["Rate writers: usage, monthly, tag, VM, GPU, project"]
    W --> RTU[("rates_to_usage")]
    RTU --> D["Distribute platform, worker, unattributed and GPU cost, per rate"]
    D --> RTU
    RTU --> A["Aggregate into the daily summary"]
    A --> DS[("daily summary")]
    DS --> UI["UI summary tables"]
    RTU --> B["Build the breakdown tree"]
    B --> BD[("reporting_ocp_cost_breakdown_p")]
    UI --> R["Existing report APIs"]
    BD --> API["GET /breakdown/openshift/cost/"]
```

Markup is left out of the diagram: it is applied to the daily summary before and after distribution,
and then written to `rates_to_usage` as its own rows.

### Data model

```mermaid
erDiagram
    price_list ||--o{ cost_model_rate : "has"
    cost_model }o--o{ price_list : "uses"
    cost_model_rate |o..o{ rates_to_usage : "rate_id, no FK constraint"
    cost_model |o..o{ rates_to_usage : "cost_model_id, no FK constraint"
    source ||..o{ rates_to_usage : "source_uuid, no FK constraint"
    report_period ||..o{ rates_to_usage : "report_period_id, no FK constraint"
    rates_to_usage }o..o{ cost_breakdown : "summed into leaves"

    rates_to_usage {
        date usage_start "partition key"
        text custom_name "the rate's name"
        decimal calculated_cost
        decimal distributed_cost
        text metric "new"
        decimal metered_quantity "new"
        decimal rate_value "new"
    }
    cost_breakdown {
        text path
        int depth
        decimal cost_value
        decimal distributed_cost
        text metric "new, leaves only"
        decimal metered_quantity "new, leaves only"
        decimal rate_value "new, leaves only"
    }
```

Dotted lines are relations the database does not enforce (see [ADR-1](#adr-1-no-foreign-keys-from-rates_to_usage-to-its-parents)).
`cost_breakdown` is short for `reporting_ocp_cost_breakdown_p`.

### Breakdown tree

Only leaves carry metering. Every inner node is the sum of its leaves.

```mermaid
flowchart LR
    R["total_cost"] --> P["project"]
    R --> O["overhead"]
    P --> PU["usage_cost"]
    P --> PM["markup"]
    PU --> L1["namespace.node.rate<br/>cost, metric, unit, quantity, rate"]
    O --> OP["platform_distributed, worker_distributed, ..."]
    OP --> OU["usage_cost"]
    OU --> L2["namespace.node.rate<br/>distributed cost, no metering"]
```

### Removing rows when a parent is deleted

```mermaid
sequenceDiagram
    participant U as API request
    participant DB as PostgreSQL
    participant W as Cost model worker
    U->>DB: delete rate or cost model
    U->>DB: commit
    U->>W: delete_rates_to_usage_rows (after commit)
    W->>DB: delete its rows in every month
    Note over DB,W: Source delete and retention purges delete the rows<br/>themselves, before the parent
    W->>DB: daily sweep (04:30 UTC) removes rows a racing run left behind
```

## What is on the branch

### Hardening

| Problem | Solution | Main commits |
|---|---|---|
| Removing a rate could fail a running calculation (`IntegrityError`), and the delete scanned the whole table inside the API request | No foreign keys to rate or cost model; a worker task deletes the rows after commit (COST-8113) | `bbeedb3d0`, `2737c6ec2` |
| Distributed rows did not record their rate, so the cleanup missed them | All six distribution templates write `rate_id` | `30f48961d` |
| Deleting a source or purging old data raced with calculations (COST-8112, COST-8114, COST-8118) | No foreign keys to source or report period; the rows are deleted explicitly before the parent | `50fc635d6` |
| A run racing a delete can leave orphaned rows | Daily sweep, only for tenants with the flag on | `ab81c7d4e` |
| Two processes could rebuild the breakdown at once (COST-8117) | Only the cost model run rebuilds it, under its lock | `f39d7c7fa` |
| On the 2nd of a month, the previous month lost its distributed GPU cost; also in any partial recalculation of a past month (COST-8586, RTU path only) | The full month is aggregated again; the run decides once whether it covers the previous month, and locks it | `939d1f507`, `f363cbe8b`, `08c98e3ce` |

### Cost breakdown API

`GET /breakdown/openshift/cost/`, a continuation of the closed
[#6102](https://github.com/project-koku/koku/pull/6102) (`a86c08cc9`, `d8bc97d4e`, `2ecfde894`,
`22cae996d`):

- flat list, or a tree with `view=tree`;
- grouping and filtering by cluster, project and node; `filter[max_depth]` cuts the tree;
- costs add up for any filter or date range and are converted to the requested currency;
- monthly rates are included, distributed cost is counted once, and platform projects stay visible
  when nothing is distributed (`a9c76e8bc`, `ffb68a3ca`, `9b9e6704e`).

### Metering

- Every rate writer stores the metric, the quantity and the rate, so
  `cost = metered_quantity × rate_value`: usage, monthly, tag, VM, GPU and project rates, in all
  three SQL directories.
- Rates of 0 produce rows with the real quantity at cost 0. Existing reports do not change.
- Breakdown leaves return `metric`, `unit`, `metered_quantity` and `rate_value`. The rate is converted
  to the requested currency; the quantity is not.
- `rate_value` is null when a leaf combines different rates, for example the values of a tag rate or
  a rate changed within the month.

### Migrations

| Number on the branch | Change |
|---|---|
| `0355` | Drop the foreign keys to rate and cost model |
| `0356` | Drop the foreign keys to report period and source |
| `0357` | Breakdown paths become unlimited text |
| `0358` | Metering columns on both tables, all nullable |
| `0359` | `rate_value` on the breakdown, nullable; to be folded into `0358` |

`main` ends at `0354`. The numbers will change when the PRs are cut, because the PRs do not ship in
this order (see [Deployment plan](#deployment-plan)).

### Already merged to `main`

Price list and cost model updates in one transaction (#6430), no deadlock when old partitions are
dropped (#6431), read-only rates endpoint with stable rate identity (#6433, #6434, #6455), UUID fix in
the GPU and VM SQL (#6459), one cost model run per provider and month (#6442, default since #6504).

## What is missing

### To merge phase one

| Item | Note |
|---|---|
| Cut the PRs from `main` | None is open yet |
| Conflicts with `main` | `koku/masu/processor/tasks.py` and `docs/architecture/celery-tasks.md`. Both are small; they were resolved once for the lab build |
| QE capacity for RTU | Smoke tests cover the code that runs with the flag off. Nobody is assigned to test the RTU path |

### Before the flag goes on

| Item | Why |
|---|---|
| Size `rates_to_usage` for production | Rows grow with daily summary rows × rates, with about 11 indexes per partition. The largest tenant peaked at about 110 million summary rows in a month (October 2026) |
| Roll out per tenant | The stage flag's strategy is 100% of traffic: enabling the environment turns on every tenant at once |
| Decide on on-prem | On-prem has no flag service. RTU stays off there until a default is added in `koku/koku/feature_flags.py` |

### Functional gaps

| Gap | Status |
|---|---|
| Capacity next to metering | Required by product for CPU, memory, storage, GPU and VM. Open: how to show capacity shared by several projects. VM capacity also needs a pipeline change |
| Raw cloud cost in the breakdown ([COST-4415](https://redhat.atlassian.net/browse/COST-4415)) | Open product question. Until then the tree of an OpenShift cluster on AWS, Azure or GCP does not include its cloud cost |
| Tag usage, node and PVC tag rates | Covered by unit tests only; the ephemeral demo data has no matching labels |
| UI | Tracked separately in koku-ui (COST-7321) |

### Known limitation

A calculation that is running while its rate or source is deleted can still write rows for it. The
daily sweep or the next recalculation of that month removes them.

## Decisions (ADR)

All decisions below are accepted unless marked otherwise.

### ADR-1: No foreign keys from `rates_to_usage` to its parents

- **Date**: 2026-11-03, agreed by the team. Reverses the original design (`CASCADE`).
- **Context**: a run loads its rates at the start and inserts rows minutes later. If a rate is deleted
  in between, the foreign key makes the insert fail. Locking would have to cover about 20 templates,
  make users wait or get a 409, and would still not help a run that already holds the old rate ID.
- **Decision**: drop the constraints to rate, cost model, report period and source. Delete the rows
  explicitly, and sweep daily for leftovers.
- **Consequences**: inserts cannot fail because of a deleted parent, and API deletes are fast. In a
  local test with 1.8 million rows, deleting 30 rates went from 7.3 s to about 1 ms. In exchange, the
  application is responsible for the cleanup, and orphaned rows can exist for up to a day.
- **Replaces**: #6268, #6269, #6272, #6274 and #6414, all closed.

### ADR-2: One cost model run per provider and month

- **Date**: 2026-11-06; the default since #6504 (2026-12-11).
- **Context**: each writer deletes its dates and inserts them again. Two overlapping runs could both
  keep their rows and double the cost. This also affected the legacy path (COST-8575).
- **Decision**: a PostgreSQL advisory lock per provider and billing month for the whole run. A run
  waits up to 2 minutes, then hands its dates to the delayed task queue.
- **Alternatives**: a lock in every writer. Rejected: runs could still mix old and new rates between
  steps, and every new writer would have to remember the lock.
- **Consequences**: different months still run in parallel; the earlier per-writer lock was removed.

### ADR-3: `rates_to_usage` is kept between runs

- **Date**: 2026-11-11.
- **Context**: deleting the rows at the end of each run would make most of the cleanup unnecessary.
- **Decision**: keep them. The GPU distribution covers a whole month and reads rows written by earlier
  runs.
- **Consequences**: the cleanup from ADR-1 is needed, and the table must be sized before production.

### ADR-4: The API does not expose `rate_id`

- **Date**: 2026-11-04.
- **Decision**: `custom_name` is a rate's only identity in the API.
- **Why**: no client needs the ID, and FedRAMP CM-7 asks for the least functionality.
- **Consequences**: renaming a rate is a delete and a create.

### ADR-5: Metering is stored in `rates_to_usage`

- **Date**: 2026-11-30, agreed with product.
- **Context**: service providers bill their tenants from quantities. The pipeline already computed
  each quantity but stored only its product with the rate.
- **Decision**: store metric, quantity and rate on the same row. The rate is stored as applied, so a
  later price change does not rewrite history.
- **Alternatives**: a separate metering table or a "metering only" mode. Rejected: the granularity is the
  same.
- **Consequences**: three nullable columns, no extra pass over the data.

### ADR-6: Monthly rates meter fractions of a month

- **Date**: 2026-12-08, product; part-month proration confirmed by engineering.
- **Decision**: a node present for a whole month meters 1 node-month, spread over the days and projects.
  A node added mid-month meters only its days, as its cost does today.
- **Consequences**: one unit per metric, and quantities add up over days and projects.

### ADR-7: Rates of 0 are metered and shown by default

- **Date**: 2026-12-08, product.
- **Context**: many metering users set no prices.
- **Decision**: a rate of 0 writes rows at cost 0, on the RTU path only. The daily summary skips them.
- **Consequences**: existing reports keep the same rows and costs. Rates of 0 count toward sizing.

### ADR-8: No tiered rates

- **Date**: 2026-12-13.
- **Context**: the API accepts tiers, but only the first tier has been charged since 2020, and no
  current production price list has more than one.
- **Decision**: meter with the rate that is charged. Evidence:
  [tiered-rates.md](../../docs/architecture/cost-breakdown/tiered-rates.md).

### ADR-9: Inner nodes of the breakdown have no metering

- **Date**: 2026-11-30 (design), implemented 2026-12-13.
- **Why**: an inner node combines core-hours, GiB-hours and node-months, which cannot be added.
- **Consequences**: overhead and markup leaves have no metering either; they are shares of cost, not
  usage.

### ADR-10: One flag, and small PRs instead of merging the branch

- **Date**: 2026-11-06 (small PRs), 2026-11-30 (no separate metering flag).
- **Decision**: everything stays behind the existing RTU flag. Migrations and code go in separate PRs.
- **Why**: the constraints can only be dropped once the explicit deletes run in production, so one
  merge cannot ship everything safely.

### Proposed, not decided

| Topic | Proposal |
|---|---|
| Phase one | Hardening and the breakdown API first; metering as phase two |
| Shared capacity | Show a node's or cluster's full capacity, labelled with the resource it belongs to, rather than splitting it between projects |
| Flag in stage before metering is merged | Possible, but rows written before metering have no quantities and need a recalculation. The earlier plan was to merge metering first |

## Deployment plan

This plan is a proposal; no PR has been opened yet.

Merging to `main` deploys to stage automatically. Production releases are manual, on Mondays and
Thursdays. The RTU flag stays off through all three releases.

```mermaid
flowchart TD
    subgraph R1["Release 1"]
        P1["PR 1: explicit deletes, cleanup task, sweep"]
        P2["PR 2: rebuild the breakdown only in the cost model run"]
        P3["PR 3: full-month GPU distribution"]
        P4["PR 4: migration, wider breakdown paths"]
    end
    subgraph R2["Release 2"]
        P5["PR 5: migration, drop rate and cost model FKs"]
        P6["PR 6: migration, drop report period and source FKs"]
        P7["PR 7: breakdown API"]
        P8["PR 8: migration, metering columns (phase two)"]
    end
    subgraph R3["Release 3"]
        P9["PR 9: metering writers and API fields (phase two)"]
    end
    P1 --> P5
    P1 --> P6
    P4 --> P7
    P8 --> P9
    P7 --> P9
    R3 --> G["Sizing and RTU testing done"]
    G --> S["Flag on in stage"]
    S --> C["Flag on in production, small tenants first"]
```

### PRs

| PR | Branch commits | Effect while the flag is off |
|---|---|---|
| 1 | `2737c6ec2`, `30f48961d`, code part of `50fc635d6`, `ab81c7d4e` | Source deletes, retention purges and rate deletes run extra deletes that find nothing. The sweep skips every tenant |
| 2 | `f39d7c7fa` | Summaries stop rebuilding a breakdown that is empty |
| 3 | `939d1f507`, `f363cbe8b`, `08c98e3ce` | Runs on the 2nd also lock the previous month |
| 4 | migration part of `d8bc97d4e` | None |
| 5 | `bbeedb3d0` | None, the table is empty |
| 6 | migration part of `50fc635d6` | None, the table is empty |
| 7 | `a86c08cc9`, code part of `d8bc97d4e`, `2ecfde894`, `22cae996d`, `a9c76e8bc`, `ffb68a3ca`, `9b9e6704e` | A new endpoint that returns no data |
| 8 | `031f2adb1` and `32c1bd2d2` as one migration | None |
| 9 | the remaining `[COST-7529]` commits | None |

The lists name the main commits; small follow-up fixes to the same code go with them.

### Rules

- **PR 1 must be in production before PRs 5 and 6.** Without it, removing the foreign keys would leave
  rows of deleted rates and sources behind.
- **Migration numbers are assigned when a PR is cut.** PR 4 ships first, so it becomes the next free
  number instead of `0357`, and the others follow.
- **Only PRs 1, 2 and 3 change code that runs today.** They need smoke tests that cover OpenShift and
  cost models.
- PRs are cut from `main`. Nothing from `dev/rtu-hardening/` goes into them.

### Turning the flag on

1. Finish the items in [Before the flag goes on](#before-the-flag-goes-on).
2. In stage, change the strategy to selected tenants, enable it, and recalculate at least the current
   and previous month.
3. Check that the daily summary costs are the same as before, that the breakdown adds up to them, and
   that no calculation fails. Include the 1st to 3rd of a month, when the previous month is finalized.
4. In production, create the flag and start with small tenants. Watch run duration
   (`RTU_POPULATE_DURATION`, `RTU_AGGREGATE_DURATION`, `RTU_MARKUP_DURATION`) and table size. Leave the
   tenants with the most labels for last.

### Rollback

| Situation | Action |
|---|---|
| Problem after the flag is on | Turn the flag off and recalculate the affected months. The legacy path writes the daily summary again and clears the breakdown for those dates |
| Problem in PR 1, 2, 3, 7 or 9 | Release the previous version. Once PRs 5 and 6 are in production, do not go back to a version without PR 1 |
| Problem in a migration | PRs 4 and 8 only widen or add columns, so older code keeps working. PRs 5 and 6 only remove constraints |

## Evidence

| Date | Where | Result |
|---|---|---|
| 2026-11-03 to 11-06 | Ephemeral | Deleting rates, cost models and sources removes exactly their rows. Overlapping runs do not double costs. The attempts to delete a rate exactly during its insert did not hit that moment; a database test covers it |
| 2026-12-13 | CI on #6425 | Passed on `e7daf6a78` |
| 2026-12-13 | Ephemeral, two clusters, two months | 15 metrics, every row metered. Adding two rates of 0 left all costs unchanged |
| 2027-01-02 | Local, merged with `main`, on-prem mode | 1,393 tests, 17 failures: 11 are the known on-prem mode failures (Hive partitions, Trino infrastructure map, GPU distribution timing, expired data purge), 6 also fail on plain `main` |
| 2027-01-02 | On-prem lab (ARM, OpenShift 4.22), real cluster data | Migrations up to `0359` applied. RTU, daily summary, breakdown leaves and breakdown root all total 363.648119. Rates of 0 show usage at cost 0 |

The lab run covers one day of data from one cluster, without tag, VM or GPU rates. The API was called
inside the cluster, not through the gateway or the UI.

The lab image also contained `main`, #6549, #6538 and a change that turns the flag on. That
combination is not on this branch.

## Where to find more

| Topic | Document |
|---|---|
| Findings, work log, history of every decision | [rtu-race-map.md](rtu-race-map.md) |
| Test plan, invariants and results | [test-plan.md](test-plan.md) |
| Setup and tools | [README.md](README.md) |
| Metering design | [metering.md](../../docs/architecture/cost-breakdown/metering.md) |
| Breakdown API | [api-and-frontend.md](../../docs/architecture/cost-breakdown/api-and-frontend.md) |
| SQL pipeline | [sql-pipeline.md](../../docs/architecture/cost-breakdown/sql-pipeline.md) |
| Open design concerns | [open-concerns.md](../../docs/architecture/cost-breakdown/open-concerns.md) |
| QE plan | [qe-test-plan-cost-breakdown.md](../../docs/tests/COST-7249/qe-test-plan-cost-breakdown.md) |

Where this overview and the work log disagree on the PR split or the shipping order, this overview is
newer.
