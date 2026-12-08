"""Exercise real Celery request callbacks and task metric attribution."""
import gc
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

import yaml
from billiard.einfo import ExceptionInfo
from billiard.exceptions import SoftTimeLimitExceeded
from billiard.exceptions import TimeLimitExceeded
from billiard.exceptions import WorkerLostError
from celery import Celery
from celery.app.trace import trace_task
from celery.exceptions import Ignore
from celery.exceptions import Reject
from celery.exceptions import Retry
from celery.worker.request import create_request_cls
from django.test import SimpleTestCase
from hypothesis import given
from hypothesis import strategies as st
from kombu import Message
from prometheus_client import CollectorRegistry
from prometheus_client import Counter
from prometheus_client import Histogram
from prometheus_client import values
from prometheus_client.values import MutexValue

from koku import celery_metrics
from masu import prometheus_stats


class SampleTask:
    name = "masu.tasks.process"

    def run(self, schema=None, context=None):
        return schema


class CeleryTaskMetricsTest(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.app = Celery("metrics-test", broker="memory://", backend="cache+memory://", set_as_current=False)
        self.addCleanup(self.app.close)
        self.task = self.app.task(name="metrics.process", acks_late=True)(SampleTask().run)._get_current_object()
        # Use isolated in-memory values; production multiprocess files are shared
        # across registries, even when the registry object is new.
        values = patch("prometheus_client.values.ValueClass", MutexValue)
        values.start()
        self.addCleanup(values.stop)
        self.registry = CollectorRegistry()
        histogram = Histogram(
            "test_duration", "test", ["task_name", "queue_class", "customer_schema"], registry=self.registry
        )
        counter = Counter("test_executions", "test", ["task_name", "queue_class", "outcome"], registry=self.registry)
        for name, value in (("CELERY_TASK_DURATION_SECONDS", histogram), ("CELERY_TASK_EXECUTIONS_TOTAL", counter)):
            patcher = patch.object(celery_metrics, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def request(self, route="ocp_xl", accepted=True, args=None, kwargs=None):
        self.pool = Mock()
        cls = create_request_cls(
            celery_metrics.TaskMetricsRequest, self.task, self.pool, "worker-a", None, app=self.app
        )
        message = Message(
            headers={"id": "attempt-id", "task": self.task.name, "retries": 2},
            body=(("tenant_a",) if args is None else args, kwargs or {}, None),
            delivery_info={"routing_key": route},
        )
        request = cls(message, decoded=True, task=self.task, app=self.app, hostname="worker-a", on_ack=Mock())
        if accepted:
            request.on_accepted(123, time.monotonic() - 2)
        return request

    def assert_attempt(self, outcome, duration=None, queue_class="xl", schema="tenant_a"):
        labels = {"task_name": self.task.name, "queue_class": queue_class, "customer_schema": schema}
        self.assertEqual(self.registry.get_sample_value("test_duration_count", labels), 1)
        observed = self.registry.get_sample_value("test_duration_sum", labels)
        if duration is not None:
            self.assertAlmostEqual(observed, duration)
        else:
            self.assertGreaterEqual(observed, 2)
            self.assertLess(observed, 10)
        self.assertEqual(
            self.registry.get_sample_value(
                "test_executions_total", {"task_name": self.task.name, "queue_class": queue_class, "outcome": outcome}
            ),
            1,
        )

    @staticmethod
    def error_info(error):
        try:
            raise error
        except Exception:
            return ExceptionInfo()

    def test_generated_success_callback_records_runtime_and_preserves_ack(self):
        request = self.request()
        with patch.object(celery_metrics.LOG, "info") as log:
            request.on_success((False, "result", 1.25))
        self.assert_attempt("success", 1.25)
        self.assertTrue(request.acknowledged)
        fields = log.call_args.args[0]
        self.assertEqual(fields["task_id"], "attempt-id")
        self.assertEqual(fields["retries"], 2)
        self.assertEqual(fields["worker"], "worker-a")
        self.assertEqual(fields["customer_schema"], "tenant_a")

    def test_failed_result_uses_runtime_and_is_not_double_counted(self):
        request = self.request()
        request.on_success((True, self.error_info(ValueError("failed")), 3.5))
        self.assert_attempt("failure", 3.5)
        self.assertTrue(request.acknowledged)

    def test_worker_loss_and_time_limit_record_elapsed_duration_once(self):
        for error in (WorkerLostError("killed"), TimeLimitExceeded(2)):
            with self.subTest(error=type(error).__name__):
                request = self.request()
                with patch.object(celery_metrics, "_record_task_metric_event") as record:
                    request.on_failure(self.error_info(error))
                    request.on_failure(self.error_info(error))
                record.assert_called_once()
                event = record.call_args.args[0]
                self.assertEqual(event[:3], (self.task.name, "xl", "tenant_a"))
                self.assertEqual(event[4], "failure")
                self.assertGreaterEqual(event[3], 2)
                self.assertTrue(request.acknowledged)

    def test_retry_ignore_and_reject_have_bounded_outcomes(self):
        for error, outcome in ((Retry("retry"), "retry"), (Ignore(), "other"), (Reject("reject"), "other")):
            with self.subTest(error=type(error).__name__):
                request = self.request()
                with patch.object(celery_metrics, "_record_task_metric_event") as record:
                    request.on_success((True, self.error_info(error), 0.5))
                self.assertEqual(record.call_args.args[0], (self.task.name, "xl", "tenant_a", 0.5, outcome))
                self.assertTrue(request.acknowledged)

    def test_default_queue_hides_customer_and_penalty_preserves_it(self):
        request = self.request(route="celery")
        request.on_success((False, None, 1))
        self.assert_attempt("success", 1, queue_class="default", schema="other")
        request = self.request(route="ocp_penalty")
        request.on_success((False, None, 1))
        self.assert_attempt("success", 1, queue_class="penalty")

    def test_metric_error_does_not_change_ack_or_suppress_completion_log(self):
        request = self.request()
        with (
            patch.object(celery_metrics, "_record_task_metric_event", side_effect=OSError("disk full")),
            patch.object(celery_metrics.LOG, "exception") as error,
            patch.object(celery_metrics.LOG, "info") as log,
        ):
            request.on_success((False, None, 1))
        error.assert_called_once()
        log.assert_called_once()
        self.assertTrue(request.acknowledged)

    def test_no_duration_for_unaccepted_pool_failure(self):
        request = self.request(accepted=False)
        with patch.object(celery_metrics, "_record_task_metric_event") as record:
            request.on_failure(self.error_info(WorkerLostError("not accepted")))
        record.assert_not_called()

    def test_pool_receives_wrapped_callbacks(self):
        request = self.request()
        request.execute_using_pool(Mock())
        callbacks = self.pool.apply_async.call_args.kwargs
        self.assertEqual(callbacks["callback"], request.on_success)
        self.assertEqual(callbacks["error_callback"], request.on_failure)
        callbacks["callback"]((False, None, 1))
        self.assert_attempt("success", 1)

    def test_schema_helpers(self):
        self.assertIsNone(celery_metrics._first_schema(None))
        self.assertIsNone(celery_metrics._schema_from_values({"context": {}, "ctx": {}}))
        self.assertEqual(celery_metrics._schema_from_values({"ctx": {"schema_name": "tenant_b"}}), "tenant_b")
        self.assertEqual(celery_metrics._extract_schema(SampleTask(), ("tenant_a",), {}), "tenant_a")
        self.assertEqual(
            celery_metrics._extract_schema(SampleTask(), (), {"unexpected": 1, "schema": "tenant_b"}), "tenant_b"
        )
        self.assertIsNone(celery_metrics._extract_schema(SimpleNamespace(), (), {}))
        self.assertIsNone(celery_metrics._extract_schema(SampleTask(), (), {}))
        self.assertEqual(celery_metrics._queue_class(SimpleNamespace(delivery_info="invalid")), "default")
        self.assertEqual(celery_metrics._customer_schema(None, "xl"), "other")

    def test_fork_waits_for_metric_writer_and_releases_child_lock(self):
        held = threading.Event()
        release = threading.Event()

        def writer():
            with celery_metrics._METRIC_WRITE_LOCK:
                held.set()
                release.wait(3)

        thread = threading.Thread(target=writer)
        thread.start()
        self.assertTrue(held.wait(2))
        timer = threading.Timer(0.1, release.set)
        timer.start()
        try:
            pid = os.fork()
            if pid == 0:
                acquired = celery_metrics._METRIC_WRITE_LOCK.acquire(timeout=1)
                os._exit(0 if acquired else 1)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                child, status = os.waitpid(pid, os.WNOHANG)
                if child:
                    self.assertEqual(os.waitstatus_to_exitcode(status), 0)
                    break
                time.sleep(0.01)
            else:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                self.fail("Forked child could not acquire the metric lock")
        finally:
            release.set()
            timer.join(3)
            thread.join(3)
        self.assertFalse(thread.is_alive())

    @given(duration=st.floats(min_value=-1000, max_value=1000, allow_nan=False, allow_infinity=False))
    def test_runtime_is_nonnegative_and_each_request_is_counted_once(self, duration):
        request = self.request()
        with patch.object(celery_metrics, "_record_task_metric_event") as record:
            request.on_success((False, None, duration))
            request.on_success((False, None, duration))
        record.assert_called_once_with((self.task.name, "xl", "tenant_a", max(0.0, duration), "success"))

    def test_bad_runtime_does_not_change_result_acknowledgement(self):
        request = self.request()
        with patch.object(celery_metrics.LOG, "exception") as error:
            request.on_success((False, None, "invalid runtime"))
        error.assert_called_once_with("Unable to prepare Celery task duration metrics")
        self.assertTrue(request.acknowledged)

    def test_summarize_reports_preserves_first_customer_on_xl_and_penalty(self):
        def summarize_reports(reports_to_summarize, queue_name=None, manifest_list=None, ingress_report_uuid=None):
            return reports_to_summarize

        self.task = self.app.task(name="masu.processor.tasks.summarize_reports")(
            summarize_reports
        )._get_current_object()
        reports = [{"schema_name": "tenant_a", "provider_type": "AWS"}, {"schema_name": "tenant_b"}]
        for route, queue_class, schema in (
            ("summary_xl", "xl", "tenant_a"),
            ("summary_penalty", "penalty", "tenant_a"),
            ("summary", "default", "other"),
        ):
            with self.subTest(route=route):
                request = self.request(route=route, args=(reports,))
                request.on_success((False, None, 2.0))
                self.assert_attempt("success", 2.0, queue_class=queue_class, schema=schema)
        self.assertEqual(celery_metrics._extract_schema(self.task, (), {"reports_to_summarize": reports}), "tenant_a")
        for invalid in ([], [None], ["tenant_a"], [{}]):
            with self.subTest(invalid=invalid):
                self.assertIsNone(celery_metrics._extract_schema(self.task, (invalid,), {}))

    def test_outcome_error_still_allows_celery_to_acknowledge_failure(self):
        info = self.error_info(ValueError("task error"))
        for entrypoint in ("on_success", "on_failure"):
            with self.subTest(entrypoint=entrypoint):
                request = self.request()
                with (
                    patch.object(request, "_failure_outcome", side_effect=RuntimeError("metrics error")),
                    patch.object(celery_metrics.LOG, "exception") as log,
                ):
                    if entrypoint == "on_success":
                        request.on_success((True, info, 1.0))
                    else:
                        request.on_failure(info)
                self.assertTrue(request.acknowledged)
                self.assertGreaterEqual(log.call_count, 1)

    def test_unpack_error_delegates_to_original_callback(self):
        cls = create_request_cls(celery_metrics.TaskMetricsRequest, self.task, Mock(), "worker-a", None, app=self.app)
        callback = Mock(return_value="celery-result")
        cls.on_success = callback
        message = Message(headers={"id": "attempt-id", "task": self.task.name}, body=((), {}, None))
        request = cls(message, decoded=True, task=self.task, app=self.app)
        invalid_result = (False,)
        with patch.object(celery_metrics.LOG, "exception"):
            result = request.on_success(invalid_result)
        self.assertEqual(result, "celery-result")
        callback.assert_called_once_with(request, invalid_result)

    def test_finished_request_is_reclaimed_without_cycle_collection(self):
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            request = self.request()
            request.on_success((False, None, 1.0))
            ref = weakref.ref(request)
            del request
            self.assertIsNone(ref())
        finally:
            if was_enabled:
                gc.enable()

    def test_saved_pool_callback_still_deduplicates_after_wrapper_cleanup(self):
        request = self.request()
        callback = request.on_success
        callback((False, None, 1.0))
        self.assertNotIn("on_success", request.__dict__)
        callback((False, None, 1.0))
        self.assert_attempt("success", 1.0)

    def test_celery_callback_exception_is_preserved_after_telemetry_error(self):
        cls = create_request_cls(celery_metrics.TaskMetricsRequest, self.task, Mock(), "worker-a", None, app=self.app)
        callback = Mock(side_effect=RuntimeError("celery callback error"))
        cls.on_success = callback
        message = Message(headers={"id": "attempt-id", "task": self.task.name}, body=((), {}, None))
        request = cls(message, decoded=True, task=self.task, app=self.app)
        with (
            patch.object(celery_metrics.LOG, "exception"),
            self.assertRaisesRegex(RuntimeError, "celery callback error"),
        ):
            request.on_success((False,))
        callback.assert_called_once_with(request, (False,))
        self.assertNotIn("on_success", request.__dict__)

    def test_real_trace_outcomes_without_runtime_are_recorded(self):
        for error, outcome in (
            (ValueError("task failed"), "failure"),
            (Retry("try again"), "retry"),
            (Ignore(), "other"),
            (Reject("reject"), "other"),
            (SoftTimeLimitExceeded(), "failure"),
        ):
            with self.subTest(error=type(error).__name__, outcome=outcome):

                def run(schema=None):
                    raise error

                self.task = self.app.task(name=f"metrics.trace_{type(error).__name__}", acks_late=True)(
                    run
                )._get_current_object()
                request = self.request()
                traced = trace_task(
                    self.task,
                    f"trace-{outcome}",
                    ("tenant_a",),
                    {},
                    request={"id": f"trace-{outcome}", "retries": 0},
                    app=self.app,
                )
                self.assertIsNone(traced.runtime)
                self.assertIsNotNone(traced.info)
                with patch.object(celery_metrics.LOG, "info") as log:
                    request.on_success((True, traced.retval, traced.runtime))
                self.assert_attempt(outcome)
                log.assert_called_once()
                self.assertEqual(log.call_args.args[0]["outcome"], outcome)
                self.assertGreaterEqual(log.call_args.args[0]["duration_seconds"], 2)
                self.assertTrue(request.acknowledged)

    def test_parent_series_are_not_reset_into_child_metric_files(self):
        script = textwrap.dedent(
            """\
            import json
            import os
            from pathlib import Path
            from prometheus_client import generate_latest
            from prometheus_client.mmap_dict import MmapedDict
            from masu import prometheus_stats as stats

            root = Path(os.environ['PROMETHEUS_MULTIPROC_DIR'])
            labels = ('test-task', 'xl', 'tenant_a')
            stats.GET_REPORT_ATTEMPTS_COUNTER.labels('test').inc()
            stats.RTU_POPULATE_DURATION.labels('test').observe(.5)
            stats.CELERY_TASK_DURATION_SECONDS.labels(*labels).observe(100)
            stats.CELERY_TASK_EXECUTIONS_TOTAL.labels('test-task', 'xl', 'success').inc()
            parent_files = set(root.glob('*.db'))
            for unused in range(3):
                pid = os.fork()
                if pid == 0:
                    stats.GET_REPORT_ATTEMPTS_COUNTER.labels('test').inc()
                    stats.RTU_POPULATE_DURATION.labels('test').observe(.5)
                    os._exit(0)
                waited, status = os.waitpid(pid, 0)
                assert os.waitstatus_to_exitcode(status) == 0, status
                for kind in ('counter', 'histogram'):
                    path = root / f'{kind}_{pid}.db'
                    keys = [json.loads(key)[0] for key, value, timestamp, offset
                            in MmapedDict.read_all_values_from_file(str(path))]
                    assert keys, path
                    assert not any(key.startswith('koku_celery_task_') for key in keys), keys

            # Adding keys in both groups afterwards catches overlapping mmap files.
            stats.GET_REPORT_ATTEMPTS_COUNTER.labels('after').inc()
            stats.CELERY_TASK_DURATION_SECONDS.labels(*labels).observe(601)
            stats.CELERY_TASK_EXECUTIONS_TOTAL.labels('test-task', 'xl', 'success').inc()
            assert {root / f'{kind}_{-os.getpid()}.db' for kind in ('counter', 'histogram')} <= parent_files
            assert set(root.glob('*_-*.db')) <= parent_files
            registry = stats.WORKER_REGISTRY
            histogram_labels = dict(zip(('task_name', 'queue_class', 'customer_schema'), labels))
            assert registry.get_sample_value('koku_celery_task_duration_seconds_count', histogram_labels) == 2
            assert registry.get_sample_value('koku_celery_task_duration_seconds_sum', histogram_labels) == 701
            assert registry.get_sample_value('koku_celery_task_duration_seconds_bucket',
                                             dict(histogram_labels, le='600.0')) == 1
            assert registry.get_sample_value('koku_celery_task_executions_total',
                   {'task_name':'test-task', 'queue_class':'xl', 'outcome':'success'}) == 2
            assert registry.get_sample_value('get_report_files_attempts_count_total', {'provider_type':'test'}) == 4
            assert registry.get_sample_value('get_report_files_attempts_count_total', {'provider_type':'after'}) == 1
            assert registry.get_sample_value('rtu_populate_duration_seconds_count', {'provider_type':'test'}) == 4
            print(generate_latest(registry).decode())
        """
        )
        with tempfile.TemporaryDirectory() as directory:
            env = dict(
                os.environ, PROMETHEUS_MULTIPROC_DIR=directory, PYTHONPATH=str(Path(__file__).resolve().parents[2])
            )
            result = subprocess.run(
                [sys.executable, "-c", script], env=env, cwd=directory, capture_output=True, text=True, timeout=30
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('le="600.0"', result.stdout)

    def test_parent_metric_types_preserve_exported_histogram_and_counter(self):
        registry = CollectorRegistry()
        default_value_class = values.ValueClass
        with patch.object(prometheus_stats, "_PARENT_VALUE_CLASS", MutexValue):
            histogram = prometheus_stats._ParentHistogram(
                "parent_duration_seconds", "test", ["task"], buckets=(600,), registry=registry
            )
            counter = prometheus_stats._ParentCounter("parent_attempts_total", "test", ["task"], registry=registry)
            histogram.labels("task").observe(100)
            histogram.labels("task").observe(601)
            counter.labels("task").inc(2)
            self.assertEqual(registry.get_sample_value("parent_duration_seconds_count", {"task": "task"}), 2)
            self.assertEqual(registry.get_sample_value("parent_duration_seconds_sum", {"task": "task"}), 701)
            self.assertEqual(
                registry.get_sample_value("parent_duration_seconds_bucket", {"task": "task", "le": "600.0"}), 1
            )
            self.assertEqual(registry.get_sample_value("parent_attempts_total", {"task": "task"}), 2)
        self.assertIs(values.ValueClass, default_value_class)

    def test_long_attempt_query_matches_exported_buckets(self):
        path = (
            Path(__file__).resolve().parents[3]
            / "dashboards/grafana-dashboard-insights-hccm-celery-tasks.configmap.yaml"
        )
        document = yaml.safe_load(path.read_text())
        dashboard = json.loads(document["data"]["hccm-celery-tasks.json"])
        panel = next(
            panel for panel in dashboard["panels"] if panel.get("title") == "Long task attempts (>10 minutes)"
        )
        selected_bounds = re.findall(r'le="([^"]+)"', panel["targets"][0]["expr"])
        with patch.object(prometheus_stats, "_PARENT_VALUE_CLASS", MutexValue):
            histogram = prometheus_stats._ParentHistogram(
                "query_duration_seconds", "test", buckets=(600,), registry=None
            )
            histogram.observe(100)
            histogram.observe(601)
            exported = {
                sample.labels["le"]: sample.value
                for metric in histogram.collect()
                for sample in metric.samples
                if sample.name.endswith("_bucket")
            }
        self.assertEqual(selected_bounds[0], "+Inf")
        self.assertEqual(len(selected_bounds), 2)
        self.assertEqual(exported[selected_bounds[0]] - exported[selected_bounds[1]], 1)

    def test_missing_runtime_without_acceptance_does_not_invent_duration(self):
        request = self.request(accepted=False)
        with (
            patch.object(celery_metrics, "_record_task_metric_event") as record,
            patch.object(celery_metrics.LOG, "info") as log,
        ):
            request.on_success((True, self.error_info(ValueError("not started")), None))
        record.assert_not_called()
        log.assert_not_called()
        self.assertTrue(request.acknowledged)

    def test_direct_failure_releases_own_callback_cycle(self):
        info = self.error_info(ValueError("failure cleanup"))
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            request = self.request()
            request.on_failure(info)
            self.assertNotIn("on_success", request.__dict__)
            ref = weakref.ref(request)
            del request
            self.assertIsNone(ref())
        finally:
            if was_enabled:
                gc.enable()
