#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test async report jobs through the API, the service, and the worker code."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import skipIf
from unittest.mock import patch
from uuid import UUID
from uuid import uuid4

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.db import connection
from django.db import OperationalError
from django.test import override_settings
from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework.test import APIClient

from api.iam.test.iam_test_case import IamTestCase
from api.iam.test.iam_test_case import RbacPermissions
from api.report.jobs import runner
from api.report.jobs import service
from api.report.jobs.models import ReportJob
from api.report.jobs.models import ReportJobResult
from api.report.view import ReportView
from api.urls import get_saas_only_urlpatterns
from api.urls import get_shared_urlpatterns
from api.utils import DateHelper
from masu.processor import is_async_report_jobs_enabled
from masu.processor import TAG_QUERY_RATE_LIMIT_ASYNC_FLAG
from masu.processor import TAG_QUERY_RATE_LIMIT_FLAG

COMPUTE = reverse("reports-openshift-cpu")
COSTS = reverse("reports-openshift-costs")
MEMORY = reverse("reports-openshift-memory")
ALL_COSTS = reverse("reports-openshift-all-costs")
ALL_INSTANCE_TYPES = reverse("reports-openshift-all-instance-type")
ASYNC_REPORTS = (COMPUTE, COSTS, MEMORY, ALL_COSTS, ALL_INSTANCE_TYPES)
VOLUMES = reverse("reports-openshift-volume")
GPU = reverse("reports-openshift-gpu")
TODAY = DateHelper().today.date()
LAST_MONTH_START = DateHelper().last_month_start.date()
MAX_BYTES = 10 * 1024 * 1024
Status = ReportJob.Status

RELAXED = {
    "ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER": 100,
    "ASYNC_REPORT_MAX_RESULTS_PER_CUSTOMER": 100,
    "ASYNC_REPORT_SUBMIT_RATE": "100/m",
}


def make_request(**changes):
    values = {
        "org_id": "1234567",
        "username": "user",
        "schema_name": "org1234567",
        "report": "openshift-compute",
        "path": COMPUTE,
        "query": "filter[limit]=1",
        "is_admin": True,
        "access": {},
    }
    return service.ReportRequest(**(values | changes))


