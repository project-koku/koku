DELETE FROM hive.{{schema | sqlsafe}}.managed_aws_openshift_disk_capacities_temp
WHERE ocp_source = {{ocp_provider_uuid}}
AND year = {{year}}
AND month = {{month}};


-- Developer notes
-- We can't use the aws_openshift_daily table to calcualte
-- the capacity because it has already aggregated cost per
-- each hour.
INSERT INTO hive.{{schema | sqlsafe}}.managed_aws_openshift_disk_capacities_temp (
    resource_id,
    capacity,
    usage_start,
    ocp_source,
    year,
    month
)
WITH cte_hours as (
    SELECT DAY(last_day_of_month({{start_date}})) * 24 as in_month
),
cte_ocp_filtered_resources as (
    select
        distinct aws.resource_id as resource_id,
        {{ocp_provider_uuid}} as ocp_source,
        DATE(aws.usage_start) as usage_start,
        aws.year as year,
        aws.month as month
    FROM hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp as aws
    JOIN hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary as ocp
        ON aws.usage_start = ocp.usage_start
        AND strpos(aws.resource_id, ocp.csi_volume_handle) != 0
        AND ocp.csi_volume_handle is not null
        AND ocp.csi_volume_handle != ''
    WHERE
        ocp.source_uuid = {{ocp_provider_uuid}}
        AND ocp.year = {{year}}
        AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar))
        AND aws.ocp_source = {{ocp_provider_uuid}}
        AND aws.source = {{cloud_provider_uuid}}
        AND aws.year = {{year}}
        AND aws.month = {{month}}
),
-- Capacity must use only EBS storage (VolumeUsage) line items.
-- Provisioned throughput/IOPS CUR rows use different units/rates; MAX(cost)/MAX(rate)
-- across usagetypes pairs storage cost with throughput rate and can inflate capacity
-- by ~512x or round to 0 (COST-8328). Baseline volumes can also get $0 / nonzero-rate
-- VolumeP-* rows when another provisioned volume exists in the account/region.
calculated_capacity AS (
    SELECT
        aws.lineitem_resourceid as resource_id,
        ROUND(MAX(aws.lineitem_unblendedcost) / (MAX(aws.lineitem_unblendedrate) / MAX(hours.in_month))) AS capacity,
        ocpaws.usage_start,
        {{ocp_provider_uuid}} as ocp_source,
        {{year}} as year,
        {{month}} as month
    FROM hive.{{schema | sqlsafe}}.aws_line_items as aws
    INNER JOIN cte_ocp_filtered_resources as ocpaws
        ON aws.lineitem_resourceid = ocpaws.resource_id
        AND DATE(aws.lineitem_usagestartdate) = ocpaws.usage_start
    CROSS JOIN cte_hours as hours
    WHERE aws.year = {{year}}
    AND aws.month = {{month}}
    AND aws.source = {{cloud_provider_uuid}}
    AND aws.lineitem_usagetype LIKE '%EBS:VolumeUsage%'
    GROUP BY aws.lineitem_resourceid, ocpaws.usage_start
)
SELECT *
FROM calculated_capacity
WHERE capacity > 0
;

DELETE FROM hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary_temp
WHERE ocp_source = {{ocp_provider_uuid}}
AND source = {{cloud_provider_uuid}}
AND year = {{year}}
AND month = {{month}};

