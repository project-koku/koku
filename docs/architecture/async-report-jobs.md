# Async report jobs

API clients add `async=true` to a report request to run it as a job in a Celery worker. The gateway ends
synchronous requests after about 30 seconds; a job may run for five minutes by default. The client side is described in
[`docs/async-reports.md`](../async-reports.md) and in the [OpenAPI specification](../specs/openapi.json).

SaaS only. The feature flag `cost-management.backend.async-report-jobs` enables it per schema. When the flag is off, new
submissions return `400`, but existing jobs finish and stay available.

## Request flow

```mermaid
sequenceDiagram
    participant Client
    participant API
    participant Primary as Primary database
    participant Worker as Report worker
    participant Replica as Read replica
    Client->>API: GET report with async=true
    API->>Primary: check limits, insert job
    API->>Worker: job ID (Celery queue report_jobs)
    API-->>Client: 202, Location
    Worker->>Primary: claim job
    Worker->>Replica: report queries
    Worker->>Primary: store result
    Client->>API: GET job
    API-->>Client: succeeded, result_url
    Client->>API: GET result
    API->>Primary: read result, shorten expiry
    API-->>Client: report JSON
```

| Code | Purpose |
| --- | --- |
| [`api/report/jobs/views.py`](../../koku/api/report/jobs/views.py) | `AsyncReportMixin` for report views, and the status and result endpoints |
| [`api/report/jobs/service.py`](../../koku/api/report/jobs/service.py) | All state changes: submit, claim, finish, download, delete, clean up |
| [`api/report/jobs/runner.py`](../../koku/api/report/jobs/runner.py) | Runs the report in the worker |
| [`api/report/jobs/models.py`](../../koku/api/report/jobs/models.py) | `ReportJob` and `ReportJobResult`, both in the public schema |
| [`api/tasks.py`](../../koku/api/tasks.py) | Celery tasks |
| [`koku/async_report_settings.py`](../../koku/koku/async_report_settings.py) | Reads and validates the limits |

`ReportView` contains the mixin, and `REPORT_VIEWS` in `runner.py` lists the views that support jobs. To support a new
report, add its view to this list and update the OpenAPI specification. Checks in the `get` method of a view, such as
the feature flag of the GPU reports, run before a job is created. The worker calls `get_report` and does not repeat them.

## Job states

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: claimed by a worker
    queued --> failed: queue_timeout
    running --> succeeded
    running --> failed: execution_timeout, result_too_large, report_error, worker_lost
    succeeded --> expired: expires_at reached
    succeeded --> consumed: deleted by the client