class ReportJobTestCase(IamTestCase):
    """Set up the feature flag, a fake broker, and shortcuts."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        flag = patch("api.report.jobs.views.is_async_report_jobs_enabled", return_value=True)
        self.flag = flag.start()
        self.addCleanup(flag.stop)
        publish = patch("api.tasks.run_report_job.apply_async")
        self.publish = publish.start()
        self.addCleanup(publish.stop)

    def get(self, url, **kwargs):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.get(url, **(self.headers | kwargs))

    def submit(self, query="", url=COMPUTE):
        response = self.get(f"{url}?{query}{'&' if query else ''}async=true")
        self.assertEqual(response.status_code, 202, response.content)
        return response.json()

    def run_job(self, job, max_bytes=MAX_BYTES):
        with self.captureOnCommitCallbacks(execute=True):
            return runner.run_job(job["id"], max_bytes)

    def move(self, job, **deltas):
        """Shift timestamps of a job. Negative seconds move them to the past."""
        row = ReportJob.objects.get(pk=job["id"])
        for field, seconds in deltas.items():
            setattr(row, field, getattr(row, field) + timedelta(seconds=seconds))
        row.save()
        return row


if not settings.ONPREM:
    AWS_COSTS = reverse("reports-aws-costs")
    EC2 = reverse("reports-aws-ec2-compute")


@skipIf(settings.ONPREM, "Report jobs are SaaS-only")
class SubmitTest(ReportJobTestCase):
    """Test creating jobs."""

    def test_submit_returns_job_without_running_the_report(self):
        with patch("api.report.view.ReportView.get_report") as get_report:
            response = self.get(f"{COMPUTE}?limit=1&async=true")
        get_report.assert_not_called()
        self.assertEqual(response.status_code, 202)
        body = response.json()
        self.assertEqual(body["status"], "queued")
        self.assertEqual(response["Location"], body["status_url"])
        self.assertEqual(body["status_url"], reverse("report-job", args=[body["id"]]))
        self.assertEqual(response["Retry-After"], "10")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIsNone(body["result_url"])
        self.assertIsNone(body["expires_at"])
        self.assertIsNone(body["error"])
        self.publish.assert_called_once_with(args=[body["id"]], soft_time_limit=300, time_limit=330)
        self.assertEqual(self.get(body["status_url"]).status_code, 200)

    def test_repeated_request_returns_the_same_job(self):
        job = self.submit("limit=1")
        self.assertEqual(self.submit("limit=1")["id"], job["id"])
        ReportJob.objects.filter(pk=job["id"]).update(status=Status.RUNNING)
        self.assertEqual(self.submit("limit=1")["id"], job["id"])
        ReportJob.objects.filter(pk=job["id"]).update(status=Status.QUEUED)
        self.run_job(job)
        again = self.submit("limit=1")
        self.assertEqual(again["id"], job["id"])
        self.assertEqual(again["status"], "succeeded")
        self.assertEqual(ReportJob.objects.count(), 1)

    @override_settings(**RELAXED)
    def test_new_job_after_failure_expiry_deletion_or_a_new_day(self):
        ids = set()
        for change in ("failed", "expired", "consumed", "yesterday", "last"):
            job = self.submit("limit=1")
            self.assertNotIn(job["id"], ids)
            ids.add(job["id"])
            if change == "expired":
                self.run_job(job)
                self.move(job, expires_at=-3601)
            elif change == "yesterday":
                with patch("api.report.jobs.service.db_now", return_value=service.db_now() + timedelta(days=1)):
                    self.assertNotEqual(self.submit("limit=1")["id"], job["id"])
                ReportJob.objects.filter(pk=job["id"]).update(status=Status.FAILED)
            else:
                ReportJob.objects.filter(pk=job["id"]).update(status=change if change != "last" else "failed")

    @override_settings(**RELAXED)
    def test_order_of_group_by_makes_a_different_job(self):
        first = self.submit("group_by[project]=*&group_by[cluster]=*")
        second = self.submit("group_by[cluster]=*&group_by[project]=*")
        self.assertNotEqual(first["id"], second["id"])

    @override_settings(**RELAXED)
    def test_percent_encoding_does_not_matter(self):
        first = self.submit("group_by[project]=*")
        second = self.submit("group_by%5Bproject%5D=%2A")
        self.assertEqual(first["id"], second["id"])

    def test_invalid_requests_create_no_job(self):
        cases = (
            ("async=maybe", {}, 400),
            ("async=true&async=true", {}, 400),
            ("async=true&unknown=1", {}, 400),
            ("async=true&start_date=2020-01-01", {}, 400),
            ("async=true", {"HTTP_ACCEPT": "text/csv"}, 406),
        )
        for query, headers, expected in cases:
            with self.subTest(query=query, headers=headers):
                self.assertEqual(self.get(f"{COMPUTE}?{query}", **headers).status_code, expected)
        self.assertEqual(self.client.head(f"{COMPUTE}?async=true", **self.headers).status_code, 405)
        self.assertFalse(ReportJob.objects.exists())

    def test_async_error_matches_synchronous_error(self):
        query = "group_by[unknown]=*"
        expected = self.get(f"{COMPUTE}?{query}")
        actual = self.get(f"{COMPUTE}?{query}&async=true")
        self.assertEqual((actual.status_code, actual.json()), (expected.status_code, expected.json()))

    def test_tag_endpoints_reject_the_parameter(self):
        self.assertEqual(self.get(f"{reverse('openshift-tags')}?async=true").status_code, 400)

    def test_flag_off_and_unsupported_report_reject_the_parameter(self):
        with patch.dict("api.report.jobs.runner.REPORT_KEYS", {"api.report.ocp.view.OCPVolumeView": None}):
            self.assertEqual(self.get(f"{VOLUMES}?async=true").status_code, 400)
        self.flag.return_value = False
        for url in ASYNC_REPORTS:
            with self.subTest(url=url):
                self.assertEqual(self.get(f"{url}?async=true").status_code, 400)
        self.assertFalse(ReportJob.objects.exists())

    def test_async_false_is_the_synchronous_report(self):
        expected = self.get(f"{COMPUTE}?filter[limit]=1&group_by[project]=*")
        actual = self.get(f"{COMPUTE}?async=false&filter[limit]=1&group_by[project]=*")
        self.assertEqual(actual.status_code, 200)
        self.assertEqual(actual.json(), expected.json())

    def test_failed_publish_still_returns_the_job_and_is_retried(self):
        self.publish.side_effect = ConnectionError("broker down")
        job = self.submit()
        self.publish.reset_mock(side_effect=True)
        self.move(job, published_at=-61)
        with self.captureOnCommitCallbacks(execute=True):
            service.reconcile()
        self.publish.assert_called_once()

    def test_tag_query_limits_are_separate_for_reports_and_jobs(self):
        """Each kind has its own flag, rate, and counter."""
        cases = (
            (AWS_COSTS, "filter[time_scope_units]=month&filter[time_scope_value]=-1&filter[tag:app]=x"),
            (COMPUTE, f"group_by[tag:app]=*&start_date={LAST_MONTH_START}&end_date={TODAY}"),
        )
        # flags that are on, then the status of two synchronous requests and two submissions
        expectations = (
            (set(), [200, 200, 202, 202]),
            ({TAG_QUERY_RATE_LIMIT_FLAG}, [200, 429, 202, 202]),
            ({TAG_QUERY_RATE_LIMIT_ASYNC_FLAG}, [200, 200, 202, 429]),
            ({TAG_QUERY_RATE_LIMIT_FLAG, TAG_QUERY_RATE_LIMIT_ASYNC_FLAG}, [200, 429, 202, 429]),
        )
        for url, query in cases:
            for flags, statuses in expectations:
                with (
                    self.subTest(url=url, flags=flags),
                    patch(
                        "api.common.throttling.is_feature_flag_enabled_by_schema",
                        side_effect=lambda schema, flag, **kwargs: flag in flags,
                    ),
                    patch(
                        "api.common.throttling.BaseTagQueryThrottle.cache", LocMemCache("tag-throttle", {})
                    ) as cache,
                    override_settings(TAG_QUERY_THROTTLE_RATE="1/2h", ASYNC_TAG_QUERY_THROTTLE_RATE="1/6h"),
                ):
                    cache.clear()
                    self.addCleanup(cache.clear)
                    sync = [self.get(f"{url}?{query}") for _ in range(2)]
                    jobs = [self.get(f"{url}?{query}&async=true") for _ in range(2)]
                    self.assertEqual([response.status_code for response in sync + jobs], statuses)
                    if sync[1].status_code == 429:
                        self.assertAlmostEqual(int(sync[1]["Retry-After"]), 2 * 3600, delta=60)
                    if jobs[1].status_code == 429:
                        self.assertAlmostEqual(int(jobs[1]["Retry-After"]), 6 * 3600, delta=60)

    def test_checks_of_a_view_run_before_a_job_is_created(self):
        with patch("api.report.ocp.view.is_feature_flag_enabled_by_schema", return_value=False):
            self.assertEqual(self.get(f"{GPU}?async=true").status_code, 403)
        with patch("api.report.aws.view.is_feature_cost_4403_ec2_compute_cost_enabled", return_value=False):
            self.assertEqual(self.get(f"{EC2}?async=true").status_code, 404)
        self.assertFalse(ReportJob.objects.exists())


@skipIf(settings.ONPREM, "Report jobs are SaaS-only")
class LimitTest(ReportJobTestCase):
    """Test rejected submissions."""

    def assert_rejected(self, query, status_code, code):
        count = ReportJob.objects.count()
        response = self.get(f"{COMPUTE}?{query}&async=true")
        self.assertEqual(response.status_code, status_code, response.content)
        error = response.json()["errors"][0]
        self.assertEqual((error["code"], error["status"], error["source"]), (code, status_code, "async"))
        self.assertIn("backoff", error["detail"])
        self.assertGreaterEqual(int(response["Retry-After"]), 1)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(ReportJob.objects.count(), count)
        return int(response["Retry-After"])

    def test_job_limit(self):
        jobs = [self.submit(f"filter[limit]={limit}&group_by[project]=*") for limit in (1, 2, 3)]
        self.assertEqual(self.assert_rejected("filter[limit]=4&group_by[project]=*", 429, "job_limit_reached"), 30)
        # An existing job is still returned, and another customer is not affected.
        self.assertEqual(self.submit("filter[limit]=1&group_by[project]=*")["id"], jobs[0]["id"])
        service.submit(make_request(org_id="other"))

    def test_result_limit_counts_only_results_that_were_not_downloaded(self):
        jobs = [self.submit(f"filter[limit]={limit}&group_by[project]=*") for limit in (1, 2, 3)]
        for job in jobs:
            self.assertEqual(self.run_job(job), "succeeded")
        query = "filter[limit]=4&group_by[project]=*"
        self.assertEqual(self.assert_rejected(query, 429, "result_limit_reached"), 300)
        self.move(jobs[0], expires_at=-3500)
        self.assertLessEqual(self.assert_rejected(query, 429, "result_limit_reached"), 100)
        self.assertEqual(self.get(f"{jobs[1]['status_url']}result/").status_code, 200)
        self.submit(query)

    @override_settings(**(RELAXED | {"ASYNC_REPORT_SUBMIT_RATE": "2/m"}))
    def test_submit_rate(self):
        first = self.submit("filter[limit]=1&group_by[project]=*")
        self.submit("filter[limit]=2&group_by[project]=*")
        query = "filter[limit]=3&group_by[project]=*"
        retry_after = self.assert_rejected(query, 429, "rate_limit_reached")
        self.assertTrue(50 <= retry_after <= 61, retry_after)
        self.assert_rejected(query, 429, "rate_limit_reached")
        self.move(first, created_at=-61)
        self.submit(query)

    @override_settings(ASYNC_REPORT_MAX_RUNNING_TOTAL=1, ASYNC_REPORT_MAX_QUEUED_TOTAL=1)
    def test_service_limit(self):
        service.submit(make_request(org_id="a"))
        service.submit(make_request(org_id="b"))
        self.assertEqual(self.assert_rejected("filter[resolution]=monthly", 503, "service_busy"), 60)

    @override_settings(ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER=0)
    def test_limits_are_configurable(self):
        self.submit("filter[resolution]=monthly")
        self.assert_rejected("filter[resolution]=daily", 429, "job_limit_reached")


@skipIf(settings.ONPREM, "Report jobs are SaaS-only")
class WorkerTest(ReportJobTestCase):
    """Test running jobs."""

    def test_result_equals_synchronous_response(self):
        queries = (
            "",
            "limit=0",
            "limit=0&offset=0&group_by[project]=*",
            "group_by[project]=*&group_by[tag:app]=*",
            "filter[limit]=2&filter[offset]=1&group_by[project]=*",
            "limit=2&offset=1&filter[resolution]=daily",
            "filter[time_scope_units]=month&filter[time_scope_value]=-1&filter[resolution]=monthly&group_by[cluster]=*",
        )
        with override_settings(**RELAXED):
            for url in ASYNC_REPORTS:
                for query in queries:
                    with self.subTest(url=url, query=query):
                        expected = self.get(f"{url}?{query}")
                        self.assertEqual(expected.status_code, 200, expected.content)
                        job = self.submit(query, url)
                        self.assertEqual(self.run_job(job), "succeeded")
                        actual = self.get(f"{job['status_url']}result/")
                        self.assertEqual(actual["Content-Type"], "application/json")
                        self.assertEqual(json.loads(actual.content), json.loads(expected.content))
                        self.assertNotIn("async", json.dumps(actual.json()["links"]))

    @override_settings(**RELAXED)
    def test_every_report_runs_as_a_job(self):
        """All report routes support jobs and return the synchronous result."""
        params = {
            "OCPMigProfilesView": "filter[gpu_vendor]=nvidia&filter[gpu_model]=A100&filter[node]=node",
            "OCPReportVirtualMachinesView": "filter[time_scope_value]=-1",
        }
        views = {}
        for pattern in get_saas_only_urlpatterns() + get_shared_urlpatterns():
            view_class = getattr(pattern.callback, "view_class", None) or getattr(pattern.callback, "cls", None)
            if str(pattern.pattern).startswith("reports/") and issubclass(view_class or object, ReportView):
                views[f"{view_class.__module__}.{view_class.__qualname__}"] = (view_class, reverse(pattern.name))
        self.assertEqual(set(views), set(runner.REPORT_KEYS))

        for path, (view_class, url) in views.items():
            with self.subTest(view=path):
                query = params.get(view_class.__name__, "")
                expected = self.get(f"{url}?{query}")
                self.assertEqual(expected.status_code, 200, expected.content)
                job = self.submit(query, url)
                self.assertEqual(self.run_job(job), "succeeded")
                actual = self.get(f"{job['status_url']}result/")
                self.assertEqual(actual.json(), expected.json())

    @override_settings(**RELAXED)
    def test_restricted_cloud_user_gets_only_permitted_data(self):
        cases = (
            (AWS_COSTS, "group_by[account]=*", {"aws.account": {"read": ["9999999999999"]}}),
            (AWS_COSTS, "group_by[org_unit_id]=R_001", {"aws.organizational_unit": {"read": ["R_001"]}}),
        )
        for url, query, access in cases:
            with self.subTest(access=access):
                fetch = RbacPermissions(access)(lambda url: self.get(url))
                expected = fetch(f"{url}?{query}")
                self.assertEqual(expected.status_code, 200, expected.content)
                job = fetch(f"{url}?{query}&async=true").json()
                self.assertEqual(self.run_job(job), "succeeded")
                self.assertEqual(fetch(f"{job['status_url']}result/").json(), expected.json())

    def test_restricted_user_gets_only_permitted_data(self):
        access = {"openshift.cluster": {"read": ["OCP-on-AWS"]}}

        @RbacPermissions(access)
        def fetch(url):
            return self.get(url)

        query = "group_by[cluster]=*"
        expected = fetch(f"{COMPUTE}?{query}")
        self.assertNotEqual(expected.json()["data"], self.get(f"{COMPUTE}?{query}").json()["data"])
        job = fetch(f"{COMPUTE}?{query}&async=true").json()
        self.assertEqual(self.run_job(job), "succeeded")
        self.assertEqual(fetch(f"{job['status_url']}result/").json(), expected.json())
        self.assertEqual(self.get(job["status_url"]).status_code, 404)

    def assert_failed(self, job, code):
        response = self.get(job["status_url"])
        self.assertEqual((response.json()["status"], response.json()["error"]["code"]), ("failed", code))
        self.assertTrue(response.json()["error"]["message"])
        self.assertNotIn("Retry-After", response)
        result = self.get(f"{job['status_url']}result/")
        self.assertEqual((result.status_code, result.json()["errors"][0]["code"]), (409, "report_failed"))
        self.assertFalse(ReportJobResult.objects.filter(job_id=job["id"]).exists())

    def test_result_too_large(self):
        job = self.submit()
        self.assertEqual(self.run_job(job, max_bytes=10), "result_too_large")
        self.assert_failed(job, "result_too_large")

    def test_errors_and_time_limits(self):
        cases = (
            (ValueError("secret detail"), "report_error"),
            (SoftTimeLimitExceeded(), "execution_timeout"),
            (OperationalError("replica went away"), "report_error"),
        )
        for error, code in cases:
            with self.subTest(code=code), patch.object(runner, "render_report", side_effect=error):
                job = self.submit()
                self.assertEqual(self.run_job(job), code)
                self.assert_failed(job, code)
                self.assertNotIn("secret", self.get(job["status_url"]).content.decode())

    def test_time_limit_while_saving_the_result(self):
        job = self.submit()
        with patch("api.report.jobs.service.ReportJobResult.objects.using", side_effect=SoftTimeLimitExceeded()):
            self.assertEqual(self.run_job(job), "execution_timeout")
        self.assert_failed(job, "execution_timeout")

    def test_slow_queries_stop_at_the_run_time_limit(self):
        def two_slow_queries(job):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(0.6)")
                cursor.execute("SELECT pg_sleep(5)")

        job = self.submit()
        ReportJob.objects.filter(pk=job["id"]).update(max_run_seconds=1)
        started = time.monotonic()
        claimed = service.claim(job["id"])
        with patch.object(runner, "render_report", side_effect=two_slow_queries):
            sid = connection.savepoint()
            payload, code = runner._run_claimed(claimed, MAX_BYTES)
            connection.savepoint_rollback(sid)
        self.assertEqual((payload, code), (None, "execution_timeout"))
        self.assertLess(time.monotonic() - started, 2)

    def test_one_running_job_per_customer_and_next_job_starts(self):
        first, second = (self.submit(f"filter[limit]={n}&group_by[project]=*") for n in (1, 2))
        claimed = service.claim(first["id"])
        self.assertIsNone(service.claim(first["id"]))  # delivered twice
        self.assertIsNone(service.claim(second["id"]))
        self.publish.reset_mock()
        self.assertTrue(service.complete(claimed, b"{}"))
        with self.captureOnCommitCallbacks(execute=True):
            service.publish_ready()
        self.assertEqual(self.publish.call_args.kwargs["args"], [second["id"]])
        self.assertIsNotNone(service.claim(second["id"]))

    @override_settings(ASYNC_REPORT_MAX_RUNNING_TOTAL=1)
    def test_running_limit_for_all_customers(self):
        first, _ = service.submit(make_request(org_id="a"))
        second, _ = service.submit(make_request(org_id="b"))
        self.assertIsNotNone(service.claim(first.id))
        self.assertIsNone(service.claim(second.id))

    def test_lost_worker(self):
        job = self.submit()
        claimed = service.claim(job["id"])
        service.reconcile()
        self.assertEqual(self.get(job["status_url"]).json()["status"], "running")
        self.move(job, lost_at=-361)
        service.reconcile()
        self.assert_failed(job, "worker_lost")
        # The old attempt finishes late and must not replace the final state.
        self.assertFalse(service.complete(claimed, b"{}"))
        self.assertFalse(service.fail(claimed, "report_error"))
        self.assert_failed(job, "worker_lost")

    def test_queue_time_allows_three_full_length_jobs(self):
        jobs = [self.submit(f"filter[limit]={n}&group_by[project]=*") for n in (1, 2, 3)]
        self.move(jobs[2], created_at=-2 * 330)  # two earlier jobs that used all their time
        service.reconcile()
        self.assertEqual(self.get(jobs[2]["status_url"]).json()["status"], "queued")
        self.move(jobs[2], created_at=-300)
        self.assertIsNone(service.claim(jobs[2]["id"]))
        self.assert_failed(jobs[2], "queue_timeout")

    def test_flag_turned_off_keeps_existing_jobs(self):
        done, waiting = (self.submit(f"filter[limit]={n}&group_by[project]=*") for n in (1, 2))
        self.run_job(done)
        self.flag.return_value = False
        self.assertEqual(self.run_job(waiting), "succeeded")
        for job in (done, waiting):
            self.assertEqual(self.get(f"{job['status_url']}result/").status_code, 200)


@skipIf(settings.ONPREM, "Report jobs are SaaS-only")
class ResultTest(ReportJobTestCase):
    """Test status, download, expiry, and deletion."""

    def finished_job(self):
        job = self.submit()
        self.assertEqual(self.run_job(job), "succeeded")
        return self.get(job["status_url"]).json()

    def expiry(self, job):
        return ReportJob.objects.get(pk=job["id"]).expires_at

    def test_result_not_ready(self):
        job = self.submit()
        for method in (self.client.get, self.client.delete):
            response = method(f"{job['status_url']}result/", **self.headers)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["errors"][0]["code"], "result_not_ready")

    def test_first_download_shortens_expiry_once(self):
        job = self.finished_job()
        original = self.expiry(job)
        self.get(job["status_url"])
        head = self.client.head(job["result_url"], **self.headers)
        self.assertEqual(head.status_code, 200)
        self.assertEqual(self.expiry(job), original)

        first = self.get(job["result_url"])
        self.assertIn("no-store", first["Cache-Control"])
        shortened = self.expiry(job)
        self.assertAlmostEqual((shortened - service.db_now()).total_seconds(), 300, delta=10)
        second = self.get(job["result_url"])
        self.assertEqual(second.content, first.content)
        self.assertEqual(self.expiry(job), shortened)

        # The result is gone on time, although cleanup did not run.
        self.move(job, expires_at=-301)
        gone = self.get(job["result_url"])
        self.assertEqual((gone.status_code, gone.json()["errors"][0]["code"]), (410, "result_gone"))
        self.assertEqual(self.get(job["status_url"]).json()["status"], "expired")

    def test_late_first_download_does_not_extend_expiry(self):
        job = self.finished_job()
        expected = self.move(job, expires_at=-3480).expires_at
        self.assertEqual(self.get(job["result_url"]).status_code, 200)
        self.assertEqual(self.expiry(job), expected)

    def test_delete(self):
        job = self.finished_job()
        for _ in range(2):
            self.assertEqual(self.client.delete(job["result_url"], **self.headers).status_code, 204)
        self.assertEqual(self.get(job["result_url"]).status_code, 410)
        self.assertEqual(self.get(job["status_url"]).json()["status"], "consumed")
        self.assertFalse(ReportJobResult.objects.exists())

    def test_other_users_and_changed_permissions(self):
        job = self.finished_job()
        original = self.expiry(job)
        row = ReportJob.objects.get(pk=job["id"])
        for changes in ({"username": "other"}, {"org_id": "other"}, {"access_hash": "changed"}):
            with self.subTest(changes=changes):
                ReportJob.objects.filter(pk=row.pk).update(**changes)
                self.assertEqual(self.get(job["status_url"]).status_code, 404)
                self.assertEqual(self.get(job["result_url"]).status_code, 404)
                delete_status = self.client.delete(job["result_url"], **self.headers).status_code
                self.assertEqual(delete_status, 204 if "access_hash" in changes else 404)
                row.save()
        self.assertEqual(self.expiry(job), original)
        self.assertEqual(self.get(reverse("report-job", args=[uuid4()])).status_code, 404)

    def test_csv_is_not_available(self):
        job = self.finished_job()
        self.assertEqual(self.get(job["result_url"], HTTP_ACCEPT="text/csv").status_code, 406)

    def test_cleanup(self):
        job = self.finished_job()
        service.reconcile()
        self.assertTrue(ReportJobResult.objects.exists())
        self.move(job, expires_at=-3601)
        service.reconcile()
        self.assertFalse(ReportJobResult.objects.exists())
        self.assertEqual(self.get(job["status_url"]).json()["status"], "expired")
        self.move(job, purge_at=-86401)
        service.reconcile()
        self.assertEqual(self.get(job["status_url"]).status_code, 404)

    def test_access_hash(self):
        first = service.hash_access(False, {"a": {"read": ["1", "2"]}, "b": {"read": []}})
        self.assertEqual(first, service.hash_access(False, {"b": {"read": []}, "a": {"read": ["2", "1"]}}))
        self.assertNotEqual(first, service.hash_access(False, {"a": {"read": ["1"]}, "b": {"read": []}}))
        self.assertNotEqual(service.hash_access(True, {}), service.hash_access(False, {}))


class FeatureFlagTest(IamTestCase):
    """Test where report jobs are available."""

    @patch("masu.processor.UNLEASH_CLIENT.is_enabled", return_value=True)
    def test_flag_has_no_effect_on_prem(self, _):
        with override_settings(ONPREM=False):
            self.assertTrue(is_async_report_jobs_enabled(self.schema_name))
        with override_settings(ONPREM=True):
            self.assertFalse(is_async_report_jobs_enabled(self.schema_name))

    @skipIf(not settings.ONPREM, "On-prem behavior")
    def test_on_prem_rejects_the_parameter(self):
        response = APIClient().get(f"{COMPUTE}?async=true", **self.headers)
        self.assertEqual(response.status_code, 400)


class ConcurrencyTest(SimpleTestCase):
    """Test races with separate database connections. The rows are committed, so each test removes them."""

    databases = {"default"}
    ORG = "race-test"

    def setUp(self):
        super().setUp()
        self.addCleanup(lambda: ReportJob.objects.filter(org_id__startswith=self.ORG).delete())
        publish = patch("api.report.jobs.service._publish")
        publish.start()
        self.addCleanup(publish.stop)

    @staticmethod
    def in_parallel(function, arguments):
        def call(argument):
            try:
                return function(argument)
            except service.SubmissionRejected as rejected:
                return rejected.code
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=len(arguments)) as pool:
            return list(pool.map(call, arguments))

    def test_same_request_creates_one_job(self):
        request = make_request(org_id=self.ORG)
        results = self.in_parallel(lambda _: service.submit(request)[0].id, range(8))
        self.assertEqual(len(set(results)), 1)

    def test_limits_hold(self):
        requests = [make_request(org_id=self.ORG, query=f"limit={n}") for n in range(8)]
        results = self.in_parallel(lambda request: service.submit(request)[0].id, requests)
        self.assertEqual(results.count("job_limit_reached"), 5)
        self.assertEqual(sum(isinstance(result, UUID) for result in results), 3)

    def test_one_worker_claims_a_job(self):
        job, _ = service.submit(make_request(org_id=self.ORG))
        claims = self.in_parallel(lambda _: service.claim(job.id), range(8))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_one_running_job_per_customer(self):
        jobs = [service.submit(make_request(org_id=self.ORG, query=f"limit={n}"))[0] for n in range(3)]
        claims = self.in_parallel(lambda job: service.claim(job.id), jobs)
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_parallel_first_downloads_and_delete(self):
        job, _ = service.submit(make_request(org_id=self.ORG))
        service.complete(service.claim(job.id), b"{}")
        results = self.in_parallel(lambda _: service.read_result(job.id), range(4))
        self.assertEqual(len({row.expires_at for row, _ in results}), 1)
        self.in_parallel(lambda _: service.delete_result(job.id), range(4))
        with self.assertRaises(service.ResultUnavailable):
            service.read_result(job.id)