-- Storage disk resource id matching
-- Algorhtim:
-- (PV Capacity) / Disk Capacity * Cost of Disk
-- PV without PVCs are unattributed storage
INSERT INTO hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary_temp (
    row_uuid,
    cluster_id,
    cluster_alias,
    data_source,
    namespace,
    node,
    persistentvolumeclaim,
    persistentvolume,
    storageclass,
    resource_id,
    usage_start,
    usage_end,
    product_code,
    product_family,
    instance_type,
    usage_account_id,
    availability_zone,
    region,
    unit,
    usage_amount,
    currency_code,
    unblended_cost,
    markup_cost,
    blended_cost,
    markup_cost_blended,
    savingsplan_effective_cost,
    markup_cost_savingsplan,
    calculated_amortized_cost,
    markup_cost_amortized,
    pod_labels,
    volume_labels,
    tags,
    aws_cost_category,
    cost_category_id,
    resource_id_matched,
    source,
    ocp_source,
    year,
    month
)
SELECT  cast(uuid() as varchar) as row_uuid, -- need a new uuid or it will deduplicate
    max(ocp.cluster_id) as cluster_id,
    max(ocp.cluster_alias) as cluster_alias,
    'Storage' as data_source,
    CASE
        WHEN max(ocp.persistentvolumeclaim) = ''
            THEN 'Storage unattributed'
        ELSE max(ocp.namespace)
    END as namespace,
    max(ocp.node) as node,
    max(ocp.persistentvolumeclaim) as persistentvolumeclaim,
    max(ocp.persistentvolume) as persistentvolume,
    max(ocp.storageclass) as storageclass,
    max(aws.resource_id) as resource_id,
    max(aws.usage_start) as usage_start,
    max(aws.usage_start) as usage_end,
    max(aws.product_code) as product_code,
    max(aws.product_family) as product_family,
    max(aws.instance_type) as instance_type,
    max(aws.usage_account_id) as usage_account_id,
    max(aws.availability_zone) as availability_zone,
    max(aws.region) as region,
    max(aws.unit) as unit,
    CASE
        WHEN max(ocp.persistentvolumeclaim) = ''
            THEN cast(NULL as double)
        ELSE max(aws.usage_amount)
    END as usage_amount,
    max(aws.currency_code) as currency_code,
    max(ocp.persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.unblended_cost)  as unblended_cost,
    (max(persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.unblended_cost)) * cast({{markup}} as decimal(24,9)) as markup_cost,
    max(ocp.persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.blended_cost)  as blended_cost,
    (max(persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.blended_cost)) * cast({{markup}} as decimal(24,9)) as markup_cost_blended,
    max(ocp.persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.savingsplan_effective_cost)  as savingsplan_effective_cost,
    (max(persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.savingsplan_effective_cost)) * cast({{markup}} as decimal(24,9)) as markup_cost_savingsplan,
    max(ocp.persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.calculated_amortized_cost)  as calculated_amortized_cost,
    (max(persistentvolumeclaim_capacity_gigabyte) / max(aws_disk.capacity) * max(aws.calculated_amortized_cost)) * cast({{markup}} as decimal(24,9)) as markup_cost_amortized,
    CASE
        WHEN max(ocp.persistentvolumeclaim) = ''
            THEN cast(NULL as varchar)
        ELSE ocp.pod_labels
    END as pod_labels,
    CASE
        WHEN max(ocp.persistentvolumeclaim) = ''
            THEN cast(NULL as varchar)
        ELSE ocp.volume_labels
    END as volume_labels,
    max(aws.tags) as tags,
    CASE
        WHEN max(ocp.persistentvolumeclaim) = ''
            THEN NULL
        ELSE max(aws.aws_cost_category)
    END as aws_cost_category,
    CASE
        WHEN max(ocp.persistentvolumeclaim) = ''
            THEN NULL
        ELSE max(ocp.cost_category_id)
    END as cost_category_id,
    max(aws.resource_id_matched) as resource_id_matched,
    {{cloud_provider_uuid}} as source,
    {{ocp_provider_uuid}} as ocp_source,
    max(aws.year) as year,
    max(aws.month) as month
FROM hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary as ocp
JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp as aws
    ON aws.usage_start = ocp.usage_start
    AND strpos(aws.resource_id, ocp.csi_volume_handle) != 0
    AND ocp.csi_volume_handle is not null
    AND ocp.csi_volume_handle != ''
JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_disk_capacities_temp AS aws_disk
    ON aws_disk.usage_start = aws.usage_start
    AND aws_disk.resource_id = aws.resource_id
WHERE ocp.source = {{ocp_provider_uuid}}
    AND ocp.year = {{year}}
    AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar)) -- padded + legacy unpadded month for partition prune
    AND ocp.day IN {{days | inclause}}
    AND ocp.persistentvolume is not null
    AND aws.source = {{cloud_provider_uuid}}
    AND aws.ocp_source = {{ocp_provider_uuid}}
    AND aws.year = {{year}}
    AND aws.month = {{month}}
    -- Filter out Node Network Costs since they cannot be attributed to a namespace and are accounted for later
    AND aws.data_transfer_direction IS NULL
    AND ocp.namespace != 'Storage unattributed'
    AND aws.resource_id_matched = True
    AND aws_disk.year = {{year}}
    AND aws_disk.month = {{month}}
    AND aws_disk.ocp_source = {{ocp_provider_uuid}}
GROUP BY aws.row_uuid, ocp.namespace, ocp.pod_labels, ocp.volume_labels;

