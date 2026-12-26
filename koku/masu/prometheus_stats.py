#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Prometheus Stats."""
import os
import time

from prometheus_client import CollectorRegistry
from prometheus_client import Counter
from prometheus_client import Gauge
from prometheus_client import Histogram
from prometheus_client import multiprocess
from prometheus_client import values
from prometheus_client.utils import floatToGoString


# A separate value group prevents ordinary child metrics from resetting the
# inherited task series. Negative file identifiers keep its mmap writers apart
# from the default group's positive-PID files. The collector merges both groups.
_PARENT_VALUE_CLASS = (
    values.MultiProcessValue(process_identifier=lambda: -os.getpid())
    if values.ValueClass._multiprocess
    else values.MutexValue
)


class _ParentCounter(Counter):
    """Bind parent-only counters to their own value group at label creation."""

    def _metric_init(self):
        self._value = _PARENT_VALUE_CLASS(
            self._type, self._name, self._name + "_total", self._labelnames, self._labelvalues, self._documentation
        )
        self._created = time.time()


class _ParentHistogram(Histogram):
    """Use the normal histogram behavior with isolated parent-only values."""

    def _metric_init(self):
        # Histogram._metric_init binds the global ValueClass when .labels()
        # creates a child. Bind our value group here without swapping globals.
        self._created = time.time()
        self._sum = _PARENT_VALUE_CLASS(
            self._type, self._name, self._name + "_sum", self._labelnames, self._labelvalues, self._documentation
        )
        self._buckets = [
            _PARENT_VALUE_CLASS(
                self._type,
                self._name,
                self._name + "_bucket",
                self._labelnames + ("le",),
                self._labelvalues + (floatToGoString(bound),),
                self._documentation,
            )
            for bound in self._upper_bounds
        ]


WORKER_REGISTRY = CollectorRegistry()
multiprocess.MultiProcessCollector(WORKER_REGISTRY)

GET_REPORT_ATTEMPTS_COUNTER = Counter(
    "get_report_files_attempts_count", "Number of ingest attempts", ["provider_type"]
)
REPORT_FILE_DOWNLOAD_ERROR_COUNTER = Counter(
    "report_file_download_error_count",
    "Number of report file download errors",
    ["provider_type"],
)
PROCESS_REPORT_ATTEMPTS_COUNTER = Counter(
    "process_report_attempts_count",
    "Number of report files attempted processing",
    ["provider_type"],
)
PROCESS_REPORT_ERROR_COUNTER = Counter(
    "process_report_error_count",
    "Number of report files attempted processing",
    ["provider_type"],
)
REPORT_SUMMARY_ATTEMPTS_COUNTER = Counter(
    "report_summary_attempts_count", "Number of report summary attempts", ["provider_type"]
)
SUMMARY_TASK_REQUEUES_TOTAL = Counter(
    "koku_summary_task_requeues_total",
    "Number of summary task requeues by reason and queue class",
    ["reason", "queue_class"],
)
COST_MODEL_COST_UPDATE_ATTEMPTS_COUNTER = Counter(
    "charge_update_attempts_count", "Number of derivied cost update attempts"
)

COST_SUMMARY_ATTEMPTS_COUNTER = Counter("cost_summary_attempts_count", "Number of cost summary update attempts")

KAFKA_CONNECTION_ERRORS_COUNTER = Counter("kafka_connection_errors", "Number of Kafka connection errors")

KAFKA_LISTENER_WATCHDOG_DIAGNOSTICS_COUNTER = Counter(
    "kafka_listener_watchdog_diagnostics_total",
    "Number of Kafka messages that exceeded the listener watchdog threshold",
)

KAFKA_LISTENER_INFLIGHT_MESSAGE_AGE_SECONDS = Gauge(
    "kafka_listener_inflight_message_age_seconds",
    "Elapsed processing time of the current Kafka listener message; zero when idle",
)

OCP_INGRESS_DOWNLOAD_GUARDRAIL_COUNTER = Counter(
    "ocp_ingress_download_guardrail_failures_total",
    "OCP ingress payload downloads stopped by listener guardrails",
    ["failure_type"],
)

CELERY_ERRORS_COUNTER = Counter("celery_errors", "Number of celery errors")

