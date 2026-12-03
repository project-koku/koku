"""Prometheus metrics and structured duration logs for Celery task attempts."""
import hashlib
import hmac
import inspect
import logging
import socket
import threading
import time
from collections.abc import Mapping
from functools import lru_cache

from celery.signals import task_postrun
from celery.signals import task_prerun
from django.conf import settings

from api.common import log_json
from masu.prometheus_stats import CELERY_TASK_DURATION_BY_CUSTOMER_SECONDS
from masu.prometheus_stats import CELERY_TASK_DURATION_SECONDS
from masu.prometheus_stats import CELERY_TASK_EXECUTIONS_TOTAL

LOG = logging.getLogger(__name__)

_RUNNING_TASKS = {}
_RUNNING_TASKS_LOCK = threading.Lock()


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


def _customer_bucket(schema, queue_class):
    """Return an opaque, stable alias only for XL and penalty queue deliveries."""
    if not schema or queue_class not in ("xl", "penalty"):
        return "other"

    secret = str(getattr(settings, "SECRET_KEY", "") or "").encode("utf-8")
    if not secret:
        return "other"

    message = f"koku-celery-customer:{schema}".encode()
    alias = hmac.new(secret, message, hashlib.sha256).hexdigest()[:16]
    return f"{queue_class}_{alias}"


def _task_context(task, args, kwargs):
    """Build only bounded or opaque metric labels and log fields."""
    request = getattr(task, "request", None)
    task_name = str(getattr(task, "name", None) or "unknown")
    queue_class = _queue_class(task)
    customer_bucket = _customer_bucket(_extract_schema(task, args, kwargs), queue_class)

    try:
        retries = max(0, int(getattr(request, "retries", 0) or 0))
    except (TypeError, ValueError):
        retries = 0

    worker = getattr(request, "hostname", None) or socket.gethostname()
    return {
        "task_name": task_name,
        "queue_class": queue_class,
        "customer_bucket": customer_bucket,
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
        CELERY_TASK_DURATION_SECONDS.labels(context["task_name"], context["queue_class"]).observe(duration)
        CELERY_TASK_EXECUTIONS_TOTAL.labels(context["task_name"], context["queue_class"], outcome).inc()
        CELERY_TASK_DURATION_BY_CUSTOMER_SECONDS.labels(context["task_name"], context["customer_bucket"]).observe(
            duration
        )
        LOG.info(
            log_json(
                msg="Celery task attempt finished",
                task_id=str(task_id),
                task_name=context["task_name"],
                queue_class=context["queue_class"],
                customer_bucket=context["customer_bucket"],
                duration_seconds=duration,
                outcome=outcome,
                retries=context["retries"],
                worker=context["worker"],
            )
        )
    except Exception:
        # Telemetry failures must not change the result of a completed task.
        LOG.exception("Unable to record Celery task duration metrics")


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