-- Unattributed Storage Cost:
-- ((Disk Capacity - Sum(PV capacity) / Disk Capacity) * Cost of Disk
INSERT INTO hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary_temp (
    row_uuid,
    cluster_id,
    cluster_alias,
    data_source,
    namespace,
    persistentvolumeclaim,
    persistentvolume,
    storageclass,
    resource_id,
    usage_start,
    usage_end,
    product_code,
    product_family,
    instance_type,
    usage_account_id,
    availability_zone,
    region,
    unit,
    usage_amount,
    currency_code,
    unblended_cost,
    markup_cost,
    blended_cost,
    markup_cost_blended,
    savingsplan_effective_cost,
    markup_cost_savingsplan,
    calculated_amortized_cost,
    markup_cost_amortized,
    resource_id_matched,
    source,
    ocp_source,
    year,
    month
)
WITH cte_total_pv_capacity as (
    SELECT
        aws_resource_id,
        SUM(combined_requests.capacity) as total_pv_capacity,
        count(distinct cluster_id) as cluster_count
    FROM (
        SELECT
            ocp.persistentvolume,
            max(ocp.persistentvolumeclaim_capacity_gigabyte) as capacity,
            aws.resource_id as aws_resource_id,
            ocp.cluster_id
        FROM hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary as ocp
        JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp as aws
            ON (aws.usage_start = ocp.usage_start)
            AND strpos(aws.resource_id, ocp.csi_volume_handle) > 0
            AND ocp.csi_volume_handle is not null
            AND ocp.csi_volume_handle != ''
        WHERE ocp.year = {{year}}
            AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar))
            AND ocp.usage_start >= {{start_date}}
            AND ocp.usage_start < date_add('day', 1, {{end_date}})
            AND aws.ocp_source = {{ocp_provider_uuid}}
            AND aws.year = {{year}}
            AND aws.month = {{month}}
            AND aws.resource_id_matched = True
        GROUP BY ocp.persistentvolume, aws.resource_id, ocp.cluster_id
    ) as combined_requests group by aws_resource_id
)
SELECT  cast(uuid() as varchar) as row_uuid, -- need a new uuid or it will deduplicate
    max(ocp.cluster_id) as cluster_id,
    max(ocp.cluster_alias) as cluster_alias,
    'Storage' as data_source,
    'Storage unattributed' as namespace,
    max(ocp.persistentvolumeclaim) as persistentvolumeclaim,
    max(ocp.persistentvolume) as persistentvolume,
    max(ocp.storageclass) as storageclass,
    max(aws.resource_id) as resource_id,
    max(aws.usage_start) as usage_start,
    max(aws.usage_start) as usage_end,
    max(aws.product_code) as product_code,
    max(aws.product_family) as product_family,
    max(aws.instance_type) as instance_type,
    max(aws.usage_account_id) as usage_account_id,
    max(aws.availability_zone) as availability_zone,
    max(aws.region) as region,
    max(aws.unit) as unit,
    cast(NULL as double) as usage_amount,
    max(aws.currency_code) as currency_code,
    (max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.unblended_cost) / max(pv_cap.cluster_count)  as unblended_cost,
    ((max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.unblended_cost)) * cast({{markup}} as decimal(24,9)) / max(pv_cap.cluster_count) as markup_cost,
    (max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.blended_cost) / max(pv_cap.cluster_count)  as blended_cost,
    ((max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.blended_cost)) * cast({{markup}} as decimal(24,9)) / max(pv_cap.cluster_count) as markup_cost_blended,
    (max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.savingsplan_effective_cost) / max(pv_cap.cluster_count)  as savingsplan_effective_cost,
    ((max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.savingsplan_effective_cost)) * cast({{markup}} as decimal(24,9)) / max(pv_cap.cluster_count) as markup_cost_savingsplan,
    (max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.calculated_amortized_cost) / max(pv_cap.cluster_count)  as calculated_amortized_cost,
    ((max(aws_disk.capacity) - max(pv_cap.total_pv_capacity)) / max(aws_disk.capacity) * max(aws.calculated_amortized_cost)) * cast({{markup}} as decimal(24,9)) / max(pv_cap.cluster_count) as markup_cost_amortized,
    max(aws.resource_id_matched) as resource_id_matched,
    {{cloud_provider_uuid}} as source,
    {{ocp_provider_uuid}} as ocp_source,
    max(aws.year) as year,
    max(aws.month) as month
FROM hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary as ocp
JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp as aws
    ON aws.usage_start = ocp.usage_start
    AND strpos(aws.resource_id, ocp.csi_volume_handle) != 0
    AND ocp.csi_volume_handle is not null
    AND ocp.csi_volume_handle != ''
    AND ocp.source = aws.ocp_source
JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_disk_capacities_temp AS aws_disk
    ON aws_disk.usage_start = aws.usage_start
    AND aws_disk.resource_id = aws.resource_id
LEFT JOIN cte_total_pv_capacity as pv_cap
    ON pv_cap.aws_resource_id = aws.resource_id
WHERE ocp.source = {{ocp_provider_uuid}}
    AND ocp.year = {{year}}
    AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar)) -- padded + legacy unpadded month for partition prune
    AND ocp.day IN {{days | inclause}}
    AND ocp.persistentvolume is not null
    AND aws.source = {{cloud_provider_uuid}}
    AND aws.year = {{year}}
    AND aws.month = {{month}}
    AND aws.data_transfer_direction IS NULL
    AND aws.resource_id_matched = True
    AND ocp.namespace != 'Storage unattributed'
    AND aws_disk.capacity != pv_cap.total_pv_capacity -- prevent inserting zero cost rows
    AND aws_disk.year = {{year}}
    AND aws_disk.month = {{month}}
    AND aws_disk.ocp_source = {{ocp_provider_uuid}}
GROUP BY aws.row_uuid, aws.resource_id;

