# Async reports

Some reports take longer than the 30 seconds that the API gateway allows, and the request ends with a
timeout. Add `async=true` to run such a report as a job. The API answers immediately with a job URL, and your client
downloads the result when it is ready.

Async jobs must be enabled for your organization. Otherwise the API rejects the parameter with `400`.

All cost and usage reports support it. Their paths begin with one of these, relative to `/api/cost-management/v1/`:

- `reports/openshift/`, including `reports/openshift/infrastructures/`
- `reports/aws/`
- `reports/azure/`
- `reports/gcp/`

Tags, forecasts, resource types, and all other endpoints do not support it.

Authentication, permissions, and all other query parameters are the same as for the normal request. The result is the
same JSON as well. CSV is not supported.

## Steps

The examples use `$TOKEN` for an access token. Use the authentication that your client already has.

1. **Submit the report.** Send the usual request with `async=true`:

   ```bash
   curl -i -G "https://console.redhat.com/api/cost-management/v1/reports/openshift/compute/" \
     -H "Authorization: Bearer $TOKEN" \
     --data-urlencode "group_by[project]=*" \
     --data-urlencode "filter[time_scope_value]=-1" \
     --data-urlencode "filter[time_scope_units]=month" \
     --data-urlencode "filter[resolution]=monthly" \
     --data-urlencode "async=true"
   ```

   ```
   HTTP/1.1 202 Accepted
   Location: /api/cost-management/v1/report-jobs/5f0c3b0e-6a5e-4a53-9a5e-0d0f7d0c9b11/
   Retry-After: 10
   ```

   The body describes the job:

   ```json
   {
     "id": "5f0c3b0e-6a5e-4a53-9a5e-0d0f7d0c9b11",
     "status": "queued",
     "status_url": "/api/cost-management/v1/report-jobs/5f0c3b0e-6a5e-4a53-9a5e-0d0f7d0c9b11/",
     "result_url": null,
     "created_at": "2026-12-30T10:00:00Z",
     "started_at": null,
     "completed_at": null,
     "expires_at": null,
     "error": null
   }
   ```

2. **Check the status.** Wait for the number of seconds in `Retry-After`, then request `status_url`. Repeat this while
   `status` is `queued` or `running`:

   ```bash
   curl -i "https://console.redhat.com$STATUS_URL" -H "Authorization: Bearer $TOKEN"
   ```

3. **Download the result.** When `status` is `succeeded`, request `result_url`:

   ```bash
   curl -f -o report.json "https://console.redhat.com$RESULT_URL" -H "Authorization: Bearer $TOKEN"
   ```

4. **Optional: delete the result** after you have saved it:

   ```bash
   curl -X DELETE "https://console.redhat.com$RESULT_URL" -H "Authorization: Bearer $TOKEN"
   ```

## Job status

| Status | Meaning | What to do |
| --- | --- | --- |
| `queued`, `running` | The report is not ready | Wait for `Retry-After` seconds and check again |
| `succeeded` | The result is ready until `expires_at` | Download it |
| `failed` | `error` contains a `code` and a `message` | See the next table |
| `expired`, `consumed` | The result expired or you deleted it | Submit the report again if you still need it |

| Error code | What to do |
| --- | --- |
| `queue_timeout` | The service was busy. Submit the report again later. |
| `execution_timeout` | Use a shorter date range or more filters. |
| `result_too_large` | Use a shorter date range, more filters, or a limit. |
| `worker_lost` | Submit the report again. |
| `report_error` | Check whether the same report works with other parameters, then contact support with the job ID. |

## Rules

- **Repeating a request is safe.** The same request returns the same job while the job is queued, running, or has a
  result. Keep the parameters in the same order: with several `group_by` parameters, the order changes the report.
  At midnight UTC a new job is created, because relative date ranges change.
- **Results are temporary.** By default a result is available for one hour, or for five minutes after the first
  download starts. Use those five minutes only to repeat an interrupted download. `expires_at` shows the exact time.
- **Each page is a separate report.** The pagination links in a result are normal report URLs. Add `async=true` to run
  the next page as a job.
- **Only the user who submitted a job can see it.** For anyone else, and after your permissions change, the job returns
  `404`.

## When a job is not accepted

| Status | `code` | Reason |
| --- | --- | --- |
| `429` | `job_limit_reached` | Your organization has the maximum number of running and queued jobs |
| `429` | `result_limit_reached` | Your organization has too many results that were not downloaded |
| `429` | `rate_limit_reached` | Your organization submitted jobs too quickly |
| `503` | `service_busy` | The service has too many jobs from all organizations |

```json
{
  "errors": [
    {
      "code": "job_limit_reached",
      "detail": "The maximum number of report jobs is already running or queued. Retry later with exponential backoff.",
      "source": "async",
      "status": 429
    }
  ]
}
```

No job was created. Retry with **exponential backoff and a maximum delay**:

1. Start with a delay of 10 seconds. Double it after each rejected attempt, up to 300 seconds.
2. Shorten each delay by a random 0-20%, so that clients do not retry at the same moment.
3. Never retry sooner than the `Retry-After` header.
4. Stop after a total time that suits your client, for example one hour, and report an error.
5. For `result_limit_reached`, first download or delete finished results.

A `429` without a `code` comes from the general rate limits of report requests. Handle it in the same way. Some customers
also have a limit for heavy tag queries, for example one job per hour. These are OpenShift or AWS reports with tag
parameters that cover a month or more. `Retry-After` can then be an hour or more, and a repeated request does not return the
existing job, so keep the job URL.
Do not retry `400`, `403`, `404`, or `406`, because the same request will fail again.

## Python example

The example needs the `requests` package. `session` is a `requests.Session` with your authentication.

```python
import random
import time

import requests

HOST = "https://console.redhat.com"
REPORT = f"{HOST}/api/cost-management/v1/reports/openshift/compute/"


def submit_job(session, params, give_up_after=3600):
    """Submit a job. Back off exponentially, up to 300 seconds, while Koku is at a limit."""
    deadline = time.monotonic() + give_up_after
    delay = 10
    while True:
        response = session.get(REPORT, params={**params, "async": "true"}, timeout=30)
        if response.status_code not in (429, 503):
            response.raise_for_status()
            return response
        wait = max(delay * random.uniform(0.8, 1), int(response.headers.get("Retry-After", 0)))
        if time.monotonic() + wait > deadline:
            raise TimeoutError(f"Koku did not accept the report job: {response.text}")
        time.sleep(wait)
        delay = min(delay * 2, 300)


def fetch_report(session, params, timeout=1500):
    """Run a report as an async job and return its JSON."""
    response = submit_job(session, params)
    job = response.json()
    deadline = time.monotonic() + timeout

    while job["status"] in ("queued", "running"):
        if time.monotonic() > deadline:
            raise TimeoutError(f"Report job {job['id']} did not finish in time")
        time.sleep(int(response.headers.get("Retry-After", 10)))
        response = session.get(HOST + job["status_url"], timeout=30)
        response.raise_for_status()
        job = response.json()

    if job["status"] != "succeeded":
        raise RuntimeError(f"Report job {job['id']} ended as {job['status']}: {job['error']}")

    result = session.get(HOST + job["result_url"], timeout=30)
    result.raise_for_status()
    return result.json()
```

```python
report = fetch_report(session, {"group_by[project]": "*", "filter[resolution]": "monthly"})
```