```

- Submitting, claiming, and publishing depend on limits, so they run under one PostgreSQL advisory lock. These
  transactions are short and never include report queries.
- A worker owns a job through the `attempt` token. A worker that lost its job cannot overwrite the final state.
- Celery can deliver a message twice or not at all. Only one worker can claim a job, and the reconciler publishes jobs
  that were not picked up. A job that started is never run again automatically.
- The API enforces `expires_at` itself, so a late cleanup does not extend the lifetime of a result.
- An identical request of the same user returns the existing job. The comparison includes the query in its original
  order, the permissions, and the UTC date.

## Databases

API pods that serve `GET`, and the report worker, use the read replica as their `default` connection
(`USE_READREPLICA`). Job data needs the primary. With a replica, Django gets a second connection, `primary`, and
`settings.REPORT_JOBS_DB_ALIAS` names the connection for job data. Without a replica it is `default`.

Only code in `api/report/jobs` uses this connection. Always pass the alias, because the default manager would write to
the read-only replica.

## Time limits

All of them follow from the maximum run time that is stored in the job:

| Limit | Value | Purpose |
| --- | --- | --- |
| `statement_timeout` | The remaining run time, set before each query | PostgreSQL ends the query even when the worker is gone |
| Celery soft time limit | Run time | Ends work outside of queries |
| Celery hard time limit | Run time + 30 seconds | Kills a worker process that does not react |
| Lost job | Run time + 60 seconds | Fails the job with `worker_lost` and frees its slot |

Celery cannot interrupt a query that is waiting for the database. That is why every query gets its own timeout.

A normal pod deletion, for example during a deployment, does not interrupt a job: the old pod finishes it first. When a
worker process dies, PostgreSQL notices the closed connection and ends the query within seconds. When a pod or node
disappears together with its network, PostgreSQL may not notice, and the query runs until its `statement_timeout`.
Lost jobs are cleaned up once a minute, so `worker_lost` can appear up to a minute after the limit.

## Permissions

A job stores the user's permissions from the submission, and the worker runs the report with exactly these permissions.
Jobs belong to an org ID and username. `User.uuid` is not usable for this, because each process creates users with
random values. When the caller's permissions differ from the stored ones, the job returns `404`; the owner can still
delete the result. The Celery message contains only the job ID.

## Limits

Set through ClowdApp parameters with the same names. Processes read them at startup and stop if a value is invalid. The
API, the report worker, and the default Celery worker must use the same values.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ASYNC_REPORT_MAX_RUN_SECONDS` | 300 | Maximum run time |
| `ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER` | 1 | Running jobs per customer |
| `ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER` | 2 | Queued jobs per customer |
| `ASYNC_REPORT_MAX_RESULTS_PER_CUSTOMER` | 3 | Queued jobs, running jobs, and results that were not downloaded, per customer |
| `ASYNC_REPORT_MAX_RUNNING_TOTAL` | 2 | Running jobs of all customers |
| `ASYNC_REPORT_MAX_QUEUED_TOTAL` | 50 | Queued jobs of all customers |
| `ASYNC_REPORT_SUBMIT_RATE` | `6/m` | New jobs per customer |
| `ASYNC_REPORT_MAX_QUEUE_SECONDS` | calculated | Maximum wait: run time x (queued jobs per customer + 1), 900 with the defaults |
| `ASYNC_REPORT_MAX_RESULT_BYTES` | 10485760 | Maximum size of the result |
| `ASYNC_REPORT_RESULT_TTL_SECONDS` | 3600 | Lifetime of a result before the first download |
| `ASYNC_REPORT_DOWNLOADED_TTL_SECONDS` | 300 | Lifetime after the first download, never later than the original expiry |
| `ASYNC_REPORT_RECORD_TTL_SECONDS` | 86400 | Lifetime of the job record after the job has ended |

Each worker pod runs one job at a time. To run more jobs, raise `ASYNC_REPORT_MAX_RUNNING_TOTAL` and
`WORKER_REPORT_JOBS_REPLICAS` together. `ASYNC_REPORT_MAX_RUN_SECONDS` must stay well below the termination grace period
of the worker (one hour).

The general OpenShift report rate limits apply to async submissions too.

Heavy tag queries (OpenShift and AWS) have separate limits for synchronous reports and jobs, each with its own counter
per customer:

| | Synchronous reports | Jobs |
| --- | --- | --- |
| Unleash flag, takes effect without a restart | `cost-management.backend.rate-limit-tag-queries` | `cost-management.backend.rate-limit-tag-queries-async` |
| Rate, read at startup | `TAG_QUERY_THROTTLE_RATE` (`1/12h`) | `ASYNC_TAG_QUERY_THROTTLE_RATE` (`1/1h`) |

Without the flag for the customer, only the job limits above apply. The throttle runs before the search for an existing
job, so it also counts and rejects repeated requests. Enable the async flag for customers whose scripts send so many
heavy tag queries that they would occupy the workers permanently.

## Monitoring

| Metric | Meaning |
| --- | --- |
| `koku_report_jobs_finished_total` | Finished async report jobs |
| `koku_report_jobs_rejected_total` | Async report submissions rejected because of a limit |
| `koku_report_jobs_queue_seconds` | Time async report jobs waited before they started |
| `koku_report_jobs_run_seconds` | Run time of async report jobs |
| `koku_report_jobs_result_bytes` | Size of async report results |
| `koku_report_jobs_oldest_queued_seconds` | Age of the oldest queued report job |
| `report_jobs_backlog` | Messages in the Celery queue |

Log messages contain the job ID and the request ID of the submission.