-- Direct resource_id matching
INSERT INTO hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary_temp (
    row_uuid,
    cluster_id,
    cluster_alias,
    data_source,
    namespace,
    node,
    resource_id,
    usage_start,
    usage_end,
    product_code,
    product_family,
    instance_type,
    usage_account_id,
    availability_zone,
    region,
    unit,
    usage_amount,
    currency_code,
    unblended_cost,
    markup_cost,
    blended_cost,
    markup_cost_blended,
    savingsplan_effective_cost,
    markup_cost_savingsplan,
    calculated_amortized_cost,
    markup_cost_amortized,
    pod_effective_usage_cpu_core_hours,
    pod_effective_usage_memory_gigabyte_hours,
    node_capacity_cpu_core_hours,
    node_capacity_memory_gigabyte_hours,
    pod_labels,
    tags,
    aws_cost_category,
    cost_category_id,
    resource_id_matched,
    source,
    ocp_source,
    year,
    month
)
SELECT aws.row_uuid,
        max(ocp.cluster_id) as cluster_id,
        max(ocp.cluster_alias) as cluster_alias,
        'Pod' as data_source,
        ocp.namespace,
        max(ocp.node) as node,
        max(aws.resource_id) as resource_id,
        max(aws.usage_start) as usage_start,
        max(aws.usage_start) as usage_end,
        max(aws.product_code) as product_code,
        max(aws.product_family) as product_family,
        max(aws.instance_type) as instance_type,
        max(aws.usage_account_id) as usage_account_id,
        max(aws.availability_zone) as availability_zone,
        max(aws.region) as region,
        max(aws.unit) as unit,
        max(aws.usage_amount) as usage_amount,
        max(aws.currency_code) as currency_code,
        max(aws.unblended_cost) as unblended_cost,
        max(aws.unblended_cost) * cast({{markup}} as decimal(24,9)) as markup_cost,
        max(aws.blended_cost) as blended_cost,
        max(aws.blended_cost) * cast({{markup}} as decimal(33,15)) as markup_cost_blended,
        max(aws.savingsplan_effective_cost) as savingsplan_effective_cost,
        max(aws.savingsplan_effective_cost) * cast({{markup}} as decimal(33,15)) as markup_cost_savingsplan,
        max(aws.calculated_amortized_cost) as calculated_amortized_cost,
        max(aws.calculated_amortized_cost) * cast({{markup}} as decimal(33,9)) as markup_cost_amortized,
        sum(ocp.pod_effective_usage_cpu_core_hours) as pod_effective_usage_cpu_core_hours,
        sum(ocp.pod_effective_usage_memory_gigabyte_hours) as pod_effective_usage_memory_gigabyte_hours,
        max(ocp.node_capacity_cpu_core_hours) as node_capacity_cpu_core_hours,
        max(ocp.node_capacity_memory_gigabyte_hours) as node_capacity_memory_gigabyte_hours,
        ocp.pod_labels,
        max(aws.tags) as tags,
        max(aws.aws_cost_category) as aws_cost_category,
        max(ocp.cost_category_id) as cost_category_id,
        max(aws.resource_id_matched) as resource_id_matched,
        {{cloud_provider_uuid}} as source,
        {{ocp_provider_uuid}} as ocp_source,
        max(aws.year) as year,
        max(aws.month) as month
    FROM hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary as ocp
    JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp as aws
        ON aws.usage_start = ocp.usage_start
            AND strpos(aws.resource_id, ocp.resource_id) != 0
    LEFT JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_disk_capacities_temp AS aws_disk
        ON aws_disk.usage_start = aws.usage_start
        AND aws_disk.resource_id = aws.resource_id
        AND aws_disk.year = aws.year
        AND aws_disk.month = aws.month
        AND aws_disk.ocp_source = aws.ocp_source
    WHERE ocp.source = {{ocp_provider_uuid}}
        AND ocp.year = {{year}}
        AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar)) -- padded + legacy unpadded month for partition prune
        AND ocp.day IN {{days | inclause}}
        AND (ocp.resource_id IS NOT NULL AND ocp.resource_id != '')
        AND aws.ocp_source = {{ocp_provider_uuid}}
        AND aws.source = {{cloud_provider_uuid}}
        AND aws.year = {{year}}
        AND aws.month = {{month}}
        AND aws.resource_id_matched = True
        -- Filter out Node Network Costs since they cannot be attributed to a namespace and are accounted for later
        AND aws.data_transfer_direction IS NULL
        AND aws_disk.resource_id is NULL -- exclude any resource used in disk capacity calculations
    GROUP BY aws.row_uuid, ocp.namespace, ocp.pod_labels
;

