#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test the Report views."""
import datetime
import random
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import quote_plus
from urllib.parse import urlencode

from dateutil import relativedelta
from django.db.models import Case
from django.db.models import Count
from django.db.models import DecimalField
from django.db.models import Sum
from django.db.models import Value
from django.db.models import When
from django.http import HttpRequest
from django.http import QueryDict
from django.urls import reverse
from django_tenants.utils import tenant_context
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIClient

from api.iam.test.iam_test_case import IamTestCase
from api.iam.test.iam_test_case import RbacPermissions
from api.metrics.constants import METRIC_CHOICES
from api.models import User
from api.provider.models import Provider
from api.query_handler import TruncDayString
from api.report.ocp.provider_map import OCPProviderMap
from api.report.ocp.query_handler import OCPReportQueryHandler
from api.report.ocp.serializers import CostBreakdownFlatItemSerializer
from api.report.ocp.serializers import CostBreakdownTreeNodeSerializer
from api.report.ocp.view import OCPCostBreakdownView
from api.report.ocp.view import OCPCpuView
from api.report.ocp.view import OCPMemoryView
from api.report.test.util.constants import OCP_NAMESPACES
from api.tags.ocp.queries import OCPTagQueryHandler
from api.tags.ocp.view import OCPTagView
from api.utils import DateHelper
from masu.test import MasuTestCase
from reporting.models import OCPUsageLineItemDailySummary
from reporting.provider.ocp.models import OCPCostUIBreakDownP


def date_to_string(dt):
    return dt.strftime("%Y-%m-%d")


def string_to_date(dt):
    return datetime.datetime.strptime(dt, "%Y-%m-%d").date()


def get_distributed_cost(dikt):
    "given a dictionary with a nested vlaues return distributed cost"
    return dikt.get("values", [{}])[0].get("cost", {}).get("distributed", {}).get("value")


