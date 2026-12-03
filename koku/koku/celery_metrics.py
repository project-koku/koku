"""Prometheus metrics and structured duration logs for Celery task attempts."""
import inspect
import logging
import multiprocessing
import queue
import socket
import threading
import time
from collections.abc import Mapping
from functools import lru_cache

from celery.signals import task_postrun
from celery.signals import task_prerun
from celery.signals import worker_before_create_process
from celery.signals import worker_ready

from api.common import log_json
from masu.prometheus_stats import CELERY_TASK_DURATION_SECONDS
from masu.prometheus_stats import CELERY_TASK_EXECUTIONS_TOTAL

LOG = logging.getLogger(__name__)

_RUNNING_TASKS = {}
_RUNNING_TASKS_LOCK = threading.Lock()
_METRIC_EVENTS = None
_METRIC_EVENTS_LOCK = threading.Lock()
_METRIC_EVENT_CONSUMER = None
_METRIC_EVENT_QUEUE_SIZE = 8192


@lru_cache(maxsize=256)
def _task_run_signature(task_type):
    """Cache each registered task signature, excluding an unbound method's self parameter."""
    signature = inspect.signature(task_type.run)
    parameters = list(signature.parameters.values())
    if parameters and parameters[0].name in ("self", "cls"):
        signature = signature.replace(parameters=parameters[1:])
    return signature


def _first_schema(values):
    """Return a schema value from a mapping with task parameters."""
    if not isinstance(values, Mapping):
        return None

    for name in ("schema", "schema_name"):
        value = values.get(name)
        if isinstance(value, str) and value:
            return value
    return None


def _schema_from_values(values):
    """Return a schema passed directly or inside the task context."""
    schema = _first_schema(values)
    if schema:
        return schema

    if isinstance(values, Mapping):
        for name in ("context", "ctx"):
            schema = _first_schema(values.get(name))
            if schema:
                return schema
    return None


def _extract_schema(task, args, kwargs):
    """Return a single schema passed to a task or in its context."""
    if getattr(task, "run", None) is None:
        return None

    try:
        arguments = _task_run_signature(type(task)).bind_partial(*(args or ()), **(kwargs or {})).arguments
    except (AttributeError, TypeError, ValueError):
        arguments = kwargs if isinstance(kwargs, Mapping) else {}

    sources = (arguments, kwargs) if isinstance(kwargs, Mapping) else (arguments,)
    for values in sources:
        schema = _schema_from_values(values)
        if schema:
            return schema
    return None


def _queue_class(task):
    """Normalize the delivered queue name to the bounded routing class label."""
    request = getattr(task, "request", None)
    delivery_info = getattr(request, "delivery_info", None) or {}
    if not isinstance(delivery_info, Mapping):
        return "default"

    routing_key = str(delivery_info.get("routing_key") or delivery_info.get("queue") or "")
    if routing_key.endswith("_penalty"):
        return "penalty"
    if routing_key.endswith("_xl"):
        return "xl"
    return "default"


def _customer_schema(schema, queue_class):
    """Return the raw customer schema only for XL and penalty queue deliveries."""
    if not schema or queue_class not in ("xl", "penalty"):
        return "other"
    return schema


def _prepare_metric_event_queue(**_signal_kwargs):
    """Create the child-to-parent queue before Celery forks a pool process."""
    global _METRIC_EVENTS
    if _METRIC_EVENTS is not None:
        return

    with _METRIC_EVENTS_LOCK:
        if _METRIC_EVENTS is None:
            _METRIC_EVENTS = multiprocessing.Queue(maxsize=_METRIC_EVENT_QUEUE_SIZE)


def _record_task_metric_event(event):
    """Update the task metrics from the worker parent process."""
    task_name, queue_class, customer_schema, duration, outcome = event
    CELERY_TASK_DURATION_SECONDS.labels(task_name, queue_class, customer_schema).observe(duration)
    CELERY_TASK_EXECUTIONS_TOTAL.labels(task_name, queue_class, outcome).inc()


def _consume_metric_events():
    """Keep task metric writes in the long-lived worker parent, not recycled children."""
    while True:
        try:
            event = _METRIC_EVENTS.get(timeout=1)
        except queue.Empty:
            continue

        try:
            _record_task_metric_event(event)
        except Exception:
            LOG.exception("Unable to aggregate Celery task duration metrics in worker parent")