-- Tag matching
INSERT INTO hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary_temp (
    row_uuid,
    cluster_id,
    cluster_alias,
    data_source,
    namespace,
    node,
    persistentvolumeclaim,
    persistentvolume,
    storageclass,
    resource_id,
    usage_start,
    usage_end,
    product_code,
    product_family,
    instance_type,
    usage_account_id,
    availability_zone,
    region,
    unit,
    usage_amount,
    currency_code,
    unblended_cost,
    markup_cost,
    blended_cost,
    markup_cost_blended,
    savingsplan_effective_cost,
    markup_cost_savingsplan,
    calculated_amortized_cost,
    markup_cost_amortized,
    pod_labels,
    volume_labels,
    tags,
    aws_cost_category,
    cost_category_id,
    resource_id_matched,
    matched_tag,
    source,
    ocp_source,
    year,
    month
)
{% if distinct_tag_matching %}
-- Match each distinct set of tag inputs once per day. MAX can be taken in
-- two stages, first per key and then per row_uuid, even for repeated IDs.
WITH cte_tagged_aws AS (
    SELECT *,
        json_query(tags, 'strict $.openshift_project' OMIT QUOTES) AS tag_project,
        json_query(tags, 'strict $.openshift_node' OMIT QUOTES) AS tag_node,
        json_query(tags, 'strict $.openshift_cluster' OMIT QUOTES) AS tag_cluster
    FROM hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp
    WHERE source = {{cloud_provider_uuid}}
        AND year = {{year}} AND month = {{month}}
        AND resource_id_matched = FALSE
        AND matched_tag <> ''
        AND ocp_source = {{ocp_provider_uuid}}
),
cte_tag_keys AS (
    SELECT DISTINCT usage_start, matched_tag, tag_project, tag_node, tag_cluster
    FROM cte_tagged_aws
),
cte_tag_matches AS (
    SELECT k.usage_start, k.matched_tag, k.tag_project, k.tag_node, k.tag_cluster,
        ocp.namespace, ocp.data_source,
        max(ocp.cluster_id) AS cluster_id,
        max(ocp.cluster_alias) AS cluster_alias,
        max(ocp.node) AS node,
        max(ocp.persistentvolumeclaim) AS persistentvolumeclaim,
        max(ocp.persistentvolume) AS persistentvolume,
        max(ocp.storageclass) AS storageclass,
        max(ocp.pod_labels) AS pod_labels,
        max(ocp.volume_labels) AS volume_labels,
        max(ocp.cost_category_id) AS cost_category_id
    FROM cte_tag_keys AS k
    JOIN hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary AS ocp
        ON k.usage_start = ocp.usage_start
        AND (
            k.tag_project = ocp.namespace
            OR k.tag_node = ocp.node
            OR k.tag_cluster = ocp.cluster_alias
            OR k.tag_cluster = ocp.cluster_id
            OR any_match(split(k.matched_tag, ','), x -> strpos(ocp.pod_labels, replace(x, ' ')) != 0)
            OR any_match(split(k.matched_tag, ','), x -> strpos(ocp.volume_labels, replace(x, ' ')) != 0)
        )
    WHERE ocp.source = {{ocp_provider_uuid}}
        AND ocp.year = {{year}}
        AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar))
        AND ocp.day IN {{days | inclause}}
        AND ocp.namespace NOT IN ('Worker unallocated', 'Platform unallocated', 'Storage unattributed', 'Network unattributed')
    GROUP BY k.usage_start, k.matched_tag, k.tag_project, k.tag_node, k.tag_cluster, ocp.namespace, ocp.data_source
)
{% endif %}
SELECT aws.row_uuid,
        max(ocp.cluster_id) as cluster_id,
        max(ocp.cluster_alias) as cluster_alias,
        ocp.data_source,
        ocp.namespace,
        max(ocp.node) as node,
        max(nullif(ocp.persistentvolumeclaim, '')) as persistentvolumeclaim,
        max(nullif(ocp.persistentvolume, '')) as persistentvolume,
        max(nullif(ocp.storageclass, '')) as storageclass,
        max(aws.resource_id) as resource_id,
        max(aws.usage_start) as usage_start,
        max(aws.usage_start) as usage_end,
        max(aws.product_code) as product_code,
        max(aws.product_family) as product_family,
        max(aws.instance_type) as instance_type,
        max(aws.usage_account_id) as usage_account_id,
        max(aws.availability_zone) as availability_zone,
        max(aws.region) as region,
        max(aws.unit) as unit,
        max(aws.usage_amount) as usage_amount,
        max(aws.currency_code) as currency_code,
        max(aws.unblended_cost) as unblended_cost,
        max(aws.unblended_cost) * cast({{markup}} as decimal(24,9)) as markup_cost,
        max(aws.blended_cost) as blended_cost,
        max(aws.blended_cost) * cast({{markup}} as decimal(33,15)) as markup_cost_blended,
        max(aws.savingsplan_effective_cost) as savingsplan_effective_cost,
        max(aws.savingsplan_effective_cost) * cast({{markup}} as decimal(33,15)) as markup_cost_savingsplan,
        max(aws.calculated_amortized_cost) as calculated_amortized_cost,
        max(aws.calculated_amortized_cost) * cast({{markup}} as decimal(33,9)) as markup_cost_amortized,
        max(ocp.pod_labels) as pod_labels,
        max(ocp.volume_labels) as volume_labels,
        max(aws.tags) as tags,
        max(aws.aws_cost_category) as aws_cost_category,
        max(ocp.cost_category_id) as cost_category_id,
        FALSE as resource_id_matched,
        max(aws.matched_tag) as matched_tag,
        {{cloud_provider_uuid}} as source,
        {{ocp_provider_uuid}} as ocp_source,
        max(aws.year) as year,
        max(aws.month) as month
{% if distinct_tag_matching %}
    FROM cte_tagged_aws AS aws
    JOIN cte_tag_matches AS ocp
        ON aws.usage_start = ocp.usage_start
        AND aws.matched_tag = ocp.matched_tag
        AND aws.tag_project IS NOT DISTINCT FROM ocp.tag_project
        AND aws.tag_node IS NOT DISTINCT FROM ocp.tag_node
        AND aws.tag_cluster IS NOT DISTINCT FROM ocp.tag_cluster
{% else %}
    FROM hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary as ocp
    JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp as aws
        ON aws.usage_start = ocp.usage_start
            AND (
                json_query(aws.tags, 'strict $.openshift_project' OMIT QUOTES) = ocp.namespace
                OR json_query(aws.tags, 'strict $.openshift_node' OMIT QUOTES) = ocp.node
                OR json_query(aws.tags, 'strict $.openshift_cluster' OMIT QUOTES) = ocp.cluster_alias
                OR json_query(aws.tags, 'strict $.openshift_cluster' OMIT QUOTES) = ocp.cluster_id
                OR (aws.matched_tag != '' AND any_match(split(aws.matched_tag, ','), x->strpos(ocp.pod_labels, replace(x, ' ')) != 0))
                OR (aws.matched_tag != '' AND any_match(split(aws.matched_tag, ','), x->strpos(ocp.volume_labels, replace(x, ' ')) != 0))
            )
        AND namespace != 'Worker unallocated'
        AND namespace != 'Platform unallocated'
        AND namespace != 'Storage unattributed'
        AND namespace != 'Network unattributed'
    WHERE ocp.source = {{ocp_provider_uuid}}
        AND ocp.year = {{year}}
        AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar)) -- padded + legacy unpadded month for partition prune
        AND ocp.day IN {{days | inclause}}
        AND aws.ocp_source = {{ocp_provider_uuid}}
        AND aws.source = {{cloud_provider_uuid}}
        AND aws.year = {{year}}
        AND aws.month = {{month}}
        AND aws.resource_id_matched = FALSE
        AND aws.matched_tag is not null and aws.matched_tag != ''
{% endif %}
    GROUP BY aws.row_uuid, ocp.namespace, ocp.data_source
