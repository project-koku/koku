-- insert_catalog_sku_rates_to_usage.sql (PRD-COST-8021 §6)
--
-- Single-pass rhcm_sku Catalog SKU rating and classic-rate suppression on
-- OpenShift / KubeVirt RTU rows (rates_to_usage):
--   1. Matches pod_labels->>'rhcm_sku' (VM / pod), volume_labels->>'rhcm_sku' (PVC),
--      and all_labels->>'rhcm_sku' (node) against the winning effective Price List's
--      enabled catalog items (v1_effective_catalog_rates).
--   2. Emits catalog_sku rows into rates_to_usage (metric_type = 'catalog_sku',
--      monthly_cost_type = 'Catalog_SKU', catalog_item_uuid = ci.uuid).
--   3. Suppresses classic usage/monthly/tag rates on:
--      - SKU-matched VMs and ALL of their virt-launcher pods (matched by
--        vm_kubevirt_io_name even if the pod did not inherit rhcm_sku).
--      - Included boot PVCs (volume_labels->>'rhcm_sku' = vm_sku AND
--        volume_labels->>'vm_kubevirt_io_name' = vm_name). Extra unlabeled PVCs
--        keep classic storage cost!
--      - Extra labeled PVCs matched to an object_type='PVC' catalog SKU.
--      - SKU-matched Pods (never virt-launcher pods) and SKU-matched Nodes.
--
-- Parameters:
--   schema, start_date, end_date, source_uuid, report_period_id, cost_model_id

-- Step 0: Delete stale catalog_sku rows for this window before repopulating.
DELETE FROM {{schema | sqlsafe}}.rates_to_usage
WHERE usage_start >= {{start_date}}::date
  AND usage_start <= {{end_date}}::date
  AND source_uuid = {{source_uuid}}::uuid
  AND report_period_id = {{report_period_id}}
  AND metric_type = 'catalog_sku';

-- Step 1: Materialize matched SKU resources for this provider & date range in one pass.
CREATE TEMP TABLE IF NOT EXISTS tmp_matched_sku_resources (
    usage_start       DATE,
    object_type       VARCHAR(16),
    external_sku      VARCHAR(255),
    catalog_item_uuid UUID,
    item_name         VARCHAR(255),
    measurement       VARCHAR(16),
    rate              NUMERIC(33, 15),
    cost_type         VARCHAR(20),
    vm_name           TEXT,
    namespace         TEXT,
    node              TEXT,
    persistentvolumeclaim TEXT,
    cluster_id        TEXT,
    cluster_alias     TEXT,
    data_source       VARCHAR(63),
    pod_labels        JSONB,
    volume_labels     JSONB,
    all_labels        JSONB,
    cost_category_id  INTEGER,
    daily_cost        NUMERIC(33, 15)
) ON COMMIT DROP;
TRUNCATE TABLE tmp_matched_sku_resources;

