# Tiered rates: history and production usage (reference)

**Decision**: metering ([COST-7529](https://redhat.atlassian.net/browse/COST-7529)) does not
support tiered rates; it uses the rate that is charged ([metering.md](./metering.md), "Decisions",
item 5). This page records the evidence: tiers are accepted by the API, have not been charged since
2020, and no customer has ever stored one in production.

**Checked**: 2026-12-13, on `mpovolny/rtu-hardening` (the same code is on `main`) and in the
production database (read-only).

## What the code does today

A rate's `tiered_rates` is a list of `{value, unit, usage: {usage_start, usage_end}}` buckets.

1. **The API accepts several tiers.** `RateSerializer._validate_continuouse_tiers`
   ([`cost_models/serializers.py`](../../../koku/cost_models/serializers.py)) requires them to be
   continuous: no gaps, no overlaps, one tier with `usage_start` null and one with `usage_end` null.
   The whole list is stored in the `rates` JSON of `cost_model` and `price_list`.
2. **The price list sync keeps only the first tier.** `extract_default_rate`
   ([`cost_models/rate_sync.py`](../../../koku/cost_models/rate_sync.py)) copies
   `tiered_rates[0].value` into `cost_model_rate.default_rate`. The `Rate` model has no field for
   further tiers or usage ranges.
3. **Both cost paths read only that value.** `CostModelDBAccessor.price_list`
   ([`masu/database/cost_model_db_accessor.py`](../../../koku/masu/database/cost_model_db_accessor.py))
   builds the rates from `Rate.default_rate`, not from the JSON, for the legacy path and the
   `rates_to_usage` path. Two `Rate` rows with the same metric and cost type are added together:
   that is "multiple rates of the same type" ([#2343](https://github.com/project-koku/koku/pull/2343),
   COST-19, 2020), not tiers.
4. **The UI edits one tier.** In koku-ui (`main`, 2026-11-24) the price list rate editor works on
   `tiered_rates[0]` only (`priceListBreakdown/rates/components/rateContent.tsx`), and the rate
   table shows `tiered_rates[0].value` (`priceListBreakdown/rates/rateTable.tsx`). Several tiers can
   only be sent through the API.

So a rate submitted with several tiers is charged the first tier's price for all usage, and the
other tiers are stored but ignored.

## History

| Date | Change | Effect on tiers |
|---|---|---|
| until 2020-03 | `OCPCostModelCostUpdater._calculate_charge` called `_calculate_variable_charge`, which split usage into the tier buckets and charged each at its rate; the monthly node cost looped over the tiers | Tiers charged (usage rates in Python) |
| 2020-03-24 | [#1828](https://github.com/project-koku/koku/pull/1828) "1760 openshift cost model cost calculation updates" (adberglund, commit `1a1a492bf`): "Removes tiered rate handling for price lists", "Moves cost processing to the database". Removed `_calculate_charge` and the monthly tier loop; the accessor's `infrastructure_rates` / `supplementary_rates` became `tiered_rates[0].value` | Only the first tier charged. `_calculate_variable_charge` stayed, uncalled outside tests, with the docstring "NOTE: Tiered rates are not currently supported." |
| 2020-08-27 | [#2343](https://github.com/project-koku/koku/pull/2343) COST-19 "Support for multiple rates of the same type in price lists" (myersCody) | Several rates per metric are summed; still first tier only |
| 2023-02-16 | [#4141](https://github.com/project-koku/koku/pull/4141) COST-3415 "amortized monthly cost for all" (adberglund) | Deleted the dead `_calculate_variable_charge` |
| 2026 | Price lists (COST-575, [#5963](https://github.com/project-koku/koku/pull/5963)) and `rates_to_usage` ([#6017](https://github.com/project-koku/koku/pull/6017)) | `Rate.default_rate` holds the first tier; no tier storage |

To reproduce: `git log -S'_calculate_variable_charge' -- koku/masu` and
`git log -S'[0].get("value")' -- koku/masu/database/cost_model_db_accessor.py`.

## Production usage (2026-12-13)

Read-only query over every tenant schema (98,446 schemas; 3,330 have cost model tables), counting
rows whose `rates` JSON has a rate with more than one entry in `tiered_rates`:

| Table | Rows | Rows with a multi-tier rate | Most tiers on one rate |
|---|---|---|---|
| `cost_model` (current) | 1,405 | 0 | 1 |
| `price_list` (current) | 1,351 | 0 | 1 |
| `cost_model_audit` (trigger on every insert, update and delete, since `cost_models` migration 0001) | 898,410 | 660 | 3 |

All 660 historical rows belong to one internal test tenant: 330 cost models with random
ten-letter names, each created and deleted on the same day, between 2019-09-18 and 2019-11-08, an
automated test suite that ran before #1828. No customer cost model or price list has ever had a
rate with more than one tier.

The query, per schema (the run wrapped it in `query_to_xml` over batches of 150 schemas; replace
`<table>` with `cost_model`, `price_list` or `cost_model_audit`):

```sql
SELECT count(*) FILTER (WHERE (
         SELECT coalesce(max(CASE WHEN jsonb_typeof(r->'tiered_rates') = 'array'
                                  THEN jsonb_array_length(r->'tiered_rates') ELSE 0 END), 0)
         FROM jsonb_array_elements(CASE WHEN jsonb_typeof(x.rates::jsonb) = 'array'
                                        THEN x.rates::jsonb ELSE '[]'::jsonb END) r) > 1) AS multi_tier_rows,
       count(*) AS rows
FROM <schema>.<table> x;
```

Check of the predicate: in a sample tenant, all six rates were found with exactly one tier.

## Follow-up (not planned)

Multi-tier input is accepted and silently ignored. If that matters, the API could reject rates
with more than one tier, or return a deprecation warning; nobody would be affected today.
