-- One project's cost breakdown for a month: the per-rate leaves behind the number the UI shows.
-- Set :project, :cluster and :month with psql -v, e.g.
--   psql -d koku -v project="'London'" -v cluster="'RTU cluster A'" -v month="'2026-10-01'" < project_breakdown.sql
-- project.* leaves are the project's own cost per rate (UI: cost.total); overhead.* leaves are what
-- distribution moved to it, per distribution type and rate. Their sum is the UI's cost with distributed costs.
WITH b AS (
    SELECT b.*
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
)
SELECT path, round(sum(coalesce(cost_value, 0) + coalesce(distributed_cost, 0)), 2) AS cost
FROM b
GROUP BY ROLLUP (top_category, path)
ORDER BY top_category NULLS LAST, path NULLS FIRST;
