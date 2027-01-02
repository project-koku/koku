---
paths:
  - "koku/masu/processor/__init__.py"
  - "koku/koku/feature_flags.py"
  - "koku/hcs/tasks.py"
  - "koku/subs/tasks.py"
---

# Agent Guide: Unleash Feature Flags

Compact reference for adding or changing backend Unleash flags. Load when the
task touches feature flags, `masu/processor/__init__.py`, or risky pipeline/SQL
paths.

## Checklist — adding a feature flag

1. Confirm the change needs a flag (risky pipeline/SQL/data path). Additive API-only may skip.
2. Name it as **enablement**: `cost-management.backend.<feature>` (never `disable-*` for rollout).
3. Add a constant (and helper if multi-call-site) in [`koku/masu/processor/__init__.py`](../../koku/masu/processor/__init__.py).
4. Gate with `is_feature_flag_enabled_by_schema(..., dev_fallback=True)`; keep the legacy path.
5. In Unleash UI: gradual rollout strategy with a **`schema IN [...]` constraint at 100% rollout** (stickiness `schema`; `source_uuid` for source-scoped flags). Never a percentage-based rollout — see the policy below.
6. Tests: mock the flag at the **import site**; CI is not `development`, so `dev_fallback=True` stays OFF unless mocked.
7. On-prem: add `ONPREM_FLAG_DEFAULTS` in [`koku/koku/feature_flags.py`](../../koku/koku/feature_flags.py) only if needed.

## Naming

| Type | Pattern | Example |
|------|---------|---------|
| Feature enablement | `cost-management.backend.<feature>` or `…enable-<feature>` | `…ocp_gpu_cost_model` |
| Ops kill-switch | `cost-management.backend.disable-<functionality>` | `…disable-summary-processing` |
| Ops classification | descriptive | `…large-customer` |

**Do not** use `disable-*` for new product features. Kill-switches are ops-only.

Source of truth for existing flags: code in `__init__.py` (plus rare inline checks in
`hcs/tasks.py` / `subs/tasks.py`). Do not maintain a markdown inventory.

## When a flag is required

- New/changed SQL INSERT/UPDATE/DELETE in the pipeline
- New pipeline steps or cost-model update flow changes
- New tables, FKs, or FK `on_delete` changes
- Changes to reporting/summary data written

Skip for purely additive API changes that do not affect data processing.

## Code pattern

```python
MY_FEATURE_UNLEASH_FLAG = "cost-management.backend.my_feature_name"

if is_feature_flag_enabled_by_schema(schema, MY_FEATURE_UNLEASH_FLAG, dev_fallback=True):
    # new path
else:
    # legacy path — must remain functional until the flag is removed
```

Prefer a named helper in `__init__.py` when checked from many call sites.

### `dev_fallback` and CI

| Value | Unleash down / unknown |
|-------|------------------------|
| `True` (preferred for new features) | ON only if client `environment` is `development` |
| `False` | Always OFF (rollback-sensitive paths, e.g. RTU) |

CI environment is typically **not** `development` → new path stays **OFF** unless
the test mocks the flag. Mock at the import location used by the code under test:

```python
@patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=True)
```

`dev_fallback=True` ≠ ON in production and ≠ ON in CI.

### Flags with a value

`get_feature_flag_value_by_schema(schema, flag)` returns the payload of the flag's variant, or `None` when the flag has
no value. Check `is_feature_flag_enabled_by_schema` first, define what the flag does without a value, and validate the
value, because anyone with access to Unleash can enter it. Example: `BaseTagQueryThrottle` in
[`koku/api/common/throttling.py`](../../koku/api/common/throttling.py). How to set a value:
[`async-report-jobs.md`](../architecture/async-report-jobs.md#set-a-rate).

### On-prem

`ONPREM=True` uses `MockUnleashClient`. Set `ONPREM_FLAG_DEFAULTS` only when the
on-prem default must differ from the generic fallback.

## Unleash UI (backend) — permission-based rollout

App context is usually `{"schema": schema}` (or `{"source_uuid": ...}`).

Rollout policy (team decision, 2026-12): **select tenants by an explicit schema
list, never by rollout percentage.** A percentage-based gradual rollout picks
tenants deterministically by hash, but anonymously — you cannot tell who runs
the new path without digging through logs, which makes verification and
incident response painful at our scale.

For schema-scoped backend flags:

1. Feature name: `cost-management.backend.<name>`
2. Strategy: flexibleRollout
3. Constraint on context `schema`, operator `IN`, values = the orgs to enable
4. **Rollout % always 100** — that is 100% of the schemas in the constraint
5. **stickiness: `schema`** — not `default` / `userId`. Wrong stickiness → flag looks broken even at 100% rollout
6. Enable in **stage at 100%** so test automation and QE exercise the new path deterministically
7. Enable in **prod only after the card reaches the "Release to Prod Pending" column** (QE review window) — a pre-enabled prod flag goes live by itself with the next release

```json
{
  "groupId": "cost-management.backend.my_feature_name",
  "rollout": "100",
  "stickiness": "schema",
  "constraints": [
    {"contextName": "schema", "operator": "IN", "values": ["org1234567"]}
  ]
}
```

Widen the rollout by adding schemas to the constraint values; open to everyone
by dropping the constraint and keeping the rollout at 100. Source-scoped flags:
constrain on `source_uuid` instead.

To check what a single tenant evaluates, use the Unleash playground with
context `schema=orgNNNNNNN`.

Local context fields: [`dev/scripts/setup_unleash.py`](../../dev/scripts/setup_unleash.py).

### Frontend (koku-ui)

UI Unleash setup differs (proxy client, context). Do not assume backend
`stickiness: schema`. Coordinate with frontend owners.

## Lifecycle

1. Create code + Unleash UI flag (permission-based, correct stickiness)
2. Roll out: OFF → selective schemas → stage 100% → prod (only after the card reaches Release to Prod Pending)
3. Validate the new path in production with the flag ON (the flag stays as the rollback switch until then)
4. Remove gate, legacy path, constant, on-prem default; archive Unleash feature

## Related

- Always-on: [`AGENTS.md`](../../AGENTS.md)
- Attached automatically when editing flag code (Claude Code, Cursor): see [`docs/agent/README.md`](README.md)
- Local Unleash creds: [`../devtools.md`](../devtools.md)
