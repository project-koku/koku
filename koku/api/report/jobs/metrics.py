#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Prometheus metrics for async report jobs. Labels must not identify customers."""
from prometheus_client import Counter
from prometheus_client import Gauge
from prometheus_client import Histogram

JOBS_FINISHED = Counter(
    "koku_report_jobs_finished_total", "Finished async report jobs", ["report", "status", "error_code"]
)
SUBMISSIONS_REJECTED = Counter(
    "koku_report_jobs_rejected_total", "Async report submissions rejected because of a limit", ["code"]
)
QUEUE_SECONDS = Histogram(
    "koku_report_jobs_queue_seconds",
    "Time async report jobs waited before they started",
    buckets=(1, 5, 10, 30, 60, 120, 300, 600, 900),
)
RUN_SECONDS = Histogram(
    "koku_report_jobs_run_seconds",
    "Run time of async report jobs",
    ["report"],
    buckets=(1, 5, 10, 20, 30, 45, 60, 90, 120, 180, 240, 300, 600),
)
RESULT_BYTES = Histogram(
    "koku_report_jobs_result_bytes",
    "Size of async report results",
    ["report"],
    buckets=(1_000, 10_000, 100_000, 1_000_000, 2_500_000, 5_000_000, 10_000_000, 25_000_000),
)
OLDEST_QUEUED_SECONDS = Gauge(
    "koku_report_jobs_oldest_queued_seconds", "Age of the oldest queued report job", multiprocess_mode="mostrecent"
)