DOWNLOAD_BACKLOG = Gauge(
    "download_backlog",
    "Number of celery tasks in the download queue",
    multiprocess_mode="livesum",
)
DOWNLOAD_XL_BACKLOG = Gauge(
    "download_xl_backlog",
    "Number of celery tasks in the download_xl queue",
    multiprocess_mode="livesum",
)
DOWNLOAD_PENALTY_BACKLOG = Gauge(
    "download_penalty_backlog",
    "Number of celery tasks in the download_penalty queue",
    multiprocess_mode="livesum",
)
SUMMARY_BACKLOG = Gauge(
    "summary_backlog",
    "Number of celery tasks in the summary queue",
    multiprocess_mode="livesum",
)
SUMMARY_XL_BACKLOG = Gauge(
    "summary_xl_backlog",
    "Number of celery tasks in the summary_xl queue",
    multiprocess_mode="livesum",
)
SUMMARY_PENALTY_BACKLOG = Gauge(
    "summary_penalty_backlog",
    "Number of celery tasks in the summary_penalty queue",
    multiprocess_mode="livesum",
)
PRIORITY_BACKLOG = Gauge(
    "priority_backlog",
    "Number of celery tasks in the priority queue",
    multiprocess_mode="livesum",
)
PRIORITY_XL_BACKLOG = Gauge(
    "priority_xl_backlog",
    "Number of celery tasks in the priority_xl queue",
    multiprocess_mode="livesum",
)
PRIORITY_PENALTY_BACKLOG = Gauge(
    "priority_penalty_backlog",
    "Number of celery tasks in the priority_penalty queue",
    multiprocess_mode="livesum",
)
REFRESH_BACKLOG = Gauge(
    "refresh_backlog",
    "Number of celery tasks in the refresh queue",
    multiprocess_mode="livesum",
)
REFRESH_XL_BACKLOG = Gauge(
    "refresh_xl_backlog",
    "Number of celery tasks in the refresh_xl queue",
    multiprocess_mode="livesum",
)
REFRESH_PENALTY_BACKLOG = Gauge(
    "refresh_penalty_backlog",
    "Number of celery tasks in the refresh_penalty queue",
    multiprocess_mode="livesum",
)
COST_MODEL_BACKLOG = Gauge(
    "cost_model_backlog",
    "Number of celery tasks in the cost_model queue",
    multiprocess_mode="livesum",
)
COST_MODEL_XL_BACKLOG = Gauge(
    "cost_model_xl_backlog",
    "Number of celery tasks in the cost_model_xl queue",
    multiprocess_mode="livesum",
)
COST_MODEL_PENALTY_BACKLOG = Gauge(
    "cost_model_penalty_backlog",
    "Number of celery tasks in the cost_model_penalty queue",
    multiprocess_mode="livesum",
)
DEFAULT_BACKLOG = Gauge(
    "default_backlog",
    "Number of celery tasks in the default queue",
    multiprocess_mode="livesum",
)
OCP_BACKLOG = Gauge("ocp_backlog", "Number of celery tasks in the OCP queue", multiprocess_mode="livesum")
OCP_XL_BACKLOG = Gauge(
    "ocp_xl_backlog",
    "Number of celery tasks in the OCP_xl queue",
    multiprocess_mode="livesum",
)
OCP_PENALTY_BACKLOG = Gauge(
    "ocp_penalty_backlog",
    "Number of celery tasks in the OCP_penalty queue",
    multiprocess_mode="livesum",
)
INGRESS_STAGING_PENDING = Gauge(
    "ingress_staging_pending",
    "Number of ingress staging rows waiting to be claimed",
    multiprocess_mode="livemostrecent",
)
INGRESS_STAGING_FAILED = Gauge(
    "ingress_staging_failed",
    "Number of ingress staging rows that exhausted retries",
    multiprocess_mode="livemostrecent",
)
INGRESS_STAGING_OLDEST_AGE = Gauge(
    "ingress_staging_oldest_unprocessed_seconds",
    "Age in seconds of the oldest ingress staging row that is not processed",
    multiprocess_mode="livemostrecent",
)
INGRESS_STAGING_PENDING_MARKERS = Gauge(
    "ingress_staging_pending_markers",
    "Number of ingress staging markers in S3 that do not have a staging row yet",
    multiprocess_mode="livemostrecent",
)
INGRESS_STAGING_PENDING_MARKER_OLDEST_AGE = Gauge(
    "ingress_staging_pending_marker_oldest_seconds",
    "Age in seconds of the oldest ingress staging marker in S3",
    multiprocess_mode="livemostrecent",
)

