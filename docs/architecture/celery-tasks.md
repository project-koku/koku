# Celery Tasks Architecture

This document provides a comprehensive map of all Celery tasks used in the Koku project. Tasks are organized by their module and purpose.

## Table of Contents

- [Report Processing Tasks](#report-processing-tasks)
- [Data Management Tasks](#data-management-tasks)
- [Provider Management Tasks](#provider-management-tasks)
- [Cost Model Tasks](#cost-model-tasks)
- [HCS (Hybrid Committed Spend) Tasks](#hcs-hybrid-committed-spend-tasks)
- [Subscriptions (SUBS) Tasks](#subscriptions-subs-tasks)
- [Sources Tasks](#sources-tasks)
- [Scheduled Beat Tasks](#scheduled-beat-tasks)
- [Queue Configuration](#queue-configuration)

---

## Report Processing Tasks

### `masu.processor.tasks.get_report_files`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `DownloadQueue.DEFAULT`

**Description**: Downloads and processes individual report files from cloud providers. This is the primary task for report ingestion.

**Key Parameters**:
- `customer_name` - Name of the customer owning the cost usage report
- `authentication` - Credentials for accessing the report
- `billing_source` - Location of the cost usage report
- `provider_type` - Provider type (AWS, Azure, GCP, OCP)
- `schema_name` - Database schema name
- `provider_uuid` - Provider unique identifier
- `report_month` - Month for report processing
- `report_context` - Context information including manifest_id, file keys
- `tracing_id` - Request tracing identifier
- `ingress_reports` - Optional ingress report data
- `ingress_reports_uuid` - Optional ingress report UUID

**Retry Configuration**:
- Auto-retries on `TrinoQueryNotFoundError` and transient Azure Cost Management authorization errors (`401` with code `S2S17001`)
- Max retries: Configured via `settings.MAX_UPDATE_RETRIES`
- Exponential backoff with jitter (max 600 seconds)
- Marks the download manifest failed only after the Azure authorization retries are exhausted
- Returns normally after exhaustion so the chord callback can finish processing other downloaded reports

**Workflow**:
1. Downloads report file from provider
2. Extracts and processes the report file (converts to Parquet)
3. Pushes processed data to S3
4. Returns report metadata for summarization

---

### `masu.processor.tasks.retry_report_manifest_discovery`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `DEFAULT`

**Description**: Retries manifest discovery for one provider and billing month after a retryable downloader error. The polling orchestrator schedules this task when the error occurs before per-file download tasks can be created.

**Key Parameters**:
- `provider_uuid` - Provider whose manifest discovery failed
- `report_month` - Billing month to retry
- `queue_name` - Optional queue override for the manifest's processing tasks
- `ingress_reports` / `ingress_report_uuid` - Optional ingress report context
- `summarize_reports` - Whether to summarize the resulting reports

**Retry Configuration**:
- Auto-retries on `ReportDownloaderRetryableError`
- Max retries: `settings.MAX_UPDATE_RETRIES`
- Exponential backoff with jitter (max 600 seconds)
- The polling task schedules the first retry after one second; the task uses Celery backoff for subsequent failures
- Logs each retry and logs an error when retries are exhausted, then returns normally so the polling flow can continue
- Looks up the provider when the task runs, keeping credentials out of the Celery message

**Workflow**:
1. Loads the provider's current account configuration
2. Retries manifest discovery for the requested month
3. Starts normal per-file processing if a manifest is found

---

### `masu.processor.tasks.summarize_reports`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `SummaryQueue.DEFAULT`

**Description**: Orchestrates the summarization of processed reports. Deduplicates reports and triggers summary table updates.

**Key Parameters**:
- `reports_to_summarize` - List of reports to process
- `queue_name` - Optional queue override
- `manifest_list` - List of manifest IDs
- `ingress_report_uuid` - Optional ingress report UUID

**Workflow**:
1. Deduplicates reports by provider
2. Determines date ranges for summarization
3. Triggers `update_summary_tables` for each time period

---

### `masu.processor.tasks.update_summary_tables`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `SummaryQueue.DEFAULT`

**Task Name**: `masu.processor.tasks.update_summary_tables`

**Description**: Populates summary tables with aggregated cost and usage data. This is the core summarization task.

**Key Parameters**:
- `schema` - Database schema name
- `provider_type` - Provider type
- `provider_uuid` - Provider unique identifier
- `start_date` - Start date for summarization
- `end_date` - End date for summarization (optional)
- `manifest_id` - Manifest identifier
- `ingress_report_uuid` - Ingress report UUID (optional)
- `queue_name` - Queue override (optional)
- `synchronous` - Run synchronously flag (default: False)
- `tracing_id` - Tracing identifier
- `ocp_on_cloud` - Enable OCP on cloud processing (default: True)
- `manifest_list` - List of manifests
- `invoice_month` - Invoice month for processing

**Workflow**:
1. Checks if task is already running or rate-limited
2. Calls `ReportSummaryUpdater` to aggregate data into summary tables
3. Triggers OCP on cloud summarization if applicable
4. For OCP providers: triggers cost model updates
5. Marks manifest as complete
6. Triggers data validation

**Dependencies**:
- Chains to `update_cost_model_costs` (for OCP)
- Chains to `mark_manifest_complete`
- Chains to `validate_daily_data`

---

### `masu.processor.tasks.update_all_summary_tables`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `SummaryQueue.DEFAULT`

**Description**: Triggers summary table updates for all providers across all schemas. Used for bulk re-summarization operations.

**Key Parameters**:
- `start_date` - Start date for summarization
- `end_date` - End date for summarization (optional)

**Workflow**:
1. Retrieves all active provider accounts
2. Queues `update_summary_tables` for each provider

---

### `masu.processor.tasks.update_openshift_on_cloud`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `SummaryQueue.DEFAULT`

**Description**: Updates OpenShift on Cloud summary data by correlating OCP usage with infrastructure provider costs.

**Key Parameters**:
- `schema_name` - Database schema
- `openshift_provider_uuid` - OpenShift provider UUID
- `infrastructure_provider_uuid` - Infrastructure provider UUID (AWS/Azure/GCP)
- `infrastructure_provider_type` - Infrastructure provider type
- `start_date` - Start date
- `end_date` - End date
- `manifest_id` - Manifest ID (optional)
- `queue_name` - Queue override (optional)
- `synchronous` - Synchronous execution flag
- `tracing_id` - Tracing ID

**Retry Configuration**:
- Auto-retries on `ReportSummaryUpdaterCloudError`
- Max retries: `settings.MAX_UPDATE_RETRIES`

**Workflow**:
1. Retrieves latest OCP manifest
2. Checks rate limiting and task deduplication
3. With the `cost-management.backend.ocp_on_cloud_single_flight` flag on (asynchronous calls only), takes a PostgreSQL session advisory lock per (OpenShift source, cloud source, billing month) of the range, in month order (`koku/masu/processor/ocp_on_cloud_run_lock.py`), and holds it for the whole run. The lock cannot expire mid-run and PostgreSQL releases it when the worker dies, so duplicate runs of the same work cannot overlap the way the WorkerCache lock allowed (COST-8410). Different months and different source pairs still run in parallel. Each run also clears its own cluster's rows of the window's summary tables inside the lock (`apply_openshift_on_cloud_window_deletes` → `delete_cluster_scoped_window_data`, scoped by cloud bill + report period for the daily summary and by cloud source + cluster for the UI tables, never truncating shared partitions), so a delayed successor of merged windows and an autoretry cannot double rows, and another cluster sharing the cloud source keeps its rows.
4. A busy lock or a busy deduplication gate defers the window to the delayed tasks (`defer_busy_openshift_on_cloud`) instead of republishing the message immediately: every waiting copy of one (OpenShift source, cloud source, month) coalesces into a single successor row (`DelayedCeleryTasks`, `metadata.work_key`) whose date range covers all windows and whose `manifest_id` is the highest numeric id seen (`keep_highest_manifest_id=True`; a missing id never replaces a stored one, and a non-numeric id keeps latest-call-wins), with `keep_earlier_deadline` so streams of copies cannot postpone it. A deferral happens before the manifest is marked started or the matched-tags cache is dropped — both only happen once the run holds the lock. With the flag off, a busy gate republishes the task immediately, as before.
5. Updates OCP on cloud summary tables
6. Triggers cost model updates
7. Triggers data validation

---

### `masu.processor.tasks.delete_openshift_on_cloud_data`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `RefreshQueue.DEFAULT`

**Description**: Deletes or truncates OCP on cloud summary data for a specific date range and table.

**Key Parameters**:
- `schema_name` - Database schema
- `infrastructure_provider_uuid` - Infrastructure provider UUID
- `start_date` - Start date
- `end_date` - End date
- `table_name` - Table to delete from
- `operation` - Operation type (DELETE_TABLE or TRUNCATE_TABLE)
- `manifest_id` - Manifest ID (optional)
- `tracing_id` - Tracing ID

---

## Data Management Tasks

### `masu.processor.tasks.remove_expired_data`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `DEFAULT`

**Description**: Removes expired report data based on retention policies.

**Key Parameters**:
- `schema_name` - Database schema
- `provider` - Provider type
- `simulate` - Simulation mode (no actual deletion)
- `provider_uuid` - Provider UUID (optional)
- `queue_name` - Queue override (optional)

---

### `masu.processor.tasks.remove_expired_trino_partitions`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `DEFAULT`

**Description**: Removes expired Trino/Hive partitions from object storage.

**Key Parameters**:
- `schema_name` - Database schema
- `provider_type` - Provider type
- `simulate` - Simulation mode

---

### `masu.celery.tasks.remove_expired_data`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Scheduled task that initiates removal of expired report data and Trino partitions for all providers.

**Key Parameters**:
- `simulate` - Simulation mode (default: False)

**Workflow**:
1. Creates an Orchestrator instance
2. Calls `remove_expired_report_data()` for all accounts
3. Calls `remove_expired_trino_partitions()` for OCP providers

---

### `masu.celery.tasks.delete_archived_data`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `SummaryQueue.DEFAULT`

**Description**: Deletes archived data from S3 for a deleted provider. Uses exponential backoff retry strategy.

**Key Parameters**:
- `schema_name` - Database schema
- `provider_type` - Provider type
- `provider_uuid` - Provider UUID

**Retry Configuration**:
- Auto-retries on `ClientError` (AWS)
- Max retries: 10
- Retry backoff: 10 seconds (exponential)

**Workflow**:
1. Validates input parameters
2. Constructs S3 prefixes for CSV and Parquet data
3. Deletes S3 objects under those prefixes
4. For OCP: deletes Hive/Trino partitions

---

### `masu.celery.tasks.purge_trino_files`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Removes files from S3 with a specific prefix. Used for data purging operations.

**Key Parameters**:
- `prefix` - S3 prefix path
- `schema_name` - Database schema
- `provider_type` - Provider type
- `provider_uuid` - Provider UUID

**Feature Flag**: Requires `enable-purge-turnpikes` Unleash flag

---

### `masu.celery.tasks.purge_manifest_records`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Removes manifest records from the database for a provider and date range.

**Key Parameters**:
- `schema_name` - Database schema
- `provider_uuid` - Provider UUID
- `dates` - Dictionary with either `start_date`/`end_date` or `bill_date`

**Feature Flag**: Requires `enable-purge-turnpikes` Unleash flag

**Side Effects**:
- Sets provider `setup_complete` to `False`

---

### `masu.processor.tasks.autovacuum_tune_schema`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `DEFAULT`

**Description**: Tunes PostgreSQL autovacuum settings for tables based on their size.

**Key Parameters**:
- `schema_name` - Database schema to tune

**Configuration**:
- Uses `AUTOVACUUM_TUNING` environment variable for custom thresholds
- Default scale factors:
  - 10M+ rows: 0.01
  - 1M+ rows: 0.02
  - 100K+ rows: 0.05

**Workflow**:
1. Queries table statistics (n_live_tup)
2. Determines appropriate autovacuum_vacuum_scale_factor
3. Adjusts table-level PostgreSQL settings

---

### `masu.celery.tasks.autovacuum_tune_schemas`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Scheduled task that triggers autovacuum tuning for all tenant schemas.

**Workflow**:
1. Retrieves all tenant schemas
2. Queues `autovacuum_tune_schema` for each schema

---

### `masu.celery.tasks.precreate_upcoming_partitions`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Scheduled task that queues creation of next month's partitions for all tenant schemas, so the first of the month does not need partition DDL on the processing path.

**Workflow**:
1. Retrieves all tenant schemas (excluding `public` and the template schema)
2. Queues `precreate_schema_partitions` for each schema with next month's start date

---

### `masu.celery.tasks.precreate_schema_partitions`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Creates the partitions for one month in one schema via `koku.pg_partition.precreate_monthly_partitions`.

**Workflow**:
1. For each range-partitioned table with a default partition, skips the month if its partition already exists
2. Skips the month if the default partition already holds rows for it (left to the on-demand path, which moves the rows)
3. Creates the partition with a session `lock_timeout` (5 s); creating a partition needs an `ACCESS EXCLUSIVE` lock on the parent, so a busy table is skipped instead of making every later statement wait, and a later run retries it

---

### `masu.processor.tasks.remove_stale_tenants`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `DEFAULT`

**Description**: Removes stale tenant records that have no associated sources and haven't been updated in 2+ weeks.

**Workflow**:
1. Identifies tenants without sources
2. Filters for tenants not updated in 2 weeks
3. Deletes tenant records
4. Clears tenant cache

---

### `masu.processor.tasks.validate_daily_data`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `PriorityQueue.DEFAULT`

**Description**: Validates data integrity between PostgreSQL and Trino tables.

**Key Parameters**:
- `schema` - Database schema
- `start_date` - Start date for validation
- `end_date` - End date for validation
- `provider_uuid` - Provider UUID
- `ocp_on_cloud_type` - OCP on cloud infrastructure type (optional)
- `context` - Context dictionary

**Feature Flag**: Requires validation to be enabled for the schema

---

## Provider Management Tasks

### `masu.celery.tasks.check_report_updates`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Scheduled task that initiates the report scanning and download process for all providers.

**Workflow**:
1. Creates an Orchestrator instance
2. Calls `prepare()` which:
   - Gets polling batch of providers
   - Starts manifest processing for each provider
   - Downloads new reports

---

### `masu.processor.tasks.mark_manifest_complete`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `PriorityQueue.DEFAULT`

**Description**: Marks a manifest and provider as complete after all processing is finished.

**Key Parameters**:
- `schema` - Database schema
- `provider_type` - Provider type
- `provider_uuid` - Provider UUID
- `ingress_report_uuid` - Ingress report UUID (optional)
- `tracing_id` - Tracing ID
- `manifest_list` - List of manifest IDs

**Workflow**:
1. Updates provider's `data_updated_timestamp` for non-OCP sources (OCP freshness is stamped by `update_cost_model_costs` after rates/distribution)
2. Marks manifests as completed in the database
3. Marks ingress report as completed (if applicable)

---

### `masu.celery.tasks.delete_provider_async`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `PriorityQueue.DEFAULT`

**Description**: Asynchronously deletes a provider record from the database.

**Key Parameters**:
- `name` - Provider name
- `provider_uuid` - Provider UUID
- `schema_name` - Database schema

---

### `masu.celery.tasks.out_of_order_source_delete_async`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `PriorityQueue.DEFAULT`

**Description**: Handles deletion of sources that were deleted out of order.

**Key Parameters**:
- `source_id` - Source ID to delete

---

### `masu.celery.tasks.missing_source_delete_async`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `PriorityQueue.DEFAULT`

**Description**: Handles deletion of missing sources.

**Key Parameters**:
- `source_id` - Source ID to delete

---

## Cost Model Tasks

### `masu.processor.tasks.update_cost_model_costs`

**Module**: `koku/masu/processor/tasks.py`

**Queue**: `CostModelQueue.DEFAULT`

**Description**: Updates usage charge information using cost models. Required for all OCP providers even without a cost model (for default distribution).

**Key Parameters**:
- `schema_name` - Database schema
- `provider_uuid` - Provider UUID
- `start_date` - Start date (optional)
- `end_date` - End date (optional)
- `queue_name` - Queue override (optional)
- `synchronous` - Synchronous execution flag
- `tracing_id` - Tracing ID

**Workflow**:
1. Checks if task is already running or rate-limited (WorkerCache, keyed by schema, provider and the exact date range)
2. For asynchronous calls, takes a PostgreSQL session advisory lock per provider and billing month of the range, in month order (`koku/masu/processor/cost_model_run_lock.py`), and holds it for the whole update, distribution and UI summaries included. Different months of a provider still run in parallel. Synchronous calls (no production caller) run without the lock.
3. Calls `CostModelCostUpdater` to apply cost model rates
4. Updates provider's `data_updated_timestamp` (this is the OCP ingest freshness stamp; cloud ingest stamps in `mark_manifest_complete` instead)

**Single-flight per provider month** (COST-8575): every cost model writer deletes its window and then inserts, as separate statements, and WorkerCache does not keep apart overlapping but different ranges, so two such runs could double rows. If a month's lock stays busy for two minutes, the run does not block its worker: `defer_busy_cost_model_update` hands its window to the delayed cost-model update of that provider month (see [Delayed cost-model updates](#delayed-cost-model-updates)) with deadline 0 and `keep_earlier_deadline`, and returns. A deferred run returns successfully, so a chained `mark_manifest_complete` / `validate_daily_data` still runs, as for a WorkerCache requeue; for OCP the validation compares usage (`pod_effective_usage_cpu_core_hours`), not cost model costs.

---

## HCS (Hybrid Committed Spend) Tasks

### `hcs.tasks.collect_hcs_report_data_from_manifest`

**Module**: `koku/hcs/tasks.py`

**Queue**: `hcs`

**Description**: Collects and processes HCS report data from manifests.

**Key Parameters**:
- `reports_to_hcs_summarize` - List of reports to process

**Supported Providers**:
- AWS
- Azure
- GCP

**Workflow**:
1. Deduplicates reports
2. Determines date ranges and finalization requirements
3. Triggers `collect_hcs_report_data` for each report

---

### `hcs.tasks.collect_hcs_report_data`

**Module**: `koku/hcs/tasks.py`

**Queue**: `hcs`

**Description**: Generates HCS reports for a specific provider and date range.

**Key Parameters**:
- `schema_name` - Database schema
- `provider_type` - Provider type
- `provider_uuid` - Provider UUID
- `start_date` - Start date (default: today - 2 days)
- `end_date` - End date (default: today)
- `tracing_id` - Tracing ID
- `finalize` - Finalization flag (default: False)

**Retry Configuration**:
- Auto-retries on `ClientError`
- Max retries: `settings.MAX_UPDATE_RETRIES`

**Feature Flag**: Requires `cost-management.backend.hcs-data-processor` Unleash flag or `ENABLE_HCS_DEBUG`

---

### `hcs.tasks.collect_hcs_report_finalization`

**Module**: `koku/hcs/tasks.py`

**Queue**: `hcs`

**Description**: Runs finalization for HCS reports. Typically scheduled for the 15th of each month.

**Key Parameters**:
- `month` - Month to finalize (optional)
- `year` - Year to finalize (optional, required with month)
- `provider_type` - Provider type filter (optional)
- `provider_uuid` - Provider UUID filter (optional)
- `schema_name` - Schema name filter (optional)
- `tracing_id` - Tracing ID

**Workflow**:
1. Determines finalization date (defaults to current month)
2. Filters providers based on parameters
3. Triggers `collect_hcs_report_data` with finalization flag for each provider

---

## Subscriptions (SUBS) Tasks

### `subs.tasks.extract_subs_data_from_reports`

**Module**: `koku/subs/tasks.py`

**Queue**: `subs_extraction`

**Description**: Extracts subscription data from processed reports and uploads to S3.

**Key Parameters**:
- `reports_to_extract` - List of reports to process
- `metered` - Metered flag from provider data source

**Supported Providers**: Configured via `ENABLE_SUBS_PROVIDER_TYPES` environment variable

**Feature Flag**: Requires `cost-management.backend.subs-data-extraction` Unleash flag or `ENABLE_SUBS_DEBUG` or `metered == "rhel"`

**Workflow**:
1. Deduplicates reports
2. Validates provider type is enabled
3. Extracts subscription data to S3
4. Triggers messaging task if messaging is enabled

---

### `subs.tasks.process_upload_keys_to_subs_message`

**Module**: `koku/subs/tasks.py`

**Queue**: `subs_transmission`

**Description**: Processes S3 subscription data and sends messages to Kafka.

**Key Parameters**:
- `context` - Context dictionary
- `schema_name` - Database schema
- `tracing_id` - Tracing ID
- `upload_keys` - List of S3 keys to process

**Feature Flag**: Requires `cost-management.backend.subs-data-messaging` Unleash flag or `ENABLE_SUBS_DEBUG`

---

## Sources Tasks

### `sources.tasks.delete_source`

**Module**: `koku/sources/tasks.py`

**Queue**: `PriorityQueue.DEFAULT`

**Description**: Deletes a provider and its associated source record.

**Key Parameters**:
- `source_id` - Source ID
- `auth_header` - Authentication header
- `koku_uuid` - Provider UUID
- `account_number` - Account number
- `org_id` - Organization ID

**Retry Configuration**:
- Auto-retries on `ProviderProcessingError`
- Max retries: `settings.MAX_SOURCE_DELETE_RETRIES`
- Exponential backoff enabled

**Workflow**:
1. Marks provider as inactive
2. Calls `SourcesProviderCoordinator.destroy_account()`
3. Deletes provider and source records

---

### `sources.tasks.delete_source_beat`

**Module**: `koku/sources/tasks.py`

**Queue**: `SummaryQueue.DEFAULT`

**Description**: Scheduled task that processes sources marked for deletion.

**Workflow**:
1. Loads providers marked with `pending_delete=True`
2. Queues `delete_source` for each provider

---

### `sources.tasks.source_status_beat`

**Module**: `koku/sources/tasks.py`

**Queue**: `PriorityQueue.DEFAULT`

**Description**: Scheduled task that pushes source status updates.

**Workflow**:
1. Retrieves all sources with source_id
2. Pushes status update for each source via `SourceStatus`

---

## Scheduled Beat Tasks

The following tasks are scheduled via Celery Beat in `koku/koku/celery.py`:

### Report Download Schedule

**Task**: `masu.celery.tasks.check_report_updates`

**Schedule**: Configured via `REPORT_DOWNLOAD_SCHEDULE` (default: hourly `0 * * * *`)

**Enabled**: When `SCHEDULE_REPORT_CHECKS` environment variable is `True`

---

### Expired Data Removal

**Task**: `masu.celery.tasks.remove_expired_data`

**Schedule**: Configured via `REMOVE_EXPIRED_REPORT_DATA_ON_DAY` (default: 1st of month) and `REMOVE_EXPIRED_REPORT_UTC_TIME` (default: 00:00)

**Enabled**: When `REMOVE_EXPIRED_REPORT_DATA_ON_DAY != 0`

---

### Autovacuum Tuning

**Task**: `masu.celery.tasks.autovacuum_tune_schemas`

**Schedule**: Configured via `VACUUM_DATA_DAY_OF_WEEK` and `VACUUM_DATA_UTC_TIME` (default: daily at 00:00)

**Always Enabled**: Yes

---

### Partition Pre-creation

**Task**: `masu.celery.tasks.precreate_upcoming_partitions`

**Schedule**: Every 8 hours (05:30, 13:30, 21:30 UTC) from `PRECREATE_PARTITIONS_START_DAY` through month end. The default is 15 (`30 5,13,21 15-31 * *`); the setting accepts 1–28 so every month has at least one run. Set it on the scheduler deployment to start earlier in an environment.

---

### Source Deletion

**Task**: `sources.tasks.delete_source_beat`

**Schedule**: Daily at 04:00 (`0 4 * * *`)

**Always Enabled**: Yes

---

### Source Status Push

**Task**: `sources.tasks.source_status_beat`

**Schedule**: Configured via `SOURCE_STATUS_SCHEDULE` (default: daily at 03:00 `0 3 * * *`)

**Always Enabled**: Yes

---

### Azure Storage Capacity Scraping

**Task**: `masu.celery.tasks.scrape_azure_storage_capacities`

**Schedule**: Daily at 02:00

**Always Enabled**: Yes

**Description**: Scrapes Azure disk capacity information from Azure documentation.

---

### Account Hierarchy Crawling

**Task**: `masu.celery.tasks.crawl_account_hierarchy`

**Schedule**: Daily at 00:00

**Always Enabled**: Yes

**Description**: Crawls AWS organization structure for account hierarchy.

---

### Currency Exchange Rates

**Task**: `masu.celery.tasks.get_daily_currency_rates`

**Schedule**: Daily at 01:00

**Enabled**: When `CURRENCY_URL` is a non-empty value (configured via environment / app-interface)

**Description**: Fetches latest currency exchange rates from the configured API and upserts dynamic monthly rates for the current month and the next month per tenant. When `CURRENCY_URL` is unset/empty (typical on-prem / airgapped), the beat is not registered so the worker does not attempt outbound requests. Newly cloned tenant schemas are filled from the existing shared snapshot at schema creation and do not wait for this beat.

---

### HCS Report Finalization

**Task**: `hcs.tasks.collect_hcs_report_finalization`

**Schedule**: 15th of each month at 00:00

**Always Enabled**: Yes

---

### Delayed Task Trigger

**Task**: `masu.celery.tasks.trigger_delayed_tasks`

**Schedule**: Configured via `DELAYED_TASK_POLLING_MINUTES` (default: every 30 minutes)

**Always Enabled**: Yes

**Description**: Processes delayed/deferred Celery tasks.

---

### Ingress Staging Reconciler

**Task**: `masu.external.downloader.ocp.payload_landing.reconcile_ingress_staging`

**Schedule**: Every minute

**Queue**: `ocp` (default beat routing; consumed by `worker-ocp`)

**Description**: Lists `ingress_staging/pending/` and registers up to 1000 S3 inbox markers into staging rows before it enqueues work. A marker is deleted only after the upsert succeeds. It then enqueues staged HCCM ingress rows that the listener's eager handoff did not finish. It does not claim rows. A successful publish sets `reconciled_at`; that `request_id` is not published again until the two-hour lease passes. Pending rows younger than one minute are left for the in-flight task. The worker task `masu.processor.ocp.staged_payloads.process_staged.process_staged_ingress_payload` claims the row and extracts the tarball on the customer OCP queue (`ocp`, `ocp_xl`, or `ocp_penalty`). Line items run as `process_staged_ingress_reports` on that same queue family. See [`reconcile.py`](../../koku/masu/external/downloader/ocp/payload_landing/reconcile.py) and [`process_staged.py`](../../koku/masu/processor/ocp/staged_payloads/process_staged.py).

---

### Ingress Staging Retention

**Task**: `masu.external.downloader.ocp.payload_landing.expire_ingress_staging`

**Schedule**: Hourly at minute 0

**Queue**: `ocp` (default beat routing; consumed by `worker-ocp`)

**Description**: Deletes `processed` staging rows whose `stored_at` is older than seven days, and deletes the matching tarball and `by_request` receipt. `failed` rows and their objects are kept. Each run loops in batches of 100 until the expired backlog is gone or a 55-minute time budget elapses.

---

## Additional Utility Tasks

### `masu.celery.tasks.collect_queue_metrics`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Collects Celery queue depth metrics for monitoring.

**Returns**: Dictionary of queue names to queue lengths

---

### `masu.celery.tasks.get_celery_queue_items`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Retrieves detailed information about tasks in queues.

**Key Parameters**:
- `queue_name` - Specific queue to inspect (optional)
- `task_name` - Specific task to filter by (optional)

**Returns**: Dictionary of queue names to task information

---

### `masu.celery.tasks.trigger_delayed_tasks`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DownloadQueue.DEFAULT`

**Description**: Triggers execution of delayed Celery tasks.

**Workflow**:
1. Calls `DelayedCeleryTasks.trigger_delayed_tasks()`
2. Locks the expired delay records (`select_for_update`) and deletes them in one transaction
3. Each delete fires the record's task through `pre_delete` with the record's current payload; a concurrent `create_or_reset_timeout` on the same record either commits first (its merged range fires) or waits and then creates a new record

#### Delayed cost-model updates

User-driven cost-model and price-list edits debounce via
[`delayed_update_cost_model_costs`](../../koku/masu/processor/tasks.py)
instead of immediately enqueueing `update_cost_model_costs` on the PriorityQueue.

- **Debounce key**: `(task_name, provider_uuid, billing_month)` stored on
  `DelayedCeleryTasks` (`metadata.billing_month`)
- **Payload**: `task_args=[schema_name, provider_uuid]`; date range in named
  `task_kwargs` (`start_date` / `end_date`) so coalesce is not index-based
- **Coalesce**: further edits for the same provider/month reset the timeout and
  keep the widest date range (`min` start, `max` end) inside
  `DelayedCeleryTasks.create_or_reset_timeout` (`merge_date_range=True`) under
  `transaction.atomic()` + `select_for_update()` so concurrent widens serialize
- **Month split**: cross-month ranges become one delayed row per calendar month
  (`DateHelper.list_month_tuples`)
- **Latency**: after the last edit, wait is approximately `DELAYED_TASK_TIME`
  (default 3600s) plus up to one Beat poll interval (`DELAYED_TASK_POLLING_MINUTES`)
- **Busy-lock deferrals** (single-flight, see `update_cost_model_costs` and
  `update_openshift_on_cloud`): a run whose provider month (or source-pair month,
  for OCP-on-cloud) is locked by another run writes into the same row with deadline 0
  and `keep_earlier_deadline=True`, which marks the row (`metadata.keep_earlier_deadline`).
  From then on any reset of that row, including a later edit through
  `delayed_update_cost_model_costs`, can move its deadline earlier but never later, so the
  row fires on the next Beat poll whatever arrives meanwhile. The mark goes with the row
  when it fires; unmarked rows keep the ordinary debounce. A busy deferral is stored even
  when `disable-celery-task-delay` is ON (firing at once would meet the same busy lock).
  OCP-on-cloud rows carry `metadata.work_key` (the cloud source UUID) so one OpenShift
  source summarized against several cloud sources keeps one successor per cloud source.
  Apart from the merged date range, a reset replaces the payload with the latest call's;
  OCP-on-cloud deferrals pass `keep_highest_manifest_id=True`, so a delayed or redelivered
  copy arriving after a newer one cannot move the row's `manifest_id` back.
  `create_or_reset_timeout` serializes a key's first creation with a transaction-scoped
  advisory lock (`_lock_delayed_task_creation`): `SELECT ... FOR UPDATE` locks nothing
  when the lookup is empty, so without it two busy copies deferring at the same moment
  would both insert a row for the same work.
- **Bypass**: when Unleash flag
  `cost-management.backend.disable-celery-task-delay` is ON for the schema, the
  delayed row is deleted immediately so `pre_delete` fires the real task promptly.
  Uses `fallback_development_true` so local/CI skip the stall when Unleash is
  unavailable. Unit tests that assert delayed rows persist must mock the flag OFF.
- **Which `is_celery_task_delay_disabled` to mock**: both `delayed_summarize_current_month`
  and `delayed_update_cost_model_costs` live in
  [`masu/processor/tasks.py`](../../koku/masu/processor/tasks.py) and import the
  checker from `masu.processor`. Always patch the **import site**, regardless of
  which higher-level caller triggers it (e.g. tag-mapping's
  `resummarize_current_month_by_tag_keys` or the cost-model API):
  `@patch("masu.processor.tasks.is_celery_task_delay_disabled", return_value=False)`.
  Patching `masu.processor.is_celery_task_delay_disabled` (the definition site) has
  no effect on the caller's already-bound reference.

Pipeline (`update_summary_tables` / OCP-on-cloud) still enqueues immediately.
The Masu `update_cost_model_costs` API defaults to immediate enqueue; pass
`delayed=true` to use `delayed_update_cost_model_costs` and receive a
`tracing_id` instead of Celery task IDs.

Tag-mapping resummarize continues to use `delayed_summarize_current_month`
(one row per provider for the current month; no billing-month key).

---

### `masu.celery.tasks.get_daily_currency_rates`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Fetches and updates daily currency exchange rates. Celery Beat schedules this task only when `CURRENCY_URL` is set.

**Configuration**:
- URL: `settings.CURRENCY_URL` (empty by default; set via environment / app-interface for SaaS)
- Retry strategy: 5 retries with exponential backoff on the HTTP fetch

**Workflow**:
1. If `CURRENCY_URL` is empty, skips the API fetch (logs and continues without dynamic discovery)
2. Otherwise fetches exchange rates from the external API
3. Updates `ExchangeRates` model for valid currencies and rebuilds the exchange rate cache
4. Upserts `MonthlyExchangeRate` dynamic rows for the current month and the next month per tenant (and may invalidate report view cache). Static definitions are rematerialized from the current month through their end date. A newly cloned schema is filled the same way when `Tenant.create_schema` commits, so it does not wait for this beat.

---

### `masu.celery.tasks.sync_events_sources`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Periodic beat task that discovers and dispatches `sync_events_source` for every active `Events` / `Events-local` provider. Celery Beat registers this beat (`sync_events_sources`) only when `COST_EVENTS_URL` is set, using `COST_EVENTS_SYNC_SCHEDULE` (default `*/15 * * * *`).

**Feature Flag**: Requires `cost-management.backend.events_source` (automatically active on-prem when `COST_EVENTS_URL` is set).

**Workflow**:
1. Checks `is_events_source_enabled()`.
2. When `COST_EVENTS_URL` is set, runs `ensure_builtin_events_source()` for each existing customer tenant to ensure a built-in `Events` provider exists without manual source setup.
3. Dispatches `sync_events_source.s(schema_name, provider_uuid, ...)` onto the customer's `DownloadQueue`.

---

### `masu.celery.tasks.sync_events_source`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DownloadQueue.DEFAULT`

**Description**: Pulls dirty daily cost rollups from `koku-events` (`GET /api/v1/export/dirty-dates` and `GET /api/v1/export/daily`) for a single `Events` provider and updates all PostgreSQL daily summary, UI summary, and tag summary tables.

**Key Parameters**:
- `schema_name` - Database schema name
- `provider_uuid` - Provider unique identifier
- `start_date` - Optional explicit backfill start date (`YYYY-MM-DD`)
- `end_date` - Optional explicit backfill end date (`YYYY-MM-DD`)
- `tracing_id` - Optional tracing identifier

**Feature Flag**: Requires `cost-management.backend.events_source`.

**Workflow**:
1. Reads the provider's last watermark (`Provider.polling_timestamp`, or `start_date`/`end_date` for backfill).
2. Calls `GET /api/v1/export/dirty-dates?since=<watermark>` to obtain `dirty_dates` and the server snapshot timestamp `as_of`.
3. Streams NDJSON rollups via `GET /api/v1/export/daily?dates=...&format=ndjson` (chunked to at most 366 dates per request).
4. Atomically replaces affected daily summary rows, updates enabled tag keys, applies tag mappings, applies markup cost model percentages (`EventsCostModelCostUpdater`), rebuilds UI summary tables and tag summaries, and ensures any newly seen event currencies are enabled in `TenantCurrency`.
5. Records a `CostUsageReportManifest` audit row, advances `Provider.polling_timestamp` to `as_of`, and invalidates the Events view cache.

---

### `masu.celery.tasks.scrape_azure_storage_capacities`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Scrapes Azure disk capacity information from Azure documentation.

**Workflow**:
1. Uses `AzureDiskSizeScraper` to fetch disk sizes
2. Creates/updates `DiskCapacity` records

---

### `masu.celery.tasks.crawl_account_hierarchy`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Crawls top-level accounts to discover organizational hierarchy.

**Key Parameters**:
- `provider_uuid` - Specific provider to crawl (optional, defaults to all)

**Supported Providers**: AWS (via `AWSOrgUnitCrawler`)

---

### `masu.celery.tasks.check_cost_model_status`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Checks OCP providers without cost models and fires notifications.

**Key Parameters**:
- `provider_uuid` - Specific provider to check (optional, defaults to all OCP providers)

**Workflow**:
1. Filters OCP providers without infrastructure_id
2. Checks if cost model exists
3. Fires notification if missing

---

### `masu.celery.tasks.check_for_stale_ocp_source`

**Module**: `koku/masu/celery/tasks.py`

**Queue**: `DEFAULT`

**Description**: Checks for OpenShift sources that haven't uploaded data recently and fires notifications.

**Key Parameters**:
- `provider_uuid` - Specific provider to check (optional)

**Workflow**:
1. Gets last manifest upload datetime for providers
2. Checks if upload was more than 3 days ago
3. Fires stale source notification

---

## Queue Configuration

### Queue Types

Koku uses multiple queue types to organize task processing:

1. **DEFAULT** - General purpose tasks
2. **DownloadQueue**:
   - `DEFAULT` - Standard download priority
   - `XL` - Extra-large provider downloads
   - `PRIORITY` - High-priority downloads
3. **SummaryQueue**:
   - `DEFAULT` - Standard summary priority
   - `XL` - Extra-large provider summaries
   - `PRIORITY` - High-priority summaries
4. **CostModelQueue**:
   - `DEFAULT` - Standard cost model updates
   - `XL` - Extra-large provider cost models
   - `PRIORITY` - High-priority cost model updates
5. **RefreshQueue**:
   - `DEFAULT` - Standard refresh operations
   - `XL` - Extra-large provider refreshes
   - `PRIORITY` - High-priority refreshes
6. **OCPQueue**:
   - `DEFAULT` - OpenShift-specific processing (includes HCCM ingress staging register, reconcile, extract, and line items when the staging listener flag is on)
   - `XL` - Extra-large OCP providers
   - `PRIORITY` - High-priority OCP processing
7. **PriorityQueue**:
   - `DEFAULT` - High-priority general tasks
   - `XL` - Extra-large high-priority tasks
   - `PRIORITY` - Highest priority tasks
8. **HCS_QUEUE** (`hcs`) - Hybrid Committed Spend processing
9. **SUBS_EXTRACTION_QUEUE** (`subs_extraction`) - Subscription data extraction
10. **SUBS_TRANSMISSION_QUEUE** (`subs_transmission`) - Subscription data messaging

### Queue Selection Logic

Queue selection is dynamic based on:
- **Customer Size**: Large customers (determined by report count threshold `XL_REPORT_COUNT`) use XL queues
- **Provider Type**: OCP providers use OCPQueue for certain operations
- **Priority Override**: Tasks can specify a priority queue via `queue_name` parameter
- **Rate Limiting**: Large customers may be rate-limited to prevent resource exhaustion

### Customer Queue Determination

The `get_customer_queue()` function (in `common.queues`) determines the appropriate queue based on:
1. Schema name (customer identifier)
2. Base queue type
3. XL provider flag (for very large providers)

---

## Task Dependencies and Workflows

### Standard Report Processing Flow

```
check_report_updates (Beat Schedule)
  └─> Orchestrator.prepare()
      └─> start_manifest_processing()
          ├─> retry_report_manifest_discovery (on retryable manifest discovery error)
          └─> get_report_files (Download) [per file]
              └─> _get_report_files (download)
              └─> _process_report_file (convert to Parquet)
              └─> Chord completion triggers:
                  ├─> summarize_reports
                  │   └─> update_summary_tables [per provider/date range]
                  │       ├─> update_openshift_on_cloud (for OCP on Cloud)
                  │       │   └─> update_cost_model_costs (OCP)
                  │       ├─> update_cost_model_costs (for OCP)
                  │       ├─> mark_manifest_complete
                  │       └─> validate_daily_data
                  ├─> collect_hcs_report_data_from_manifest
                  │   └─> collect_hcs_report_data
                  └─> extract_subs_data_from_reports
                      └─> process_upload_keys_to_subs_message
```

### Source Deletion Flow

```
delete_source_beat (Beat Schedule)
  └─> delete_source [per provider]
      └─> SourcesProviderCoordinator.destroy_account()
          └─> delete_archived_data (async)
```

---

## Performance Considerations

### Task Deduplication

Several tasks implement deduplication to prevent concurrent execution:
- `update_summary_tables` - Uses `WorkerCache` to track running tasks
- `update_openshift_on_cloud` - Uses `WorkerCache` to track running tasks. With `cost-management.backend.ocp_on_cloud_single_flight` on, also holds a PostgreSQL session advisory lock per (OpenShift source, cloud source, billing month) for the whole run (`ocp_on_cloud_run_lock.py`) and defers busy work to the delayed tasks instead of republishing it. When `cost-management.backend.ocp-on-cloud-month-wide-matched-tags` is on, matched-tag Trino fetches are month-wide, cached in Valkey by schema + OCP provider + cloud provider + month, and single-flighted with `try_lock_single_task` (`cache.add`) so five-day windows inside that run reuse one result. A run that actually processes deletes that cluster/cloud/month entry first so a later rebuild cannot reuse a stale empty result; enabling or disabling tag keys invalidates every matched-tags entry for the tenant.
- `update_cost_model_costs` - Uses `WorkerCache` for deduplication

### Rate Limiting

Large customers are rate-limited to prevent resource exhaustion:
- Checked via `is_rate_limit_customer_large(schema)`
- Implemented via `rate_limit_tasks(task_name, schema)`
- Tasks are requeued when rate-limited

### Worker Configuration

- **Max tasks per worker**: Configured via `MAX_CELERY_TASKS_PER_WORKER` (default: 10)
- **Worker alive timeout**: Configured via `WORKER_PROC_ALIVE_TIMEOUT` (default: 4 seconds)
- **Probe liveness heartbeat**: Configured via `PROBE_LIVENESS_HEARTBEAT_SECONDS` (default: 60). Worker `/livez` fails if the Celery parent heartbeat is older than this. Long-running child tasks stay live while the parent still ticks. Listener `/livez` is separate (consumer thread alive/dead, not this timer).
- **Broker retry**: Max 4 retries with exponential backoff (max 3 seconds)

---

## Monitoring and Debugging

### Tracing

All tasks support tracing via `tracing_id` parameter:
- Used for correlating log entries
- Typically set to `manifest_id`, `request_id`, or generated UUID
- Included in all structured log messages via `log_json()`

### Metrics

Tasks expose Prometheus metrics:
- `GET_REPORT_ATTEMPTS_COUNTER` - Report download attempts
- `REPORT_FILE_DOWNLOAD_ERROR_COUNTER` - Download errors
- `PROCESS_REPORT_ATTEMPTS_COUNTER` - Processing attempts
- `PROCESS_REPORT_ERROR_COUNTER` - Processing errors
- `REPORT_SUMMARY_ATTEMPTS_COUNTER` - Summary attempts
- `COST_MODEL_COST_UPDATE_ATTEMPTS_COUNTER` - Cost model update attempts

Celery workers also record one duration observation per task attempt through the existing `/metrics` pull
endpoint. The parent Request callbacks live in [celery_metrics.py](../../koku/koku/celery_metrics.py); metric definitions
are in [prometheus_stats.py](../../koku/masu/prometheus_stats.py).

- `koku_celery_task_duration_seconds` - Duration histogram by task name, normalized queue class
  (`default`, `xl`, `penalty`), and customer schema
- `koku_celery_task_executions_total` - Attempt count by task name, queue class, and outcome
  (`success`, `failure`, `retry`, `other`)
- The `customer_schema` label contains the raw schema name only for XL and penalty routes; all other
  executions use `other`. This keeps customer attribution while avoiding customer labels on the
  general queues. Schemas are read from direct arguments, task context, or the first report dictionary
  in a list argument such as `summarize_reports(reports_to_summarize, ...)`.

Task IDs stay out of metric labels. Each completed pool attempt emits a structured log entry with the task ID,
duration, outcome, retry count, worker, queue class, and customer schema for Kibana investigation. The
[`TaskMetricsRequest`](../../koku/koku/celery_metrics.py) used by
[`LogErrorsTask`](../../koku/koku/celery.py) records from the worker parent's pool callbacks. There is no
metrics queue, consumer thread, or child signal writer. Celery generates an optimized `on_success` method;
the request wraps that final bound callback during initialization and preserves Celery's acknowledgement,
retry, and failure handling even if telemetry raises. The instance callback wrapper is removed when the
attempt completes so finished requests can be reclaimed without a cyclic garbage collection pass.

Successful child results supply their execution runtime. Celery failures and retries can omit the runtime;
those attempts, worker loss, and hard timeouts use monotonic elapsed time since pool acceptance, including
any delay before the parent detects the failure.
Duplicate callback notifications are counted once per request. Attempts that never reach pool acceptance
and direct/eager execution do not produce these pool metrics. Terminating the entire worker pod before a
callback or scrape can still lose observations.

Async prefork callbacks execute on the parent event loop. For the threaded pool fallback, a lock around
metric updates and `os.register_at_fork` handlers ensure a fork waits for those updates to finish; the lock
is released in both parent and child. The parent alone writes these task metrics, avoiding a new pair of
histogram and counter files for every recycled child. Both task metrics bind an isolated value group when
labels are first used. Its `histogram_-<pid>.db` and `counter_-<pid>.db` files use negative identifiers to avoid
sharing mmap writers with existing positive-PID files. Ordinary child metric updates cannot reset inherited
task series into child files; the multiprocess collector merges the two groups normally.

The probe server's [`/metrics` handler](../../koku/koku/probe_server.py) merges multiprocess files on every
scrape. The parent histogram and counter files remain between scrapes because they hold cumulative values for
the next scrape; the worker pod's `/tmp` is cleared when the pod is replaced. Other metrics written directly
by child processes still follow the existing per-process file lifecycle. The
[`mark_process_dead` call](../../koku/gunicorn_conf.py) is for Gunicorn children and only cleans live-gauge
files; deleting histogram or counter files would make the aggregated values drop. For a production `/tmp`
snapshot (with `pods/exec` access):

```sh
oc --context=prod -n hccm-prod exec deploy/koku-clowder-worker-download -- sh -c 'ls /tmp/*.db | wc -l; du -sh /tmp'
```

Histogram boundaries are 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800, and 3600 seconds.

### Task Inspection

Use `get_celery_queue_items` task to inspect queue contents:
```python
from masu.celery.tasks import get_celery_queue_items

# Get all tasks in all queues
get_celery_queue_items.delay()

# Get tasks in specific queue
get_celery_queue_items.delay(queue_name='summary')

# Get specific task type
get_celery_queue_items.delay(task_name='masu.processor.tasks.update_summary_tables')
```

---

## Error Handling

### Automatic Retries

Tasks with automatic retry configuration:
- `retry_report_manifest_discovery` - Retries retryable manifest discovery failures, including Azure Cost Management `401` responses with code `S2S17001`
- `get_report_files` - Retries on Trino 404 errors and Azure Cost Management `401` responses with code `S2S17001`
- `update_openshift_on_cloud` - Retries on cloud correlation errors
- `delete_archived_data` - Retries on AWS client errors
- `delete_source` - Retries on provider processing errors
- `collect_hcs_report_data` - Retries on AWS client errors

### Error Logging

All tasks use the `LogErrorsTask` base class which:
- Logs exceptions with full context
- Identifies foreign key violations
- Integrates with Sentry for error tracking

### Failure Recovery

- Manifest processing failures update manifest state to `FAILED`
- Tasks check for disabled sources/schemas before processing
- WorkerCache is cleaned up on task failure

---

## Feature Flags

Several tasks respect Unleash feature flags:

- **Events Source Sync**: `cost-management.backend.events_source`
- **HCS Processing**: `cost-management.backend.hcs-data-processor`
- **SUBS Extraction**: `cost-management.backend.subs-data-extraction`
- **SUBS Messaging**: `cost-management.backend.subs-data-messaging`
- **Trino File Purging**: `enable-purge-turnpikes`

---

## Environment Variables

Key environment variables affecting task behavior:

- `COST_EVENTS_URL` - Base URL of the `koku-events` export service; enables the `sync_events_sources` beat
- `COST_EVENTS_AUTH_TOKEN` - Shared bearer token for `koku-events` `/api/v1/export/*`
- `COST_EVENTS_CA_CERT` - Optional CA bundle path for TLS verification against `koku-events`
- `COST_EVENTS_SYNC_SCHEDULE` - 5-field cron schedule for `sync_events_sources` (default `*/15 * * * *`)
- `COST_EVENTS_HTTP_TIMEOUT` - HTTP timeout in seconds for `koku-events` export requests (default `60`)
- `SCHEDULE_REPORT_CHECKS` - Enable scheduled report checks
- `REPORT_DOWNLOAD_SCHEDULE` - Cron schedule for report downloads
- `REMOVE_EXPIRED_REPORT_DATA_ON_DAY` - Day of month for data removal
- `REMOVE_EXPIRED_REPORT_UTC_TIME` - Time for data removal
- `VACUUM_DATA_DAY_OF_WEEK` - Day for autovacuum tuning
- `VACUUM_DATA_UTC_TIME` - Time for autovacuum tuning
- `SOURCE_STATUS_SCHEDULE` - Schedule for source status pushes
- `DELAYED_TASK_POLLING_MINUTES` - Interval for delayed task checking
- `MAX_CELERY_TASKS_PER_WORKER` - Worker recycling threshold
- `WORKER_PROC_ALIVE_TIMEOUT` - Worker startup timeout
- `PROBE_LIVENESS_HEARTBEAT_SECONDS` - Seconds of stale Celery parent heartbeat before worker `/livez` fails (default 60)
- `MAX_UPDATE_RETRIES` - Maximum retry attempts for updates
- `MAX_SOURCE_DELETE_RETRIES` - Maximum retry attempts for source deletion
- `XL_REPORT_COUNT` - Threshold for marking provider as XL
- `AUTOVACUUM_TUNING` - Custom autovacuum thresholds (JSON)
- `ENABLE_HCS_DEBUG` - Enable HCS processing debugging
- `ENABLE_SUBS_DEBUG` - Enable SUBS processing debugging
- `ENABLE_SUBS_PROVIDER_TYPES` - List of providers enabled for SUBS

---

## Document Version

- **Last Updated**: 2025-10-21
- **Koku Version**: Current (as of document creation)
- **Total Tasks Documented**: 50+
