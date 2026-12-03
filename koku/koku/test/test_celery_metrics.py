"""Tests for Celery task metrics and structured task-attempt logging."""
import queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

from django.test import SimpleTestCase

from koku import celery_metrics


class SampleTask:
    """Task stub with a representative Celery request and run signature."""

    name = "masu.tasks.process"

    def __init__(self, delivery_info=None, retries=0, hostname=None):
        self.request = SimpleNamespace(delivery_info=delivery_info, retries=retries, hostname=hostname)

    def run(self, schema=None, context=None):
        pass


class CeleryTaskMetricsTest(SimpleTestCase):
    """Exercise the metric helpers without a broker or database."""

    def setUp(self):
        super().setUp()
        self.running_tasks = dict(celery_metrics._RUNNING_TASKS)
        self.metric_events = celery_metrics._METRIC_EVENTS
        self.metric_event_consumer = celery_metrics._METRIC_EVENT_CONSUMER
        celery_metrics._RUNNING_TASKS.clear()
        celery_metrics._METRIC_EVENTS = None
        celery_metrics._METRIC_EVENT_CONSUMER = None

    def tearDown(self):
        celery_metrics._RUNNING_TASKS.clear()
        celery_metrics._RUNNING_TASKS.update(self.running_tasks)
        celery_metrics._METRIC_EVENTS = self.metric_events
        celery_metrics._METRIC_EVENT_CONSUMER = self.metric_event_consumer
        super().tearDown()

    def test_task_run_signature_removes_bound_self_and_keeps_static_signature(self):
        class StaticTask:
            @staticmethod
            def run(schema):
                pass

        bound = celery_metrics._task_run_signature(SampleTask)
        static = celery_metrics._task_run_signature(StaticTask)

        self.assertEqual(list(bound.parameters), ["schema", "context"])
        self.assertEqual(list(static.parameters), ["schema"])
        self.assertIsNone(SampleTask().run())
        self.assertIsNone(StaticTask.run(None))

    def test_schema_helpers_accept_direct_and_nested_schema_values(self):
        self.assertIsNone(celery_metrics._first_schema(None))
        self.assertEqual(celery_metrics._first_schema({"schema": "tenant_a"}), "tenant_a")
        self.assertEqual(celery_metrics._first_schema({"schema": "", "schema_name": "tenant_b"}), "tenant_b")
        self.assertEqual(celery_metrics._schema_from_values({"context": {"schema": "tenant_c"}}), "tenant_c")
        self.assertEqual(celery_metrics._schema_from_values({"ctx": {"schema_name": "tenant_d"}}), "tenant_d")
        self.assertIsNone(celery_metrics._schema_from_values({"context": {}, "ctx": {}}))

    def test_extract_schema_binds_task_arguments_and_falls_back_to_kwargs(self):
        task = SampleTask()

        self.assertEqual(celery_metrics._extract_schema(task, ("tenant_a",), {}), "tenant_a")
        self.assertEqual(
            celery_metrics._extract_schema(task, (), {"context": {"schema": "tenant_b"}}),
            "tenant_b",
        )
        self.assertEqual(
            celery_metrics._extract_schema(task, (), {"unexpected": True, "schema": "tenant_c"}),
            "tenant_c",
        )
        self.assertIsNone(celery_metrics._extract_schema(SimpleNamespace(), (), {}))
        self.assertIsNone(celery_metrics._extract_schema(task, (), ()))

    def test_queue_class_and_customer_schema_are_normalized(self):
        self.assertEqual(celery_metrics._queue_class(SampleTask({"routing_key": "ocp_xl"})), "xl")
        self.assertEqual(celery_metrics._queue_class(SampleTask({"queue": "ocp_penalty"})), "penalty")
        self.assertEqual(celery_metrics._queue_class(SampleTask({"routing_key": "celery"})), "default")
        self.assertEqual(celery_metrics._queue_class(SampleTask("invalid")), "default")
        self.assertEqual(celery_metrics._queue_class(SimpleNamespace()), "default")
        self.assertEqual(celery_metrics._customer_schema("tenant_a", "xl"), "tenant_a")
        self.assertEqual(celery_metrics._customer_schema("tenant_a", "penalty"), "tenant_a")
        self.assertEqual(celery_metrics._customer_schema("tenant_a", "default"), "other")
        self.assertEqual(celery_metrics._customer_schema(None, "xl"), "other")

    def test_prepare_metric_queue_creates_one_bounded_queue(self):
        created_queue = Mock()
        with patch.object(celery_metrics.multiprocessing, "Queue", return_value=created_queue) as make_queue:
            celery_metrics._prepare_metric_event_queue()
            celery_metrics._prepare_metric_event_queue()

        self.assertIs(celery_metrics._METRIC_EVENTS, created_queue)
        make_queue.assert_called_once_with(maxsize=celery_metrics._METRIC_EVENT_QUEUE_SIZE)

    def test_record_metric_event_updates_histogram_and_counter(self):
        with (
            patch.object(celery_metrics.CELERY_TASK_DURATION_SECONDS, "labels") as histogram_labels,
            patch.object(celery_metrics.CELERY_TASK_EXECUTIONS_TOTAL, "labels") as counter_labels,
        ):
            celery_metrics._record_task_metric_event(("task", "xl", "tenant_a", 2.5, "success"))

        histogram_labels.assert_called_once_with("task", "xl", "tenant_a")
        histogram_labels.return_value.observe.assert_called_once_with(2.5)
        counter_labels.assert_called_once_with("task", "xl", "success")
        counter_labels.return_value.inc.assert_called_once_with()

    def test_consumer_retries_empty_queue_and_logs_bad_metric_events(self):
        stop = RuntimeError("stop consumer")
        metric_queue = Mock()
        metric_queue.get.side_effect = [("task", "default", "other", 1.0, "success"), queue.Empty, stop]

        with (
            patch.object(celery_metrics, "_METRIC_EVENTS", metric_queue),
            patch.object(celery_metrics, "_record_task_metric_event", side_effect=ValueError("bad event")) as record,
            patch.object(celery_metrics.LOG, "exception") as log_exception,
            self.assertRaisesRegex(RuntimeError, "stop consumer"),
        ):
            celery_metrics._consume_metric_events()

        record.assert_called_once_with(("task", "default", "other", 1.0, "success"))
        log_exception.assert_called_once_with("Unable to aggregate Celery task duration metrics in worker parent")
        self.assertEqual(metric_queue.get.call_count, 3)

    def test_start_consumer_handles_no_queue_running_thread_and_new_thread(self):
        with patch.object(celery_metrics.threading, "Thread") as make_thread:
            celery_metrics._start_metric_event_consumer()
            make_thread.assert_not_called()

            celery_metrics._METRIC_EVENTS = Mock()
            celery_metrics._METRIC_EVENT_CONSUMER = None
            celery_metrics._start_metric_event_consumer()
            make_thread.assert_called_once_with(
                target=celery_metrics._consume_metric_events,
                name="celery-task-metric-aggregator",
                daemon=True,
            )
            make_thread.return_value.start.assert_called_once_with()

            make_thread.return_value.is_alive.return_value = True
            celery_metrics._start_metric_event_consumer()
            make_thread.assert_called_once()

    def test_publish_metric_event_updates_directly_or_enqueues_and_drops_full_queue(self):
        context = {"task_name": "task", "queue_class": "xl", "customer_schema": "tenant_a"}
        event = ("task", "xl", "tenant_a", 1.25, "success")

        with patch.object(celery_metrics, "_record_task_metric_event") as record:
            celery_metrics._publish_task_metric_event(context, 1.25, "success")
        record.assert_called_once_with(event)

        metric_queue = Mock()
        with patch.object(celery_metrics, "_METRIC_EVENTS", metric_queue):
            celery_metrics._publish_task_metric_event(context, 1.25, "success")
        metric_queue.put_nowait.assert_called_once_with(event)

        metric_queue.put_nowait.side_effect = queue.Full
        with patch.object(celery_metrics, "_METRIC_EVENTS", metric_queue), patch.object(
            celery_metrics.LOG, "warning"
        ) as log_warning:
            celery_metrics._publish_task_metric_event(context, 1.25, "success")
        log_warning.assert_called_once()

    def test_task_context_uses_normalized_labels_and_safe_defaults(self):
        task = SampleTask({"routing_key": "ocp_xl"}, retries="2", hostname="worker-a")
        context = celery_metrics._task_context(task, ("tenant_a",), {})

        self.assertEqual(context["task_name"], "masu.tasks.process")
        self.assertEqual(context["queue_class"], "xl")
        self.assertEqual(context["customer_schema"], "tenant_a")
        self.assertEqual(context["retries"], 2)
        self.assertEqual(context["worker"], "worker-a")

        with patch.object(celery_metrics.socket, "gethostname", return_value="worker-b"):
            fallback = celery_metrics._task_context(SimpleNamespace(request=SimpleNamespace(retries="bad")), (), {})
        self.assertEqual(fallback["task_name"], "unknown")
        self.assertEqual(fallback["customer_schema"], "other")
        self.assertEqual(fallback["retries"], 0)
        self.assertEqual(fallback["worker"], "worker-b")

    def test_prerun_ignores_missing_inputs_records_start_and_logs_context_errors(self):
        celery_metrics._task_metrics_prerun(task_id=None, task=SampleTask())
        celery_metrics._task_metrics_prerun(task_id="task-id", task=None)
        self.assertEqual(celery_metrics._RUNNING_TASKS, {})

        context = {"task_name": "task"}
        with (
            patch.object(celery_metrics, "_task_context", return_value=context),
            patch.object(celery_metrics.time, "perf_counter", return_value=12.0),
        ):
            celery_metrics._task_metrics_prerun(task_id="task-id", task=SampleTask())
        self.assertEqual(celery_metrics._RUNNING_TASKS[("task-id", threading.get_ident())], (12.0, context))

        with (
            patch.object(celery_metrics, "_task_context", side_effect=ValueError("bad task")),
            patch.object(celery_metrics.LOG, "exception") as log_exception,
        ):
            celery_metrics._task_metrics_prerun(task_id="other-id", task=SampleTask())
        log_exception.assert_called_once_with("Unable to prepare Celery task duration metrics")
        self.assertNotIn(("other-id", threading.get_ident()), celery_metrics._RUNNING_TASKS)

    def test_task_outcomes_are_normalized(self):
        self.assertEqual(celery_metrics._task_outcome("SUCCESS"), "success")
        self.assertEqual(celery_metrics._task_outcome("failure"), "failure")
        self.assertEqual(celery_metrics._task_outcome("RETRY"), "retry")
        self.assertEqual(celery_metrics._task_outcome("REVOKED"), "other")
        self.assertEqual(celery_metrics._task_outcome(None), "other")

    def test_postrun_publishes_duration_logs_and_survives_metric_errors(self):
        celery_metrics._task_metrics_postrun(task_id=None)
        celery_metrics._task_metrics_postrun(task_id="missing")

        context = {
            "task_name": "task",
            "queue_class": "default",
            "customer_schema": "other",
            "retries": 0,
            "worker": "worker-a",
        }
        key = ("task-id", threading.get_ident())
        celery_metrics._RUNNING_TASKS[key] = (10.0, context)
        with (
            patch.object(celery_metrics.time, "perf_counter", return_value=12.0),
            patch.object(celery_metrics, "_publish_task_metric_event") as publish,
            patch.object(celery_metrics.LOG, "info") as log_info,
        ):
            celery_metrics._task_metrics_postrun(task_id="task-id", state="SUCCESS")
        publish.assert_called_once_with(context, 2.0, "success")
        log_info.assert_called_once()
        self.assertNotIn(key, celery_metrics._RUNNING_TASKS)

        celery_metrics._RUNNING_TASKS[key] = (10.0, context)
        with (
            patch.object(celery_metrics.time, "perf_counter", return_value=11.0),
            patch.object(celery_metrics, "_publish_task_metric_event", side_effect=RuntimeError("queue error")),
            patch.object(celery_metrics.LOG, "exception") as log_exception,
            patch.object(celery_metrics.LOG, "info") as log_info,
        ):
            celery_metrics._task_metrics_postrun(task_id="task-id", state="FAILURE")
        log_exception.assert_called_once_with("Unable to publish Celery task duration metrics")
        log_info.assert_called_once()

    def test_register_connects_task_and_worker_lifecycle_signals(self):
        with (
            patch.object(celery_metrics.task_prerun, "connect") as task_prerun_connect,
            patch.object(celery_metrics.task_postrun, "connect") as task_postrun_connect,
            patch.object(celery_metrics.worker_before_create_process, "connect") as before_fork_connect,
            patch.object(celery_metrics.worker_ready, "connect") as worker_ready_connect,
        ):
            celery_metrics.register_celery_task_metrics()

        self.assertEqual(task_prerun_connect.call_args.kwargs["dispatch_uid"], "koku_celery_task_metrics_prerun")
        self.assertEqual(task_postrun_connect.call_args.kwargs["dispatch_uid"], "koku_celery_task_metrics_postrun")
        self.assertEqual(before_fork_connect.call_args.kwargs["dispatch_uid"], "koku_celery_task_metric_queue")
        self.assertEqual(worker_ready_connect.call_args.kwargs["dispatch_uid"], "koku_celery_task_metric_consumer")