# Database health. A periodic task sets these on whichever worker runs it, so a pod can hold an
# old value. Alerts must use the pod with the newest DB_HEALTH_CHECK_TIMESTAMP. "mostrecent"
# keeps the value after the worker process that set it is recycled.
DB_STALLED_CLIENT_WRITE_SESSIONS = Gauge(
    "koku_db_stalled_client_write_sessions",
    "Number of database sessions stuck sending data to their client",
    multiprocess_mode="mostrecent",
)
DB_OLDEST_TRANSACTION_AGE = Gauge(
    "koku_db_oldest_transaction_age_seconds",
    "Age in seconds of the oldest open database transaction",
    multiprocess_mode="mostrecent",
)
DB_DEAD_ROW_RATIO = Gauge(
    "koku_db_dead_row_ratio",
    "Highest ratio of dead to live rows among tables with many dead rows",
    multiprocess_mode="mostrecent",
)
DB_HEALTH_CHECK_TIMESTAMP = Gauge(
    "koku_db_health_check_timestamp_seconds",
    "Unix time when a database health check last succeeded",
    ["check"],
    multiprocess_mode="mostrecent",
)

HCS_BACKLOG = Gauge("hcs_backlog", "Number of celery tasks in the HCS queue", multiprocess_mode="livesum")

SUBS_EXTRACTION_BACKLOG = Gauge(
    "subs_extraction_backlog",
    "Number of celery tasks in the SUBS Data Extraction queue",
    multiprocess_mode="livesum",
)

SUBS_TRANSMISSION_BACKLOG = Gauge(
    "subs_transmission_backlog",
    "Number of celery tasks in the SUBS Data Transmission queue",
    multiprocess_mode="livesum",
)

QUEUES = {
    "download": DOWNLOAD_BACKLOG,
    "download_xl": DOWNLOAD_XL_BACKLOG,
    "download_penalty": DOWNLOAD_PENALTY_BACKLOG,
    "summary": SUMMARY_BACKLOG,
    "summary_xl": SUMMARY_XL_BACKLOG,
    "summary_penalty": SUMMARY_PENALTY_BACKLOG,
    "priority": PRIORITY_BACKLOG,
    "priority_xl": PRIORITY_XL_BACKLOG,
    "priority_penalty": PRIORITY_PENALTY_BACKLOG,
    "refresh": REFRESH_BACKLOG,
    "refresh_xl": REFRESH_XL_BACKLOG,
    "refresh_penalty": REFRESH_PENALTY_BACKLOG,
    "cost_model": COST_MODEL_BACKLOG,
    "cost_model_xl": COST_MODEL_XL_BACKLOG,
    "cost_model_penalty": COST_MODEL_PENALTY_BACKLOG,
    "celery": DEFAULT_BACKLOG,
    "ocp": OCP_BACKLOG,
    "ocp_xl": OCP_XL_BACKLOG,
    "ocp_penalty": OCP_PENALTY_BACKLOG,
    "hcs": HCS_BACKLOG,
    "subs_extraction": SUBS_EXTRACTION_BACKLOG,
    "subs_transmission": SUBS_TRANSMISSION_BACKLOG,
}

RTU_POPULATE_DURATION = Histogram(
    "rtu_populate_duration_seconds",
    "Time to populate usage rates_to_usage rows",
    ["provider_type"],
)
RTU_AGGREGATE_DURATION = Histogram(
    "rtu_aggregate_duration_seconds",
    "Time to aggregate rates_to_usage into daily summary",
    ["provider_type"],
)
RTU_MARKUP_DURATION = Histogram(
    "rtu_markup_duration_seconds",
    "Time to populate markup rates_to_usage rows",
    ["provider_type"],
)

CELERY_TASK_DURATION_SECONDS = _ParentHistogram(
    "koku_celery_task_duration_seconds",
    "Duration of each Celery task attempt in seconds, by task, queue, and customer schema",
    ["task_name", "queue_class", "customer_schema"],
    buckets=(0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800, 3600),
)

CELERY_TASK_EXECUTIONS_TOTAL = _ParentCounter(
    "koku_celery_task_executions_total",
    "Number of completed Celery task attempts by outcome",
    ["task_name", "queue_class", "outcome"],
)

SOURCES_KAFKA_LOOP_RETRY = Counter("sources_kafka_retry_errors", "Number of sources kafka retry errors")

SOURCES_PROVIDER_OP_RETRY_LOOP_COUNTER = Counter(
    "sources_provider_op_retry_errors", "Number of sources provider operation retry errors"
)

SOURCES_HTTP_CLIENT_ERROR_COUNTER = Counter("sources_http_client_errors", "Number of sources http client errors")

RHEL_ELS_VCPU_HOURS = Counter("rhel_els_vcpu_hours", "Number of RHEL ELS VCPU Hours", ["provider_type"])
RHEL_ELS_SYSTEMS_PROCESSED = Counter(
    "rhel_els_system_count", "Number of RHEL ELS systems processed", ["provider_type"]
)