;

{%- if distribution == 'cpu' -%}
{%- set pod_column = 'pod_effective_usage_cpu_core_hours' -%}
{%- set node_column = 'node_capacity_cpu_core_hours' -%}
{%- else -%}
{%- set pod_column = 'pod_effective_usage_memory_gigabyte_hours' -%}
{%- set node_column = 'node_capacity_memory_gigabyte_hours' -%}
{%- endif -%}
INSERT INTO hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary (
    row_uuid,
    cluster_id,
    cluster_alias,
    data_source,
    namespace,
    node,
    persistentvolumeclaim,
    persistentvolume,
    storageclass,
    resource_id,
    usage_start,
    usage_end,
    product_code,
    product_family,
    instance_type,
    usage_account_id,
    account_alias_id,
    availability_zone,
    region,
    unit,
    usage_amount,
    data_transfer_direction,
    currency_code,
    unblended_cost,
    markup_cost,
    blended_cost,
    markup_cost_blended,
    savingsplan_effective_cost,
    markup_cost_savingsplan,
    calculated_amortized_cost,
    markup_cost_amortized,
    tags,
    aws_cost_category,
    cost_category_id,
    resource_id_matched,
    matched_tag,
    source,
    ocp_source,
    year,
    month,
    day
)
{% if distinct_tag_matching %}
-- Keep all AWS temp partitions for this cloud source. Different OCP sources
-- can contribute different matched_tag values for the same row_uuid.
WITH cte_tagged_aws AS (
    SELECT row_uuid, usage_start, matched_tag,
        json_query(tags, 'strict $.openshift_project' OMIT QUOTES) AS tag_project,
        json_query(tags, 'strict $.openshift_node' OMIT QUOTES) AS tag_node,
        json_query(tags, 'strict $.openshift_cluster' OMIT QUOTES) AS tag_cluster
    FROM hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp
    WHERE source = {{cloud_provider_uuid}}
        AND year = {{year}} AND month = {{month}}
        AND resource_id_matched = FALSE
        AND matched_tag <> ''
),
cte_tag_keys AS (
    SELECT DISTINCT usage_start, matched_tag, tag_project, tag_node, tag_cluster
    FROM cte_tagged_aws
),
cte_ocp AS (
    SELECT DISTINCT usage_start, source, namespace, node, cluster_alias, cluster_id, pod_labels, volume_labels
    FROM hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary AS ocp
    WHERE ocp.namespace NOT IN ('Worker unallocated', 'Platform unallocated', 'Storage unattributed', 'Network unattributed')
        AND ocp.year = {{year}}
        AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar))
        AND ocp.day IN {{days | inclause}}
),
cte_tag_matches AS (
    SELECT DISTINCT k.usage_start, k.matched_tag, k.tag_project, k.tag_node, k.tag_cluster, ocp.source
    FROM cte_tag_keys AS k
    JOIN cte_ocp AS ocp
        ON k.usage_start = ocp.usage_start
        AND (
            k.tag_project = ocp.namespace
            OR k.tag_node = ocp.node
            OR k.tag_cluster = ocp.cluster_alias
            OR k.tag_cluster = ocp.cluster_id
            OR any_match(split(k.matched_tag, ','), x -> strpos(ocp.pod_labels, replace(x, ' ')) != 0)
            OR any_match(split(k.matched_tag, ','), x -> strpos(ocp.volume_labels, replace(x, ' ')) != 0)
        )
),
cte_cluster_counts AS (
    SELECT aws.row_uuid, count(DISTINCT ocp.source) AS cluster_count
    FROM cte_tagged_aws AS aws
    JOIN cte_tag_matches AS ocp
        ON aws.usage_start = ocp.usage_start
        AND aws.matched_tag = ocp.matched_tag
        AND aws.tag_project IS NOT DISTINCT FROM ocp.tag_project
        AND aws.tag_node IS NOT DISTINCT FROM ocp.tag_node
        AND aws.tag_cluster IS NOT DISTINCT FROM ocp.tag_cluster
    GROUP BY aws.row_uuid
{% else %}
WITH cte_cluster_counts AS (
    -- Count distinct clusters matching each AWS resource for tag-matched resources
    -- This must query source OCP data to get accurate count across all OCP sources,
    -- not just the temp table which only contains data for the current OCP source.
    -- We use the temp table to get tags/matched_tag, but join to ALL OCP sources to count matches.
    SELECT aws_temp.row_uuid,
        count(DISTINCT ocp.source) as cluster_count
    FROM hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp AS aws_temp
    JOIN hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary as ocp
        ON aws_temp.usage_start = ocp.usage_start
            AND (
                json_query(aws_temp.tags, 'strict $.openshift_project' OMIT QUOTES) = ocp.namespace
                OR json_query(aws_temp.tags, 'strict $.openshift_node' OMIT QUOTES) = ocp.node
                OR json_query(aws_temp.tags, 'strict $.openshift_cluster' OMIT QUOTES) = ocp.cluster_alias
                OR json_query(aws_temp.tags, 'strict $.openshift_cluster' OMIT QUOTES) = ocp.cluster_id
                OR (aws_temp.matched_tag != '' AND any_match(split(aws_temp.matched_tag, ','), x->strpos(ocp.pod_labels, replace(x, ' ')) != 0))
                OR (aws_temp.matched_tag != '' AND any_match(split(aws_temp.matched_tag, ','), x->strpos(ocp.volume_labels, replace(x, ' ')) != 0))
            )
        AND ocp.namespace != 'Worker unallocated'
        AND ocp.namespace != 'Platform unallocated'
        AND ocp.namespace != 'Storage unattributed'
        AND ocp.namespace != 'Network unattributed'
    WHERE aws_temp.source = {{cloud_provider_uuid}}
        AND aws_temp.year = {{year}}
        AND aws_temp.month = {{month}}
        AND aws_temp.resource_id_matched = FALSE
        AND aws_temp.matched_tag IS NOT NULL
        AND aws_temp.matched_tag != ''
        AND ocp.year = {{year}}
        AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar))
        AND ocp.day IN {{days | inclause}}
        -- Don't filter by ocp.source here - we want to count ALL matching OCP sources
    GROUP BY aws_temp.row_uuid
{% endif %}
),
cte_rankings AS (
    SELECT pds.row_uuid,
        count(*) as aws_uuid_count,
        COALESCE(ccc.cluster_count, 1) as cluster_count
    FROM hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary_temp AS pds
    LEFT JOIN cte_cluster_counts AS ccc
        ON pds.row_uuid = ccc.row_uuid
    WHERE pds.ocp_source = {{ocp_provider_uuid}} AND year = {{year}} AND month = {{month}}
    GROUP BY pds.row_uuid, ccc.cluster_count
)
SELECT pds.row_uuid,
    cluster_id,
    cluster_alias,
    data_source,
    namespace,
    node,
    persistentvolumeclaim,
    persistentvolume,
    storageclass,
    resource_id,
    usage_start,
    usage_end,
    product_code,
    product_family,
    instance_type,
    usage_account_id,
    aa.id as account_alias_id,
    availability_zone,
    region,
    unit,
    -- For tag-matched resources, split cost across clusters; for resource_id-matched, only split within cluster
    CASE WHEN pds.resource_id_matched = FALSE
        THEN usage_amount / (r.aws_uuid_count * r.cluster_count)
        ELSE usage_amount / r.aws_uuid_count
    END as usage_amount,
    NULL AS data_transfer_direction,
    currency_code,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * unblended_cost
        WHEN resource_id_matched = FALSE
        THEN unblended_cost / (r.aws_uuid_count * r.cluster_count)
        ELSE unblended_cost / r.aws_uuid_count
    END as unblended_cost,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * unblended_cost * cast({{markup}} as decimal(24,9))
        WHEN resource_id_matched = FALSE
        THEN unblended_cost / (r.aws_uuid_count * r.cluster_count) * cast({{markup}} as decimal(24,9))
        ELSE unblended_cost / r.aws_uuid_count * cast({{markup}} as decimal(24,9))
    END as markup_cost,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * blended_cost
        WHEN resource_id_matched = FALSE
        THEN blended_cost / (r.aws_uuid_count * r.cluster_count)
        ELSE blended_cost / r.aws_uuid_count
    END as blended_cost,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * blended_cost * cast({{markup}} as decimal(24,9))
        WHEN resource_id_matched = FALSE
        THEN blended_cost / (r.aws_uuid_count * r.cluster_count) * cast({{markup}} as decimal(24,9))
        ELSE blended_cost / r.aws_uuid_count * cast({{markup}} as decimal(24,9))
    END as markup_cost_blended,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * savingsplan_effective_cost
        WHEN resource_id_matched = FALSE
        THEN savingsplan_effective_cost / (r.aws_uuid_count * r.cluster_count)
        ELSE savingsplan_effective_cost / r.aws_uuid_count
    END as savingsplan_effective_cost,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * savingsplan_effective_cost * cast({{markup}} as decimal(24,9))
        WHEN resource_id_matched = FALSE
        THEN savingsplan_effective_cost / (r.aws_uuid_count * r.cluster_count) * cast({{markup}} as decimal(24,9))
        ELSE savingsplan_effective_cost / r.aws_uuid_count * cast({{markup}} as decimal(24,9))
    END as markup_cost_savingsplan,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * calculated_amortized_cost
        WHEN resource_id_matched = FALSE
        THEN calculated_amortized_cost / (r.aws_uuid_count * r.cluster_count)
        ELSE calculated_amortized_cost / r.aws_uuid_count
    END as calculated_amortized_cost,
    CASE WHEN resource_id_matched = TRUE AND data_source = 'Pod'
        THEN ({{pod_column | sqlsafe}} / nullif({{node_column | sqlsafe}}, 0)) * calculated_amortized_cost * cast({{markup}} as decimal(33,9))
        WHEN resource_id_matched = FALSE
        THEN calculated_amortized_cost / (r.aws_uuid_count * r.cluster_count) * cast({{markup}} as decimal(33,9))
        ELSE calculated_amortized_cost / r.aws_uuid_count * cast({{markup}} as decimal(33,9))
    END as markup_cost_amortized,
    CASE WHEN pds.pod_labels IS NOT NULL
        THEN json_format(cast(
            map_concat(
                cast(json_parse(pds.pod_labels) as map(varchar, varchar)),
                cast(json_parse(pds.tags) as map(varchar, varchar))
            ) as JSON))
        ELSE json_format(cast(
            map_concat(
                cast(json_parse(pds.volume_labels) as map(varchar, varchar)),
                cast(json_parse(pds.tags) as map(varchar, varchar))
            ) as JSON))
    END as tags,
    aws_cost_category,
    cost_category_id,
    pds.resource_id_matched,
    pds.matched_tag,
    {{cloud_provider_uuid}} as source,
    {{ocp_provider_uuid}} as ocp_source,
    pds.year as year,
    pds.month as month,
{%- if zero_pad_hive_partitions %}
    lpad(cast(day(usage_start) as varchar), 2, '0') as day
{%- else %}
    cast(day(usage_start) as varchar) as day
{%- endif %}
FROM hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary_temp AS pds
JOIN cte_rankings as r
    ON pds.row_uuid = r.row_uuid
