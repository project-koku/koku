# Catalog SKU (`rhcm_sku`) RTU Suppression & Distribution Exclusion

How OpenShift and OpenShift Virtualization (KubeVirt) resources tagged with `rhcm_sku` are rated from active **Catalog SKU** price-list rates without double-counting classic cost-model rates or leaking into cluster overhead distribution.

See also: [Price Lists README](./README.md) · [Calculation and Resolution](./calculation-and-resolution.md)

---

## Pipeline placement

```mermaid
flowchart LR
    A[Classic RTU rates<br/>usage, monthly, VM, tags] --> B[Catalog SKU pass<br/>insert_catalog_sku_rates_to_usage.sql]
    B --> C[Cost distribution<br/>distribute_*_rtu.sql<br/>excludes catalog_sku]
    C --> D[Daily summary rollup<br/>aggregate_rates_to_daily_summary.sql]
    D --> E[Markup + UI summaries +<br/>/reports/catalog/costs/]
```

Triggered per month inside [`OCPCostModelCostUpdater._update_catalog_sku_rates_to_usage`](../../../koku/masu/processor/ocp/ocp_cost_model_cost_updater.py#L1095-L1124) → [`OCPReportDBAccessor.populate_catalog_sku_rates_to_usage`](../../../koku/masu/database/ocp_report_db_accessor.py#L1496-L1511). When the effective price list has no active `CatalogItemRate` rows from enabled catalogs, the pass returns immediately.

---

## Layer 1: Classic RTU suppression

Implemented in [`insert_catalog_sku_rates_to_usage.sql`](../../../koku/masu/database/sql/openshift/cost_model/usage_rates/insert_catalog_sku_rates_to_usage.sql):

1. **Match active SKUs** ([lines 55–262](../../../koku/masu/database/sql/openshift/cost_model/usage_rates/insert_catalog_sku_rates_to_usage.sql#L55-L262)) into `TEMP TABLE tmp_matched_sku_resources` against the winning effective `PriceList` (`priority ASC`, covering `start_date`) and enabled, non-deleted catalogs:
   - `VM`: `pod_labels->>'rhcm_sku' = external_sku` **and** `pod_labels->>'vm_kubevirt_io_name' IS NOT NULL`.
   - `pod`: `pod_labels->>'rhcm_sku' = external_sku` **and** `pod_labels->>'vm_kubevirt_io_name' IS NULL` (`virt-launcher` pods are never rated as Pod SKUs).
   - `PVC`: `volume_labels->>'rhcm_sku' = external_sku` on `data_source = 'Storage'`, excluding boot PVCs whose `(usage_start, namespace, vm_kubevirt_io_name, rhcm_sku)` already matched a `VM` SKU.
   - `node`: `all_labels->>'rhcm_sku' = external_sku` where `node IS NOT NULL AND node != ''`.

2. **Suppress overlapping classic RTU rows** ([lines 267–319](../../../koku/masu/database/sql/openshift/cost_model/usage_rates/insert_catalog_sku_rates_to_usage.sql#L267-L319)) via `DELETE FROM rates_to_usage` with `metric_type NOT IN ('catalog_sku', 'markup')`:

   | Resource | Classic RTU rows | Replacement row | Notes |
   |---|---|---|---|
   | Matched KubeVirt VM & all its `virt-launcher` pods | **Suppressed** | `catalog_sku` (VM) | Matches `rtu.pod_labels->>'vm_kubevirt_io_name' = m.vm_name` even if the pod lacks `rhcm_sku` |
   | Included boot PVC of matched VM | **Suppressed** | Covered by VM SKU | Requires both `vm_kubevirt_io_name = m.vm_name` and `rhcm_sku = m.external_sku` |
   | Extra **unlabeled** PVC on matched VM | **Preserved** | None | Add-on disk keeps classic storage cost |
   | Extra **labeled** PVC (`PVC` SKU) | **Suppressed** | `catalog_sku` (PVC) | Matched independently as `object_type = 'PVC'` |
   | Matched regular Pod (`pod` SKU) | **Suppressed** | `catalog_sku` (Pod) | Only where `vm_kubevirt_io_name IS NULL` |
   | Regular unlabeled Pod / mismatched `object_type` / unrated SKU | **Preserved** | None | Classic billing remains intact |
   | Matched Node (`node` SKU) | **Suppressed** | `catalog_sku` (Node) | Matches `rtu.node = m.node` |
   | `markup` rows | **Preserved** | N/A | Never deleted by SKU suppression |

3. **Insert `catalog_sku` rows** ([lines 322–375](../../../koku/masu/database/sql/openshift/cost_model/usage_rates/insert_catalog_sku_rates_to_usage.sql#L322-L375)) with `metric_type = 'catalog_sku'`, `monthly_cost_type = 'Catalog_SKU'`, and `catalog_item_uuid = ci.uuid`.

End-to-end verification lives in [`test_ocp_rhcm_sku_rtu_suppression_rules`](../../../koku/api/report/catalog/test_catalog_reporting.py#L152-L337).

---

## Layer 2: Distribution exclusion & summary routing

All six RTU distribution SQL templates exclude `metric_type = 'catalog_sku'` so SKU charges stay directly attributed and are never pulled into overhead redistribution pools:

- [`distribute_worker_cost_rtu.sql`](../../../koku/masu/database/sql/openshift/cost_model/distribute_cost/distribute_worker_cost_rtu.sql)
- [`distribute_platform_cost_rtu.sql`](../../../koku/masu/database/sql/openshift/cost_model/distribute_cost/distribute_platform_cost_rtu.sql)
- [`distribute_unattributed_storage_cost_rtu.sql`](../../../koku/masu/database/sql/openshift/cost_model/distribute_cost/distribute_unattributed_storage_cost_rtu.sql)
- [`distribute_unattributed_network_cost_rtu.sql`](../../../koku/masu/database/sql/openshift/cost_model/distribute_cost/distribute_unattributed_network_cost_rtu.sql)
- [`self_hosted_sql/.../distribute_unallocated_gpu_cost_rtu.sql`](../../../koku/masu/database/self_hosted_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql)
- [`trino_sql/.../distribute_unallocated_gpu_cost_rtu.sql`](../../../koku/masu/database/trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql)

In [`aggregate_rates_to_daily_summary.sql`](../../../koku/masu/database/sql/openshift/cost_model/usage_rates/aggregate_rates_to_daily_summary.sql#L136-L138) Step 3, `catalog_sku` rows roll into `cost_model_volume_cost` (for `Storage`) or `cost_model_cpu_cost` (for `VM`/`pod`/`node`). The unified [`CatalogCostReportView`](../../../koku/api/report/catalog/view.py#L97-L136) reads `rates_to_usage` where `metric_type = 'catalog_sku'` directly and merges those totals with Events catalog summaries.

---

## Known follow-ups

- **Hourly VM/pod quantity:** Currently multiplies hourly rates by `pod_usage_cpu_core_hours` (fallback `24.0` for VMs) rather than pure wall-clock VM uptime hours.
- **Monthly presence amortization:** OCP currently bills `rate / days_in_month` per day present in `lids`, whereas Events (`monthly_sku_presence`) amortizes `1 × monthly_rate` across every calendar day of the month even for partial-month presence.
- **Node suppression scope:** `rtu.node = m.node` currently suppresses all classic rows on a SKU-matched node; confirm whether tenant pod rates co-located on a SKU-priced node should stay suppressed or restrict deletion to `monthly_cost_type = 'Node'` / node-level classic rows.
