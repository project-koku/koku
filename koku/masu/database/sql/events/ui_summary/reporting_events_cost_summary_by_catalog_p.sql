-- Populate reporting_events_cost_summary_by_catalog_p (PRD-COST-8021 S6).
--
-- Handles two billing modes cleanly:
--   1. hourly / classic rows: daily aggregation by usage_start, joining
--      cost_model_catalog_item + cost_model_catalog so display names always
--      reflect current CatalogItem.name without mutating closed-month costs.
--   2. monthly_presence rows: spreads the monthly total evenly across all
--      calendar days of the billing month (matching OCP monthly amortization),
--      preserving exact 1 x monthly rate per resource across the month.
DELETE FROM {{schema | sqlsafe}}.reporting_events_cost_summary_by_catalog_p
WHERE usage_start >= date_trunc('month', {{start_date}}::date)::date
    AND usage_start <= (date_trunc('month', {{end_date}}::date) + interval '1 month - 1 day')::date
    AND source_uuid = {{source_uuid}}::uuid
;

INSERT INTO {{schema | sqlsafe}}.reporting_events_cost_summary_by_catalog_p (
    id,
    usage_start,
    usage_end,
    tenant_id,
    project_id,
    catalog_uuid,
    catalog_name,
    catalog_item_uuid,
    external_sku,
    catalog_item_name,
    object_type,
    billing_mode,
    cost_type,
    raw_cost,
    markup_cost,
    currency,
    source_uuid
)
-- 1. Hourly and classic daily rows
SELECT
    uuid_generate_v4() AS id,
    lids.usage_start,
    lids.usage_start AS usage_end,
    lids.tenant_id,
    lids.project_id,
    c.uuid AS catalog_uuid,
    c.name AS catalog_name,
    COALESCE(lids.catalog_item_uuid, ci.uuid) AS catalog_item_uuid,
    COALESCE(ci.external_sku, lids.catalog_item) AS external_sku,
    COALESCE(ci.name, lids.catalog_item) AS catalog_item_name,
    ci.object_type AS object_type,
    COALESCE(lids.billing_mode, 'hourly') AS billing_mode,
    lids.cost_type,
    SUM(lids.raw_cost) AS raw_cost,
    SUM(lids.markup_cost) AS markup_cost,
    lids.currency,
    lids.source_uuid
FROM {{schema | sqlsafe}}.reporting_eventscostentrylineitem_daily_summary lids
LEFT JOIN {{schema | sqlsafe}}.cost_model_catalog_item ci
    ON ci.uuid = lids.catalog_item_uuid
LEFT JOIN {{schema | sqlsafe}}.cost_model_catalog c
    ON c.uuid = ci.catalog_id
WHERE lids.usage_start >= date_trunc('month', {{start_date}}::date)::date
    AND lids.usage_start <= (date_trunc('month', {{end_date}}::date) + interval '1 month - 1 day')::date
    AND lids.source_uuid = {{source_uuid}}::uuid
    AND COALESCE(lids.billing_mode, '') != 'monthly_presence'
    AND (lids.catalog_item_uuid IS NOT NULL OR lids.catalog_item IS NOT NULL)
GROUP BY
    lids.usage_start,
    lids.tenant_id,
    lids.project_id,
    c.uuid,
    c.name,
    COALESCE(lids.catalog_item_uuid, ci.uuid),
    COALESCE(ci.external_sku, lids.catalog_item),
    COALESCE(ci.name, lids.catalog_item),
    ci.object_type,
    COALESCE(lids.billing_mode, 'hourly'),
    lids.cost_type,
    lids.currency,
    lids.source_uuid

UNION ALL

-- 2. Monthly presence rows amortized evenly across calendar days of each month
SELECT
    uuid_generate_v4() AS id,
    gs.day::date AS usage_start,
    gs.day::date AS usage_end,
    m.tenant_id,
    m.project_id,
    m.catalog_uuid,
    m.catalog_name,
    m.catalog_item_uuid,
    m.external_sku,
    m.catalog_item_name,
    m.object_type,
    'monthly_presence' AS billing_mode,
    m.cost_type,
    m.monthly_raw_cost / EXTRACT(DAY FROM (m.month_start + interval '1 month - 1 day'))::numeric AS raw_cost,
    m.monthly_markup_cost / EXTRACT(DAY FROM (m.month_start + interval '1 month - 1 day'))::numeric AS markup_cost,
    m.currency,
    m.source_uuid
FROM (
    SELECT
        date_trunc('month', lids.usage_start)::date AS month_start,
        lids.tenant_id,
        lids.project_id,
        c.uuid AS catalog_uuid,
        c.name AS catalog_name,
        COALESCE(lids.catalog_item_uuid, ci.uuid) AS catalog_item_uuid,
        COALESCE(ci.external_sku, lids.catalog_item) AS external_sku,
        COALESCE(ci.name, lids.catalog_item) AS catalog_item_name,
        ci.object_type AS object_type,
        lids.cost_type,
        SUM(COALESCE(lids.raw_cost, 0)) AS monthly_raw_cost,
        SUM(COALESCE(lids.markup_cost, 0)) AS monthly_markup_cost,
        lids.currency,
        lids.source_uuid
    FROM {{schema | sqlsafe}}.reporting_eventscostentrylineitem_daily_summary lids
    LEFT JOIN {{schema | sqlsafe}}.cost_model_catalog_item ci
        ON ci.uuid = lids.catalog_item_uuid
    LEFT JOIN {{schema | sqlsafe}}.cost_model_catalog c
        ON c.uuid = ci.catalog_id
    WHERE lids.usage_start >= date_trunc('month', {{start_date}}::date)::date
        AND lids.usage_start <= (date_trunc('month', {{end_date}}::date) + interval '1 month - 1 day')::date
        AND lids.source_uuid = {{source_uuid}}::uuid
        AND lids.billing_mode = 'monthly_presence'
    GROUP BY
        date_trunc('month', lids.usage_start)::date,
        lids.tenant_id,
        lids.project_id,
        c.uuid,
        c.name,
        COALESCE(lids.catalog_item_uuid, ci.uuid),
        COALESCE(ci.external_sku, lids.catalog_item),
        COALESCE(ci.name, lids.catalog_item),
        ci.object_type,
        lids.cost_type,
        lids.currency,
        lids.source_uuid
    HAVING SUM(COALESCE(lids.raw_cost, 0)) != 0 OR SUM(COALESCE(lids.markup_cost, 0)) != 0
) m
CROSS JOIN LATERAL generate_series(m.month_start, (m.month_start + interval '1 month - 1 day')::date, interval '1 day') AS gs(day)
;