def _start_metric_event_consumer(**_signal_kwargs):
    """Start the parent consumer after the prefork pool is running."""
    global _METRIC_EVENT_CONSUMER
    if _METRIC_EVENTS is None:
        return

    with _METRIC_EVENTS_LOCK:
        if _METRIC_EVENT_CONSUMER is not None and _METRIC_EVENT_CONSUMER.is_alive():
            return

        _METRIC_EVENT_CONSUMER = threading.Thread(
            target=_consume_metric_events,
            name="celery-task-metric-aggregator",
            daemon=True,
        )
        _METRIC_EVENT_CONSUMER.start()


def _publish_task_metric_event(context, duration, outcome):
    """Queue a child result for aggregation in the worker parent."""
    event = (
        context["task_name"],
        context["queue_class"],
        context["customer_schema"],
        duration,
        outcome,
    )
    if _METRIC_EVENTS is None:
        _record_task_metric_event(event)
        return

    try:
        _METRIC_EVENTS.put_nowait(event)
    except queue.Full:
        LOG.warning(
            log_json(
                msg="Dropped Celery task metric event because the parent queue is full",
                task_name=context["task_name"],
                queue_class=context["queue_class"],
                customer_schema=context["customer_schema"],
            )
        )


def _task_context(task, args, kwargs):
    """Build metric labels and log fields for one task attempt."""
    request = getattr(task, "request", None)
    task_name = str(getattr(task, "name", None) or "unknown")
    queue_class = _queue_class(task)
    customer_schema = _customer_schema(_extract_schema(task, args, kwargs), queue_class)

    try:
        retries = max(0, int(getattr(request, "retries", 0) or 0))
    except (TypeError, ValueError):
        retries = 0

    worker = getattr(request, "hostname", None) or socket.gethostname()
    return {
        "task_name": task_name,
        "queue_class": queue_class,
        "customer_schema": customer_schema,
        "retries": retries,
        "worker": str(worker),
    }


def _task_metrics_prerun(sender=None, task_id=None, task=None, args=None, kwargs=None, **_signal_kwargs):
    """Remember the monotonic start time for this task attempt."""
    task = task or sender
    if task is None or task_id is None:
        return

    key = (str(task_id), threading.get_ident())
    try:
        context = _task_context(task, args, kwargs)
        started = time.perf_counter()
    except Exception:
        LOG.exception("Unable to prepare Celery task duration metrics")
        return

    with _RUNNING_TASKS_LOCK:
        _RUNNING_TASKS[key] = (started, context)


def _task_outcome(state):
    """Normalize Celery states to a small, stable counter label set."""
    return {
        "SUCCESS": "success",
        "FAILURE": "failure",
        "RETRY": "retry",
    }.get(str(state or "").upper(), "other")


def _task_metrics_postrun(sender=None, task_id=None, task=None, state=None, **_signal_kwargs):
    """Observe and log the duration of one Celery task attempt."""
    if task_id is None:
        return

    key = (str(task_id), threading.get_ident())
    with _RUNNING_TASKS_LOCK:
        execution = _RUNNING_TASKS.pop(key, None)
    if execution is None:
        return

    started, context = execution
    duration = max(0.0, time.perf_counter() - started)
    outcome = _task_outcome(state)

    try:
        _publish_task_metric_event(context, duration, outcome)
    except Exception:
        # Telemetry failures must not change the result of a completed task.
        LOG.exception("Unable to publish Celery task duration metrics")

    LOG.info(
        log_json(
            msg="Celery task attempt finished",
            task_id=str(task_id),
            task_name=context["task_name"],
            queue_class=context["queue_class"],
            customer_schema=context["customer_schema"],
            duration_seconds=duration,
            outcome=outcome,
            retries=context["retries"],
            worker=context["worker"],
        )
    )


def register_celery_task_metrics():
    """Register task lifecycle signal receivers once per worker process."""
    task_prerun.connect(
        _task_metrics_prerun,
        weak=False,
        dispatch_uid="koku_celery_task_metrics_prerun",
    )
    task_postrun.connect(
        _task_metrics_postrun,
        weak=False,
        dispatch_uid="koku_celery_task_metrics_postrun",
    )
    worker_before_create_process.connect(
        _prepare_metric_event_queue,
        weak=False,
        dispatch_uid="koku_celery_task_metric_queue",
    )
    worker_ready.connect(
        _start_metric_event_consumer,
        weak=False,
        dispatch_uid="koku_celery_task_metric_consumer",
    )