LEFT JOIN postgres.{{schema | sqlsafe}}.reporting_awsaccountalias AS aa
    ON pds.usage_account_id = aa.account_id
WHERE pds.ocp_source = {{ocp_provider_uuid}} AND year = {{year}} AND month = {{month}}
;

-- Put Node Network Costs into the Network unattributed namespace
INSERT INTO hive.{{schema | sqlsafe}}.managed_reporting_ocpawscostlineitem_project_daily_summary (
    row_uuid,
    cluster_id,
    cluster_alias,
    data_source,
    namespace,
    node,
    persistentvolumeclaim,
    persistentvolume,
    storageclass,
    resource_id,
    usage_start,
    usage_end,
    product_code,
    product_family,
    instance_type,
    usage_account_id,
    account_alias_id,
    availability_zone,
    region,
    unit,
    usage_amount,
    data_transfer_direction,
    currency_code,
    unblended_cost,
    markup_cost,
    blended_cost,
    markup_cost_blended,
    savingsplan_effective_cost,
    markup_cost_savingsplan,
    calculated_amortized_cost,
    markup_cost_amortized,
    tags,
    source,
    ocp_source,
    year,
    month,
    day
)
SELECT
    aws.row_uuid AS row_uuid,
    max(cluster_id),
    max(cluster_alias),
    max(data_source),
    'Network unattributed' AS namespace,
    ocp.node AS node,
    max(persistentvolumeclaim),
    max(persistentvolume),
    max(storageclass),
    max(aws.resource_id),
    max(aws.usage_start),
    max(usage_end),
    max(product_code),
    max(product_family),
    max(instance_type),
    max(usage_account_id),
    max(aa.id) AS account_alias_id,
    max(availability_zone),
    max(region),
    max(unit),
    max(usage_amount),
    data_transfer_direction,
    max(currency_code),
    max(unblended_cost),
    max(unblended_cost) * cast({{markup}} AS decimal(24,9)),
    max(blended_cost),
    max(blended_cost) * cast({{markup}} AS decimal(24,9)),
    max(savingsplan_effective_cost),
    max(savingsplan_effective_cost) * cast({{markup}} AS decimal(24,9)),
    max(calculated_amortized_cost),
    max(calculated_amortized_cost) * cast({{markup}} AS decimal(33,9)),
    max(aws.tags) as tags,
    max({{cloud_provider_uuid}}) AS source,
    max({{ocp_provider_uuid}}) AS ocp_source,
    max(aws.year) as year,
    max(aws.month) as month,
    max(cast(day(aws.usage_start) AS varchar)) AS day
FROM hive.{{schema | sqlsafe}}.reporting_ocpusagelineitem_daily_summary AS ocp
JOIN hive.{{schema | sqlsafe}}.managed_aws_openshift_daily_temp AS aws
    ON aws.usage_start = ocp.usage_start
    AND strpos(aws.resource_id, ocp.resource_id) != 0
LEFT JOIN postgres.{{schema | sqlsafe}}.reporting_awsaccountalias AS aa
    ON aws.usage_account_id = aa.account_id
WHERE ocp.source = {{ocp_provider_uuid}}
    AND ocp.year = {{year}}
    AND ocp.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar)) -- padded + legacy unpadded month for partition prune
    AND ocp.day IN {{days | inclause}}
    AND (ocp.resource_id IS NOT NULL AND ocp.resource_id != '')
    AND aws.ocp_source = {{ocp_provider_uuid}}
    AND aws.resource_id_matched = True
    AND aws.year = {{year}}
    AND aws.month = {{month}}
    AND aws.data_transfer_direction IS NOT NULL
    AND aws.data_transfer_direction != ''
    AND ocp.data_source = 'Pod'
GROUP BY
    aws.row_uuid,
    ocp.node,
    aws.data_transfer_direction
;