WITH effective_pl AS (
    SELECT pcm.price_list_id
    FROM {{schema | sqlsafe}}.price_list_cost_model_map pcm
    JOIN {{schema | sqlsafe}}.price_list pl ON pcm.price_list_id = pl.uuid
    WHERE pcm.cost_model_id = {{cost_model_id}}::uuid
      AND pl.effective_start_date <= {{start_date}}::date
      AND pl.effective_end_date >= {{start_date}}::date
    ORDER BY pcm.priority ASC
    LIMIT 1
),
active_sku_rates AS (
    SELECT
        ci.uuid AS catalog_item_uuid,
        ci.external_sku,
        ci.name AS item_name,
        ci.object_type,
        cir.measurement,
        cir.rate,
        cir.cost_type
    FROM {{schema | sqlsafe}}.cost_model_catalog_item_rate cir
    JOIN effective_pl epl ON epl.price_list_id = cir.price_list_id
    JOIN {{schema | sqlsafe}}.cost_model_catalog_item ci ON ci.uuid = cir.catalog_item_id
    JOIN {{schema | sqlsafe}}.cost_model_catalog c ON c.uuid = ci.catalog_id
    WHERE c.enabled = TRUE
      AND c.deleted_at IS NULL
      AND ci.deleted_at IS NULL
),
matched_vms AS (
    SELECT
        lids.usage_start,
        'VM'::varchar(16) AS object_type,
        r.external_sku,
        r.catalog_item_uuid,
        r.item_name,
        r.measurement,
        r.rate,
        r.cost_type,
        lids.pod_labels->>'vm_kubevirt_io_name' AS vm_name,
        lids.namespace,
        MAX(lids.node) AS node,
        NULL::text AS persistentvolumeclaim,
        lids.cluster_id,
        MAX(lids.cluster_alias) AS cluster_alias,
        'Pod'::varchar(63) AS data_source,
        MIN(lids.pod_labels::text)::jsonb AS pod_labels,
        NULL::jsonb AS volume_labels,
        MIN(lids.all_labels::text)::jsonb AS all_labels,
        MAX(lids.cost_category_id) AS cost_category_id,
        CASE
            WHEN r.measurement = 'hour' THEN
                COALESCE(
                    NULLIF(SUM(COALESCE(lids.pod_usage_cpu_core_hours, 0)), 0),
                    24.0
                ) * r.rate
            ELSE
                r.rate / EXTRACT(DAY FROM (date_trunc('month', lids.usage_start) + interval '1 month - 1 day'))::numeric
        END AS daily_cost
    FROM {{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary lids
    JOIN active_sku_rates r
        ON r.object_type = 'VM'
        AND lids.pod_labels->>'rhcm_sku' = r.external_sku
    WHERE lids.usage_start >= {{start_date}}::date
      AND lids.usage_start <= {{end_date}}::date
      AND lids.source_uuid = {{source_uuid}}::uuid
      AND lids.report_period_id = {{report_period_id}}
      AND lids.data_source = 'Pod'
      AND lids.cost_model_rate_type IS NULL
      AND lids.pod_labels->>'vm_kubevirt_io_name' IS NOT NULL
    GROUP BY
        lids.usage_start, r.external_sku, r.catalog_item_uuid, r.item_name,
        r.measurement, r.rate, r.cost_type,
        lids.pod_labels->>'vm_kubevirt_io_name', lids.namespace, lids.cluster_id
),
matched_pods AS (
    SELECT
        lids.usage_start,
        'pod'::varchar(16) AS object_type,
        r.external_sku,
        r.catalog_item_uuid,
        r.item_name,
        r.measurement,
        r.rate,
        r.cost_type,
        NULL::text AS vm_name,
        lids.namespace,
        lids.node,
        NULL::text AS persistentvolumeclaim,
        lids.cluster_id,
        MAX(lids.cluster_alias) AS cluster_alias,
        'Pod'::varchar(63) AS data_source,
        MIN(lids.pod_labels::text)::jsonb AS pod_labels,
        NULL::jsonb AS volume_labels,
        MIN(lids.all_labels::text)::jsonb AS all_labels,
        MAX(lids.cost_category_id) AS cost_category_id,
        CASE
            WHEN r.measurement = 'hour' THEN
                GREATEST(SUM(COALESCE(lids.pod_usage_cpu_core_hours, 0)), 0) * r.rate
            ELSE
                r.rate / EXTRACT(DAY FROM (date_trunc('month', lids.usage_start) + interval '1 month - 1 day'))::numeric
        END AS daily_cost
    FROM {{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary lids
    JOIN active_sku_rates r
        ON r.object_type = 'pod'
        AND lids.pod_labels->>'rhcm_sku' = r.external_sku
    WHERE lids.usage_start >= {{start_date}}::date
      AND lids.usage_start <= {{end_date}}::date
      AND lids.source_uuid = {{source_uuid}}::uuid
      AND lids.report_period_id = {{report_period_id}}
      AND lids.data_source = 'Pod'
      AND lids.cost_model_rate_type IS NULL
      -- PRD: virt-launcher pods are never treated as Pod SKUs
      AND lids.pod_labels->>'vm_kubevirt_io_name' IS NULL
    GROUP BY
        lids.usage_start, r.external_sku, r.catalog_item_uuid, r.item_name,
        r.measurement, r.rate, r.cost_type,
        lids.namespace, lids.node, lids.cluster_id
),
matched_pvcs AS (
    SELECT
        lids.usage_start,
        'PVC'::varchar(16) AS object_type,
        r.external_sku,
        r.catalog_item_uuid,
        r.item_name,
        r.measurement,
        r.rate,
        r.cost_type,
        lids.volume_labels->>'vm_kubevirt_io_name' AS vm_name,
        lids.namespace,
        MAX(lids.node) AS node,
        lids.persistentvolumeclaim,
        lids.cluster_id,
        MAX(lids.cluster_alias) AS cluster_alias,
        'Storage'::varchar(63) AS data_source,
        NULL::jsonb AS pod_labels,
        MIN(lids.volume_labels::text)::jsonb AS volume_labels,
        MIN(lids.all_labels::text)::jsonb AS all_labels,
        MAX(lids.cost_category_id) AS cost_category_id,
        r.rate / EXTRACT(DAY FROM (date_trunc('month', lids.usage_start) + interval '1 month - 1 day'))::numeric AS daily_cost
    FROM {{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary lids
    JOIN active_sku_rates r
        ON r.object_type = 'PVC'
        AND lids.volume_labels->>'rhcm_sku' = r.external_sku
    WHERE lids.usage_start >= {{start_date}}::date
      AND lids.usage_start <= {{end_date}}::date
      AND lids.source_uuid = {{source_uuid}}::uuid
      AND lids.report_period_id = {{report_period_id}}
      AND lids.data_source = 'Storage'
      AND lids.cost_model_rate_type IS NULL
      -- Exclude included boot PVCs whose rhcm_sku matches their owning SKU-matched VM
      AND NOT EXISTS (
          SELECT 1 FROM matched_vms mv
          WHERE mv.usage_start = lids.usage_start
            AND mv.namespace = lids.namespace
            AND mv.vm_name = lids.volume_labels->>'vm_kubevirt_io_name'
            AND mv.external_sku = lids.volume_labels->>'rhcm_sku'
      )
    GROUP BY
        lids.usage_start, r.external_sku, r.catalog_item_uuid, r.item_name,
        r.measurement, r.rate, r.cost_type,
        lids.volume_labels->>'vm_kubevirt_io_name', lids.namespace, lids.persistentvolumeclaim, lids.cluster_id
),
matched_nodes AS (
    SELECT
        lids.usage_start,
        'node'::varchar(16) AS object_type,
        r.external_sku,
        r.catalog_item_uuid,
        r.item_name,
        r.measurement,
        r.rate,
        r.cost_type,
        NULL::text AS vm_name,
        MAX(lids.namespace) AS namespace,
        lids.node,
        NULL::text AS persistentvolumeclaim,
        lids.cluster_id,
        MAX(lids.cluster_alias) AS cluster_alias,
        'Pod'::varchar(63) AS data_source,
        NULL::jsonb AS pod_labels,
        NULL::jsonb AS volume_labels,
        MIN(lids.all_labels::text)::jsonb AS all_labels,
        MAX(lids.cost_category_id) AS cost_category_id,
        r.rate / EXTRACT(DAY FROM (date_trunc('month', lids.usage_start) + interval '1 month - 1 day'))::numeric AS daily_cost
    FROM {{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary lids
    JOIN active_sku_rates r
        ON r.object_type = 'node'
        AND lids.all_labels->>'rhcm_sku' = r.external_sku
    WHERE lids.usage_start >= {{start_date}}::date
      AND lids.usage_start <= {{end_date}}::date
      AND lids.source_uuid = {{source_uuid}}::uuid
      AND lids.report_period_id = {{report_period_id}}
      AND lids.node IS NOT NULL
      AND lids.node != ''
      AND lids.cost_model_rate_type IS NULL
    GROUP BY
        lids.usage_start, r.external_sku, r.catalog_item_uuid, r.item_name,
        r.measurement, r.rate, r.cost_type,
        lids.node, lids.cluster_id
)
INSERT INTO tmp_matched_sku_resources
SELECT * FROM matched_vms
UNION ALL
SELECT * FROM matched_pods
UNION ALL
SELECT * FROM matched_pvcs
UNION ALL
SELECT * FROM matched_nodes;

-- Step 2: Suppress classic RTU rows on SKU-matched VMs, their virt-launcher pods,
--         their included boot PVCs, SKU-matched extra PVCs, Pods, and Nodes.
--         Extra unlabeled PVCs attached to a SKU-matched VM are intentionally preserved!
DELETE FROM {{schema | sqlsafe}}.rates_to_usage rtu
WHERE rtu.usage_start >= {{start_date}}::date
  AND rtu.usage_start <= {{end_date}}::date
  AND rtu.source_uuid = {{source_uuid}}::uuid
  AND rtu.report_period_id = {{report_period_id}}
  AND rtu.metric_type NOT IN ('catalog_sku', 'markup')
  AND (
      -- Suppress classic Pod/VM rates on SKU-matched VM and its virt-launcher pods
      EXISTS (
          SELECT 1 FROM tmp_matched_sku_resources m
          WHERE m.object_type = 'VM'
            AND m.usage_start = rtu.usage_start
            AND m.namespace = rtu.namespace
            AND rtu.data_source = 'Pod'
            AND rtu.pod_labels->>'vm_kubevirt_io_name' = m.vm_name
      )
      -- Suppress classic Storage rates on INCLUDED boot PVC (matching VM rhcm_sku + vm_kubevirt_io_name)
      OR EXISTS (
          SELECT 1 FROM tmp_matched_sku_resources m
          WHERE m.object_type = 'VM'
            AND m.usage_start = rtu.usage_start
            AND m.namespace = rtu.namespace
            AND rtu.data_source = 'Storage'
            AND rtu.volume_labels->>'vm_kubevirt_io_name' = m.vm_name
            AND rtu.volume_labels->>'rhcm_sku' = m.external_sku
      )
      -- Suppress classic Storage rates on SKU-matched extra labeled PVCs
      OR EXISTS (
          SELECT 1 FROM tmp_matched_sku_resources m
          WHERE m.object_type = 'PVC'
            AND m.usage_start = rtu.usage_start
            AND m.namespace = rtu.namespace
            AND rtu.data_source = 'Storage'
            AND rtu.persistentvolumeclaim = m.persistentvolumeclaim
      )
      -- Suppress classic Pod rates on SKU-matched Pods (excluding virt-launcher)
      OR EXISTS (
          SELECT 1 FROM tmp_matched_sku_resources m
          WHERE m.object_type = 'pod'
            AND m.usage_start = rtu.usage_start
            AND m.namespace = rtu.namespace
            AND rtu.data_source = 'Pod'
            AND rtu.pod_labels->>'vm_kubevirt_io_name' IS NULL
            AND rtu.pod_labels->>'rhcm_sku' = m.external_sku
      )
      -- Suppress classic Node rates on SKU-matched Nodes
      OR EXISTS (
          SELECT 1 FROM tmp_matched_sku_resources m
          WHERE m.object_type = 'node'
            AND m.usage_start = rtu.usage_start
            AND rtu.node = m.node
      )
  );

-- Step 3: Insert catalog_sku rows into rates_to_usage.
INSERT INTO {{schema | sqlsafe}}.rates_to_usage (
    uuid,
    cost_model_id,
    report_period_id,
    source_uuid,
    usage_start,
    usage_end,
    node,
    namespace,
    cluster_id,
    cluster_alias,
    data_source,
    persistentvolumeclaim,
    pod_labels,
    volume_labels,
    all_labels,
    label_hash,
    custom_name,
    metric_type,
    cost_model_rate_type,
    monthly_cost_type,
    calculated_cost,
    cost_category_id,
    rate_id,
    catalog_item_uuid
)
SELECT
    uuid_generate_v4(),
    {{cost_model_id}}::uuid,
    {{report_period_id}},
    {{source_uuid}}::uuid,
    m.usage_start,
    m.usage_start,
    m.node,
    m.namespace,
    m.cluster_id,
    m.cluster_alias,
    m.data_source,
    m.persistentvolumeclaim,
    m.pod_labels,
    m.volume_labels,
    m.all_labels,
    encode(sha256(convert_to(COALESCE(m.pod_labels::text, '')
        || '|' || COALESCE(m.volume_labels::text, '')
        || '|' || COALESCE(m.all_labels::text, ''), 'UTF8')), 'hex'),
    LEFT(m.item_name, 50),
    'catalog_sku',
    m.cost_type,
    'Catalog_SKU',
    m.daily_cost,
    m.cost_category_id,
    NULL::uuid,
    m.catalog_item_uuid
FROM tmp_matched_sku_resources m;
