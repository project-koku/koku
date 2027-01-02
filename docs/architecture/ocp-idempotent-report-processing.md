# Idempotent OCP report processing

Processing the same OpenShift report file more than once must leave exactly one copy of its
data, on SaaS (Parquet on S3, read by Trino) and on-prem (PostgreSQL line item tables). Today a
second pass over the same file stores its rows a second time, and the daily summary sums both
copies, so usage and cost model cost for that day are doubled.

The design has two layers:

1. **Phase 1, mitigation:** a session-scoped PostgreSQL advisory lock per payload on the legacy
   Kafka listener, so a second, concurrent delivery of the same payload waits for the first (it is
   retried, not processed in parallel). No schema change; the pattern is already used for cost
   model runs.
2. **Phase 2, fix:** idempotent writes, so any repeated processing (retries, redelivery, the staged
   path) replaces the earlier copy instead of adding to it.

| | |
|---|---|
| **Jira** | [COST-8751](https://redhat.atlassian.net/browse/COST-8751) (impact analysis and design discussion in the comments) |
| **Reproducer** | [PR #6538](https://github.com/project-koku/koku/pull/6538), [`test_repeated_report_processing.py`](../../koku/masu/test/processor/ocp/test_repeated_report_processing.py) |
| **Status** | Phase 1 implemented behind a flag (PR #6538, SaaS Kafka listener only); Phase 2 proposed |
| **Prerequisite reading** | [`csv-processing-ocp.md`](csv-processing-ocp.md) (daily split, Parquet conversion), [`payload_landing.md`](payload_landing.md) (staged ingress), [`onprem_data_flow.md`](../onprem_data_flow.md) |

---

## Problem

### When a file is processed twice

A report file is processed more than once when the same payload is delivered again:

- the same payload is uploaded twice (observed in production: two request ids for the same
  manifest, 10 to 40 seconds apart, processed concurrently by two listener pods);
- the legacy Kafka listener rewinds after a database error, or a pod dies mid-message;
- the staged ingress path ([`_run_claimed`](../../koku/masu/processor/ocp/staged_payloads/process_staged.py))
  retries on any exception, up to `MAX_UPDATE_RETRIES`.

Delivery is at least once in all of these, so the write path has to be idempotent (Phase 2).
Serialising a concurrent second pass (Phase 1) removes the most frequent production case quickly, but
cannot be the correctness guarantee on its own: it does not cover retries after a partial write or
the staged path.

Not affected: size-split payloads. When the operator splits a large report, each part is a
separate file with its own name (`writePart` and `createCSVUploadName` in
koku-metrics-operator `internal/packaging/packaging.go`), packaged one file per tarball under the
same manifest. Each part is processed once and must be kept.

### Why the second copy survives

```mermaid
flowchart LR
    A["report file<br/>…-storage-usage-202612.4.csv"] --> B["divide_csv_daily<br/>counter = report_tracker[type.day.manifest]++"]
    B -->|pass 1| C1["storage_usage.2026-12-16.123.0.csv"]
    B -->|pass 2| C2["storage_usage.2026-12-16.123.1.csv"]
    C1 --> D1["Parquet …123.0_0.parquet<br/>…123.0_daily_0.parquet"]
    C2 --> D2["Parquet …123.1_0.parquet<br/>…123.1_daily_0.parquet"]
    D1 --> E["Trino summary: sum()"]
    D2 --> E
```

1. [`divide_csv_daily()`](../../koku/masu/processor/ocp/staged_payloads/processing.py#L96-L142)
   names each daily file `{report_type}.{day}.{manifest_id}.{counter}.csv`, where `counter` is
   `manifest.report_tracker[f"{report_type}.{day}.{manifest_id}"]`, incremented on every split.
   Both listener paths (legacy and staged) call it through `extract_payload`.
2. SaaS: the Parquet object name is the daily file stem plus a chunk suffix (`_{i}.parquet`,
   `_daily_{i}.parquet`) in
   [`convert_csv_to_parquet()`](../../koku/masu/processor/parquet/parquet_report_processor.py#L465-L553)
   and [`create_daily_parquet()`](../../koku/masu/processor/parquet/parquet_report_processor.py#L555-L566).
   A second pass writes new object names.
3. The pre-write cleanup ([`_delete_old_data()`](../../koku/masu/processor/parquet/parquet_report_processor.py#L672-L699))
   runs once per `{type}.{day}.{manifest}` (the `s3_parquet_cleared_tracker` key), and its filter
   [`select_ocp_s3_parquet_keys_to_clear()`](../../koku/masu/util/aws/common.py#L690) never deletes
   objects of the current manifest, because size-split parts of one manifest share the day and must
   coexist. The post-write dedup
   ([`deduplicate_s3_objects_by_metadata()`](../../koku/masu/util/ocp/common.py#L892)) also only
   removes other manifests. A second copy of the same file under the same manifest is
   indistinguishable from a legitimate part, so it is kept.
4. On-prem: [`delete_day_postgres()`](../../koku/masu/processor/ocp/ocp_report_parquet_processor.py#L113-L197)
   excludes rows of the current manifest (`manifestid IS DISTINCT FROM …` in
   [`reportdb_accessor_postgres.py`](../../koku/koku/reportdb_accessor_postgres.py#L84-L108)), and
   [`write_to_self_hosted_table()`](../../koku/masu/processor/ocp/ocp_report_parquet_processor.py#L238-L292)
   appends with new UUIDs. The rows are added again.
5. Both summary templates (`trino_sql/openshift/reporting_ocpusagelineitem_daily_summary.sql` and its
   `self_hosted_sql` counterpart) sum line items without a manifest or file filter.

A later manifest for the same day replaces the day (cross-manifest replacement), so only
duplicates of the **last** payload for a day persist.

### On-prem writer and transactions

`write_to_self_hosted_table()` passes Django's connection (`connection.connection`) to a new
SQLAlchemy engine per chunk. SQLAlchemy rolls the connection back on first use and commits after
`to_sql`. Any transaction the caller has open on that connection is rolled back, and the rows are
committed on their own. The reproducer neutralises this to keep test data inside the test
transaction. The on-prem part of Phase 2 uses a session-scoped lock so that it does not depend on the writer's
transaction behaviour; fixing the writer is tracked separately.

### Production evidence

Summarised; details are in the COST-8751 comments.

- Duplicate processing of the same file (split count greater than the number of files of that type
  in the manifest) occurs every day, at a low rate (about 0.04% of report type-days), and has
  increased since November 2026.
- Where the duplicated payload was the last one for a day, the daily summary shows exactly 2x pod or
  storage usage for that day. Per-PVC coverage exceeds 24 hours in a day (48 hours), which is not
  reachable by normal usage changes.
- Cost model cost is overstated on those days where the cost model rates the duplicated metrics.
- The staged ingress flag (`cost-management.backend.ingress-staging-listener`) is not enabled in
  production; all observed cases are on the legacy listener path.

---

## Phase 1: serialise concurrent processing of the same payload

### Today

The only duplicate check is
[`record_report_status()`](../../koku/masu/processor/tasks.py#L430-L457), called per report file in
[`extract_payload()`](../../koku/masu/processor/ocp/staged_payloads/processing.py#L478-L494) before
the daily split. It skips a file only when `completed_datetime` is set. Two pods processing the same
payload seconds apart both find it empty, both split and both write.
[`_process_report_file()`](../../koku/masu/processor/_tasks/process.py#L58-L60) then sets
`PROCESSING` and `started_datetime` without checking whether another worker holds the file.

### Mechanism

A session-scoped advisory lock (`pg_try_advisory_lock` / `pg_advisory_unlock`) held for the whole
handling of one payload on the legacy listener, the same pattern as
[`cost_model_run_lock.py`](../../koku/masu/processor/cost_model_run_lock.py) (COST-8575) and the
session lock in
[`ocp_report_db_accessor.py`](../../koku/masu/database/ocp_report_db_accessor.py#L812-L840).

- **Key:** one 64-bit key, the first 8 bytes of sha256 over the namespace, the provider the
  payload was resolved to, the manifest uuid and the sorted report file names of this payload
  ([`payload_lock_key()`](../../koku/masu/processor/ocp/staged_payloads/payload_lock.py)).
  Duplicates of the same payload contend for the same lock. Size-split payloads of one manifest
  carry different files, so they get different keys and keep processing in parallel. The provider
  is part of the key because the manifest uuid and file names come from the upload: two uploads
  resolved to different providers (or organisations) never wait on each other.
- **Scope:** [`process_messages()`](../../koku/masu/external/kafka_msg_handler.py#L428-L460) opens a
  lock scope (context manager) around `handle_message()` and `process_extracted_reports()`.
  `extract_payload()` takes the lock through that scope as soon as the manifest is read, before the
  `record_report_status()` check; the scope releases it in `finally`. On the legacy path extraction
  and processing run in the same thread and the same database session, so one session lock covers
  both.
- **Not acquired:** `extract_payload()` raises `PayloadInProgressError`;
  `legacy_message_processing()` turns it into a retryable `KafkaMsgHandlerError`, so
  `listen_for_messages()` rewinds the offset and retries after `RETRY_SECONDS` instead of
  committing. Log "payload is being processed by another worker, retrying later" and count it in
  `ocp_payload_lock_contended_total`. The listener does not block on the lock: blocking could
  exceed the Kafka `max.poll.interval.ms`, while rewinding keeps polling. The retry downloads the
  payload again; duplicate deliveries are rare, so this cost is accepted.
- **Why not skip and commit:** the delivery would be retired without doing its work. If the holder
  then fails (or the partition was reassigned and the holder dies after losing it), nothing retries
  the payload. Its Resource Optimization files, which are shipped after the lock is taken, would
  also be dropped.
- **Acquired:** the existing `completed_datetime` check skips the files the holder completed, so
  a retry after the holder finished does no work; after a holder failure it processes the files
  that were not completed.

### Why an advisory lock rather than a timestamp claim

A conditional update on `CostUsageReportStatus.started_datetime` (a lease) works across processes,
but its duration is a guess: too short and a slow file is taken over (the duplicate again), too long
and the file of a worker that died stays blocked; a redelivered message that skips such a file loses
it until the next upload. `started_datetime` is only cleared on handled errors
([`process.py`](../../koku/masu/processor/_tasks/process.py#L76-L80)), not when a pod is killed.

A session advisory lock needs no lease and no schema change: when the holder dies, its connection
closes and PostgreSQL releases the lock, so the redelivered message acquires it and processes the
payload.

| Situation | Behaviour |
|-----------|-----------|
| Second pod receives the same payload while the first processes it | Lock not acquired; offset rewound, retried until the first finishes; the retry skips the completed files |
| Holder pod is killed | Connection closes, lock released; the waiting or redelivered message processes the payload |
| Holder fails with an error the listener commits | The waiting duplicate acquires the lock and processes the files without `completed_datetime` (errors that set it, `NotImplementedError` in [`process.py`](../../koku/masu/processor/_tasks/process.py#L80-L84), stay final as with a single delivery) |
| Partition reassigned while the holder still runs | The new owner retries until the lock is free; the offset is not committed before the work is done |
| Listener closes its DB connection after a DB error (`close_and_set_db_connection`) | Lock released; behaviour falls back to today's for that message |
| Same payload arrives after the first finished | Lock acquired; `record_report_status()` skips the completed files (unchanged) |

### Limits

- Legacy Kafka listener only, so in practice SaaS only. On the staged path extraction and
  processing are separate Celery tasks
  ([`process_staged.py`](../../koku/masu/processor/ocp/staged_payloads/process_staged.py)), so a
  session lock cannot span them; outside a lock scope `try_lock_payload()` takes no lock.
- On-prem is not covered. Deployments from the operator have no Kafka: uploads arrive through the
  direct upload endpoint ([`onprem_upload.py`](../../koku/api/onprem_upload.py)) and take the staged
  path. The staged path claims rows per `request_id`
  ([`claim.py`](../../koku/masu/external/downloader/ocp/payload_landing/claim.py)), so the same
  tarball uploaded twice (two request ids) can still be processed concurrently there. A duplicate
  check at staged registration (same manifest uuid and report files already pending or processing)
  is the staged counterpart of this lock; it also covers SaaS once the staged listener flag is on.
- Does not cover a retry after a partial write of the same delivery; Phase 2 does.
- Behind its own enablement flag (IQ-1).

---

## Phase 2: idempotent writes

```mermaid
flowchart LR
    A["report file<br/>…-storage-usage-202612.4.csv"] --> B["divide_csv_daily<br/>part = sha256(basename)[:16]"]
    B -->|pass 1 and pass 2| C["storage_usage.2026-12-16.123.3f9a1c2e7b04d5a8.csv"]
    C --> S["SaaS: same object keys (overwrite)<br/>then prune leftover chunks of the part"]
    C --> P["On-prem: lock part, delete part rows,<br/>write"]
```

### Key decisions

| # | Decision | Rationale |
|---|----------|-----------|
| D1 | The daily file name carries a stable **part id** instead of the counter: `{report_type}.{day}.{manifest_id}.{part_id}` | The original file name distinguishes size-split parts and is identical when the same file is processed again. One change in a function both listener paths share. |
| D2 | `part_id` = first 16 hex characters of `sha256(original_file.name)` | Fixed length and safe characters regardless of operator naming. Only the base name: the full path contains a per-attempt temporary directory. 64 bits is ample for the handful of files per manifest and type. |
| D3 | The cleared key stays `{type}.{day}.{manifest}` (`filename.stem.rsplit(".", 1)[0]`) | Cross-manifest replacement and the hour-based checks (#6145, #6481) are unchanged. |
| D4 | SaaS: overwrite by key, then prune leftover chunks of the same part | Concurrent writers converge on the same keys. Write first, prune second, so a failed attempt never leaves the part missing. |
| D5 | On-prem: nullable `report_part` column; per-part delete then write under a session-scoped advisory lock, with the existing writer | Rows cannot be overwritten by key; the lock serialises concurrent writers of the same part. A crash leaves the part partial until the retry, which deletes and rewrites it. No rewrite of the writer needed. |
| D6 | One accessor method for the part delete: a real `DELETE` in PostgreSQL, a no-op in Trino with deletion on S3 objects | Same pattern as the existing manifest and reportnumhours deletes in `reportdb_accessor_trino.py`. No change to `trino_sql/` or `self_hosted_sql/` summary templates. |
| D7 | `report_tracker` keeps counting splits but is no longer part of file names | It is the production signal used to detect repeated processing. |
| D8 | One enablement flag for both deployments; existing damage repaired by a separate job | Pipeline write path change (see [`unleash-flags.md`](../agent/unleash-flags.md)); the fix does not repair data written before it. |
| D9 | The part id reaches every consumer explicitly, with a test per consumer | The on-prem writer (`report_part`) and the SaaS prune get it through `ocp_files_to_process`; a consumer that does not receive it silently keeps today's behaviour. |

### Part id (both deployments)

In [`divide_csv_daily()`](../../koku/masu/processor/ocp/staged_payloads/processing.py#L96-L142),
with the flag on:

```python
part_id = hashlib.sha256(Path(file_path).name.encode(), usedforsecurity=False).hexdigest()[:16]
day_file = f"{report_type}.{day}.{manifest_id}.{part_id}.csv"
```

The `report_tracker` update stays as it is (D7). The returned metadata gains `report_part`
(`part_id`) and `source_file` (the original base name), carried into `ocp_files_to_process` by
[`create_daily_archives()`](../../koku/masu/processor/ocp/staged_payloads/processing.py#L145-L191)
next to `meta_reportdatestart` and `meta_reportnumhours`.

The archived daily CSV in S3 (`copy_local_report_file_to_s3_bucket`) gets the same stable name, so
a repeated pass overwrites it as well.

### SaaS (S3 and Trino)

- [`get_metadata()`](../../koku/masu/processor/parquet/parquet_report_processor.py#L604-L609) adds
  `ReportPart` and `SourceFile` to the object metadata (traceability; the prune does not need it).
- After the raw and daily Parquet files of a daily file are written, list the raw and daily
  Parquet paths and delete objects whose name starts with the daily file stem
  (`{type}.{day}.{manifest}.{part_id}_`) and that were not written in this attempt. The name prefix
  identifies the part without reading object metadata. The OCP-on-cloud (`openshift`) path needs
  no pruning: the OCP writer does not write there.
- No change to the pre-write cleanup or the post-write dedup: they keep handling other manifests.
- No Trino schema change.

Concurrent writers of the same part write the same keys with the same content (same manifest, same
file). Each writer only prunes keys of the part that it did not write; with identical content both
writers produce the same key set, so neither prunes the other's objects.

### On-prem (PostgreSQL)

- Migration (separate PR, merged first): nullable `report_part` (`CharField(max_length=16, null=True)`)
  on every model in `SELF_HOSTED_MODEL_MAP` and `SELF_HOSTED_DAILY_MODEL_MAP`
  ([`self_hosted_models.py`](../../koku/reporting/provider/ocp/self_hosted_models.py)), on the
  `OCPLineItemBase` abstract base. Nullable, so the previous release keeps inserting.
- `write_to_self_hosted_table()` sets `report_part` from the daily file's metadata. The writer is
  otherwise unchanged.
- For each daily file, `convert_to_parquet()` on-prem brackets the part with a session-scoped lock
  (the same pattern as Phase 1 and the cost model run lock):

  ```text
  SELECT pg_advisory_lock(hashtext('ocp_part'), hashtext(source || day || manifest || part))
  try:
      DELETE raw and daily rows WHERE source, year, month, usage_start = day, manifestid, report_part
      write raw chunks and daily frames (existing writer)
  finally:
      SELECT pg_advisory_unlock(...)
  ```

  The lock serialises concurrent writers of the same part (without it, both could delete before
  either inserts). The delete and the chunk writes commit separately, as today; a crash leaves the
  part partial until the retry, which deletes and rewrites it. Rows written before the change have
  `report_part` NULL and are not touched.
- A session-level lock survives the rollback and commit the writer's SQLAlchemy engine issues on the
  shared connection (see "On-prem writer and transactions"); a transaction-scoped lock would not.
  Making the writer take part in Django transactions is a separate hardening task.
- New accessor method `get_delete_report_part_sql(...)` in
  [`reportdb_accessor.py`](../../koku/koku/reportdb_accessor.py) with the PostgreSQL implementation;
  the Trino implementation returns `""` (D6).

### Feature flag

Phase 2 flag: `cost-management.backend.ocp-idempotent-report-parts` (name to confirm), constant in
[`koku/masu/processor/__init__.py`](../../koku/masu/processor/__init__.py). Off by default in
SaaS, on by default on-prem through `ONPREM_FLAG_DEFAULTS` in
[`koku/koku/feature_flags.py`](../../koku/koku/feature_flags.py) once the migration is released.
Evaluated per schema in `divide_csv_daily()`; downstream steps follow the name they receive (a
daily file with a part id gets the prune or the per-part delete, a counter name keeps today's
behaviour), so a flag change mid-manifest cannot mix behaviours within one daily file. This relies
on D9: each consumer must receive the part id, and has a test that fails if it does not.

Phase 1 flag: `cost-management.backend.ocp-payload-processing-lock` (name to confirm), evaluated per
schema in `extract_payload()`.

---

## Edge cases

| Case | Behaviour |
|------|-----------|
| Size-split parts of one manifest, same day | Different file names, different part ids, all kept. |
| Same payload processed concurrently by two pods | Phase 1 (legacy listener): the second pod waits (Kafka retry) and then skips the completed files. Phase 2: SaaS same keys, overwrite; on-prem the second writer waits on the part lock, then replaces the first writer's rows. |
| Retry after a partial write | SaaS: same keys overwritten, leftover chunks pruned. On-prem: the retry deletes the partial part and rewrites it. |
| A later manifest for the same day | Unchanged: cross-manifest replacement and hour-based checks still apply. |
| Old operators without daily reports (`operator_version` set, `operator_daily_reports` false) | Not split, original file name used as-is; `should_s3_parquet_be_cleared` is false. Out of scope; no change. |
| Manifests in flight when the flag is switched on | One copy under the counter name and one under the part name are possible, once per such manifest. |
| Existing duplicated data | Not repaired by the fix; see remediation below. |

---

## Remediation of existing data

A one-off job (separate PR), run per schema and source over the retention window:

1. Find Parquet objects (raw, daily, OCP-on-cloud) and archived daily CSVs with the same
   `{type}.{day}.{manifest}` and more than one counter suffix. These are candidates only: size-split
   parts of one report also share `{type}.{day}.{manifest}` with different counters and must be
   kept. The counter name does not record which original report file a set came from, and equal
   sizes do not prove two sets are the same part.
2. Group the candidate sets by content: a fingerprint of the sorted rows (for example a hash over
   the rows of the counter set). Two sets with the same fingerprint are the same report part
   processed twice; keep one and delete the others. Sets whose content differs are different parts
   (or an unexplained difference) and are kept; report them instead of deleting.
3. Re-run the summary and the cost model update for the affected days.

On-prem: equivalent detection on rows with the same `manifestid`, day and identical content is
harder without `report_part`; scope to be decided (IQ-4).

---

## Open questions

| ID | Question | Status | Proposal |
|----|----------|--------|----------|
| IQ-1 | Flag names | Open | Phase 1 `cost-management.backend.ocp-payload-processing-lock`, Phase 2 `cost-management.backend.ocp-idempotent-report-parts` |
| IQ-2 | Part id length | Proposed | 16 hex characters of sha256 (D2) |
| IQ-3 | On-prem writer commits and rolls back the caller's transaction | Separate task | Write through Django's cursor (`COPY` or `execute_values`); not required by this design |
| IQ-4 | On-prem remediation for rows written before `report_part` | Open | Detect duplicated (source, day, manifest) by row counts against the manifest's file count; decide after SaaS remediation |
| IQ-5 | Should a second, concurrent pass be prevented? | Resolved | Yes, Phase 1: session advisory lock per payload on the legacy listener; the second delivery is retried, not committed |
| IQ-7 | Phase 1 metric name and alerting | Resolved | `ocp_payload_lock_contended_total`: deliveries sent back for retry because another worker holds the payload |
| IQ-6 | Why is the same payload uploaded twice? | Open | Investigate operator upload timeout and retry (COST-8749) |

---

## Tests

The reproducer ([PR #6538](https://github.com/project-koku/koku/pull/6538)) defines the acceptance
tests; they run the real path from `divide_csv_daily()` through `convert_to_parquet()` against the
test database and an in-memory S3:

| Test | Today | With the fix |
|------|-------|--------------|
| Repeated split gives the same daily file names | fails | passes |
| On-prem: processing the same report twice does not duplicate rows | fails (96/4 instead of 48/2) | passes |
| SaaS: processing the same report twice does not duplicate objects | fails (4 instead of 2) | passes |
| On-prem and SaaS: size-split parts are both kept | passes | passes |

To add with Phase 1:

- a second delivery of the same payload while the first holds the lock raises a retryable error
  and records nothing (lock taken through a second database connection);
- the lock is released after processing and after an exception;
- size-split payloads of one manifest get different keys;
- flag off keeps today's behaviour.

To add with Phase 2:

- concurrent writers of the same part (on-prem, two threads with separate connections; needs a
  transactional test case);
- the part id reaches the on-prem writer (`report_part` set) and the SaaS prune (D9);
- a retry with a different chunk count leaves no stale chunks (SaaS prune);
- flag off keeps today's names and behaviour;
- `test_divide_csv_daily` in `test_kafka_msg_handler.py` currently asserts the counter names
  (`.0`, then `.1`); with the flag on it asserts the part id.

---

## Delivery

| Step | Content |
|------|---------|
| 1 | PR #6538: reproducer (failing tests) |
| 2 | Phase 1 PR: payload processing lock on the legacy listener, flag, tests |
| 3 | Enable the Phase 1 flag in stage, then production; watch the contention metric and the duplicate counter (split count against file count) |
| 4 | Migration PR: nullable `report_part` on the self-hosted OCP line item tables |
| 5 | Phase 2 PR: part id, SaaS prune, on-prem per-part delete under the session lock, flag, tests |
| 6 | Remediation PR: detection and cleanup job, summary and cost model re-run |
| 7 | Enable the Phase 2 flag in stage, then production; validate with the duplicate counter and the per-PVC coverage check |
| 8 | Remove the flags and the counter naming |
| Separate | On-prem writer hardening (IQ-3) |

## Risks

- A contended delivery keeps its partition busy (rewind and retry every `RETRY_SECONDS`, downloading
  the payload each time) until the holder finishes. A holder that hangs while holding its session
  blocks that partition too.
- When the holder fails after a partial write, the waiting duplicate processes the files that were
  not completed; data the holder wrote before failing is still duplicated until Phase 2.
- A large part holds the on-prem part lock for the duration of its write; only a concurrent writer
  of the same part waits. A crash leaves the part partial until the retry.
- The one-time mix of counter and part names for manifests in flight at the flag switch (edge cases).
- Remediation deletes customer data objects; it must report before deleting and delete only copies
  proven to be the same report part by content.

## Changelog

| Date | Change |
|------|--------|
| 2026-12-18 | Initial design (COST-8751) |
| 2026-12-18 | Added Phase 1 (session advisory lock per payload on the legacy listener); on-prem Phase 2 uses a session lock with the existing writer; D9 |
| 2026-12-18 | Phase 1 implemented (PR #6538): 64-bit lock key from sha256; scope limited to the Kafka listener (SaaS); on-prem staged path noted as not covered |
| 2026-12-19 | Review: contended deliveries are retried (offset rewound) instead of skipped and committed; provider in the lock key; remediation deletes only content-identical copies |
