-- One project's per-rate cost breakdown for a month as JSON: one object per tree leaf (path, rate, cost).
-- Until the breakdown has an API (#6102), this is the JSON of the split. Set :project, :cluster, :month:
--   psql -d koku -At -v project="'London'" -v cluster="'RTU cluster A'" -v month="'2026-10-01'" < project_breakdown_json.sql
SELECT json_agg(json_build_object('path', path, 'rate', custom_name, 'cost', cost) ORDER BY path)
FROM (
    SELECT b.path, b.custom_name, round(sum(coalesce(b.cost_value, 0) + coalesce(b.distributed_cost, 0)), 2) AS cost
    FROM org7654321.reporting_ocp_cost_breakdown_p b
    JOIN public.api_provider p ON p.uuid = b.source_uuid
    WHERE p.name = :cluster
      AND b.namespace = :project
      AND b.usage_start >= :month::date
      AND b.usage_start < (:month::date + interval '1 month')
      AND NOT EXISTS (
          SELECT 1 FROM org7654321.reporting_ocp_cost_breakdown_p c
          WHERE c.parent_path = b.path AND c.source_uuid = b.source_uuid AND c.usage_start = b.usage_start
            AND c.namespace IS NOT DISTINCT FROM b.namespace AND c.node IS NOT DISTINCT FROM b.node
      )
    GROUP BY b.path, b.custom_name
) leaves;
