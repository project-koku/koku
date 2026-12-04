"""Parent-side Prometheus metrics and duration logs for Celery pool attempts."""
import inspect
import logging
import os
import threading
from collections.abc import Mapping
from functools import lru_cache
from time import monotonic

from billiard.einfo import ExceptionWithTraceback
from celery.exceptions import Ignore
from celery.exceptions import Reject
from celery.exceptions import Retry
from celery.exceptions import Terminated
from celery.worker.request import Request

from api.common import log_json
from masu.prometheus_stats import CELERY_TASK_DURATION_SECONDS
from masu.prometheus_stats import CELERY_TASK_EXECUTIONS_TOTAL

LOG = logging.getLogger(__name__)

# Async prefork callbacks run on the parent hub. Also protect threaded pool
# callbacks: no fork may inherit Prometheus locks held by these metric writes.
_METRIC_WRITE_LOCK = threading.Lock()
os.register_at_fork(
    before=_METRIC_WRITE_LOCK.acquire,
    after_in_parent=_METRIC_WRITE_LOCK.release,
    after_in_child=_METRIC_WRITE_LOCK.release,
)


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
    """Return a schema passed directly, in context, or in the first report."""
    schema = _first_schema(values)
    if schema:
        return schema

    if isinstance(values, Mapping):
        for name in ("context", "ctx"):
            schema = _first_schema(values.get(name))
            if schema:
                return schema
        for value in values.values():
            if isinstance(value, list) and value:
                schema = _first_schema(value[0])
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
    delivery_info = getattr(task, "delivery_info", None) or {}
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


def _record_task_metric_event(event):
    """Update cumulative task metrics only from the pool's parent callbacks."""
    task_name, queue_class, customer_schema, duration, outcome = event
    with _METRIC_WRITE_LOCK:
        CELERY_TASK_DURATION_SECONDS.labels(task_name, queue_class, customer_schema).observe(duration)
        CELERY_TASK_EXECUTIONS_TOTAL.labels(task_name, queue_class, outcome).inc()


class TaskMetricsRequest(Request):
    """Record completed pool attempts without child writers or a metrics queue."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._metrics_started = None
        self._metrics_recorded = False
        # Celery's create_request_cls overrides on_success on the generated
        # subclass. Wrap that final bound callback, preserving its ack behavior.
        self.on_success = self._metrics_on_success

    def on_accepted(self, pid, time_accepted):
        """Use the pool's monotonic acceptance time for missing child results."""
        self._metrics_started = time_accepted
        return super().on_accepted(pid, time_accepted)

    def _metrics_on_success(self, result, **kwargs):
        try:
            failed, retval, runtime = result
            outcome = self._failure_outcome(retval) if failed else "success"
            self._record_attempt(runtime, outcome)
        except Exception:
            LOG.exception("Unable to record Celery task result metrics")
        finally:
            # Release the instance-bound wrapper's reference cycle. The class
            # retains Celery's generated callback, including its ack handling.
            self.__dict__.pop("on_success", None)
            callback_result = type(self).on_success(self, result, **kwargs)
        return callback_result

    @staticmethod
    def _failure_outcome(exc_info):
        exc = exc_info.exception
        if isinstance(exc, ExceptionWithTraceback):
            exc = exc.exc
        if isinstance(exc, Retry):
            return "retry"
        if isinstance(exc, (Ignore, Reject, Terminated)):
            return "other"
        return "failure"

    def on_failure(self, exc_info, send_failed_event=True, return_ok=False):
        """Include worker loss and hard timeouts reported by billiard."""
        try:
            if self._metrics_started is not None:
                self._record_attempt(monotonic() - self._metrics_started, self._failure_outcome(exc_info))
        except Exception:
            LOG.exception("Unable to record Celery task failure metrics")
        finally:
            self.__dict__.pop("on_success", None)
            callback_result = super().on_failure(exc_info, send_failed_event=send_failed_event, return_ok=return_ok)
        return callback_result

    def _record_attempt(self, duration, outcome):
        if duration is None:
            if self._metrics_started is None:
                return
            duration = monotonic() - self._metrics_started
        with _METRIC_WRITE_LOCK:
            if self._metrics_recorded:
                return
            self._metrics_recorded = True
        try:
            queue_class = _queue_class(self)
            customer_schema = _customer_schema(_extract_schema(self.task, self.args, self.kwargs), queue_class)
            duration = max(0.0, float(duration))
            fields = {
                "task_id": self.id,
                "task_name": self.task.name,
                "queue_class": queue_class,
                "customer_schema": customer_schema,
                "duration_seconds": duration,
                "outcome": outcome,
                "retries": self.request_dict.get("retries", 0),
                "worker": self.hostname,
            }
        except Exception:
            LOG.exception("Unable to prepare Celery task duration metrics")
            return

        try:
            _record_task_metric_event((self.task.name, queue_class, customer_schema, duration, outcome))
        except Exception:
            LOG.exception("Unable to record Celery task duration metrics")
        LOG.info(log_json(msg="Celery task attempt finished", **fields))