class OCPReportViewTest(IamTestCase):
    """Tests the report view."""

    @classmethod
    def setUpClass(cls):
        """Set up the test class."""
        super().setUpClass()
        cls.dh = DateHelper()
        cls.ten_days_ago = cls.dh.n_days_ago(cls.dh.now, 9)
        cls.provider_map = OCPProviderMap(Provider.PROVIDER_OCP, "costs", cls.schema_name)
        cls.cost_term = (
            cls.provider_map.cloud_infrastructure_cost
            + cls.provider_map.markup_cost
            + cls.provider_map.cost_model_cost
        )
        cls.cost_term_by_project = (
            cls.provider_map.cloud_infrastructure_cost
            + cls.provider_map.markup_cost
            + cls.provider_map.cost_model_cost
        )

        cls.distributed_cost_term_by_project = (
            cls.provider_map.cloud_infrastructure_cost
            + cls.provider_map.markup_cost
            + cls.provider_map.cost_model_cost
            + cls.provider_map.distributed_platform_cost
            + cls.provider_map.distributed_unattributed_network_cost
            + cls.provider_map.distributed_unattributed_storage_cost
            + cls.provider_map.distributed_worker_cost
        )

    def setUp(self):
        """Set up the customer view tests."""
        super().setUp()

        self.report_ocp_cpu = {
            "group_by": {"project": ["*"]},
            "filter": {"resolution": "monthly", "time_scope_value": "-1", "time_scope_units": "month"},
            "data": [
                {
                    "date": "2018-10",
                    "projects": [
                        {
                            "project": "default",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "default",
                                    "limit": "null",
                                    "usage": 0.119385,
                                    "request": 9.506666,
                                }
                            ],
                        },
                        {
                            "project": "metering",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "metering",
                                    "limit": "null",
                                    "usage": 4.464511,
                                    "request": 53.985832,
                                }
                            ],
                        },
                        {
                            "project": "monitoring",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "monitoring",
                                    "limit": "null",
                                    "usage": 7.861343,
                                    "request": 17.920067,
                                }
                            ],
                        },
                        {
                            "project": "openshift-web-console",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "openshift-web-console",
                                    "limit": "null",
                                    "usage": 0.862687,
                                    "request": 4.753333,
                                }
                            ],
                        },
                    ],
                }
            ],
            "total": {"pod_usage_cpu_core_hours": 13.307928, "pod_request_cpu_core_hours": 86.165898},
        }
        self.report_ocp_mem = {
            "group_by": {"project": ["*"]},
            "filter": {"resolution": "monthly", "time_scope_value": "-1", "time_scope_units": "month"},
            "data": [
                {
                    "date": "2018-10",
                    "projects": [
                        {
                            "project": "default",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "default",
                                    "memory_usage_gigabytes": 0.162249,
                                    "memory_requests_gigabytes": 1.063302,
                                }
                            ],
                        },
                        {
                            "project": "metering",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "metering",
                                    "memory_usage_gigabytes": 5.899788,
                                    "memory_requests_gigabytes": 7.007081,
                                }
                            ],
                        },
                        {
                            "project": "monitoring",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "monitoring",
                                    "memory_usage_gigabytes": 3.178287,
                                    "memory_requests_gigabytes": 4.153526,
                                }
                            ],
                        },
                        {
                            "project": "openshift-web-console",
                            "values": [
                                {
                                    "date": "2018-10",
                                    "project": "openshift-web-console",
                                    "memory_usage_gigabytes": 0.068988,
                                    "memory_requests_gigabytes": 0.207677,
                                }
                            ],
                        },
                    ],
                }
            ],
            "total": {"pod_usage_memory_gigabytes": 9.309312, "pod_request_memory_gigabytes": 12.431585},
        }

    @patch("api.report.ocp.query_handler.OCPReportQueryHandler")
    def test_ocpcpuview_success(self, mock_handler):
        """Test OCP cpu view report."""
        mock_handler.return_value.execute_query.return_value = self.report_ocp_cpu
        params = {
            "group_by[node]": "*",
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
        }
        user = User.objects.get(username=self.user_data["username"])

        django_request = HttpRequest()
        if not django_request.META.get("HTTP_HOST"):
            django_request.META["HTTP_HOST"] = "testhost"

        qd = QueryDict(mutable=True)
        qd.update(params)
        django_request.GET = qd
        request = Request(django_request)
        request.user = user

        response = OCPCpuView().get(request)
        self.assertIsInstance(response, Response)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @patch("api.report.ocp.query_handler.OCPReportQueryHandler")
    def test_ocpmemview_success(self, mock_handler):
        """Test OCP memory view report."""
        mock_handler.return_value.execute_query.return_value = self.report_ocp_mem
        params = {
            "group_by[node]": "*",
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
        }
        user = User.objects.get(username=self.user_data["username"])

        django_request = HttpRequest()
        if not django_request.META.get("HTTP_HOST"):
            django_request.META["HTTP_HOST"] = "testhost"

        qd = QueryDict(mutable=True)
        qd.update(params)
        django_request.GET = qd
        request = Request(django_request)
        request.user = user

        response = OCPMemoryView().get(request)
        self.assertIsInstance(response, Response)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_ocp_cpu(self):
        """Test that OCP CPU endpoint works."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        response = client.get(url, **self.headers)

        expected_end_date = self.dh.today.date().strftime("%Y-%m-%d")
        expected_start_date = self.ten_days_ago.strftime("%Y-%m-%d")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        dates = sorted(item.get("date") for item in data.get("data"))
        self.assertEqual(dates[0], expected_start_date)
        self.assertEqual(dates[-1], expected_end_date)

        for item in data.get("data"):
            if item.get("values"):
                values = item.get("values")[0]
                self.assertTrue("limit" in values)
                self.assertTrue("usage" in values)
                self.assertTrue("request" in values)

    def test_costs_api_has_units(self):
        """Test that the costs API returns units."""
        url = reverse("reports-openshift-costs")
        client = APIClient()
        response = client.get(url, **self.headers)
        response_json = response.json()

        total = response_json.get("meta", {}).get("total", {})
        data = response_json.get("data", {})
        self.assertTrue("cost" in total)
        self.assertEqual(total.get("cost", {}).get("total", {}).get("units"), "USD")

        for item in data:
            if item.get("values"):
                values = item.get("values")[0]
                self.assertTrue("cost" in values)
                self.assertEqual(values.get("cost", {}).get("total").get("units"), "USD")

    def test_cpu_api_has_units(self):
        """Test that the CPU API returns units."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        response = client.get(url, **self.headers)
        response_json = response.json()

        total = response_json.get("meta", {}).get("total", {})
        data = response_json.get("data", {})
        self.assertTrue("usage" in total)
        self.assertEqual(total.get("usage", {}).get("units"), "Core-Hours")

        for item in data:
            if item.get("values"):
                values = item.get("values")[0]
                self.assertTrue("usage" in values)
                self.assertEqual(values.get("usage", {}).get("units"), "Core-Hours")

    def test_memory_api_has_units(self):
        """Test that the memory API returns units."""
        url = reverse("reports-openshift-memory")
        client = APIClient()
        response = client.get(url, **self.headers)
        response_json = response.json()

        total = response_json.get("meta", {}).get("total", {})
        data = response_json.get("data", {})
        self.assertTrue("usage" in total)
        self.assertEqual(total.get("usage", {}).get("units"), "GiB-Hours")

        for item in data:
            if item.get("values"):
                values = item.get("values")[0]
                self.assertTrue("usage" in values)
                self.assertEqual(values.get("usage", {}).get("units"), "GiB-Hours")

    def test_execute_query_ocp_cpu_last_thirty_days(self):
        """Test that OCP CPU endpoint works."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"filter[time_scope_value]": "-30", "filter[time_scope_units]": "day", "filter[resolution]": "daily"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)

        expected_end_date = self.dh.today
        expected_start_date = self.dh.n_days_ago(expected_end_date, 29)
        expected_end_date = str(expected_end_date.date())
        expected_start_date = str(expected_start_date.date())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        dates = sorted(item.get("date") for item in data.get("data"))
        self.assertEqual(dates[0], expected_start_date)
        self.assertEqual(dates[-1], expected_end_date)

        for item in data.get("data"):
            if item.get("values"):
                values = item.get("values")[0]
                self.assertTrue("limit" in values)
                self.assertTrue("usage" in values)
                self.assertTrue("request" in values)

    def test_execute_query_ocp_cpu_this_month(self):
        """Test that data is returned for the full month."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)

        expected_date = self.dh.today.strftime("%Y-%m")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        dates = sorted(item.get("date") for item in data.get("data"))
        self.assertEqual(dates[0], expected_date)

        values = data.get("data")[0].get("values")[0]
        self.assertTrue("limit" in values)
        self.assertTrue("usage" in values)
        self.assertTrue("request" in values)

    def test_execute_query_ocp_cpu_this_month_daily(self):
        """Test that data is returned for the full month."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"filter[resolution]": "daily", "filter[time_scope_value]": "-1", "filter[time_scope_units]": "month"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)

        expected_start_date = self.dh.this_month_start.strftime("%Y-%m-%d")
        expected_end_date = self.dh.today.strftime("%Y-%m-%d")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        dates = sorted(item.get("date") for item in data.get("data"))
        self.assertEqual(dates[0], expected_start_date)
        self.assertEqual(dates[-1], expected_end_date)

        for item in data.get("data"):
            if item.get("values"):
                values = item.get("values")[0]
                self.assertTrue("limit" in values)
                self.assertTrue("usage" in values)
                self.assertTrue("request" in values)

    def test_execute_query_ocp_cpu_last_month(self):
        """Test that data is returned for the last month."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-2",
            "filter[time_scope_units]": "month",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)

        expected_date = self.dh.last_month_start.strftime("%Y-%m")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        dates = sorted(item.get("date") for item in data.get("data"))
        self.assertEqual(dates[0], expected_date)

        values = data.get("data")[0].get("values")[0]
        self.assertTrue("limit" in values)
        self.assertTrue("usage" in values)
        self.assertTrue("request" in values)

    def test_execute_query_ocp_cpu_last_month_daily(self):
        """Test that data is returned for the full month."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"filter[resolution]": "daily", "filter[time_scope_value]": "-2", "filter[time_scope_units]": "month"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)

        expected_start_date = self.dh.last_month_start.strftime("%Y-%m-%d")
        expected_end_date = self.dh.last_month_end.strftime("%Y-%m-%d")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        dates = sorted(item.get("date") for item in data.get("data"))
        self.assertEqual(dates[0], expected_start_date)
        self.assertEqual(dates[-1], expected_end_date)

        for item in data.get("data"):
            if item.get("values"):
                values = item.get("values")[0]
                self.assertTrue("limit" in values)
                self.assertTrue("usage" in values)
                self.assertTrue("request" in values)

    def test_execute_query_ocp_memory_group_by_limit(self):
        """Test that OCP Mem endpoint works with limits."""
        url = reverse("reports-openshift-memory")
        client = APIClient()
        params = {
            "group_by[node]": "*",
            "filter[limit]": "1",
            "filter[time_scope_value]": "-10",
            "filter[time_scope_units]": "day",
            "filter[resolution]": "daily",
        }
        url = f"{url}?{urlencode(params, quote_via=quote_plus)}"
        response = client.get(url, **self.headers)
        data = response.data

        with tenant_context(self.tenant):
            totals = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .values(*["usage_start"])
                .annotate(usage=Sum("pod_usage_memory_gigabyte_hours"))
            )
            num_nodes = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .exclude(data_source="GPU")
                .aggregate(Count("node", distinct=True))
                .get("node__count")
            )

        totals = {total.get("usage_start").strftime("%Y-%m-%d"): total.get("usage") for total in totals}

        self.assertIn("nodes", data.get("data")[0])

        # assert the others count is correct
        meta = data.get("meta")
        if "'No-node'" in str(data):
            num_nodes += 1
        self.assertEqual(meta.get("others"), num_nodes - 1)

        # Check if limit returns the correct number of results, and
        # that the totals add up properly
        for item in data.get("data"):
            if item.get("nodes"):
                date = item.get("date")
                nodes = item.get("nodes")
                node_total_usage = 0
                for node in nodes:
                    if node.get("values")[0].get("usage", {}):
                        node_value = node.get("values")[0].get("usage", {}).get("value", 0)
                        node_total_usage += node_value
                self.assertEqual(node_total_usage, totals.get(date))

    def test_execute_query_ocp_memory_group_by_limit_large(self):
        """Test that OCP Mem endpoint works with limits."""
        url = reverse("reports-openshift-memory")
        client = APIClient()
        params = {
            "group_by[node]": "*",
            "filter[limit]": "1000",
            "filter[time_scope_value]": "-10",
            "filter[time_scope_units]": "day",
            "filter[resolution]": "daily",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        data = response.data

        # assert the others count is correct
        meta = data.get("meta")
        self.assertEqual(meta.get("others"), 0)

    def test_execute_query_ocp_costs_group_by_cluster(self):
        """Test that the costs endpoint is reachable."""
        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {"group_by[cluster]": "*"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_ocp_costs_group_by_node(self):
        """Test that the costs endpoint is reachable."""
        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {"group_by[node]": "*"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_ocp_costs_group_by_project(self):
        """Test that the costs endpoint is reachable."""
        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {
            "group_by[project]": "*",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
            "filter[resolution]": "monthly",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Using .data instead of .json() retains the Decimal types for
        # direct value and type comparisons
        data = response.data

        with tenant_context(self.tenant):
            cost = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.dh.this_month_start.date())
                .annotate(**{"infra_exchange_rate": Value(Decimal(1.0)), "exchange_rate": Value(Decimal(1.0))})
                .aggregate(total=self.cost_term_by_project)
                .get("total")
            )
            expected_total = cost if cost is not None else 0
        total = data.get("meta", {}).get("total", {}).get("cost", {}).get("total", {}).get("value", 0)
        self.assertNotEqual(total, Decimal(0))
        self.assertAlmostEqual(total, expected_total, 6)

    def test_execute_query_ocp_costs_group_by_project__distributed_costs(self):
        """Test that the costs endpoint is reachable and returns distributed costs."""
        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {
            "group_by[project]": "*",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
            "filter[resolution]": "monthly",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Using .data instead of .json() retains the Decimal types for
        # direct value and type comparisons
        data = response.data

        with tenant_context(self.tenant):
            cost = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.dh.this_month_start.date())
                .annotate(**{"infra_exchange_rate": Value(Decimal(1.0)), "exchange_rate": Value(Decimal(1.0))})
                .aggregate(total=self.distributed_cost_term_by_project)
                .get("total")
            )
            expected_total = cost if cost is not None else 0
        meta_total_cost = data.get("meta", {}).get("total", {}).get("cost", {})
        total = meta_total_cost.get("total", {}).get("value", 0)
        distributed_cost = data.get("meta", {}).get("total", {}).get("cost", {}).get("distributed", {}).get("value", 0)
        expected_dist_cost_keys = {
            "platform_distributed",
            "worker_unallocated_distributed",
            "network_unattributed_distributed",
            "storage_unattributed_distributed",
        }
        self.assertTrue(
            expected_dist_cost_keys.issubset(meta_total_cost),
            f"Missing {expected_dist_cost_keys.difference(meta_total_cost)}",
        )
        self.assertNotEqual(total, Decimal(0))
        self.assertNotEqual(distributed_cost, Decimal(0))
        self.assertAlmostEqual(distributed_cost, expected_total, 6)

    def test_virtual_machines_distributed_costs(self):
        """Test that the virtual machines endpoint returns distributed costs."""
        url = reverse("reports-openshift-virtual-machines")
        client = APIClient()
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.data

        meta_total_cost = data.get("meta", {}).get("total", {}).get("cost", {})
        expected_dist_cost_keys = {
            "platform_distributed",
            "worker_unallocated_distributed",
            "network_unattributed_distributed",
            "storage_unattributed_distributed",
        }
        self.assertTrue(
            expected_dist_cost_keys.issubset(meta_total_cost),
            f"Missing {expected_dist_cost_keys.difference(meta_total_cost)}",
        )

    def test_execute_query_ocp_costs_with_delta(self):
        """Test that deltas work for costs."""
        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {
            "delta": "cost",
            "filter[resolution]": "daily",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        this_month_start = self.dh.this_month_start
        last_month_start = self.dh.last_month_start

        date_delta = relativedelta.relativedelta(months=1)
        last_month_end = self.dh.this_month_end - date_delta

        with tenant_context(self.tenant):
            current_total = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=this_month_start.date())
                .annotate(**{"infra_exchange_rate": Value(Decimal(1.0)), "exchange_rate": Value(Decimal(1.0))})
                .aggregate(total=self.cost_term)
                .get("total")
            )
            current_total = current_total if current_total is not None else 0

            current_totals = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=this_month_start.date())
                .annotate(
                    **{
                        "date": TruncDayString("usage_start"),
                        "infra_exchange_rate": Value(Decimal(1.0)),
                        "exchange_rate": Value(Decimal(1.0)),
                    }
                )
                .values(*["date"])
                .annotate(total=self.cost_term)
            )

            prev_totals = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=last_month_start.date())
                .filter(usage_start__lte=last_month_end.date())
                .annotate(
                    **{
                        "date": TruncDayString("usage_start"),
                        "infra_exchange_rate": Value(Decimal(1.0)),
                        "exchange_rate": Value(Decimal(1.0)),
                    }
                )
                .values(*["date"])
                .annotate(total=self.cost_term)
            )

        current_totals = {total.get("date"): total.get("total") for total in current_totals}
        prev_totals = {
            date_to_string(string_to_date(total.get("date")) + date_delta): total.get("total")
            for total in prev_totals
            if date_to_string(string_to_date(total.get("date")) + date_delta) in current_totals
        }

        prev_total = sum(prev_totals.values())
        prev_total = prev_total if prev_total is not None else 0

        expected_delta = current_total - prev_total
        delta = data.get("meta", {}).get("delta", {}).get("value")
        self.assertNotEqual(delta, Decimal(0))
        self.assertAlmostEqual(delta, expected_delta, 6)
        for item in data.get("data"):
            date = item.get("date")
            expected_delta = current_totals.get(date, 0) - prev_totals.get(date, 0)
            values = item.get("values", [])
            delta_value = 0
            if values:
                delta_value = values[0].get("delta_value")
            self.assertAlmostEqual(delta_value, expected_delta, 1)

    def test_execute_query_ocp_costs_with_delta_distributed_cost(self):
        """Test that deltas work for costs."""
        url = reverse("reports-openshift-costs")
        project_name = OCP_NAMESPACES[4]
        params = {
            "delta": "distributed_cost",
            "group_by[project]": project_name,
            "filter[resolution]": "daily",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        this_month_start = self.dh.this_month_start
        last_month_start = self.dh.last_month_start

        date_delta = relativedelta.relativedelta(months=1)
        last_month_end = self.dh.this_month_end - date_delta

        self.cost_term = (
            self.provider_map.cloud_infrastructure_cost
            + self.provider_map.markup_cost
            + self.provider_map.cost_model_cost
            + self.provider_map.distributed_platform_cost
            + self.provider_map.distributed_worker_cost
            + self.provider_map.distributed_unattributed_network_cost
            + self.provider_map.distributed_unattributed_storage_cost
        )

        with tenant_context(self.tenant):
            current_total = (
                OCPUsageLineItemDailySummary.objects.filter(
                    usage_start__gte=this_month_start.date(), namespace=project_name
                )
                .annotate(**{"infra_exchange_rate": Value(Decimal(1.0)), "exchange_rate": Value(Decimal(1.0))})
                .aggregate(total=self.cost_term)
                .get("total")
            )
            current_total = current_total if current_total is not None else 0

            current_totals = (
                OCPUsageLineItemDailySummary.objects.filter(
                    usage_start__gte=this_month_start.date(), namespace=project_name
                )
                .annotate(
                    **{
                        "date": TruncDayString("usage_start"),
                        "infra_exchange_rate": Value(Decimal(1.0)),
                        "exchange_rate": Value(Decimal(1.0)),
                    }
                )
                .values(*["date"])
                .annotate(total=self.cost_term)
            )

            prev_totals = (
                OCPUsageLineItemDailySummary.objects.filter(
                    usage_start__gte=last_month_start.date(), namespace=project_name
                )
                .filter(usage_start__lte=last_month_end.date())
                .annotate(
                    **{
                        "date": TruncDayString("usage_start"),
                        "infra_exchange_rate": Value(Decimal(1.0)),
                        "exchange_rate": Value(Decimal(1.0)),
                    }
                )
                .values(*["date"])
                .annotate(total=self.cost_term)
            )

        current_totals = {total.get("date"): total.get("total") for total in current_totals}
        prev_totals = {
            date_to_string(string_to_date(total.get("date")) + date_delta): total.get("total")
            for total in prev_totals
            if date_to_string(string_to_date(total.get("date")) + date_delta) in current_totals
        }

        prev_total = sum(prev_totals.values())
        prev_total = prev_total if prev_total is not None else 0
        expected_delta = current_total - prev_total
        delta = data.get("meta", {}).get("delta", {}).get("value")
        self.assertNotEqual(delta, Decimal(0))
        self.assertAlmostEqual(delta, expected_delta, 6)
        tested = False
        for item in data.get("data"):
            date = item.get("date")
            expected_delta = current_totals.get(date, 0) - prev_totals.get(date, 0)
            if projects := item.get("projects"):
                values = projects[0].get("values", [])
                delta_value = values[0].get("delta_value")
                self.assertAlmostEqual(delta_value, expected_delta, 1)
                tested = True
        self.assertTrue(tested)

    def test_execute_query_ocp_costs_with_invalid_delta(self):
        """Test that bad deltas don't work for costs."""
        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {"delta": "usage"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        params = {"delta": "request"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_execute_query_ocp_cpu_with_delta_cost(self):
        """Test that cost deltas work for CPU."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"delta": "cost"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_ocp_cpu_with_delta_usage(self):
        """Test that usage deltas work for CPU."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"delta": "usage"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_ocp_cpu_with_delta_request(self):
        """Test that request deltas work for CPU."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"delta": "request"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_ocp_memory_with_delta(self):
        """Test that deltas work for CPU."""
        url = reverse("reports-openshift-memory")
        client = APIClient()
        params = {"delta": "request"}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_ocp_cpu_with_delta_usage__capacity(self):
        """Test that usage v capacity deltas work."""
        delta = "usage__capacity"
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"delta": delta}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        delta_one, delta_two = delta.split("__")
        data = response.data
        data = [entry for entry in data.get("data", []) if entry.get("values")]
        self.assertNotEqual(len(data), 0)
        for entry in data:
            values = entry.get("values")[0]
            delta_percent = (
                (values.get(delta_one, {}).get("value") / values.get(delta_two, {}).get("value") * 100)  # noqa: W504
                if values.get(delta_two, {}).get("value")
                else 0
            )
            self.assertEqual(values.get("delta_percent"), delta_percent)

    def test_execute_query_ocp_cpu_with_delta_usage__request(self):
        """Test that usage v request deltas work."""
        delta = "usage__request"
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"delta": delta}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        delta_one, delta_two = delta.split("__")
        data = response.data
        data = [entry for entry in data.get("data", []) if entry.get("values")]
        self.assertNotEqual(len(data), 0)
        for entry in data:
            values = entry.get("values")[0]
            delta_percent = (
                (values.get(delta_one, {}).get("value") / values.get(delta_two, {}).get("value") * 100)  # noqa: W504
                if values.get(delta_two, {}).get("value")
                else 0
            )
            self.assertEqual(values.get("delta_percent"), delta_percent)

    def test_execute_query_ocp_cpu_with_delta_request__capacity(self):
        """Test that request v capacity deltas work."""
        delta = "request__capacity"
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"delta": delta}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        delta_one, delta_two = delta.split("__")
        data = response.json()
        data = [entry for entry in data.get("data", []) if entry.get("values")]
        self.assertNotEqual(len(data), 0)
        for entry in data:
            values = entry.get("values")[0]
            delta_percent = (
                (values.get(delta_one, {}).get("value") / values.get(delta_two, {}).get("value") * 100)  # noqa: W504
                if values.get(delta_two)
                else 0
            )
            self.assertAlmostEqual(values.get("delta_percent"), delta_percent)

    def test_execute_query_group_by_project(self):
        """Test that grouping by project filters data."""
        with tenant_context(self.tenant):
            # Force Django to do GROUP BY to get nodes
            projects = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .values(*["namespace"])
                .annotate(project_count=Count("namespace"))
                .all()
            )
            # The project filter is a substring match. Pick the longest fixture
            # name so it cannot also match a different project such as koku-prod.
            project_of_interest = max((project["namespace"] for project in projects if project["namespace"]), key=len)

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"group_by[project]": project_of_interest}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        for entry in data.get("data", []):
            for project in entry.get("projects", []):
                self.assertEqual(project.get("project"), project_of_interest)

    def test_execute_query_group_by_project_duplicate_projects(self):
        """Test that same-named projects across clusters are accounted for."""
        data_config = {"namespaces": ["project_one", "project_two"]}
        project_of_interest = data_config["namespaces"][0]

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"group_by[project]": project_of_interest}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        for entry in data.get("data", []):
            for project in entry.get("projects", []):
                self.assertEqual(project.get("project"), project_of_interest)
                values = project.get("values", [])
                self.assertEqual(len(values), 1)

    def test_execute_query_filter_by_project_duplicate_projects(self):
        """Test that same-named projects across clusters are accounted for."""
        data_config = {"namespaces": ["project_one", "project_two"]}
        project_of_interest = data_config["namespaces"][0]

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"filter[project]": project_of_interest}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertNotEqual(data.get("data", []), [])
        for entry in data.get("data", []):
            values = entry.get("values", [])
            if values:
                self.assertEqual(len(values), 1)

    def test_execute_query_group_by_cluster(self):
        """Test that grouping by cluster filters data."""
        with tenant_context(self.tenant):
            # Force Django to do GROUP BY to get nodes
            clusters = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .values(*["cluster_id"])
                .annotate(cluster_count=Count("cluster_id"))
                .all()
            )
            cluster_of_interest = clusters[0].get("cluster_id")

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"group_by[cluster]": cluster_of_interest}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        for entry in data.get("data", []):
            for cluster in entry.get("clusters", []):
                self.assertEqual(cluster.get("cluster"), cluster_of_interest)

    def test_execute_query_group_by_pod_fails(self):
        """Test that grouping by pod filters data."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"group_by[pod]": "*"}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_execute_query_group_by_node(self):
        """Test that grouping by node filters data."""
        with tenant_context(self.tenant):
            # Force Django to do GROUP BY to get nodes
            nodes = (
                OCPUsageLineItemDailySummary.objects.values(*["node"])
                .filter(usage_start__gte=self.ten_days_ago.date())
                .values(*["node"])
                .annotate(node_count=Count("node"))
                .all()
            )
            node_of_interest = nodes[0].get("node")

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"group_by[node]": node_of_interest}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        for entry in data.get("data", []):
            for node in entry.get("nodes", []):
                self.assertIn(node.get("node"), node_of_interest)

    def test_execute_query_group_by_node_duplicate_projects(self):
        """Test that same-named nodes across clusters are accounted for."""
        data_config = {"nodes": ["node_one", "node_two"]}
        node_of_interest = data_config["nodes"][0]

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"group_by[node]": node_of_interest}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        for entry in data.get("data", []):
            for node in entry.get("nodes", []):
                self.assertEqual(node.get("node"), node_of_interest)
                values = node.get("values", [])
                self.assertEqual(len(values), 1)

    def test_execute_query_filter_by_node_duplicate_projects(self):
        """Test that same-named nodes across clusters are accounted for."""
        with tenant_context(self.tenant):
            nodes = OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date()).values_list(
                "node"
            )
            node_of_interest = nodes[0][0]

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"filter[node]": node_of_interest}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        self.assertNotEqual(data.get("data"), [])
        for entry in data.get("data", []):
            values = entry.get("values", [])
            if values:
                self.assertEqual(len(values), 1)

    def test_execute_query_with_tag_filter(self):
        """Test that data is filtered by tag key."""
        url = "?filter[type]=pod&filter[time_scope_value]=-10&filter[enabled]=true"
        query_params = self.mocked_query_params(url, OCPTagView)
        handler = OCPTagQueryHandler(query_params)
        tag_keys = handler.get_tag_keys()
        tag_keys.sort(reverse=True)
        filter_key = tag_keys[0]

        self.cost_term = (
            self.provider_map.cloud_infrastructure_cost
            + self.provider_map.markup_cost
            + self.provider_map.cost_model_cpu_cost
        )

        with tenant_context(self.tenant):
            labels = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .filter(pod_labels__has_key=filter_key)
                .values(*["pod_labels"])
                .all()
            )
            label_of_interest = labels[0]
            filter_value = label_of_interest.get("pod_labels", {}).get(filter_key)

            totals = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .filter(**{f"pod_labels__{filter_key}": filter_value})
                .annotate(**{"infra_exchange_rate": Value(Decimal(1.0)), "exchange_rate": Value(Decimal(1.0))})
                .aggregate(
                    **{
                        "usage": Sum("pod_usage_cpu_core_hours"),
                        "request": Sum("pod_request_cpu_core_hours"),
                        "limit": Sum("pod_limit_cpu_core_hours"),
                        "cost": self.cost_term,
                    }
                )
            )

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {f"filter[tag:{filter_key}]": filter_value, "filter[time_scope_value]": -10}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.data
        data_totals = data.get("meta", {}).get("total", {})
        for key in totals:
            expected = totals[key]
            if key == "cost":
                result = data_totals.get(key, {}).get("total", {}).get("value")
            else:
                result = data_totals.get(key, {}).get("value")
            self.assertEqual(result, expected)

    def test_execute_costs_query_with_tag_filter(self):
        """Test that data is filtered by tag key."""
        url = "?filter[type]=pod&filter[time_scope_value]=-10&filter[enabled]=true"
        query_params = self.mocked_query_params(url, OCPTagView)
        handler = OCPTagQueryHandler(query_params)
        tag_keys = handler.get_tag_keys()
        tag_keys.sort(reverse=True)
        filter_key = tag_keys[0]
        with tenant_context(self.tenant):
            labels = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .filter(pod_labels__has_key=filter_key)
                .values(*["all_labels"])
                .all()
            )
            label_of_interest = labels[1]
            filter_value = label_of_interest.get("all_labels", {}).get(filter_key)
            tag_filter = {f"all_labels__{filter_key}": filter_value, "usage_start__gte": self.ten_days_ago.date()}
            totals = (
                OCPUsageLineItemDailySummary.objects.filter(**tag_filter)
                .annotate(**{"infra_exchange_rate": Value(Decimal(1.0)), "exchange_rate": Value(Decimal(1.0))})
                .aggregate(cost=self.cost_term)
            )

        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {f"filter[tag:{filter_key}]": filter_value, "filter[time_scope_value]": -10}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.data
        data_totals = data.get("meta", {}).get("total", {})
        for key in totals:
            expected = totals[key]
            result = data_totals.get(key, {}).get("total", {}).get("value")
            self.assertNotEqual(result, Decimal(0))
            self.assertEqual(result, expected)

    def test_execute_query_with_wildcard_tag_filter(self):
        """Test that data is filtered to include entries with tag key."""
        url = "?filter[type]=pod&filter[enabled]=true"
        query_params = self.mocked_query_params(url, OCPTagView)
        handler = OCPTagQueryHandler(query_params)
        tag_keys = handler.get_tag_keys()
        filter_key = tag_keys[0]

        self.cost_term = (
            self.provider_map.cloud_infrastructure_cost
            + self.provider_map.markup_cost
            + self.provider_map.cost_model_cpu_cost
        )

        with tenant_context(self.tenant):
            totals = (
                OCPUsageLineItemDailySummary.objects.filter(
                    usage_start__gte=self.ten_days_ago.date(), pod_labels__has_key=filter_key
                )
                .annotate(**{"infra_exchange_rate": Value(Decimal(1.0)), "exchange_rate": Value(Decimal(1.0))})
                .aggregate(
                    **{
                        "usage": Sum("pod_usage_cpu_core_hours"),
                        "request": Sum("pod_request_cpu_core_hours"),
                        "limit": Sum("pod_limit_cpu_core_hours"),
                        "cost": self.cost_term,
                    }
                )
            )

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            f"filter[tag:{filter_key}]": "*",
            "filter[time_scope_value]": "-10",
            "filter[time_scope_units]": "day",
            "filter[resolution]": "daily",
        }

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.data
        data_totals = data.get("meta", {}).get("total", {})
        for data_key in totals:
            with self.subTest(data_key=data_key):
                expected = totals[data_key]
                if data_key == "cost":
                    result = data_totals.get(data_key, {}).get("total", {}).get("value")
                else:
                    result = data_totals.get(data_key, {}).get("value")
                self.assertEqual(result, expected)

    def test_execute_query_with_tag_group_by(self):
        """Test that data is grouped by tag key."""
        url = "?filter[type]=pod&filter[enabled]=true"
        query_params = self.mocked_query_params(url, OCPTagView)
        handler = OCPTagQueryHandler(query_params)
        tag_keys = handler.get_tag_keys()
        group_by_key = tag_keys[0]

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {f"group_by[tag:{group_by_key}]": "*"}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        data = data.get("data", [])
        expected_keys = ["date", group_by_key + "s"]
        for entry in data:
            self.assertEqual(list(entry.keys()), expected_keys)

    def test_execute_costs_query_with_tag_group_by(self):
        """Test that data is grouped by tag key."""
        url = "?filter[type]=pod&filter[enabled]=true"
        query_params = self.mocked_query_params(url, OCPTagView)
        handler = OCPTagQueryHandler(query_params)
        tag_keys = handler.get_tag_keys()
        group_by_key = tag_keys[0]

        url = reverse("reports-openshift-costs")
        client = APIClient()
        params = {f"group_by[tag:{group_by_key}]": "*"}

        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        data = data.get("data", [])
        expected_keys = ["date", group_by_key + "s"]
        for entry in data:
            self.assertEqual(list(entry.keys()), expected_keys)

    def test_execute_query_with_group_by_tag_and_limit(self):
        """Test that data is grouped by tag key and limited."""
        client = APIClient()
        tag_url = reverse("openshift-tags")
        tag_url = tag_url + "?filter[time_scope_value]=-2&key_only=True&filter[enabled]=true"
        response = client.get(tag_url, **self.headers)
        tag_keys = response.data.get("data", [])
        tag_key = tag_keys[0]
        tag_key_plural = tag_key + "s"

        url = reverse("reports-openshift-cpu")
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-2",
            "filter[time_scope_units]": "month",
            f"group_by[tag:{tag_key}]": "*",
            "filter[limit]": 2,
        }
        url = f"{url}?{urlencode(params, quote_via=quote_plus)}"
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        data = data.get("data", [])
        previous_tag_usage = data[0].get(tag_key_plural, [])[0].get("values", [{}])[0].get("usage", {}).get("value", 0)
        for entry in data[0].get(tag_key_plural, []):
            current_tag_usage = entry.get("values", [{}])[0].get("usage", {}).get("value", 0)
            if "Other" not in entry.get(tag_key):
                self.assertLessEqual(current_tag_usage, previous_tag_usage)
                previous_tag_usage = current_tag_usage

    def test_execute_query_with_group_by_and_limit(self):
        """Test that data is grouped by and limited."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {"group_by[node]": "*", "filter[limit]": 1}
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        data = data.get("data", [])
        self.assertNotEqual(data, [])
        for entry in data:
            other = entry.get("nodes", [])[-1:]
            if other:
                self.assertIn("Other", other[0].get("node"))

    def test_execute_query_with_group_by_order_by_and_limit(self):
        """Test that data is grouped by and limited on order by."""
        order_by_options = ["cost", "infrastructure", "supplementary", "usage", "request", "limit"]
        order_mapping = ["cost", "infrastructure", "supplementary"]

        for option in order_by_options:
            with self.subTest(test=option):
                client = APIClient()
                order_by_dict_key = f"order_by[{option}]"
                params = {
                    "filter[resolution]": "monthly",
                    "filter[time_scope_value]": "-1",
                    "filter[time_scope_units]": "month",
                    "group_by[node]": "*",
                    order_by_dict_key: "desc",
                    "filter[limit]": 5,
                }

                url = f"{reverse('reports-openshift-cpu')}?" + urlencode(params, quote_via=quote_plus)
                response = client.get(url, **self.headers)
                self.assertEqual(response.status_code, status.HTTP_200_OK)

                data = response.json()
                data = data.get("data", [])
                self.assertTrue(data)
                nodes = data[0].get("nodes", [])
                data_key = None
                if option in order_mapping:
                    data_key = option
                    for node in nodes:
                        if node.get("node") in ("Others", "No-node"):
                            continue
                        previous_value = node.get("values", [])[0].get(data_key, {}).get("total", {}).get("value")
                        break
                else:
                    for node in nodes:
                        if node.get("node") in ("Others", "No-node"):
                            continue
                        previous_value = node.get("values", [])[0].get(option, {}).get("value")
                        break
                for entry in nodes:
                    if entry.get("node", "") in ("Others", "No-node"):
                        continue
                    if data_key:
                        current_value = entry.get("values", [])[0].get(data_key, {}).get("total", {}).get("value")
                    else:
                        current_value = entry.get("values", [])[0].get(option, {}).get("value")
                    self.assertTrue(current_value <= previous_value)
                    previous_value = current_value

    def test_order_by_distributed_cost_ranked_list(self):
        """Test that data is grouped by & limited using offset.

        - offset here triggers our ranked list logic
        """
        limit_size = 2
        for order_option in ["asc", "desc"]:
            with self.subTest(order_option=order_option):
                client = APIClient()
                params = {
                    "filter[resolution]": "monthly",
                    "filter[time_scope_value]": "-1",
                    "filter[time_scope_units]": "month",
                    "group_by[project]": "*",
                    "order_by[distributed_cost]": order_option,
                    "filter[limit]": limit_size,
                    "filter[offset]": 0,
                }
                url = f"{reverse('reports-openshift-costs')}?" + urlencode(params, quote_via=quote_plus)
                response = client.get(url, **self.headers)
                self.assertEqual(response.status_code, status.HTTP_200_OK)

                data = response.json()
                self.assertTrue(data.get("links", {}).get("next"))
                self.assertTrue(data.get("links", {}).get("last"))
                data = data.get("data", [])
                self.assertTrue(data)
                projects = data[0].get("projects")
                self.assertEqual(len(projects), limit_size)
                # Grab first element
                for project in projects:
                    if project.get("project") in ("Others", "No-project"):
                        continue
                    previous_value = get_distributed_cost(project)
                    self.assertIsNotNone(previous_value)
                    break
                for entry in projects:
                    if entry.get("project", "") in ("Others", "No-project"):
                        continue
                    current_value = get_distributed_cost(entry)
                    if order_option == "desc":
                        self.assertTrue(current_value <= previous_value)
                    else:
                        self.assertTrue(current_value >= previous_value)
                    previous_value = current_value

    def test_execute_query_with_group_by_project_order_by_distributed_cost(self):
        """Test that data is grouped by and limited on order by."""
        for order_option in ["asc", "desc"]:
            with self.subTest(order_option=order_option):
                client = APIClient()
                params = {
                    "filter[resolution]": "monthly",
                    "filter[time_scope_value]": "-1",
                    "filter[time_scope_units]": "month",
                    "group_by[project]": "*",
                    "order_by[distributed_cost]": order_option,
                    "filter[limit]": 5,
                }

                url = f"{reverse('reports-openshift-costs')}?" + urlencode(params, quote_via=quote_plus)
                response = client.get(url, **self.headers)
                self.assertEqual(response.status_code, status.HTTP_200_OK)

                data = response.json()
                data = data.get("data", [])
                self.assertTrue(data)
                projects = data[0].get("projects")
                self.assertIsNotNone(projects)
                # Grab first element
                for project in projects:
                    if project.get("project") in ("Others", "No-project"):
                        continue
                    previous_value = get_distributed_cost(project)
                    self.assertIsNotNone(previous_value)
                    break
                for entry in projects:
                    if entry.get("project", "") in ("Others", "No-project"):
                        continue
                    current_value = get_distributed_cost(entry)
                    if order_option == "desc":
                        self.assertTrue(current_value <= previous_value)
                    else:
                        self.assertTrue(current_value >= previous_value)
                    previous_value = current_value

    def test_execute_query_with_order_by(self):
        """Test that the possible order by options work."""
        order_by_options = ["cost", "infrastructure", "supplementary", "usage", "request", "limit"]
        for option in order_by_options:
            url = reverse("reports-openshift-cpu")
            client = APIClient()
            order_by_dict_key = f"order_by[{option}]"
            params = {
                "filter[resolution]": "monthly",
                "filter[time_scope_value]": "-1",
                "filter[time_scope_units]": "month",
                order_by_dict_key: "desc",
            }

            url = url + "?" + urlencode(params, quote_via=quote_plus)
            response = client.get(url, **self.headers)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_with_order_by_delta(self):
        """Test that data is grouped and limited by order by delta."""
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
            "group_by[cluster]": "*",
            "order_by[delta]": "desc",
            "delta": "usage__capacity",
        }
        url = reverse("reports-openshift-cpu") + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        cluster = data.get("data", [])[0].get("clusters", [])
        p_usage = cluster[0].get("values", [])[0].get("usage", {}).get("value")
        p_cap = cluster[0].get("values", [])[0].get("capacity", {}).get("value")
        previous_usage = p_usage / p_cap
        for entry in cluster:
            c_usage = entry.get("values", [])[0].get("usage", {}).get("value")
            c_cap = entry.get("values", [])[0].get("capacity", {}).get("value")
            current_usage = c_usage / c_cap
            self.assertTrue(current_usage <= previous_usage)
            previous_usage = current_usage

    def test_execute_query_volume(self):
        """Test that the volume endpoint functions."""
        url = reverse("reports-openshift-volume")
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        data = response.json()
        values = data.get("data")[0].get("values")[0]
        self.assertTrue("usage" in values)
        self.assertTrue("request" in values)
        self.assertTrue("cost" in values)
        self.assertEqual(values.get("usage", {}).get("units"), "GiB-Mo")

    def test_execute_query_default_pagination(self):
        """Test that the default pagination works."""
        url = reverse("reports-openshift-volume")
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        data = response_data.get("data", [])
        meta = response_data.get("meta", {})
        count = meta.get("count", 0)

        self.assertIn("total", meta)
        self.assertIn("filter", meta)
        self.assertIn("count", meta)

        self.assertEqual(len(data), count)

    def test_execute_query_limit_pagination(self):
        """Test that the default pagination works with a limit."""
        limit = 2
        start_date = self.ten_days_ago.date().strftime("%Y-%m-%d")
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            "filter[resolution]": "daily",
            "filter[time_scope_value]": "-10",
            "filter[time_scope_units]": "day",
            "limit": limit,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        data = response_data.get("data", [])
        meta = response_data.get("meta", {})
        count = meta.get("count", 0)

        self.assertIn("total", meta)
        self.assertIn("count", meta)

        self.assertNotEqual(len(data), count)
        if limit > count:
            self.assertEqual(len(data), count)
        else:
            self.assertEqual(len(data), limit)
        self.assertEqual(data[0].get("date"), start_date)

    def test_execute_query_limit_offset_pagination(self):
        """Test that the default pagination works with an offset."""
        limit = 1
        offset = 1
        start_date = (self.ten_days_ago + datetime.timedelta(days=offset)).date().strftime("%Y-%m-%d")
        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            "filter[resolution]": "daily",
            "filter[time_scope_value]": "-10",
            "filter[time_scope_units]": "day",
            "limit": limit,
            "offset": offset,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        data = response_data.get("data", [])
        meta = response_data.get("meta", {})
        count = meta.get("count", 0)
        self.assertIn("total", meta)
        self.assertIn("count", meta)

        self.assertNotEqual(len(data), count)
        if limit + offset > count:
            self.assertEqual(len(data), max((count - offset), 0))
        else:
            self.assertEqual(len(data), limit)
        self.assertEqual(data[0].get("date"), start_date)

    def test_execute_query_filter_limit_offset_pagination(self):
        """Test that the ranked group pagination works."""
        limit = 1
        offset = 0

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
            "group_by[project]": "*",
            "filter[limit]": limit,
            "filter[offset]": offset,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        data = response_data.get("data", [])
        meta = response_data.get("meta", {})
        count = meta.get("count", 0)

        self.assertIn("total", meta)
        self.assertIn("filter", meta)
        self.assertIn("count", meta)

        for entry in data:
            projects = entry.get("projects", [])
            if limit + offset > count:
                self.assertEqual(len(projects), max((count - offset), 0))
            else:
                self.assertEqual(len(projects), limit)

    def test_execute_query_filter_limit_high_offset_pagination(self):
        """Test that the default pagination works."""
        limit = 1
        offset = 10

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
            "group_by[project]": "*",
            "filter[limit]": limit,
            "filter[offset]": offset,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        data = response_data.get("data", [])
        meta = response_data.get("meta", {})
        count = meta.get("count", 0)

        self.assertIn("total", meta)
        self.assertIn("filter", meta)
        self.assertIn("count", meta)

        for entry in data:
            projects = entry.get("projects", [])
            if limit + offset > count:
                self.assertEqual(len(projects), max((count - offset), 0))
            else:
                self.assertEqual(len(projects), limit)

    def test_execute_query_with_and_filter(self):
        """Test the filter[and:] param in the view."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()

        with tenant_context(self.tenant):
            projects = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .values("namespace")
                .distinct()
            )
            projects = [project.get("namespace") for project in projects]

        params = {
            "filter[resolution]": "daily",
            "filter[time_scope_value]": "-10",
            "filter[time_scope_units]": "day",
            "filter[and:project]": projects,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        data = response_data.get("data", [])
        for entry in data:
            self.assertEqual(entry.get("values"), [])

    def test_execute_query_with_and_group_by(self):
        """Test the group_by[and:] param in the view."""
        url = reverse("reports-openshift-cpu")
        client = APIClient()

        with tenant_context(self.tenant):
            clusters = (
                OCPUsageLineItemDailySummary.objects.filter(usage_start__gte=self.ten_days_ago.date())
                .values("cluster_id")
                .distinct()
            )
            clusters = [cluster.get("cluster_id") for cluster in clusters]
        params = {
            "filter[resolution]": "daily",
            "filter[time_scope_value]": "-10",
            "filter[time_scope_units]": "day",
            "group_by[and:cluster]": clusters,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response_data = response.json()
        data = response_data.get("data", [])
        for entry in data:
            self.assertEqual(entry.get("clusters"), [])

    def test_execute_query_with_and_tag_filter(self):
        """Test the filter[and:tag:] param in the view."""
        url = "?filter[type]=pod&filter[time_scope_value]=-1&filter[enabled]=true"
        query_params = self.mocked_query_params(url, OCPTagView)
        handler = OCPTagQueryHandler(query_params)
        tag_keys = handler.get_tag_keys()
        filter_key = tag_keys[0]

        with tenant_context(self.tenant):
            labels = (
                OCPUsageLineItemDailySummary.objects.filter(
                    report_period__report_period_start__gte=self.dh.this_month_start.date()
                )
                .filter(pod_labels__has_key=filter_key)
                .values(*["pod_labels"])
                .all()
            )
            label_of_interest = labels[0]
            filter_value = label_of_interest.get("pod_labels", {}).get(filter_key)

        url = reverse("reports-openshift-cpu")
        client = APIClient()

        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
            f"filter[and:tag:{filter_key}]": filter_value,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_execute_query_with_and_tag_group_by(self):
        """Test the group_by[and:tag:] param in the view."""
        url = "?filter[type]=pod&filter[time_scope_value]=-1&filter[enabled]=true"
        query_params = self.mocked_query_params(url, OCPTagView)
        handler = OCPTagQueryHandler(query_params)
        tag_keys = handler.get_tag_keys()
        group_by_key = tag_keys[0]

        with tenant_context(self.tenant):
            labels = (
                OCPUsageLineItemDailySummary.objects.filter(
                    report_period__report_period_start__gte=self.dh.this_month_start.date()
                )
                .filter(pod_labels__has_key=group_by_key)
                .values(*["pod_labels"])
                .all()
            )
            label_of_interest = labels[0]
            group_by_value = label_of_interest.get("pod_labels", {}).get(group_by_key)

        url = reverse("reports-openshift-cpu")
        client = APIClient()
        params = {
            "filter[resolution]": "monthly",
            "filter[time_scope_value]": "-1",
            "filter[time_scope_units]": "month",
            f"group_by[and:tag:{group_by_key}]": group_by_value,
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_order_by_tag_wo_group(self):
        """Test that order by tags without a group-by fails."""
        baseurl = reverse("reports-openshift-cpu")
        client = APIClient()

        tag_url = reverse("openshift-tags")
        tag_url = tag_url + "?filter[time_scope_value]=-1&key_only=True"
        response = client.get(tag_url, **self.headers)
        tag_keys = response.data.get("data", [])

        for key in tag_keys:
            order_by_dict_key = f"order_by[tag:{key}]"
            params = {
                "filter[resolution]": "monthly",
                "filter[time_scope_value]": "-1",
                "filter[time_scope_units]": "month",
                order_by_dict_key: random.choice(["asc", "desc"]),
            }

            url = baseurl + "?" + urlencode(params, quote_via=quote_plus)
            response = client.get(url, **self.headers)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_order_by_tag_w_wrong_group(self):
        """Test that order by tags with a non-matching group-by fails."""
        baseurl = reverse("reports-openshift-cpu")
        client = APIClient()

        tag_url = reverse("openshift-tags")
        tag_url = tag_url + "?filter[time_scope_value]=-1&key_only=True"
        response = client.get(tag_url, **self.headers)
        tag_keys = response.data.get("data", [])

        for key in tag_keys:
            order_by_dict_key = f"order_by[tag:{key}]"
            params = {
                "filter[resolution]": "monthly",
                "filter[time_scope_value]": "-1",
                "filter[time_scope_units]": "month",
                order_by_dict_key: random.choice(["asc", "desc"]),
                "group_by[usage]": random.choice(["asc", "desc"]),
            }

            url = baseurl + "?" + urlencode(params, quote_via=quote_plus)
            response = client.get(url, **self.headers)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_order_by_tag_w_tag_group(self):
        """Test that order by tags with a matching group-by tag works."""
        baseurl = reverse("reports-openshift-cpu")
        client = APIClient()

        tag_url = reverse("openshift-tags")
        tag_url = tag_url + "?filter[time_scope_value]=-1&key_only=True"
        response = client.get(tag_url, **self.headers)
        tag_keys = response.data.get("data", [])

        for key in tag_keys:
            order_by_dict_key = f"order_by[tag:{key}]"
            group_by_dict_key = f"group_by[tag:{key}]"
            params = {
                "filter[resolution]": "monthly",
                "filter[time_scope_value]": "-1",
                "filter[time_scope_units]": "month",
                order_by_dict_key: random.choice(["asc", "desc"]),
                group_by_dict_key: "*",
            }

            url = baseurl + "?" + urlencode(params, quote_via=quote_plus)
            response = client.get(url, **self.headers)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_order_by_with_bad_query_value(self):
        """Given order by and invalid data in one of the query parameters,
        ensure a 400 status is returned.
        """

        url = reverse("reports-openshift-volume")
        client = APIClient()
        params = {
            "order_by": "",
            "end_date": 'zj{{print+"3042"+"4354"}}zj',
        }
        url = f"{url}?{urlencode(params)}"
        response = client.get(url, **self.headers)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("wrong format", response.data["end_date"][0])

    def test_distributed_cost_requires_group_by_project(self):
        """Test the distributed cost param requires group by project."""
        url = reverse("reports-openshift-costs")
        params = [{"delta": "distributed_cost"}, {"order_by[distributed_cost]": "asc"}]
        for param in params:
            with self.subTest(param=param):
                url = url + "?" + urlencode(param, quote_via=quote_plus)
                response = APIClient().get(url, **self.headers)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_costs_endpoint_includes_gpu_costs_in_total(self):
        """Test that GPU costs are included in costs endpoint total calculation."""
        test_project = "gpu-cost-test-project"
        gpu_cost = Decimal("100.00")
        cpu_cost = Decimal("50.00")
        memory_cost = Decimal("25.00")
        expected_total = gpu_cost + cpu_cost + memory_cost

        # Create data with multiple cost components including GPU
        with tenant_context(self.tenant):
            self.baker.make(
                "OCPUsageLineItemDailySummary",
                usage_start=self.dh.this_month_start.date(),
                namespace=test_project,
                cost_model_gpu_cost=gpu_cost,
                cost_model_cpu_cost=cpu_cost,
                cost_model_memory_cost=memory_cost,
                raw_currency="USD",
            )

        # Query costs endpoint
        url = reverse("reports-openshift-costs")
        params = {
            "filter[project]": test_project,
            "filter[time_scope_units]": "month",
            "filter[time_scope_value]": "-1",
            "filter[resolution]": "monthly",
        }
        url = url + "?" + urlencode(params, quote_via=quote_plus)
        response = APIClient().get(url, **self.headers)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data

        # Verify the total includes all cost components (CPU + Memory + GPU)
        total_cost = data.get("meta", {}).get("total", {}).get("cost", {}).get("total", {}).get("value", 0)
        self.assertIsNotNone(total_cost)
        self.assertAlmostEqual(Decimal(str(total_cost)), expected_total, places=2)


class OCPCostBreakdownViewTest(MasuTestCase):
    """E2E tests for the /breakdown/openshift/cost/ endpoint.

    Uses MasuTestCase (rather than IamTestCase) so tests can seed
    OCPCostUIBreakDownP rows directly against a real OCP provider/tenant,
    which lets these tests assert on actual response *content* rather than
    only status codes and key presence.
    """

    def setUp(self):
        super().setUp()
        # The breakdown endpoint defaults to filter[time_scope_value]=-10,
        # filter[time_scope_units]=day (see OCPCostBreakdownQueryParamSerializer),
        # so seeded rows must fall within the last 10 days, not just "this month".
        self.breakdown_usage_date = self.dh.today.date()
        self._seed_breakdown_rows()

    def _make_breakdown_row(self, **overrides):
        defaults = {
            "usage_start": self.breakdown_usage_date,
            "usage_end": self.breakdown_usage_date,
            "source_uuid_id": self.ocp_provider_uuid,
            "cluster_id": self.ocp_cluster_id,
            "cluster_alias": self.ocp_cluster_id,
            "namespace": None,
            "node": None,
            "custom_name": "total_cost",
            "metric_type": "aggregate",
            "cost_model_rate_type": None,
            "cost_value": None,
            "distributed_cost": None,
            "raw_currency": "USD",
            "path": "total_cost",
            "depth": 1,
            "parent_path": "",
            "top_category": "total",
            "breakdown_category": "total",
        }
        defaults.update(overrides)
        with tenant_context(self.tenant):
            return OCPCostUIBreakDownP.objects.create(**defaults)

    def _seed_breakdown_rows(self):
        """Seed a small, deterministic tree: root, two namespaces sharing a
        rate name (project leaves), and one overhead leaf.

        The two project leaves sharing "CPU usage" reproduce the exact shape
        of the P1 path-collision bug: before the fix, both would render to
        the identical `path` "project.usage_cost.CPU usage".
        """
        with tenant_context(self.tenant):
            # Delete the whole table, not just rows matching this provider/date.
            # Other test classes in this module (e.g. TestBreakdownPopulationSQL,
            # TestDistributionIntegration) populate this table via raw SQL, which
            # runs as its own autocommitted unit of work and is NOT rolled back by
            # Django's TestCase transaction wrapping. A provider/date-scoped
            # delete here can therefore still leave those rows behind, polluting
            # this class's otherwise-deterministic fixture.
            OCPCostUIBreakDownP.objects.all().delete()

        self._make_breakdown_row(
            cost_value=Decimal("200.0"),
            distributed_cost=Decimal("40.0"),
        )
        for namespace, cost_value in (("ns-a", Decimal("120.0")), ("ns-b", Decimal("80.0"))):
            self._make_breakdown_row(
                namespace=namespace,
                custom_name="CPU usage",
                metric_type="cpu_core_usage_per_hour",
                cost_model_rate_type="Supplementary",
                path=f"project.usage_cost.{namespace}.CPU usage",
                parent_path="project.usage_cost",
                depth=4,
                top_category="project",
                breakdown_category="usage_cost",
                cost_value=cost_value,
            )
        self._make_breakdown_row(
            namespace="ns-a",
            custom_name="Node cost",
            metric_type="node_cost_per_month",
            cost_model_rate_type="Infrastructure",
            path="overhead.platform_distributed.infrastructure.ns-a.Node cost",
            parent_path="overhead.platform_distributed.infrastructure",
            depth=5,
            top_category="overhead",
            breakdown_category="infrastructure",
            distributed_cost=Decimal("40.0"),
        )

    @staticmethod
    def _flat_rows(response):
        return [row for date_group in response.data.get("data", []) for row in date_group.get("values", [])]

    # The two depth-4 project leaf paths created by _seed_breakdown_rows. The
    # breakdown endpoint is not scoped to a single provider/date range by the
    # filters these tests exercise, so other standing fixture data (e.g. the
    # OCP-on-Prem provider's own cost-model pipeline output, seeded once for
    # the whole test session by ModelBakeryDataLoader) can also legitimately
    # produce depth-4/project rows. Tests must check these seeded paths are
    # *present*, not that they are the only rows returned.
    _seeded_project_leaf_paths = frozenset({"project.usage_cost.ns-a.CPU usage", "project.usage_cost.ns-b.CPU usage"})

    def test_breakdown_url_resolves(self):
        """Breakdown URL name resolves correctly."""
        url = reverse("ocp-cost-breakdown")
        self.assertIn("breakdown/openshift/cost", url)

    def test_breakdown_endpoint_returns_200(self):
        """Breakdown endpoint must return 200 with valid default params."""
        url = reverse("ocp-cost-breakdown")
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_breakdown_flat_view_has_data_key(self):
        """Flat view response must contain 'data' key."""
        url = reverse("ocp-cost-breakdown")
        response = APIClient().get(url, **self.headers)
        self.assertIn("data", response.data)

    def test_breakdown_tree_view_transforms_values(self):
        """Tree view (view=tree) must replace 'values' with 'tree' in response."""
        url = reverse("ocp-cost-breakdown") + "?view=tree"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data.get("data", [])
        for date_group in data:
            self._assert_no_values_key(date_group)

    def _assert_no_values_key(self, obj):
        """Recursively assert that 'values' is replaced by 'tree' in tree view."""
        if isinstance(obj, dict):
            if "tree" in obj:
                self.assertNotIn("values", obj, "'values' should be replaced by 'tree' in tree view")
            for v in obj.values():
                self._assert_no_values_key(v)
        elif isinstance(obj, list):
            for item in obj:
                self._assert_no_values_key(item)

    def test_breakdown_group_by_cluster(self):
        """Breakdown endpoint must accept group_by[cluster]=*."""
        url = reverse("ocp-cost-breakdown") + "?group_by[cluster]=*"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_breakdown_invalid_view_returns_400(self):
        """Invalid view parameter must return 400."""
        url = reverse("ocp-cost-breakdown") + "?view=invalid"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_breakdown_endpoint_has_rbac_permission(self):
        """Breakdown view must use OpenShiftAccessPermission for RBAC."""
        from api.common.permissions.openshift_access import OpenShiftAccessPermission
        from api.report.ocp.view import OCPCostBreakdownView

        self.assertIn(OpenShiftAccessPermission, OCPCostBreakdownView.permission_classes)

    @RbacPermissions({"openshift.cluster": {"read": []}})
    def test_breakdown_rbac_no_cluster_access_returns_403(self):
        """A user with no openshift.cluster read access must receive 403."""
        url = reverse("ocp-cost-breakdown")
        response = self.client.get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_breakdown_order_by_distributed_cost(self):
        """order_by[distributed_cost]=desc returns 200."""
        url = reverse("ocp-cost-breakdown") + "?order_by[distributed_cost]=desc"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_breakdown_order_by_allowlist_fields_no_group_by(self):
        """Allowlisted order_by fields with string values work without group_by."""
        for field in ("cost_value", "distributed_cost", "path"):
            url = reverse("ocp-cost-breakdown") + f"?order_by[{field}]=desc"
            response = APIClient().get(url, **self.headers)
            self.assertEqual(response.status_code, status.HTTP_200_OK, f"order_by[{field}] should return 200")

    def test_breakdown_tag_filter_accepted(self):
        """Tag filter is silently dropped, not rejected (200 not 400)."""
        url = reverse("ocp-cost-breakdown") + "?filter[tag:app]=web"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_breakdown_filter_depth(self):
        """filter[depth]=4 includes the two ns-a/ns-b project leaves seeded by this test.

        The endpoint is not scoped to a single provider/date range by this filter alone,
        so other standing fixture data (e.g. the OCP-on-Prem provider's own cost-model
        pipeline output seeded once for the whole test session) can also legitimately
        appear at depth 4. Assert the seeded rows are present and correctly shaped
        rather than that they are the *only* depth-4 rows in the schema.
        """
        url = reverse("ocp-cost-breakdown") + "?filter[depth]=4"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        rows = self._flat_rows(response)
        self.assertTrue(rows, "Expected the seeded depth-4 rows in the response")
        self.assertTrue(all(r.get("depth") == 4 for r in rows), f"Non-depth-4 rows leaked through filter: {rows}")
        paths = {r.get("path") for r in rows}
        self.assertTrue(
            self._seeded_project_leaf_paths.issubset(paths),
            f"Expected seeded paths {self._seeded_project_leaf_paths} missing from filtered result: {paths}",
        )

    def test_breakdown_filter_top_category(self):
        """filter[top_category]=project excludes the overhead row."""
        url = reverse("ocp-cost-breakdown") + "?filter[top_category]=project"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        rows = self._flat_rows(response)
        self.assertTrue(rows, "Expected the seeded project rows in the response")
        self.assertTrue(
            all(r.get("top_category") == "project" for r in rows), f"Non-project rows leaked through filter: {rows}"
        )
        self.assertFalse(
            any(r.get("top_category") == "overhead" for r in rows), "Overhead row should be excluded by the filter"
        )

    def test_breakdown_filter_path(self):
        """filter[path]=project.usage_cost matches the two seeded ns-a/ns-b rows via startswith.

        See test_breakdown_filter_depth for why this asserts a subset rather than
        an exact set: other standing project.usage_cost.* rows can legitimately
        co-exist in the schema.
        """
        url = reverse("ocp-cost-breakdown") + "?filter[path]=project.usage_cost"
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        rows = self._flat_rows(response)
        self.assertTrue(rows, "Expected the seeded project.usage_cost rows in the response")
        self.assertTrue(
            all(r.get("path", "").startswith("project.usage_cost") for r in rows),
            f"Rows outside project.usage_cost leaked through filter: {rows}",
        )
        paths = {r.get("path") for r in rows}
        self.assertTrue(
            self._seeded_project_leaf_paths.issubset(paths),
            f"Expected seeded paths {self._seeded_project_leaf_paths} missing from filtered result: {paths}",
        )

    # ------------------------------------------------------------------
    # P0 regression: cost_value/distributed_cost missing from response rows
    # ------------------------------------------------------------------
    def test_breakdown_flat_view_includes_cost_value_and_distributed_cost(self):
        """[P0] Flat response rows must include cost_value/distributed_cost.

        Regression test for a bug where these fields existed in "aggregates"
        (meta.total) but not in "annotations" (per-row data) in
        api/report/ocp/provider_map.py, so API responses silently omitted
        the actual dollar amounts for every row.
        """
        url = reverse("ocp-cost-breakdown")
        response = APIClient().get(url, **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        rows = self._flat_rows(response)
        project_leaves = [
            r
            for r in rows
            if r.get("depth") == 4
            and r.get("top_category") == "project"
            and r.get("path") in self._seeded_project_leaf_paths
        ]
        self.assertTrue(project_leaves, "Expected the seeded depth-4 project leaves in the response")

        for row in project_leaves:
            self.assertIn("cost_value", row, f"cost_value missing from breakdown row: {row}")
            self.assertIn("distributed_cost", row, f"distributed_cost missing from breakdown row: {row}")
            self.assertIsNotNone(row["cost_value"], f"cost_value should be populated for a project leaf: {row}")

        # Scoped to this test's own seeded paths -- other standing fixture data
        # (e.g. the OCP-on-Prem provider's own cost-model pipeline output) can
        # also produce depth-4/project rows and would otherwise inflate this sum.
        seeded_total = sum(Decimal(str(r["cost_value"])) for r in project_leaves)
        self.assertEqual(seeded_total, Decimal("200.0"))

    # ------------------------------------------------------------------
    # P1 regression: path collisions across namespaces sharing a rate name
    # ------------------------------------------------------------------
    def test_breakdown_flat_view_paths_disambiguated_by_namespace(self):
        """[P1] Rows for different namespaces sharing a rate name must have distinct paths.

        Before the fix, ns-a and ns-b would both render to
        "project.usage_cost.CPU usage", causing one to silently disappear
        in the tree view (see test_build_tree_collapses_rows_with_duplicate_path).
        """
        url = reverse("ocp-cost-breakdown")
        response = APIClient().get(url, **self.headers)
        rows = self._flat_rows(response)
        # Scoped to this test's own seeded paths -- see test_breakdown_filter_depth
        # for why other depth-4/project rows can legitimately co-exist in the schema.
        project_leaf_paths = {
            r["path"]
            for r in rows
            if r.get("depth") == 4
            and r.get("top_category") == "project"
            and r["path"] in self._seeded_project_leaf_paths
        }
        self.assertEqual(
            project_leaf_paths,
            self._seeded_project_leaf_paths,
            f"Expected 2 distinct paths for the 2 seeded namespaces sharing a rate name, got: {project_leaf_paths}",
        )

    # ------------------------------------------------------------------
    # Contract conformance: documented response serializers match reality
    # ------------------------------------------------------------------
    def test_breakdown_flat_rows_conform_to_documented_serializer(self):
        """Flat rows must validate against CostBreakdownFlatItemSerializer.

        Keeps the documented response contract in api/report/ocp/serializers.py
        from silently drifting out of sync with the actual view output again
        (this is exactly how the P0 bug went undetected).
        """
        url = reverse("ocp-cost-breakdown")
        response = APIClient().get(url, **self.headers)
        rows = self._flat_rows(response)
        self.assertTrue(rows, "Expected seeded breakdown rows in the response")
        for row in rows:
            serializer = CostBreakdownFlatItemSerializer(data=row)
            self.assertTrue(
                serializer.is_valid(), f"Breakdown row failed contract validation: {serializer.errors} for row {row}"
            )

    def test_breakdown_tree_nodes_conform_to_documented_serializer(self):
        """Tree nodes must validate against CostBreakdownTreeNodeSerializer."""
        url = reverse("ocp-cost-breakdown") + "?view=tree"
        response = APIClient().get(url, **self.headers)
        checked_any = False
        for date_group in response.data.get("data", []):
            tree = date_group.get("tree")
            if tree:
                checked_any = True
                self._assert_tree_node_conforms(tree)
        self.assertTrue(checked_any, "Expected at least one non-empty tree in the response")

    def _assert_tree_node_conforms(self, node):
        children = node.get("children", [])
        serializer = CostBreakdownTreeNodeSerializer(data=node)
        self.assertTrue(
            serializer.is_valid(), f"Tree node failed contract validation: {serializer.errors} for node {node}"
        )
        for child in children:
            self._assert_tree_node_conforms(child)


class OCPCostBreakdownTreeBuilderTest(IamTestCase):
    """Unit tests for OCPCostBreakdownView._build_tree() path-collision handling.

    These are DB-free: they document the exact vulnerability class that the
    P1 path-disambiguation fix in reporting_ocp_cost_breakdown_p.sql closes
    (see TestBreakdownPopulationSQL.test_depth4_paths_unique_per_namespace
    in masu/test/processor/ocp/test_phase4_distribution.py for the SQL-level
    regression test that guarantees the SQL never feeds colliding paths in).
    """

    def test_build_tree_merges_rows_with_duplicate_path(self):
        """_build_tree keys nodes by `path`; rows sharing one are merged and their costs summed, not lost."""
        rows = [
            {"path": "total_cost", "parent_path": "", "depth": 1, "cost_value": 200.0},
            {
                "path": "project.usage_cost.CPU usage",
                "parent_path": "total_cost",
                "depth": 4,
                "namespace": "ns-a",
                "cost_value": 120.0,
            },
            {
                "path": "project.usage_cost.CPU usage",
                "parent_path": "total_cost",
                "depth": 4,
                "namespace": "ns-b",
                "cost_value": 80.0,
            },
        ]
        tree = OCPCostBreakdownView._build_tree(rows)
        self.assertEqual(len(tree["children"]), 1, "Rows sharing a path are one node")
        self.assertEqual(tree["children"][0]["cost_value"], 200.0, "The merged node holds both rows' cost")
        self.assertEqual(tree["cost_value"], 200.0)

    def test_build_tree_preserves_siblings_with_unique_paths(self):
        """With unique paths (the post-fix shape), both siblings survive."""
        rows = [
            {"path": "total_cost", "parent_path": "", "depth": 1, "cost_value": 200.0},
            {
                "path": "project.usage_cost.ns-a.CPU usage",
                "parent_path": "total_cost",
                "depth": 4,
                "namespace": "ns-a",
                "cost_value": 120.0,
            },
            {
                "path": "project.usage_cost.ns-b.CPU usage",
                "parent_path": "total_cost",
                "depth": 4,
                "namespace": "ns-b",
                "cost_value": 80.0,
            },
        ]
        tree = OCPCostBreakdownView._build_tree(rows)
        self.assertEqual(len(tree["children"]), 2)
        namespaces = {child["namespace"] for child in tree["children"]}
        self.assertEqual(namespaces, {"ns-a", "ns-b"})


class OCPCostBreakdownTotalsTest(MasuTestCase):
    """The breakdown API adds up like the cluster's cost: per date bucket, once, and for a project.

    Seeds a consistent tree for two days of last month (each day: root 100 = project 70 + overhead 30;
    project leaves ns-a 50 and ns-b 20; one overhead leaf, ns-a 30 distributed). Found in an
    ephemeral demo (2026-11-29): a monthly tree showed one day's root, meta.total counted every
    level of the tree, and a tree filtered by project was empty.
    """

    def setUp(self):
        super().setUp()
        self.first_day = self.dh.last_month_start.date()
        self.second_day = self.first_day + datetime.timedelta(days=1)
        with tenant_context(self.tenant):
            OCPCostUIBreakDownP.objects.all().delete()
        for day in (self.first_day, self.second_day):
            self._seed_day(day)

    def _row(self, day, **fields):
        row = {
            "usage_start": day,
            "usage_end": day,
            "source_uuid_id": self.ocp_provider_uuid,
            "cluster_id": self.ocp_cluster_id,
            "cluster_alias": self.ocp_cluster_id,
            "raw_currency": "USD",
            "metric_type": "aggregate",
            "custom_name": "",
        }
        row.update(fields)
        with tenant_context(self.tenant):
            OCPCostUIBreakDownP.objects.create(**row)

    def _aggregate(self, day, path, parent_path, depth, top_category, cost_value=None, distributed_cost=None):
        self._row(
            day,
            namespace=None,
            node=None,
            path=path,
            parent_path=parent_path,
            depth=depth,
            top_category=top_category,
            breakdown_category=path.split(".")[-1],
            cost_value=cost_value,
            distributed_cost=distributed_cost,
        )

    def _seed_day(self, day):
        self._aggregate(day, "total_cost", "", 1, "total", Decimal("70"), Decimal("30"))
        self._aggregate(day, "project", "total_cost", 2, "project", Decimal("70"))
        self._aggregate(day, "project.usage_cost", "project", 3, "project", Decimal("70"))
        self._aggregate(day, "overhead", "total_cost", 2, "overhead", None, Decimal("30"))
        self._aggregate(day, "overhead.platform_distributed", "overhead", 3, "overhead", None, Decimal("30"))
        self._aggregate(
            day,
            "overhead.platform_distributed.usage_cost",
            "overhead.platform_distributed",
            4,
            "overhead",
            None,
            Decimal("30"),
        )
        # Metering: ns-a 25 core-hours at 2 each day; ns-b's rate changes from 2 to 4 on the second day.
        ns_b_rate = Decimal("2") if day == self.first_day else Decimal("4")
        for namespace, cost, rate in (("ns-a", Decimal("50"), Decimal("2")), ("ns-b", Decimal("20"), ns_b_rate)):
            self._row(
                day,
                namespace=namespace,
                node="node-1",
                custom_name="cpu",
                metric_type="cpu",
                metric="cpu_core_usage_per_hour",
                metered_quantity=cost / rate,
                rate_value=rate,
                cost_model_rate_type="Supplementary",
                path=f"project.usage_cost.{namespace}.node-1.cpu",
                parent_path="project.usage_cost",
                depth=4,
                top_category="project",
                breakdown_category="usage_cost",
                cost_value=cost,
            )
        self._row(
            day,
            namespace="ns-a",
            node="node-1",
            custom_name="node",
            metric_type="cpu",
            cost_model_rate_type="platform_distributed",
            path="overhead.platform_distributed.usage_cost.ns-a.node-1.node",
            parent_path="overhead.platform_distributed.usage_cost",
            depth=5,
            top_category="overhead",
            breakdown_category="usage_cost",
            distributed_cost=Decimal("30"),
        )

    def _get(self, **params):
        query = {
            "start_date": self.first_day.isoformat(),
            "end_date": self.second_day.isoformat(),
            "filter[resolution]": "monthly",
            "filter[cluster]": self.ocp_cluster_id,
            **params,
        }
        response = APIClient().get(f"{reverse('ocp-cost-breakdown')}?{urlencode(query)}", **self.headers)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    @staticmethod
    def _cost(node):
        return Decimal(str(node.get("cost_value") or 0)) + Decimal(str(node.get("distributed_cost") or 0))

    def _find(self, node, path):
        if node.get("path") == path:
            return node
        for child in node.get("children", []):
            if found := self._find(child, path):
                return found
        return None

    def test_monthly_tree_sums_the_days(self):
        """One tree for the month: the root and every node hold both days, parents the sum of their children."""
        data = self._get(view="tree")
        trees = [group["tree"] for group in data["data"]]
        self.assertEqual(len(trees), 1)
        root = trees[0]
        self.assertEqual(root["path"], "total_cost")
        self.assertEqual(self._cost(root), Decimal("200"))
        self.assertEqual(self._cost(self._find(root, "project")), Decimal("140"))
        self.assertEqual(self._cost(self._find(root, "overhead")), Decimal("60"))
        self.assertEqual(self._cost(self._find(root, "project.usage_cost.ns-a.node-1.cpu")), Decimal("100"))

    def test_meta_total_counts_each_cost_once(self):
        """meta.total is the cost of the leaves, not of every level of the tree."""
        for view in ("flat", "tree"):
            with self.subTest(view=view):
                total = self._get(view=view)["meta"]["total"]
                self.assertEqual(Decimal(str(total["cost_value"])), Decimal("140"))
                self.assertEqual(Decimal(str(total["distributed_cost"])), Decimal("60"))

    def test_project_tree_is_the_projects_leaves(self):
        """A tree filtered by project has a root: the project's own leaves, rolled up."""
        data = self._get(view="tree", **{"filter[project]": "ns-a"})
        root = data["data"][0]["tree"]
        self.assertEqual(root.get("path"), "total_cost")
        self.assertEqual(self._cost(root), Decimal("160"))
        self.assertEqual(self._cost(self._find(root, "project")), Decimal("100"))
        self.assertEqual(self._cost(self._find(root, "overhead.platform_distributed")), Decimal("60"))
        total = data["meta"]["total"]
        self.assertEqual(Decimal(str(total["cost_value"])) + Decimal(str(total["distributed_cost"])), Decimal("160"))

    def test_max_depth_cuts_the_tree_and_keeps_the_sums(self):
        """filter[max_depth]=2: the root and its two children, with the sums of all the leaves."""
        root = self._get(view="tree", **{"filter[max_depth]": "2"})["data"][0]["tree"]
        self.assertEqual(self._cost(root), Decimal("200"))
        self.assertEqual([child["path"] for child in root["children"]], ["overhead", "project"])
        self.assertEqual(self._cost(self._find(root, "project")), Decimal("140"))
        self.assertEqual(self._cost(self._find(root, "overhead")), Decimal("60"))
        self.assertTrue(all(child["children"] == [] for child in root["children"]))

    def test_max_depth_for_a_project_rolls_up_its_leaves(self):
        """A project tree cut to three levels still adds up: its inner rows are derived from its leaves."""
        root = self._get(view="tree", **{"filter[project]": "ns-a", "filter[max_depth]": "3"})["data"][0]["tree"]
        self.assertEqual(self._cost(root), Decimal("160"))
        self.assertEqual(self._cost(self._find(root, "project.usage_cost")), Decimal("100"))
        self.assertEqual(self._cost(self._find(root, "overhead.platform_distributed")), Decimal("60"))
        self.assertIsNone(self._find(root, "project.usage_cost.ns-a.node-1.cpu"))

    def test_max_depth_flat_lists_the_cut_tree(self):
        """The flat view with filter[max_depth] lists the cut tree's nodes, once each, with their sums."""
        data = self._get(view="flat", **{"filter[max_depth]": "3"})
        rows = [row for group in data["data"] for row in group["values"]]
        self.assertEqual(
            [row["path"] for row in rows],
            ["total_cost", "overhead", "overhead.platform_distributed", "project", "project.usage_cost"],
        )
        costs = {row["path"]: self._cost(row) for row in rows}
        self.assertEqual(costs["total_cost"], Decimal("200"))
        self.assertEqual(costs["project.usage_cost"], Decimal("140"))
        self.assertEqual(costs["overhead.platform_distributed"], Decimal("60"))
        self.assertTrue(all("children" not in row for row in rows))
        total = data["meta"]["total"]
        self.assertEqual(Decimal(str(total["cost_value"])) + Decimal(str(total["distributed_cost"])), Decimal("200"))

    def test_exact_depth_is_rejected_with_the_tree_view(self):
        """filter[depth] drops the leaves the tree is built from: the tree view asks for filter[max_depth]."""
        query = urlencode({"view": "tree", "filter[depth]": "2"})
        response = APIClient().get(f"{reverse('ocp-cost-breakdown')}?{query}", **self.headers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("max_depth", str(response.data))

    def _metering(self, data, path):
        """A path's metering in the monthly bucket, from either view."""
        if "tree" in data["data"][0]:
            node = self._find(data["data"][0]["tree"], path)
        else:
            node = next(row for group in data["data"] for row in group["values"] if row["path"] == path)
        return {field: node.get(field) for field in ("metric", "unit", "metered_quantity", "rate_value")}

    def test_leaves_carry_their_metering(self):
        """A leaf has its meter, the period's quantity and its rate; inner nodes mix units and have none.

        ns-b's rate changed within the period, so it has no single rate (COST-7529).
        """
        for view in ("flat", "tree"):
            with self.subTest(view=view):
                data = self._get(view=view)
                ns_a = self._metering(data, "project.usage_cost.ns-a.node-1.cpu")
                self.assertEqual((ns_a["metric"], ns_a["unit"]), ("cpu_core_usage_per_hour", "core-hours"))
                self.assertEqual(Decimal(str(ns_a["metered_quantity"])), Decimal("50"))
                self.assertEqual(Decimal(str(ns_a["rate_value"])), Decimal("2"))
                ns_b = self._metering(data, "project.usage_cost.ns-b.node-1.cpu")
                self.assertEqual(Decimal(str(ns_b["metered_quantity"])), Decimal("15"))
                self.assertIsNone(ns_b["rate_value"])
                for path in ("total_cost", "project.usage_cost"):
                    self.assertEqual(set(self._metering(data, path).values()), {None}, path)

    def test_every_cost_model_metric_has_a_unit(self):
        """Leaves of any rate get a unit, GPU included (its metric definition is behind a flag)."""
        for metric in METRIC_CHOICES:
            with self.subTest(metric=metric):
                self.assertTrue(OCPCostBreakdownView._unit(metric))
        self.assertEqual(OCPCostBreakdownView._unit("gpu_cost_per_month"), "gpu-month")

    def test_costs_are_converted_to_the_requested_currency(self):
        """Every amount and meta.total use the handler's exchange rate (QE plan BD-33).

        The handler resolves the rate from the source's cost model currency per month; a rate of 2
        for the test source stands in for it. Before the fix the breakdown summed the stored,
        unconverted amounts while meta.currency named the requested currency.
        """
        rates = {
            "exchange_rate": Case(
                When(source_uuid=self.ocp_provider_uuid, then=Value(Decimal("2"))),
                default=Value(Decimal("1")),
                output_field=DecimalField(),
            ),
            "infra_exchange_rate": Value(Decimal("1"), output_field=DecimalField()),
        }
        with patch.object(OCPReportQueryHandler, "exchange_rate_annotation_dict", new=property(lambda _: rates)):
            for view in ("flat", "tree"):
                with self.subTest(view=view):
                    data = self._get(view=view)
                    total = data["meta"]["total"]
                    self.assertEqual(Decimal(str(total["cost_value"])), Decimal("280"))
                    self.assertEqual(Decimal(str(total["distributed_cost"])), Decimal("120"))
                    if view == "tree":
                        root = data["data"][0]["tree"]
                        self.assertEqual(self._cost(root), Decimal("400"))
                        leaf = self._find(root, "project.usage_cost.ns-a.node-1.cpu")
                        self.assertEqual(self._cost(leaf), Decimal("200"))
                        # The rate is converted like the costs; the quantity is not.
                        self.assertEqual(Decimal(str(leaf["rate_value"])), Decimal("4"))
                        self.assertEqual(Decimal(str(leaf["metered_quantity"])), Decimal("50"))
                    else:
                        leaf = next(
                            row
                            for group in data["data"]
                            for row in group["values"]
                            if row["path"] == "project.usage_cost.ns-a.node-1.cpu"
                        )
                        self.assertEqual(self._cost(leaf), Decimal("200"))
