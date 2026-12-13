-- Metering (COST-7529): metric, metered_quantity (gpu-months) and rate_value
-- (the monthly rate as entered), with calculated_cost = metered_quantity * rate_value.
-- Phase 3: RTU INSERT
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
    metric,
    metered_quantity,
    rate_value
)
SELECT
    uuid_generate_v4() as uuid,
    {{cost_model_id}} AS cost_model_id,
    {{report_period_id}} as report_period_id,
    gpu.source::uuid as source_uuid,
    gpu.usage_start,
    gpu.usage_start as usage_end,
    gpu.node as node,
    gpu.namespace as namespace,
    {{cluster_id}} as cluster_id,
    {{cluster_alias}} as cluster_alias,
    'GPU' as data_source,
    NULL AS persistentvolumeclaim,
    NULL::jsonb AS pod_labels,
    NULL::jsonb AS volume_labels,
    jsonb_build_object(
        'gpu-model', gpu.gpu_model_name,
        'gpu-vendor', gpu.gpu_vendor_name,
        'gpu-memory-mib', gpu.gpu_memory_capacity_mib::varchar,
        'mig-profile', gpu.mig_profile,
        'mig-slice-count', gpu.mig_slice_count::varchar,
        'gpu-max-slices', gpu.gpu_max_slices::varchar,
        'mig-strategy', gpu.mig_strategy,
        'mig-memory-mib', gpu.mig_memory_capacity_mib::varchar,
        'gpu-mode', CASE WHEN NULLIF(gpu.mig_profile, '') IS NOT NULL THEN 'MIG' ELSE 'dedicated' END,
        'gpu-uuid', gpu.gpu_uuid,
        'mig-instance-id', gpu.mig_instance_id
    ) as all_labels,
    encode(sha256(decode(COALESCE((NULL::jsonb)::text, '') || '|' || COALESCE((NULL::jsonb)::text, '') || '|' || COALESCE(jsonb_build_object(
        'gpu-model', gpu.gpu_model_name,
        'gpu-vendor', gpu.gpu_vendor_name,
        'gpu-memory-mib', gpu.gpu_memory_capacity_mib::varchar,
        'mig-profile', gpu.mig_profile,
        'mig-slice-count', gpu.mig_slice_count::varchar,
        'gpu-max-slices', gpu.gpu_max_slices::varchar,
        'mig-strategy', gpu.mig_strategy,
        'mig-memory-mib', gpu.mig_memory_capacity_mib::varchar,
        'gpu-mode', CASE WHEN NULLIF(gpu.mig_profile, '') IS NOT NULL THEN 'MIG' ELSE 'dedicated' END,
        'gpu-uuid', gpu.gpu_uuid,
        'mig-instance-id', gpu.mig_instance_id
    )::text, ''), 'escape')), 'hex') AS label_hash,
    {{custom_name}} AS custom_name,
    {{metric_type}} AS metric_type,
    {{rate_type}} AS cost_model_rate_type,
    'Tag' AS monthly_cost_type,
    -- GPU cost calculation with MIG slice support:
    -- For MIG: (rate / days_in_month) * (uptime_seconds / 86400) * (slice_count / max_slices)
    -- For dedicated: (rate / days_in_month) * (uptime_seconds / 86400)
    {%- if rate is defined %}
    (CAST({{rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} AS decimal(24,9))) * (gpu.gpu_pod_uptime / 86400.0) *
        CASE
            WHEN gpu.mig_slice_count IS NOT NULL AND gpu.gpu_max_slices IS NOT NULL AND gpu.gpu_max_slices > 0
            THEN CAST(gpu.mig_slice_count AS decimal(24,9)) / CAST(gpu.gpu_max_slices AS decimal(24,9))
            ELSE 1.0
        END AS calculated_cost,
    {%- elif value_rates is defined %}
    CASE
        {%- for value, value_rate in value_rates.items() %}
        WHEN gpu.gpu_model_name = '{{value | sqlsafe}}'
        THEN (CAST({{value_rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} AS decimal(24,9))) * (gpu.gpu_pod_uptime / 86400.0) *
            CASE
                WHEN gpu.mig_slice_count IS NOT NULL AND gpu.gpu_max_slices IS NOT NULL AND gpu.gpu_max_slices > 0
                THEN CAST(gpu.mig_slice_count AS decimal(24,9)) / CAST(gpu.gpu_max_slices AS decimal(24,9))
                ELSE 1.0
            END
        {%- endfor %}
        {%- if default_rate is defined %}
        ELSE (CAST({{default_rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} AS decimal(24,9))) * (gpu.gpu_pod_uptime / 86400.0) *
            CASE
                WHEN gpu.mig_slice_count IS NOT NULL AND gpu.gpu_max_slices IS NOT NULL AND gpu.gpu_max_slices > 0
                THEN CAST(gpu.mig_slice_count AS decimal(24,9)) / CAST(gpu.gpu_max_slices AS decimal(24,9))
                ELSE 1.0
            END
        {%- else %}
        ELSE 0
        {%- endif %}
    END AS calculated_cost,
    {%- elif default_rate is defined %}
    (CAST({{default_rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} AS decimal(24,9))) * (gpu.gpu_pod_uptime / 86400.0) *
        CASE
            WHEN gpu.mig_slice_count IS NOT NULL AND gpu.gpu_max_slices IS NOT NULL AND gpu.gpu_max_slices > 0
            THEN CAST(gpu.mig_slice_count AS decimal(24,9)) / CAST(gpu.gpu_max_slices AS decimal(24,9))
            ELSE 1.0
        END AS calculated_cost,
    {%- else %}
    0 AS calculated_cost,
    {%- endif %}
    cat_ns.cost_category_id,
    {{rate_uuid}} AS rate_id,
    {{metric}} AS metric,
    -- gpu-months: GPU-days used (times the MIG slice share) / days in month
    (gpu.gpu_pod_uptime / 86400.0) *
        CASE
            WHEN gpu.mig_slice_count IS NOT NULL AND gpu.gpu_max_slices IS NOT NULL AND gpu.gpu_max_slices > 0
            THEN CAST(gpu.mig_slice_count AS decimal(24,9)) / CAST(gpu.gpu_max_slices AS decimal(24,9))
            ELSE 1.0
        END / CAST({{amortized_denominator}} AS decimal(24,9)) AS metered_quantity,
    {%- if rate is defined %}
    CAST({{rate}} AS decimal(24,9)) AS rate_value
    {%- elif value_rates is defined %}
    CASE
        {%- for value, value_rate in value_rates.items() %}
        WHEN gpu.gpu_model_name = '{{value | sqlsafe}}'
        THEN CAST({{value_rate}} AS decimal(24,9))
        {%- endfor %}
        {%- if default_rate is defined %}
        ELSE CAST({{default_rate}} AS decimal(24,9))
        {%- else %}
        ELSE 0
        {%- endif %}
    END AS rate_value
    {%- elif default_rate is defined %}
    CAST({{default_rate}} AS decimal(24,9)) AS rate_value
    {%- else %}
    0 AS rate_value
    {%- endif %}
FROM {{schema | sqlsafe}}.openshift_gpu_usage_line_items_daily AS gpu
LEFT JOIN {{schema | sqlsafe}}.reporting_ocp_cost_category_namespace AS cat_ns
    ON gpu.namespace LIKE cat_ns.namespace
WHERE gpu.usage_start >= DATE({{start_date}})
  AND gpu.usage_start <= DATE({{end_date}})
  AND gpu.source = {{source_uuid | string}}
  AND gpu.year = {{year}}
  AND gpu.month = {{month}}
  AND gpu.gpu_vendor_name = '{{tag_key | sqlsafe}}'
RETURNING 1;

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
    metric,
    metered_quantity,
    rate_value
)
WITH cte_unutilized_uptime_hours AS (
    -- MIG-aware unallocated GPU calculation per GPU model:
    -- total_gpu_slice_hours = node_uptime_hours * gpu_count * max_slices
    -- utilized_slice_hours = sum(pod_uptime * slice_count) / 3600
    -- unutilized_slice_hours = total_gpu_slice_hours - utilized_slice_hours
    --
    -- We use node_labels interval_start count to determine actual node uptime hours.
    -- We group by GPU model to handle nodes with multiple GPU types correctly.
    -- Each GPU model has its own max_slices value (e.g., A100=7, T4=1).
    SELECT
        node_ut.node,
        regexp_replace(COALESCE(gpu.gpu_model_name, (node_ut.node_labels::jsonb)->>'nvidia_com_gpu_product'), '[^a-zA-Z0-9]+', ' ', 'g') as model,
        node_ut.usage_start,
        gpu.max_slices_per_gpu as max_slices_per_gpu,
        -- Calculate unallocated slice-hours for this GPU model on this node
        -- total_capacity = node_uptime_hours * gpu_count * max_slices
        -- gpu_uuid is the physical GPU UUID, so count distinct gives physical GPU count
        CASE
            WHEN LOWER(TRIM((node_ut.node_labels::jsonb)->>'nvidia_com_mig_strategy')) IS NULL OR LOWER(TRIM((node_ut.node_labels::jsonb)->>'nvidia_com_mig_strategy')) = 'mixed'
                THEN count(node_ut.interval_start) * CAST(TRIM((node_ut.node_labels::jsonb)->>'nvidia_com_gpu_count') AS DECIMAL(33, 15)) * gpu.max_slices_per_gpu - coalesce(max(gpu.aggregated_slice_uptime), 0)
            WHEN LOWER(TRIM((node_ut.node_labels::jsonb)->>'nvidia_com_mig_strategy')) = 'single'
                THEN count(node_ut.interval_start) * CAST(TRIM((node_ut.node_labels::jsonb)->>'nvidia_com_gpu_count') AS DECIMAL(33, 15)) - coalesce(max(gpu.aggregated_slice_uptime), 0)
            ELSE 0
        END as unutilized_uptime
    FROM {{schema | sqlsafe}}.openshift_node_labels_line_items as node_ut
    LEFT JOIN (
        SELECT
            sum(gpu.gpu_pod_uptime * COALESCE(gpu.mig_slice_count, 1)) / 3600 as aggregated_slice_uptime,
            max(COALESCE(gpu.gpu_max_slices, 1)) as max_slices_per_gpu,
            -- gpu_uuid is the physical GPU UUID, so count distinct gives physical GPU count
            COUNT(DISTINCT gpu.gpu_uuid)::DECIMAL(33, 15) as physical_gpu_count,
            gpu.node,
            gpu.gpu_model_name,
            gpu.usage_start as interval_date
        FROM {{schema | sqlsafe}}.openshift_gpu_usage_line_items_daily as gpu
        WHERE gpu.source = {{source_uuid | string}}
            AND gpu.year = {{year}}
            AND gpu.month = {{month}}
            AND gpu.usage_start >= DATE({{start_date}})
            AND gpu.usage_start <= DATE({{end_date}})
            AND gpu.gpu_vendor_name = '{{tag_key | sqlsafe}}'
        GROUP BY gpu.node, gpu.gpu_model_name, gpu.usage_start
    ) AS gpu
        ON gpu.node = node_ut.node
        AND gpu.interval_date = node_ut.usage_start
    WHERE node_ut.usage_start >= DATE({{start_date}})
        AND node_ut.usage_start <= DATE({{end_date}})
        AND node_ut.month = {{month}}
        AND node_ut.year = {{year}}
        AND node_ut.source = {{source_uuid | string}}
        AND node_ut.node_labels like '%%"nvidia_com_gpu_present": "True"%%'
    GROUP BY node_ut.node, gpu.gpu_model_name, node_ut.usage_start, gpu.max_slices_per_gpu,
             gpu.physical_gpu_count, gpu.aggregated_slice_uptime, node_ut.node_labels
)
SELECT
    uuid_generate_v4() as uuid,
    {{cost_model_id}} AS cost_model_id,
    {{report_period_id}} as report_period_id,
    {{source_uuid}}::uuid as source_uuid,
    hrs.usage_start as usage_start,
    hrs.usage_start as usage_end,
    hrs.node,
    'GPU unallocated' as namespace,
    {{cluster_id}} as cluster_id,
    {{cluster_alias}} as cluster_alias,
    'GPU' as data_source,
    NULL AS persistentvolumeclaim,
    NULL::jsonb AS pod_labels,
    NULL::jsonb AS volume_labels,
    jsonb_build_object(
        'gpu-model', hrs.model,
        'max-slices-per-gpu', hrs.max_slices_per_gpu::varchar
    ) as all_labels,
    encode(sha256(decode(COALESCE((NULL::jsonb)::text, '') || '|' || COALESCE((NULL::jsonb)::text, '') || '|' || COALESCE(jsonb_build_object(
        'gpu-model', hrs.model,
        'max-slices-per-gpu', hrs.max_slices_per_gpu::varchar
    )::text, ''), 'escape')), 'hex') AS label_hash,
    {{custom_name}} AS custom_name,
    {{metric_type}} AS metric_type,
    {{rate_type}} AS cost_model_rate_type,
    'Tag' AS monthly_cost_type,
    -- Unallocated cost with MIG slice support:
    -- hourly_rate = rate / (days_in_month * 24)
    -- slice_hourly_rate = hourly_rate / max_slices
    -- unallocated_cost = slice_hourly_rate * unutilized_slice_hours
    {%- if rate is defined %}
    (CAST({{rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} * 24 * hrs.max_slices_per_gpu AS decimal(24,9))) * hrs.unutilized_uptime AS calculated_cost,
    {%- elif value_rates is defined %}
    CASE
        {%- for value, value_rate in value_rates.items() %}
        WHEN hrs.model = '{{value | sqlsafe}}'
        THEN (CAST({{value_rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} * 24 * hrs.max_slices_per_gpu AS decimal(24,9))) * hrs.unutilized_uptime
        {%- endfor %}
        {%- if default_rate is defined %}
        ELSE (CAST({{default_rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} * 24 * hrs.max_slices_per_gpu AS decimal(24,9))) * hrs.unutilized_uptime
        {%- else %}
        ELSE 0
        {%- endif %}
    END AS calculated_cost,
    {%- elif default_rate is defined %}
    (CAST({{default_rate}} AS decimal(24,9)) / CAST({{amortized_denominator}} * 24 * hrs.max_slices_per_gpu AS decimal(24,9))) * hrs.unutilized_uptime AS calculated_cost,
    {%- else %}
    0 AS calculated_cost,
    {%- endif %}
    NULL AS cost_category_id,
    {{rate_uuid}} AS rate_id,
    {{metric}} AS metric,
    -- gpu-months: unused slice-hours / (hours in month * slices per GPU)
    hrs.unutilized_uptime / CAST({{amortized_denominator}} * 24 * hrs.max_slices_per_gpu AS decimal(24,9)) AS metered_quantity,
    {%- if rate is defined %}
    CAST({{rate}} AS decimal(24,9)) AS rate_value
    {%- elif value_rates is defined %}
    CASE
        {%- for value, value_rate in value_rates.items() %}
        WHEN hrs.model = '{{value | sqlsafe}}'
        THEN CAST({{value_rate}} AS decimal(24,9))
        {%- endfor %}
        {%- if default_rate is defined %}
        ELSE CAST({{default_rate}} AS decimal(24,9))
        {%- else %}
        ELSE 0
        {%- endif %}
    END AS rate_value
    {%- elif default_rate is defined %}
    CAST({{default_rate}} AS decimal(24,9)) AS rate_value
    {%- else %}
    0 AS rate_value
    {%- endif %}
FROM cte_unutilized_uptime_hours as hrs
WHERE unutilized_uptime > 0
RETURNING 1;
