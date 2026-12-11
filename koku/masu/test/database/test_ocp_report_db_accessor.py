#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test the OCPReportDBAccessor utility object."""
import logging
import pkgutil
import random
import uuid
from collections import defaultdict
from datetime import datetime
from datetime import timedelta
from decimal import Decimal
from unittest.mock import call
from unittest.mock import Mock
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.db import DatabaseError
from django.db import IntegrityError
from django.db import OperationalError
from django.db import transaction
from django.db.models import F
from django.db.models import Max
from django.db.models import Min
from django.db.models import Q
from django.db.models import Sum
from django.test import override_settings
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django_tenants.utils import schema_context
from model_bakery import baker
from trino.exceptions import TrinoExternalError
from trino.exceptions import TrinoUserError

from api.metrics import constants as metric_constants
from api.provider.models import Provider
from api.report.test.util.constants import OCP_PVC_LABELS
from koku.database_exc import ExtendedDBException
from koku.trino_database import TrinoHiveMetastoreError
from koku.trino_database import TrinoStatementExecError
from masu.database import OCP_REPORT_TABLE_MAP
from masu.database.ocp_report_db_accessor import OCPReportDBAccessor
from masu.test import MasuTestCase
from masu.util.common import SummaryRangeConfig
from reporting.models import OCPUsageLineItemDailySummary
from reporting.provider.all.models import EnabledTagKeys
from reporting.provider.all.models import TagMapping
from reporting.provider.ocp.models import COST_BREAKDOWN_UI_SUMMARY_TABLE
from reporting.provider.ocp.models import OCPCluster
from reporting.provider.ocp.models import OCPNode
from reporting.provider.ocp.models import OCPProject
from reporting.provider.ocp.models import OCPPVC
from reporting.provider.ocp.models import OCPUsageReportPeriod
from reporting.provider.ocp.models import UI_SUMMARY_TABLES

LOG = logging.getLogger(__name__)


class OCPReportDBAccessorTest(MasuTestCase):
    """Test Cases for the OCPReportDBAccessor object."""

    def setUp(self):
        """Set up a test with database objects."""
        super().setUp()

        self.accessor = OCPReportDBAccessor(schema=self.schema)

        self.cluster_id = "testcluster"
        self.ocp_provider_uuid = self.ocp_provider.uuid

    @patch.object(OCPReportDBAccessor, "_prepare_and_execute_raw_sql_query")
    def test_populate_usage_costs_materializes_node_aggregate(self, mock_execute):
        """Keep the node aggregate out of the outer join's repeated execution path."""
        with self.accessor as acc:
            acc.populate_usage_costs(
                "Infrastructure",
                {metric_constants.OCP_METRIC_CPU_CORE_EFFECTIVE_USAGE_HOUR: Decimal("0.3")},
                "cpu",
                self.start_date,
                self.start_date,
                self.ocp_provider_uuid,
                1,
            )

        sql = mock_execute.call_args.args[1]
        self.assertEqual(sql.count("WITH cte_node_cost AS MATERIALIZED ("), 1)
        self.assertIn("LEFT JOIN cte_node_cost", sql)

    def test_get_usage_period_query_by_provider(self):
        """Test that periods are returned filtered by provider."""
        with self.accessor as acc:
            provider_uuid = self.ocp_provider_uuid
            period_query = acc.get_usage_period_query_by_provider(provider_uuid)
            periods = period_query.all()
            self.assertGreater(len(periods), 0)
            period = periods[0]
            self.assertEqual(period.provider_id, provider_uuid)

    def test_report_periods_for_provider_uuid(self):
        """Test that periods are returned filtered by provider id and start date."""
        with self.accessor as acc:
            provider_uuid = self.ocp_provider_uuid
            reporting_period = OCPUsageReportPeriod.objects.filter(provider=self.ocp_provider_uuid).first()
            start_date = str(reporting_period.report_period_start)
            period = acc.report_periods_for_provider_uuid(provider_uuid, start_date)
            self.assertEqual(period.provider_id, provider_uuid)

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.delete_ocp_hive_partition_by_day")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_populate_line_item_daily_summary_table_trino(self, mock_execute, *args):
        """
        Test that OCP trino processing calls executescript
        """
        start_date = self.dh.this_month_start
        end_date = self.dh.next_month_start
        cluster_id = "ocp-cluster"
        cluster_alias = "OCP FTW"
        report_period_id = 1
        source = self.provider_uuid
        with self.accessor as acc:
            acc.populate_line_item_daily_summary_table_trino(
                start_date,
                end_date,
                report_period_id,
                cluster_id,
                cluster_alias,
                source,
            )
            mock_execute.assert_called()

    def test_ocp_daily_summary_sql_zero_pads_month_day_partitions(self):
        """COST-8094: Hive month/day writes are flag-gated; reads use dual-format month."""
        sql_template = pkgutil.get_data(
            "masu.database",
            "trino_sql/openshift/reporting_ocpusagelineitem_daily_summary.sql",
        ).decode("utf-8")
        self.assertIn("zero_pad_hive_partitions", sql_template)
        self.assertIn("lpad(cast(month(pua.usage_start) as varchar), 2, '0') as month", sql_template)
        self.assertIn("cast(month(pua.usage_start) as varchar) as month", sql_template)
        self.assertNotIn("lpad(lids.month, 2, '0') = {{month}}", sql_template)
        self.assertIn(
            "lids.month IN ({{month}}, CAST(CAST({{month}} AS integer) AS varchar))",
            sql_template,
        )

    @patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    @patch.object(OCPReportDBAccessor, "delete_ocp_hive_partition_by_day")
    @patch.object(OCPReportDBAccessor, "_execute_trino_multipart_sql_query")
    def test_populate_line_item_daily_summary_passes_padded_and_legacy_days(self, mock_exec, mock_delete, *_mocks):
        """COST-8094: read filters get padded + legacy days; delete keeps padded-only."""
        start_date = self.dh.this_month_start
        end_date = self.dh.this_month_start.replace(day=5)
        with self.accessor as acc:
            acc.populate_line_item_daily_summary_table_trino(
                start_date, end_date, 1, "cluster", "alias", self.provider_uuid
            )
        bind_params = mock_exec.call_args.kwargs.get("bind_params") or mock_exec.call_args[1].get("bind_params", {})
        days = bind_params.get("days")
        self.assertEqual(
            days,
            ("1", "01", "2", "02", "3", "03", "4", "04", "5", "05"),
        )
        self.assertTrue(bind_params.get("zero_pad_hive_partitions"))
        mock_delete.assert_called_once()
        delete_days = mock_delete.call_args.args[0]
        self.assertEqual(delete_days, ("01", "02", "03", "04", "05"))

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    def test_populate_line_item_daily_summary_table_trino_exception_warn(self, mock_table_exists):
        """
        Test that a warning is logged when a TrinoStatementExecError is raised because
        a partion already exists.
        """

        start_date = self.dh.this_month_start
        end_date = self.dh.next_month_start
        cluster_id = "ocp-cluster"
        cluster_alias = "OCP FTW"
        report_period_id = 1
        source = self.provider_uuid
        message = "One or more Partitions Already exist"
        with (
            patch.object(self.accessor, "delete_ocp_hive_partition_by_day"),
            patch.object(self.accessor, "_execute_trino_multipart_sql_query") as mock_sql_query,
            self.accessor as acc,
            self.assertLogs("masu.database.ocp_report_db_accessor", level="WARN") as logger,
        ):
            trino_error = TrinoUserError(
                {
                    "errorType": "USER_ERROR",
                    "errorName": "ALREADY_EXISTS",
                    "message": message,
                }
            )
            mock_sql_query.side_effect = TrinoStatementExecError("SELECT * from table", 1, {}, trino_error)

            acc.populate_line_item_daily_summary_table_trino(
                start_date,
                end_date,
                report_period_id,
                cluster_id,
                cluster_alias,
                source,
            )

        self.assertIn(
            f"WARNING:masu.database.ocp_report_db_accessor:{{'message': '{message}'",
            logger.output[0],
        )

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    def test_populate_line_item_daily_summary_table_trino_exception(self, mock_table_exists):
        """
        Test that a TrinoStatementExecError is raised for errors that are not partition related.
        """

        start_date = self.dh.this_month_start
        end_date = self.dh.next_month_start
        cluster_id = "ocp-cluster"
        cluster_alias = "OCP FTW"
        report_period_id = 1
        source = self.provider_uuid
        with (
            patch.object(self.accessor, "delete_ocp_hive_partition_by_day"),
            patch.object(self.accessor, "_execute_trino_multipart_sql_query") as mock_sql_query,
            self.accessor as acc,
            self.assertRaisesRegex(TrinoStatementExecError, "Something went wrong"),
        ):
            trino_error = TrinoExternalError(
                {
                    "errorType": "EXTERNAL",
                    "errorName": "SOME_EXTERNAL_PROBLEM",
                    "message": "Something went wrong",
                }
            )
            mock_sql_query.side_effect = TrinoStatementExecError("SELECT * from table", 1, {}, trino_error)

            acc.populate_line_item_daily_summary_table_trino(
                start_date,
                end_date,
                report_period_id,
                cluster_id,
                cluster_alias,
                source,
            )

    def test_populate_tag_based_usage_costs(self):  # noqa: C901
        """
        Test that the usage costs are updated when tag values are passed in.
        This test runs for both Infrastructure and Supplementary cost types
        as well as all 6 metrics that apply to this update
        and uses subtests that will identify the metric, the tag value, the line item id, and the cost type if it fails.
        """
        # set up the key value pairs to test and the map for cost type and the fields it needs
        key_value_pairs = {"app": ["banking", "mobile", "weather"]}
        cost_type = {
            "cpu_core_usage_per_hour": ["cpu", "pod_usage_cpu_core_hours"],
            "cpu_core_request_per_hour": ["cpu", "pod_request_cpu_core_hours"],
            "memory_gb_usage_per_hour": ["memory", "pod_usage_memory_gigabyte_hours"],
            "memory_gb_request_per_hour": [
                "memory",
                "pod_request_memory_gigabyte_hours",
            ],
            "storage_gb_usage_per_month": [
                "storage",
                "persistentvolumeclaim_usage_gigabyte_months",
            ],
            "storage_gb_request_per_month": [
                "storage",
                "volume_request_storage_gigabyte_months",
            ],
        }
        start_date = self.dh.this_month_start
        end_date = self.dh.this_month_end
        self.cluster_id = "OCP-on-AWS"
        with self.accessor as acc:
            # define the two usage types to test
            usage_types = ("Infrastructure", "Supplementary")
            for usage_type in usage_types:
                # create dictionaries for rates
                for cost, usage_fields in cost_type.items():
                    if usage_fields[0] == "cpu":
                        cost_term = "cost_model_cpu_cost"
                    elif usage_fields[0] == "memory":
                        cost_term = "cost_model_memory_cost"
                    elif usage_fields[0] == "storage":
                        cost_term = "cost_model_volume_cost"
                    rate_costs = {}
                    # go through and populate values for the key value pairs for this usage and cost type
                    node_tag_rates = {}
                    for key, values in key_value_pairs.items():
                        values_dict = {}
                        for value in values:
                            node_rate = random.randrange(1, 100)
                            values_dict[value] = node_rate
                        node_tag_rates[key] = values_dict
                    rate_costs[cost] = node_tag_rates
                    # define the arguments for the function based on what usage type needs to be tested
                    if usage_type == "Infrastructure":
                        infrastructure_rates = rate_costs
                        supplementary_rates = {}
                    else:
                        infrastructure_rates = {}
                        supplementary_rates = rate_costs
                    # get the three querysets to be evaluated based on the pod_labels
                    banking_qset = (
                        OCPUsageLineItemDailySummary.objects.filter(
                            cluster_id=self.cluster_id,
                            pod_labels__contains={"app": "banking"},
                        )
                        .values("usage_start")
                        .annotate(
                            cost=Sum(cost_term),
                            usage=Sum(usage_fields[1]),
                        )
                    )
                    mobile_qset = (
                        OCPUsageLineItemDailySummary.objects.filter(
                            cluster_id=self.cluster_id,
                            pod_labels__contains={"app": "mobile"},
                        )
                        .values("usage_start")
                        .annotate(
                            cost=Sum(cost_term),
                            usage=Sum(usage_fields[1]),
                        )
                    )
                    weather_qset = (
                        OCPUsageLineItemDailySummary.objects.filter(
                            cluster_id=self.cluster_id,
                            pod_labels__contains={"app": "weather"},
                        )
                        .values("usage_start")
                        .annotate(
                            cost=Sum(cost_term),
                            usage=Sum(usage_fields[1]),
                        )
                    )

                    # populate a results dictionary for each item in the querysets using the cost before the update
                    initial_results_dict = defaultdict(dict)
                    mapper = {
                        "banking": (banking_qset, {"app": "banking"}),
                        "mobile": (mobile_qset, {"app": "mobile"}),
                        "weather": (weather_qset, {"app": "weather"}),
                    }
                    for word, qset_tuple in mapper.items():
                        qset = qset_tuple[0]
                        for entry in qset:
                            # For each label, by date store the usage, cost
                            initial_results_dict[word][entry.get("usage_start")] = (
                                entry.get("usage") or 0,
                                entry.get("cost") or 0,
                            )

                    # Clean up Tag rows created by prior loop iterations to avoid polluting initial values.
                    OCPUsageLineItemDailySummary.objects.filter(
                        cluster_id=self.cluster_id, monthly_cost_type="Tag"
                    ).delete()

                    acc.populate_tag_usage_costs(
                        infrastructure_rates,
                        supplementary_rates,
                        start_date,
                        end_date,
                        self.cluster_id,
                    )

                    labels_field = "volume_labels" if usage_fields[0] == "storage" else "pod_labels"
                    for value, rate in rate_costs.get(cost).get("app").items():
                        rtu_qset = (
                            OCPUsageLineItemDailySummary.objects.filter(
                                cluster_id=self.cluster_id,
                                monthly_cost_type="Tag",
                                cost_model_rate_type=usage_type,
                                **{f"{labels_field}__contains": {"app": value}},
                            )
                            .values("usage_start")
                            .annotate(cost=Sum(cost_term))
                        )
                        rtu_costs = {entry["usage_start"]: float(entry["cost"]) for entry in rtu_qset}

                        for day, vals in initial_results_dict.get(value).items():
                            with self.subTest(
                                msg=f"Metric: {cost}, Value: {value}, usage_type: {usage_type}, id: {day}"
                            ):
                                if day >= start_date.date():
                                    expected_cost = float(vals[0] * rate)
                                else:
                                    expected_cost = 0
                                actual_cost = rtu_costs.get(day, 0)
                                self.assertAlmostEqual(actual_cost, expected_cost)

    def test_populate_tag_based_default_usage_costs(self):  # noqa: C901
        """Test that the usage costs are updated correctly when default tag values are passed in."""
        # set up the key value pairs to test and the map for cost type and the fields it needs
        cost_type = {
            "cpu_core_usage_per_hour": ["cpu", "pod_usage_cpu_core_hours"],
            "cpu_core_request_per_hour": ["cpu", "pod_request_cpu_core_hours"],
            "memory_gb_usage_per_hour": ["memory", "pod_usage_memory_gigabyte_hours"],
            "memory_gb_request_per_hour": [
                "memory",
                "pod_request_memory_gigabyte_hours",
            ],
            "storage_gb_usage_per_month": [
                "storage",
                "persistentvolumeclaim_usage_gigabyte_months",
            ],
            "storage_gb_request_per_month": [
                "storage",
                "volume_request_storage_gigabyte_months",
            ],
        }
        start_date = self.dh.this_month_start
        end_date = self.dh.this_month_end
        self.cluster_id = "OCP-on-AWS"
        with self.accessor as acc:
            # define the two usage types to test
            usage_types = ("Infrastructure", "Supplementary")
            for usage_type in usage_types:
                # create dictionaries for rates
                for cost, usage_fields in cost_type.items():
                    if usage_fields[0] == "cpu":
                        cost_term = "cost_model_cpu_cost"
                    elif usage_fields[0] == "memory":
                        cost_term = "cost_model_memory_cost"
                    elif usage_fields[0] == "storage":
                        cost_term = "cost_model_volume_cost"
                    rate_costs = {}
                    """
                    {
                        'cpu_core_usage_per_hour': {
                            'app': {
                                'default_value': '100.0000000000', 'defined_keys': ['far', 'manager', 'walk']
                        }
                    }
                    """

                    rate_costs[cost] = {
                        "app": {
                            "default_value": random.randrange(1, 100),
                            "defined_keys": ["mobile", "banking"],
                        }
                    }
                    # define the arguments for the function based on what usage type needs to be tested
                    if usage_type == "Infrastructure":
                        infrastructure_rates = rate_costs
                        supplementary_rates = {}
                    else:
                        infrastructure_rates = {}
                        supplementary_rates = rate_costs
                    # get the three querysets to be evaluated based on the pod_labels
                    banking_qset = (
                        OCPUsageLineItemDailySummary.objects.filter(
                            cluster_id=self.cluster_id,
                            pod_labels__contains={"app": "banking"},
                        )
                        .values("usage_start")
                        .annotate(
                            cost=Sum(cost_term),
                            usage=Sum(usage_fields[1]),
                        )
                    )
                    mobile_qset = (
                        OCPUsageLineItemDailySummary.objects.filter(
                            cluster_id=self.cluster_id,
                            pod_labels__contains={"app": "mobile"},
                        )
                        .values("usage_start")
                        .annotate(
                            usage=Sum(usage_fields[1]),
                            cost=Sum(cost_term),
                        )
                    )
                    weather_qset = (
                        OCPUsageLineItemDailySummary.objects.filter(
                            cluster_id=self.cluster_id,
                            pod_labels__contains={"app": "weather"},
                        )
                        .values("usage_start")
                        .annotate(
                            usage=Sum(usage_fields[1]),
                            cost=Sum(cost_term),
                        )
                    )

                    # populate a results dictionary for each item in the querysets using the cost before the update
                    initial_results_dict = defaultdict(dict)
                    mapper = {
                        "banking": banking_qset,
                        "mobile": mobile_qset,
                        "weather": weather_qset,
                    }
                    for word, qset in mapper.items():
                        for entry in qset:
                            # For each label, by date store the usage, cost
                            initial_results_dict[word][entry.get("usage_start")] = (
                                entry.get("usage") or 0,
                                entry.get("cost") or 0,
                            )

                    # Clean up Tag rows created by prior loop iterations to avoid polluting initial values.
                    OCPUsageLineItemDailySummary.objects.filter(
                        cluster_id=self.cluster_id, monthly_cost_type="Tag"
                    ).delete()

                    acc.populate_tag_usage_default_costs(
                        infrastructure_rates,
                        supplementary_rates,
                        start_date,
                        end_date,
                        self.cluster_id,
                    )

                    labels_field = "volume_labels" if usage_fields[0] == "storage" else "pod_labels"
                    tag_values = ["banking", "mobile", "weather"]
                    for value in tag_values:
                        rtu_qset = (
                            OCPUsageLineItemDailySummary.objects.filter(
                                cluster_id=self.cluster_id,
                                monthly_cost_type="Tag",
                                cost_model_rate_type=usage_type,
                                **{f"{labels_field}__contains": {"app": value}},
                            )
                            .values("usage_start")
                            .annotate(cost=Sum(cost_term))
                        )
                        rtu_costs = {entry["usage_start"]: float(entry["cost"]) for entry in rtu_qset}

                        for day, vals in initial_results_dict.get(value).items():
                            with self.subTest(
                                msg=f"Metric: {cost}, Value: {value}, usage_type: {usage_type}, day: {day}"
                            ):
                                if value == "banking" or value == "mobile":
                                    expected_cost = 0
                                else:
                                    if day >= start_date.date():
                                        rate = rate_costs.get(cost).get("app").get("default_value")
                                        expected_cost = float(vals[0] * rate)
                                    else:
                                        expected_cost = 0
                                actual_cost = rtu_costs.get(day, 0)
                                self.assertAlmostEqual(actual_cost, expected_cost)

    def test_table_properties(self):
        self.assertEqual(self.accessor.line_item_daily_summary_table, OCPUsageLineItemDailySummary)

    def test_table_map(self):
        self.assertEqual(self.accessor._table_map, OCP_REPORT_TABLE_MAP)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_get_ocp_infrastructure_map_trino(self, mock_trino):
        """Test that Trino is used to find matched tags."""
        subtests = ["aws", "gcp", "azure"]
        mock_trino.side_effect = [True, True, [["test", "test", "test"]]] * len(subtests)
        for p_type_var_substring in subtests:
            with self.subTest(p_type_var_substring=p_type_var_substring):
                kwargs = {
                    "start_date": self.dh.this_month_start.date(),
                    "end_date": self.dh.this_month_end.date(),
                    f"{p_type_var_substring}_provider_uuid": uuid.uuid4(),
                }
                accessor = OCPReportDBAccessor(schema=self.schema)
                result = accessor.get_ocp_infrastructure_map_trino(**kwargs)
                self.assertEqual(result, {"test": ("test", "test")})

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_get_ocp_infrastructure_map_trino_table_does_not_exist(self, table_exists):
        """Test trino returns empty dict if table does not exit"""
        subtests = ["aws", "gcp", "azure"]
        table_exists.side_effect = [True, False] * len(subtests)
        for p_type_var_substring in subtests:
            with self.subTest(p_type_var_substring=p_type_var_substring):
                kwargs = {
                    "start_date": self.dh.this_month_start.date(),
                    "end_date": self.dh.this_month_end.date(),
                    f"{p_type_var_substring}_provider_uuid": uuid.uuid4(),
                }
                accessor = OCPReportDBAccessor(schema=self.schema)
                result = accessor.get_ocp_infrastructure_map_trino(**kwargs)
                self.assertEqual(result, {})

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_projects_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_nodes_trino")
    def test_populate_openshift_cluster_information_tables(
        self, mock_get_nodes, mock_get_pvcs, mock_get_projects, mock_table
    ):
        """Test that we populate cluster info."""
        nodes = ["test_node_1", "test_node_2"]
        resource_ids = ["id_1", "id_2"]
        capacity = [1, 1]
        volumes = ["vol_1", "vol_2"]
        pvcs = ["pvc_1", "pvc_2"]
        csi_volume_handles = ["csi1", "csi2"]
        projects = ["project_1", "project_2"]
        roles = ["master", "worker"]
        arches = ["arm64", "amd64"]
        mock_get_nodes.return_value = zip(nodes, resource_ids, capacity, roles, arches)
        mock_get_pvcs.return_value = zip(volumes, pvcs, csi_volume_handles)
        mock_get_projects.return_value = projects
        mock_table.return_value = True
        cluster_id = uuid.uuid4()
        cluster_alias = "test-cluster-1"

        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()

        with self.accessor as acc:
            cluster = acc.populate_cluster_table(self.aws_provider, cluster_id, cluster_alias)
            OCPPVC.objects.get_or_create(
                persistent_volume_claim=pvcs[0],
                persistent_volume=volumes[0],
                cluster=cluster,
            )
            acc.populate_openshift_cluster_information_tables(
                self.aws_provider, cluster_id, cluster_alias, start_date, end_date
            )

            self.assertIsNotNone(OCPCluster.objects.filter(cluster_id=cluster_id).first())
            for node in nodes:
                db_node = OCPNode.objects.filter(node=node).first()
                self.assertIsNotNone(db_node)
                self.assertIsNotNone(db_node.node)
                self.assertIsNotNone(db_node.resource_id)
                self.assertIsNotNone(db_node.node_capacity_cpu_cores)
                self.assertIsNotNone(db_node.cluster_id)
                self.assertIsNotNone(db_node.node_role)
            for pvc in pvcs:
                self.assertIsNotNone(OCPPVC.objects.filter(persistent_volume_claim=pvc).first())
            for project in projects:
                self.assertIsNotNone(OCPProject.objects.filter(project=project).first())

            mock_table.reset_mock()
            mock_get_pvcs.reset_mock()
            mock_table.return_value = False

            acc.populate_openshift_cluster_information_tables(
                self.ocp_provider, cluster_id, cluster_alias, start_date, end_date
            )
            mock_get_pvcs.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_projects_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_pvcs_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_nodes_trino")
    def test_get_openshift_topology_for_multiple_providers(
        self, mock_get_nodes, mock_get_pvcs, mock_get_projects, mock_table
    ):
        """Test that OpenShift topology is populated."""
        nodes = ["test_node_1", "test_node_2"]
        resource_ids = ["id_1", "id_2"]
        capacity = [1, 1]
        volumes = ["vol_1", "vol_2"]
        pvcs = ["pvc_1", "pvc_2"]
        csi_volume_handles = ["csi1", "csi2"]
        projects = ["project_1", "project_2"]
        roles = ["master", "worker"]
        arches = ["arm64", "amd63"]
        mock_get_nodes.return_value = zip(nodes, resource_ids, capacity, roles, arches)
        mock_get_pvcs.return_value = zip(volumes, pvcs, csi_volume_handles)
        mock_get_projects.return_value = projects
        mock_table.return_value = True
        cluster_id = str(uuid.uuid4())
        cluster_alias = "test-cluster-1"

        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()

        with self.accessor as acc:
            # Using the aws_provider to short cut this test instead of creating a brand
            # new provider. The OCP providers already have data, and can't be used here
            acc.populate_openshift_cluster_information_tables(
                self.aws_provider, cluster_id, cluster_alias, start_date, end_date
            )

            cluster = OCPCluster.objects.filter(cluster_id=cluster_id).first()
            nodes = OCPNode.objects.filter(cluster=cluster).all()
            pvcs = OCPPVC.objects.filter(cluster=cluster).all()
            projects = OCPProject.objects.filter(cluster=cluster).all()
            topology = acc.get_openshift_topology_for_multiple_providers([self.aws_provider_uuid])
            self.assertEqual(len(topology), 1)
            topo = topology[0]
            self.assertEqual(topo.get("cluster_id"), cluster_id)
            self.assertEqual(nodes.count(), len(topo.get("nodes")))
            for node in nodes:
                self.assertIn(node.node, topo.get("nodes"))
            for pvc in pvcs:
                self.assertIn(pvc.persistent_volume_claim, topo.get("persistent_volume_claims"))
                self.assertIn(pvc.persistent_volume, topo.get("persistent_volumes"))
                self.assertIn(pvc.csi_volume_handle, topo.get("csi_volume_handle"))
            for project in projects:
                self.assertIn(project.project, topo.get("projects"))

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_pvcs_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_nodes_trino")
    def test_get_filtered_openshift_topology_for_multiple_providers(self, mock_get_nodes, mock_get_pvcs, mock_table):
        """Test that OpenShift topology is populated."""
        nodes = ["test_node_1", "test_node_2"]
        resource_ids = ["id_1", "id_2"]
        capacity = [1, 1]
        volumes = ["vol_1", "vol_2"]
        pvcs = ["pvc_1", "pvc_2"]
        roles = ["master", "worker"]
        mock_get_nodes.return_value = zip(nodes, resource_ids, capacity, roles)
        mock_get_pvcs.return_value = zip(volumes, pvcs)
        mock_table.return_value = True
        cluster_id = str(uuid.uuid4())
        cluster_alias = "test-cluster-1"

        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()

        with self.accessor as acc:
            cluster = OCPCluster(
                cluster_id=cluster_id,
                cluster_alias=cluster_alias,
                provider_id=self.gcp_provider_uuid,
            )
            cluster.save()
            topology = acc.get_filtered_openshift_topology_for_multiple_providers(
                [self.gcp_provider_uuid], start_date, end_date
            )
            self.assertEqual(len(topology), 1)
            topo = topology[0]
            self.assertEqual(topo.get("cluster_id"), cluster_id)
            self.assertEqual(len(nodes), len(topo.get("nodes")))
            for node in nodes:
                self.assertIn(node, topo.get("nodes"))
            for volume in volumes:
                self.assertIn(volume, topo.get("persistent_volumes"))

    def test_populate_node_table_update_role(self):
        """Test that populating the node table for an entry that previously existed fills the node role correctly."""
        node_info = ["node_role_test_node", "node_role_test_id", 1, "worker", "arm64"]
        cluster_id = str(uuid.uuid4())
        cluster_alias = "node_role_test"
        with self.accessor as acc:
            cluster = acc.populate_cluster_table(self.aws_provider, cluster_id, cluster_alias)
            node = OCPNode.objects.create(
                node=node_info[0],
                resource_id=node_info[1],
                node_capacity_cpu_cores=node_info[2],
                cluster=cluster,
            )
            self.assertIsNone(node.node_role)
            acc.populate_node_table(cluster, [node_info])
            node = OCPNode.objects.get(
                node=node_info[0],
                resource_id=node_info[1],
                node_capacity_cpu_cores=node_info[2],
                cluster=cluster,
            )
            self.assertEqual(node.node_role, node_info[3])

    def test_populate_node_table_update_arch(self):
        """Test that populating the node table for an entry that previously existed fills the arch correctly."""
        node_info = ["node_role_test_node", "node_role_test_id", 1, "worker", "arm64"]
        cluster_id = str(uuid.uuid4())
        cluster_alias = "node_role_test"
        with self.accessor as acc:
            cluster = acc.populate_cluster_table(self.aws_provider, cluster_id, cluster_alias)
            node = OCPNode.objects.create(
                node=node_info[0],
                resource_id=node_info[1],
                node_capacity_cpu_cores=node_info[2],
                cluster=cluster,
                node_role=node_info[3],
            )
            self.assertEqual(node.node_role, node_info[3])
            self.assertIsNone(node.architecture)
            acc.populate_node_table(cluster, [node_info])
            node = OCPNode.objects.get(
                node=node_info[0],
                resource_id=node_info[1],
                node_capacity_cpu_cores=node_info[2],
                cluster=cluster,
            )
            self.assertEqual(node.architecture, node_info[4])

    def test_populate_cluster_table_update_cluster_alias(self):
        """Test updating cluster alias for entry in the cluster table."""
        cluster_id = str(uuid.uuid4())
        cluster_alias = "cluster_alias"
        new_cluster_alias = "new_cluster_alias"
        with self.accessor as acc:
            acc.populate_cluster_table(self.aws_provider, cluster_id, cluster_alias)
            cluster = OCPCluster.objects.filter(cluster_id=cluster_id).first()
            self.assertEqual(cluster.cluster_alias, cluster_alias)
            acc.populate_cluster_table(self.aws_provider, cluster_id, new_cluster_alias)
            cluster = OCPCluster.objects.filter(cluster_id=cluster_id).first()
            self.assertEqual(cluster.cluster_alias, new_cluster_alias)

    def test_populate_cluster_table_delete_duplicates(self):
        """Test updating cluster alias for duplicate entry in the cluster table."""
        cluster_id = str(uuid.uuid4())
        new_cluster_alias = "new_cluster_alias"
        with self.accessor as acc:
            acc.populate_cluster_table(self.aws_provider, cluster_id, "cluster_alias")
            # Forcefully create a second entry
            OCPCluster.objects.get_or_create(
                cluster_id=cluster_id,
                cluster_alias=self.aws_provider.name,
                provider_id=self.aws_provider_uuid,
            )
            acc.populate_cluster_table(self.aws_provider, cluster_id, new_cluster_alias)
            clusters = OCPCluster.objects.filter(cluster_id=cluster_id)
            self.assertEqual(len(clusters), 1)
            cluster = clusters.first()
            self.assertEqual(cluster.cluster_alias, new_cluster_alias)

    def test_populate_node_table_second_time_no_change(self):
        """Test that populating the node table for an entry a second time does not duplicate entries."""
        node_info = ["node_role_test_node", "node_role_test_id", 1, "worker", "arm64"]
        cluster_id = str(uuid.uuid4())
        cluster_alias = "node_role_test"
        with self.accessor as acc:
            cluster = acc.populate_cluster_table(self.aws_provider, cluster_id, cluster_alias)
            acc.populate_node_table(cluster, [node_info])
            node_count = OCPNode.objects.filter(
                node=node_info[0],
                resource_id=node_info[1],
                node_capacity_cpu_cores=node_info[2],
                cluster=cluster,
            ).count()
            self.assertEqual(node_count, 1)
            acc.populate_node_table(cluster, [node_info])
            node_count = OCPNode.objects.filter(
                node=node_info[0],
                resource_id=node_info[1],
                node_capacity_cpu_cores=node_info[2],
                cluster=cluster,
            ).count()
            self.assertEqual(node_count, 1)

    @patch(
        "reporting.provider.ocp.models.OCPPVC.objects.create",
        side_effect=IntegrityError,
    )
    @patch("masu.database.ocp_report_db_accessor.LOG.warning")
    def test_populate_pvc_table_handles_integrity_error(self, mock_log, mock_create):
        """Test that populating OCPPVC table handles IntegrityError exception."""

        pvcs = ["pvc_1", "pvc_2"]
        cluster_id = uuid.uuid4()
        cluster_alias = "test-cluster-1"

        with self.accessor as accessor:
            cluster = accessor.populate_cluster_table(self.ocp_provider, cluster_id, cluster_alias)
            accessor.populate_pvc_table(cluster, pvcs)

            mock_create.assert_called()
            self.assertTrue(
                any("IntegrityError raised when creating pvc" in str(call) for call in mock_log.call_args_list)
            )

    def test_delete_infrastructure_raw_cost_from_daily_summary(self):
        """Test that infra raw cost is deleted."""
        with self.accessor as acc:
            start_date = self.dh.this_month_start.date()
            end_date = self.dh.this_month_end.date()
            report_period = acc.report_periods_for_provider_uuid(self.ocpaws_provider_uuid, start_date)
            report_period_id = report_period.id
            count = OCPUsageLineItemDailySummary.objects.filter(
                report_period_id=report_period_id,
                usage_start__gte=start_date,
                infrastructure_raw_cost__gt=0,
            ).count()
            self.assertNotEqual(count, 0)
            acc.delete_infrastructure_raw_cost_from_daily_summary(
                self.ocpaws_provider_uuid, report_period_id, start_date, end_date
            )
            count = OCPUsageLineItemDailySummary.objects.filter(
                report_period_id=report_period_id,
                usage_start__gte=start_date,
                infrastructure_raw_cost__gt=0,
            ).count()
            self.assertEqual(count, 0)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.table_exists_trino")
    @patch("masu.database.report_db_accessor_base.trino_db.connect")
    @patch("time.sleep", return_value=None)
    def test_delete_ocp_hive_partition_by_day(self, mock_sleep, mock_connect, mock_table_exists, mock_schema_exists):
        """Test that deletions work with retries."""
        mock_schema_exists.return_value = False
        self.accessor.delete_ocp_hive_partition_by_day([1], self.ocp_provider_uuid, self.ocp_provider_uuid, "2022")
        mock_connect.assert_not_called()

        mock_connect.reset_mock()

        mock_schema_exists.return_value = True
        attrs = {"cursor.side_effect": TrinoExternalError({"errorName": "HIVE_METASTORE_ERROR"})}
        mock_connect.return_value = Mock(**attrs)

        with self.assertRaises(TrinoHiveMetastoreError):
            self.accessor.delete_ocp_hive_partition_by_day([1], self.aws_provider_uuid, self.ocp_provider_uuid, "2022")

        mock_connect.assert_called()
        self.assertEqual(mock_connect.call_count, settings.HIVE_PARTITION_DELETE_RETRIES)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.table_exists_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_delete_hive_partitions_by_source_success(self, mock_trino, mock_table_exist):
        """Test that deletions work with retries."""
        result = self.accessor.delete_hive_partitions_by_source("table", "partition_column", self.ocp_provider_uuid)
        mock_trino.assert_called()
        self.assertTrue(result)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.table_exists_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_find_expired_trino_partitions_success(self, mock_trino, mock_table_exist):
        """Test that deletions work with retries."""
        result = self.accessor.find_expired_trino_partitions("table", "source_column", "2024-06-01")
        mock_trino.assert_called()
        self.assertTrue(result)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_find_expired_trino_partitions_no_schema(self, mock_trino, mock_schema):
        """Test that deletions work with retries."""
        mock_schema.return_value = False
        result = self.accessor.find_expired_trino_partitions("table", "source_column", "2024-06-01")
        mock_trino.assert_not_called()
        self.assertFalse(result)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.table_exists_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_find_expired_trino_partitions_no_table(self, mock_trino, mock_table_exist, mock_schema):
        """Test that deletions work with retries."""
        mock_schema.return_value = True
        mock_table_exist.return_value = False
        result = self.accessor.find_expired_trino_partitions("table", "source_column", "2024-06-01")
        mock_trino.assert_not_called()
        self.assertFalse(result)

    @patch("reporting.provider.ocp.self_hosted_models.get_self_hosted_models")
    def test_delete_self_hosted_data_by_source(self, mock_get_models):
        """Test that delete_self_hosted_data_by_source deletes from all self-hosted tables."""
        # Create mock models
        mock_staging_model = Mock()
        mock_staging_model.objects.filter.return_value.delete.return_value = (5, {})
        mock_staging_model._meta.db_table = "staging_table"

        mock_line_item_model = Mock()
        mock_line_item_model.objects.filter.return_value.delete.return_value = (10, {})
        mock_line_item_model._meta.db_table = "line_item_table"

        mock_get_models.return_value = [mock_staging_model, mock_line_item_model]

        with patch(
            "reporting.provider.ocp.self_hosted_models.OCPUsageLineItemDailySummaryStaging",
            mock_staging_model,
        ):
            with self.accessor as acc:
                result = acc.delete_self_hosted_data_by_source(self.ocp_provider_uuid)

                # Verify staging table filtered by source_uuid
                mock_staging_model.objects.filter.assert_called_with(source_uuid=str(self.ocp_provider_uuid))
                # Verify line item table filtered by source
                mock_line_item_model.objects.filter.assert_called_with(source=str(self.ocp_provider_uuid))
                self.assertEqual(result, 15)  # 5 + 10

    @patch("reporting.provider.ocp.self_hosted_models.get_self_hosted_models")
    def test_delete_self_hosted_data_by_source_no_data(self, mock_get_models):
        """Test delete_self_hosted_data_by_source when no data exists."""
        mock_model = Mock()
        mock_model.objects.filter.return_value.delete.return_value = (0, {})
        mock_model._meta.db_table = "test_table"

        mock_get_models.return_value = [mock_model]

        with self.accessor as acc:
            result = acc.delete_self_hosted_data_by_source(uuid.uuid4())
            self.assertEqual(result, 0)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.table_exists_trino")
    @patch("masu.database.report_db_accessor_base.trino_db.connect")
    @patch("time.sleep", return_value=None)
    def test_delete_hive_partitions_by_source_failure(
        self, mock_sleep, mock_connect, mock_table_exist, mock_schema_exists
    ):
        """Test that deletions work with retries."""
        mock_schema_exists.return_value = False
        self.accessor.delete_hive_partitions_by_source("table", "partition_column", self.ocp_provider_uuid)
        mock_connect.assert_not_called()
        mock_connect.reset_mock()

        mock_schema_exists.return_value = True

        attrs = {"cursor.side_effect": TrinoExternalError({"errorName": "HIVE_METASTORE_ERROR"})}
        mock_connect.return_value = Mock(**attrs)

        with self.assertRaises(TrinoHiveMetastoreError):
            self.accessor.delete_hive_partitions_by_source("table", "partition_column", self.ocp_provider_uuid)

        mock_connect.assert_called()
        self.assertEqual(mock_connect.call_count, settings.HIVE_PARTITION_DELETE_RETRIES)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_get_max_min_timestamp_from_parquet(self, mock_query):
        """Get the max and min timestamps for parquet data given a date range"""
        start_date, end_date = datetime(2022, 3, 1), datetime(2022, 3, 30)
        table = [
            {
                "name": "valid-dates",
                "return": ["2022-04-01", "2022-04-30"],
                "expected": (datetime(2022, 4, 1), datetime(2022, 4, 30)),
            },
            {
                "name": "none-dates",
                "return": [None, None],
                "expected": (start_date, end_date),
            },
            {
                "name": "none-start-date",
                "return": [None, "2022-04-30"],
                "expected": (start_date, datetime(2022, 4, 30)),
            },
            {
                "name": "none-end-date",
                "return": ["2022-04-01", None],
                "expected": (datetime(2022, 4, 1), end_date),
            },
        ]

        for test in table:
            with self.subTest(test=test["name"]):
                mock_query.return_value = [test["return"]]  # returned value is a list of a list
                result = self.accessor.get_max_min_timestamp_from_parquet(uuid.uuid4(), start_date, end_date)
                self.assertEqual(result, test["expected"])
                self.assertTrue(hasattr(result[0], "date"))
                self.assertTrue(hasattr(result[1], "date"))

    def test_delete_all_except_infrastructure_raw_cost_from_daily_summary(self):
        """Test that deleting saves OCP on Cloud data."""
        with self.accessor as acc:
            start_date = self.dh.this_month_start
            end_date = self.dh.this_month_end

            # First test an OCP on Cloud source to make sure we don't delete that data
            provider_uuid = self.ocp_on_aws_ocp_provider.uuid
            report_period = acc.report_periods_for_provider_uuid(provider_uuid, start_date)

            report_period_id = report_period.id
            initial_non_raw_count = (
                OCPUsageLineItemDailySummary.objects.filter(
                    Q(infrastructure_raw_cost__isnull=True) | Q(infrastructure_raw_cost=0),
                    report_period_id=report_period_id,
                )
                .exclude(cost_model_rate_type="platform_distributed")
                .exclude(data_source="GPU")
                .count()
            )
            # the distributed cost is being added so the initial count is no longer zero.
            initial_raw_count = OCPUsageLineItemDailySummary.objects.filter(
                Q(infrastructure_raw_cost__isnull=False) & ~Q(infrastructure_raw_cost=0),
                report_period_id=report_period_id,
            ).count()

            acc.delete_all_except_infrastructure_raw_cost_from_daily_summary(
                provider_uuid, report_period_id, start_date, end_date
            )

            new_non_raw_count = (
                OCPUsageLineItemDailySummary.objects.filter(
                    Q(infrastructure_raw_cost__isnull=True) | Q(infrastructure_raw_cost=0),
                    report_period_id=report_period_id,
                )
                .exclude(data_source="GPU")
                .count()
            )
            new_raw_count = OCPUsageLineItemDailySummary.objects.filter(
                Q(infrastructure_raw_cost__isnull=False) & ~Q(infrastructure_raw_cost=0),
                report_period_id=report_period_id,
            ).count()

            self.assertEqual(initial_non_raw_count, 0)
            self.assertEqual(new_non_raw_count, 0)
            self.assertEqual(initial_raw_count, new_raw_count)

            # Now test an on prem OCP cluster to make sure we still remove non raw costs
            provider_uuid = self.ocp_provider.uuid
            report_period = acc.report_periods_for_provider_uuid(provider_uuid, start_date)

            report_period_id = report_period.id
            initial_non_raw_count = (
                OCPUsageLineItemDailySummary.objects.filter(
                    Q(infrastructure_raw_cost__isnull=True) | Q(infrastructure_raw_cost=0),
                    report_period_id=report_period_id,
                )
                .exclude(data_source="GPU")
                .count()
            )
            initial_raw_count = OCPUsageLineItemDailySummary.objects.filter(
                Q(infrastructure_raw_cost__isnull=False) & ~Q(infrastructure_raw_cost=0),
                report_period_id=report_period_id,
            ).count()

            acc.delete_all_except_infrastructure_raw_cost_from_daily_summary(
                provider_uuid, report_period_id, start_date, end_date
            )

            new_non_raw_count = (
                OCPUsageLineItemDailySummary.objects.filter(
                    Q(infrastructure_raw_cost__isnull=True) | Q(infrastructure_raw_cost=0),
                    report_period_id=report_period_id,
                )
                .exclude(data_source="GPU")
                .count()
            )
            new_raw_count = OCPUsageLineItemDailySummary.objects.filter(
                Q(infrastructure_raw_cost__isnull=False) & ~Q(infrastructure_raw_cost=0),
                report_period_id=report_period_id,
            ).count()

            self.assertNotEqual(initial_non_raw_count, new_non_raw_count)
            self.assertEqual(initial_raw_count, 0)
            self.assertEqual(new_raw_count, 0)

    def test_populate_monthly_cost_sql_no_report_period(self):
        """Test that updating monthly costs without a matching report period no longer throws an error"""
        start_date = "2000-01-01"
        end_date = "2000-02-01"
        with self.assertLogs("masu.database.ocp_report_db_accessor", level="INFO") as logger:
            with self.accessor as acc:
                acc.populate_monthly_cost_sql("Cluster", "", "", start_date, end_date, "", self.provider_uuid)
                self.assertIn("no report period for OCP provider", logger.output[0])

    def test_populate_monthly_cost_sql_invalid_cost_type(self):
        """Test that updating monthly costs without a matching report period no longer throws an error"""
        with self.assertLogs("masu.database.ocp_report_db_accessor", level="INFO") as logger:
            with self.accessor as acc:
                acc.populate_monthly_cost_sql(
                    "Fake",
                    "",
                    "",
                    self.start_date,
                    self.start_date,
                    "",
                    self.provider_uuid,
                )
                self.assertIn("Skipping populate_monthly_cost_sql update", logger.output[0])

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_populate_usage_costs_vm_rate(self, mock_trino, mock_trino_exists):
        """Test the populate vm hourly usage costs"""
        with self.accessor as acc:
            acc.populate_vm_usage_costs(
                metric_constants.SUPPLEMENTARY_COST_TYPE,
                {metric_constants.OCP_VM_HOUR: 1, metric_constants.OCP_VM_CORE_HOUR: 2},
                self.dh.this_month_start,
                self.dh.this_month_end,
                self.ocp_provider_uuid,
                1,
            )
            mock_trino.assert_called()

    def test_populate_monthly_cost_tag_sql_no_report_period(self):
        """Test that updating monthly costs without a matching report period no longer throws an error"""
        start_date = "2000-01-01"
        end_date = "2000-02-01"
        with self.assertLogs("masu.database.ocp_report_db_accessor", level="INFO") as logger:
            with self.accessor as acc:
                acc.populate_tag_cost_sql("", "", "", "", start_date, end_date, "", self.provider_uuid)
                self.assertIn("no report period for OCP provider", logger.output[0])

    def test_populate_distributed_cost_sql_no_report_period(self):
        """Test that updating monthly costs without a matching report period no longer throws an error"""
        start_date = "2000-01-01"
        end_date = "2000-02-01"
        summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
        with self.accessor as acc:
            # Should not raise an exception when no report period exists
            acc.populate_distributed_cost_sql(summary_range, self.provider_uuid, {"platform_cost": True})

    @patch("masu.util.ocp.common.trino_table_exists", return_value=False)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_populate_distributed_cost_sql_uses_legacy_when_use_rtu_false(
        self, mock_trino_execute, mock_sql_execute, mock_data_get, mock_table_exists
    ):
        """Flag OFF (use_rtu=False): legacy distribute_*_cost.sql, no per-rate/RTU helpers."""
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        mock_data_get.return_value = b"SELECT 1;"

        with (
            self.accessor as acc,
            patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
        ):
            mock_dh = Mock()
            mock_dh.parse_to_date.return_value = start_date
            mock_dh.now_utc = self.dh.now.replace(day=15)
            mock_dh_class.return_value = mock_dh

            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True},
                use_rtu=False,
            )

        requested = [c.args[1] for c in mock_data_get.call_args_list]
        self.assertIn(
            "sql/openshift/cost_model/distribute_cost/distribute_platform_cost.sql",
            requested,
        )
        self.assertIn(
            "sql/openshift/cost_model/distribute_cost/distribute_worker_cost.sql",
            requested,
        )
        self.assertNotIn(
            "sql/openshift/cost_model/distribute_cost/distribute_platform_cost_per_rate.sql",
            requested,
        )
        self.assertNotIn(
            "sql/openshift/cost_model/distribute_cost/create_distribution_temp_tables.sql",
            requested,
        )
        self.assertNotIn(
            "sql/openshift/cost_model/distribute_cost/delete_distributed_rates_to_usage.sql",
            requested,
        )
        mock_trino_execute.assert_not_called()

    def _setup_distributed_cost_sql_mocks(self, start_date, end_date):
        """Helper to set up common mocks for distributed cost SQL tests."""
        masu_database = "masu.database"

        def get_pkgutil_values(file):
            sql = pkgutil.get_data(masu_database, f"sql/openshift/cost_model/{file}")
            return sql.decode("utf-8")

        default_sql_params = {
            "start_date": start_date,
            "end_date": end_date,
            "schema": self.schema,
            "report_period_id": 1,
            "distribution": "cpu",
            "source_uuid": self.ocp_test_provider_uuid,
            "populate": True,
        }
        delete_monthly = [
            get_pkgutil_values("delete_monthly_cost_model_rate_type.sql"),
            default_sql_params,
        ]
        delete_rtu = [
            get_pkgutil_values("distribute_cost/delete_distributed_rates_to_usage.sql"),
            default_sql_params,
        ]
        create_temp_tables = [
            get_pkgutil_values("distribute_cost/create_distribution_temp_tables.sql"),
            default_sql_params,
        ]
        side_effect = [
            # populate_distributed_cost_sql materializes the shared
            # denominator/namespace_usage temp tables once, before the
            # per-distribution-type loop (Option B perf fix).
            create_temp_tables,
            delete_monthly,
            delete_rtu,
            [
                get_pkgutil_values("distribute_cost/distribute_platform_cost_per_rate.sql"),
                default_sql_params,
            ],
            delete_monthly,
            delete_rtu,
            [
                get_pkgutil_values("distribute_cost/distribute_worker_cost_per_rate.sql"),
                default_sql_params,
            ],
            delete_monthly,
            delete_rtu,
            [
                get_pkgutil_values("distribute_cost/distribute_unattributed_storage_per_rate.sql"),
                default_sql_params,
            ],
            delete_monthly,
            delete_rtu,
            [
                get_pkgutil_values("distribute_cost/distribute_unattributed_network_per_rate.sql"),
                default_sql_params,
            ],
            delete_monthly,
            delete_rtu,
        ]
        mock_jinja = Mock()
        mock_jinja.side_effect = side_effect
        return masu_database, mock_jinja

    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_populate_distributed_cost_sql_called(
        self, mock_trino_execute, mock_sql_execute, mock_data_get, mock_table_exists
    ):
        """Test that distribution is called and GPU skipped for current month (not second of month)."""
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        # Testing 1st and 3rd (previous window GPU finalization window) alongside 15th
        days_to_test = [1, 3, 15]

        for day in days_to_test:
            with self.subTest(day=day):
                masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)
                mock_data_get.reset_mock()
                mock_sql_execute.reset_mock()
                mock_trino_execute.reset_mock()
                with (
                    self.accessor as acc,
                    patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
                ):
                    mock_dh = Mock()
                    mock_dh.parse_to_date.return_value = start_date
                    mock_dh.now_utc = self.dh.now.replace(day=day)
                    mock_dh_class.return_value = mock_dh

                    acc.prepare_query = mock_jinja
                    summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)

                    acc.populate_distributed_cost_sql(
                        summary_range,
                        self.ocp_test_provider_uuid,
                        {
                            "worker_cost": True,
                            "platform_cost": True,
                            "gpu_unallocated": True,
                        },
                        use_rtu=True,
                    )

                    # Validate that standard SQL distributions (Platform/Worker) still run
                    mock_sql_execute.assert_called()

                    # Validate that no Trino distributions (GPU) are called on these days
                    mock_trino_execute.assert_not_called()

                    # Double check the specific GPU SQL file was never requested
                    gpu_call = call(
                        masu_database,
                        "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
                    )
                    self.assertNotIn(gpu_call, mock_data_get.call_args_list)

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._reporting_period_has_gpu_data",
        return_value=True,
    )
    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_populate_distributed_cost_sql_gpu_runs_prev_month_on_second_of_month(
        self,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
        mock_has_gpu_data,
    ):
        """Test that GPU distribution runs for previous month only on the second of the month."""
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)

        with (
            self.accessor as acc,
            patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
        ):
            mock_dh = Mock()
            mock_dh.parse_to_date.return_value = start_date
            mock_dh.now_utc = self.dh.now.replace(day=2)  # Second of the month
            mock_dh.last_month_start = self.dh.last_month_start
            mock_dh.last_month_end = self.dh.last_month_end
            mock_dh_class.return_value = mock_dh

            acc.prepare_query = mock_jinja
            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                use_rtu=True,
            )
            gpu_call = call(
                masu_database,
                "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
            )
            self.assertIn(gpu_call, mock_data_get.call_args_list)
            mock_trino_execute.assert_called()

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._reporting_period_has_gpu_data",
        return_value=True,
    )
    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_gpu_distribution_skipped_when_already_finalized(
        self,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
        mock_has_gpu_data,
    ):
        """Test that GPU distribution is skipped on day 2 when data already exists."""
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)

        with (
            self.accessor as acc,
            patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
            patch("masu.database.ocp_report_db_accessor.OCPUsageLineItemDailySummary.objects") as mock_qs,
        ):
            mock_qs.filter.return_value.exists.return_value = True
            mock_dh = Mock()
            mock_dh.parse_to_date.return_value = start_date
            mock_dh.now_utc = self.dh.now.replace(day=2)
            mock_dh.last_month_start = self.dh.last_month_start
            mock_dh.last_month_end = self.dh.last_month_end
            mock_dh_class.return_value = mock_dh

            acc.prepare_query = mock_jinja
            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                use_rtu=True,
            )

            # GPU should NOT run — already finalized
            gpu_call = call(
                masu_database,
                "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
            )
            self.assertNotIn(gpu_call, mock_data_get.call_args_list)
            mock_trino_execute.assert_not_called()

            # Other distributions (platform, worker) should still run
            mock_sql_execute.assert_called()

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._reporting_period_has_gpu_data",
        return_value=True,
    )
    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_gpu_distribution_runs_when_not_yet_finalized(
        self,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
        mock_has_gpu_data,
    ):
        """Test that GPU distribution runs on day 2 when no existing data is found."""
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)

        with (
            self.accessor as acc,
            patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
            patch("masu.database.ocp_report_db_accessor.OCPUsageLineItemDailySummary.objects") as mock_qs,
        ):
            mock_qs.filter.return_value.exists.return_value = False
            mock_dh = Mock()
            mock_dh.parse_to_date.return_value = start_date
            mock_dh.now_utc = self.dh.now.replace(day=2)
            mock_dh.last_month_start = self.dh.last_month_start
            mock_dh.last_month_end = self.dh.last_month_end
            mock_dh_class.return_value = mock_dh

            acc.prepare_query = mock_jinja
            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                use_rtu=True,
            )

            # GPU SHOULD run — not yet finalized
            gpu_call = call(
                masu_database,
                "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
            )
            self.assertIn(gpu_call, mock_data_get.call_args_list)
            mock_trino_execute.assert_called()

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._reporting_period_has_gpu_data",
        return_value=True,
    )
    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_gpu_previous_month_follows_the_run_decision_not_the_clock(
        self,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
        mock_has_gpu_data,
    ):
        """The run's previous_month_distribution decides, not the day the distribution runs (S7a).

        A deferred day-2 run firing on the 3rd still distributes the previous month; a run that
        started on the 1st (and so did not lock the previous month) does not, even past midnight.
        """
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        for day, decision, expected in ((3, True, True), (2, False, False)):
            with self.subTest(day=day, decision=decision):
                masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)
                mock_data_get.reset_mock()
                mock_trino_execute.reset_mock()
                with (
                    self.accessor as acc,
                    patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
                    patch("masu.database.ocp_report_db_accessor.OCPUsageLineItemDailySummary.objects") as mock_qs,
                ):
                    mock_qs.filter.return_value.exists.return_value = False
                    mock_dh = Mock()
                    mock_dh.parse_to_date.return_value = start_date
                    mock_dh.now_utc = self.dh.now.replace(day=day)
                    mock_dh.last_month_start = self.dh.last_month_start
                    mock_dh.last_month_end = self.dh.last_month_end
                    mock_dh_class.return_value = mock_dh

                    acc.prepare_query = mock_jinja
                    summary_range = SummaryRangeConfig(
                        start_date=start_date, end_date=end_date, previous_month_distribution=decision
                    )
                    acc.populate_distributed_cost_sql(
                        summary_range,
                        self.ocp_test_provider_uuid,
                        {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                        use_rtu=True,
                    )
                    gpu_call = call(
                        masu_database,
                        "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
                    )
                    self.assertEqual(gpu_call in mock_data_get.call_args_list, expected)
                    self.assertEqual(summary_range.summarize_previous_month, expected)

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._reporting_period_has_gpu_data",
        return_value=True,
    )
    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_natural_finalization_not_affected_by_guard(
        self,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
        mock_has_gpu_data,
    ):
        """Test that natural finalization (previous month data) bypasses the guard entirely."""
        start_date = self.dh.last_month_start.date()
        end_date = self.dh.last_month_end.date()
        masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)

        with self.accessor as acc:
            acc.prepare_query = mock_jinja
            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                use_rtu=True,
            )
            # Natural path (is_current_month=False) should ALWAYS run GPU distribution
            gpu_call = call(
                masu_database,
                "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
            )
            self.assertIn(gpu_call, mock_data_get.call_args_list)
            mock_trino_execute.assert_called()

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._reporting_period_has_gpu_data",
        return_value=False,
    )
    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_populate_distributed_cost_sql_skips_gpu_full_month_when_no_gpu_data(
        self,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
        mock_has_gpu_data,
    ):
        """Test that GPU distribution is skipped when cluster has no GPU data (day 2)."""
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)

        with (
            self.accessor as acc,
            patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
        ):
            mock_dh = Mock()
            mock_dh.parse_to_date.return_value = start_date
            mock_dh.now_utc = self.dh.now.replace(day=2)
            mock_dh.last_month_start = self.dh.last_month_start
            mock_dh.last_month_end = self.dh.last_month_end
            mock_dh_class.return_value = mock_dh

            acc.prepare_query = mock_jinja
            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                use_rtu=True,
            )
            gpu_call = call(
                masu_database,
                "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
            )
            self.assertNotIn(gpu_call, mock_data_get.call_args_list)

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._reporting_period_has_gpu_data",
        return_value=True,
    )
    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_populate_distributed_cost_sql_gpu_runs_for_previous_month(
        self,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
        mock_has_gpu_data,
    ):
        """Test that GPU distribution runs when directly processing a previous month."""
        start_date = self.dh.last_month_start.date()
        end_date = self.dh.last_month_end.date()
        masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)

        with self.accessor as acc:
            acc.prepare_query = mock_jinja
            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                use_rtu=True,
            )
            gpu_call = call(
                masu_database,
                "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
            )
            self.assertIn(gpu_call, mock_data_get.call_args_list)
            mock_trino_execute.assert_called()

    @patch("masu.util.ocp.common.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.report_periods_for_provider_uuid")
    def test_populate_distributed_cost_sql_gpu_skipped_no_prev_report_period(
        self,
        mock_report_periods,
        mock_trino_execute,
        mock_sql_execute,
        mock_data_get,
        mock_table_exists,
    ):
        """Test that GPU distribution is skipped when no report period exists for previous month."""
        start_date = self.dh.this_month_start.date()
        end_date = self.dh.this_month_end.date()
        masu_database, mock_jinja = self._setup_distributed_cost_sql_mocks(start_date, end_date)

        # Return current month report period, but None for previous month
        current_report_period = Mock()
        current_report_period.id = 1
        mock_report_periods.side_effect = lambda provider_uuid, date: (
            current_report_period if date == start_date else None
        )

        with (
            self.accessor as acc,
            patch("masu.database.ocp_report_db_accessor.DateHelper") as mock_dh_class,
        ):
            mock_dh = Mock()
            mock_dh.parse_to_date.return_value = start_date
            mock_dh.now_utc = self.dh.now.replace(day=1)  # First of the month
            mock_dh.last_month_start = self.dh.last_month_start
            mock_dh.last_month_end = self.dh.last_month_end
            mock_dh_class.return_value = mock_dh

            acc.prepare_query = mock_jinja
            summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date)
            acc.populate_distributed_cost_sql(
                summary_range,
                self.ocp_test_provider_uuid,
                {"worker_cost": True, "platform_cost": True, "gpu_unallocated": True},
                use_rtu=True,
            )
            # GPU should NOT be called since no report period exists for previous month
            gpu_call = call(
                masu_database,
                "trino_sql/openshift/cost_model/distribute_cost/distribute_unallocated_gpu_cost_rtu.sql",
            )
            self.assertNotIn(gpu_call, mock_data_get.call_args_list)
            mock_trino_execute.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=False)
    def test_update_line_item_daily_summary_with_tag_mapping_joins_on_primary_key(self, mock_flag):
        """The tag-mapping UPDATE finds rows by (usage_start, uuid), the table's primary key."""
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with CaptureQueriesContext(connection) as captured:
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today)
        updates = [
            query["sql"]
            for query in captured.captured_queries
            if "UPDATE" in query["sql"] and "cte_update_labels" in query["sql"]
        ]
        self.assertEqual(len(updates), 1)
        self.assertIn("lids.uuid = update_data.uuid", updates[0])
        self.assertIn("lids.usage_start = update_data.usage_start", updates[0])

    def test_tag_mapping_pre_analyze_flag_off_keeps_update_unchanged(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=False),
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
            CaptureQueriesContext(connection) as captured,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today, [1])
        update.assert_called_once()
        self.assertFalse(any("ANALYZE" in query["sql"] for query in captured.captured_queries))

    def test_tag_mapping_pre_analyze_targets_existing_monthly_leaf_before_update(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        partition = "reporting_ocpusagelineitem_daily_summary_2200_01"
        with connection.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{self.schema}"."{partition}" PARTITION OF '
                f'"{self.schema}"."reporting_ocpusagelineitem_daily_summary" '
                "FOR VALUES FROM ('2200-01-01') TO ('2200-02-01')"
            )

        def flag_enabled(schema, flag, dev_fallback=False):
            self.assertEqual(schema, self.schema)
            self.assertTrue(dev_fallback)
            return flag.endswith("ocp_tag_mapping_pre_analyze")

        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", side_effect=flag_enabled),
            CaptureQueriesContext(connection) as captured,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(
                datetime(2200, 1, 1), datetime(2200, 1, 2), [1]
            )
        statements = [query["sql"] for query in captured.captured_queries]
        analyze_indexes = [index for index, sql in enumerate(statements) if sql.startswith("ANALYZE ")]
        update_indexes = [
            index for index, sql in enumerate(statements) if "cte_update_labels" in sql and "UPDATE" in sql
        ]
        self.assertEqual(len(analyze_indexes), 1)
        self.assertEqual(len(update_indexes), 1)
        self.assertLess(analyze_indexes[0], update_indexes[0])
        self.assertIn(f'"{self.schema}"."{partition}"', statements[analyze_indexes[0]])

    def test_tag_mapping_pre_analyze_skips_absent_leaf(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch(
                "masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema",
                side_effect=lambda schema, flag, **kwargs: flag.endswith("ocp_tag_mapping_pre_analyze"),
            ),
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
            CaptureQueriesContext(connection) as captured,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(
                datetime(2201, 1, 1), datetime(2201, 1, 2), [1]
            )
        update.assert_called_once()
        statements = [query["sql"] for query in captured.captured_queries]
        self.assertTrue(any("to_regclass" in sql for sql in statements))
        self.assertFalse(any(sql.startswith("ANALYZE ") for sql in statements))

    def test_tag_mapping_pre_analyze_restores_timeouts_in_outer_transaction(self):
        partition = "reporting_ocpusagelineitem_daily_summary_2200_03"
        with connection.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{self.schema}"."{partition}" PARTITION OF '
                f'"{self.schema}"."reporting_ocpusagelineitem_daily_summary" '
                "FOR VALUES FROM ('2200-03-01') TO ('2200-04-01')"
            )
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '17s'")
                cursor.execute("SET LOCAL statement_timeout = '2min'")
            self.accessor._analyze_tag_mapping_partition(partition)
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
                self.assertEqual(cursor.fetchone(), ("17s", "2min"))

    def test_tag_mapping_pre_analyze_restores_timeouts_when_partition_absent(self):
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '17s'")
                cursor.execute("SET LOCAL statement_timeout = '2min'")
            self.accessor._analyze_tag_mapping_partition("reporting_ocpusagelineitem_daily_summary_2201_03")
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
                self.assertEqual(cursor.fetchone(), ("17s", "2min"))

    def test_tag_mapping_pre_analyze_error_rolls_back_timeouts(self):
        partition = "reporting_ocpusagelineitem_daily_summary_2200_04"
        with connection.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{self.schema}"."{partition}" PARTITION OF '
                f'"{self.schema}"."reporting_ocpusagelineitem_daily_summary" '
                "FOR VALUES FROM ('2200-04-01') TO ('2200-05-01')"
            )

        def fail_analyze(execute, sql, params, many, context):
            if sql.startswith("ANALYZE "):
                return execute("SELECT 1 / 0", None, False, context)
            return execute(sql, params, many, context)

        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '17s'")
                cursor.execute("SET LOCAL statement_timeout = '2min'")
            with connection.execute_wrapper(fail_analyze), self.assertRaises(DatabaseError):
                self.accessor._analyze_tag_mapping_partition(partition)
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('lock_timeout'), current_setting('statement_timeout')")
                self.assertEqual(cursor.fetchone(), ("17s", "2min"))

    def test_tag_mapping_pre_analyze_failure_still_runs_update(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch(
                "masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema",
                side_effect=lambda schema, flag, **kwargs: flag.endswith("ocp_tag_mapping_pre_analyze"),
            ),
            patch.object(self.accessor, "_analyze_tag_mapping_partition", side_effect=DatabaseError("test failure")),
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
            self.assertLogs("masu.database.ocp_report_db_accessor", level="WARNING") as logs,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today, [1])
        update.assert_called_once()
        self.assertTrue(any("OCP tag-mapping pre-ANALYZE failed" in line for line in logs.output))

    def test_tag_mapping_pre_analyze_handles_each_month_once(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch(
                "masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema",
                side_effect=lambda schema, flag, **kwargs: flag.endswith("ocp_tag_mapping_pre_analyze"),
            ),
            patch.object(self.accessor, "_analyze_tag_mapping_partition") as analyze,
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(
                datetime(2200, 1, 1), datetime(2200, 2, 2), [1]
            )
        self.assertEqual(
            analyze.call_args_list,
            [
                call("reporting_ocpusagelineitem_daily_summary_2200_01"),
                call("reporting_ocpusagelineitem_daily_summary_2200_02"),
            ],
        )
        update.assert_called_once()

    def test_tag_mapping_pre_analyze_skips_no_report_period_or_mapping(self):
        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=True),
            patch.object(self.accessor, "_analyze_tag_mapping_partition") as analyze,
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today, [1])
        analyze.assert_not_called()
        update.assert_not_called()

        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch(
                "masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=False
            ) as flag,
            patch.object(self.accessor, "_analyze_tag_mapping_partition") as analyze,
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today)
        analyze.assert_not_called()
        update.assert_called_once()
        self.assertFalse(any(args[0][1].endswith("ocp_tag_mapping_pre_analyze") for args in flag.call_args_list))

    def test_tag_mapping_materialization_flag_controls_candidate_cte(self):
        """Only the enabled path fences the candidate scan against repeated execution."""
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)

        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                with (
                    patch(
                        "masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema",
                        side_effect=lambda schema, name, **kwargs: enabled
                        and name == "cost-management.backend.ocp_tag_mapping_materialized_candidates",
                    ) as flag,
                    patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
                ):
                    self.accessor.update_line_item_daily_summary_with_tag_mapping(
                        self.dh.this_month_start, self.dh.today, [1]
                    )
                update.assert_called_once()
                sql, bind_params = self.accessor.prepare_query(update.call_args.args[1], update.call_args.args[2])
                self.assertEqual("cte_labels_to_update as MATERIALIZED (" in sql, enabled)
                self.assertEqual("cte_labels_to_update as (" in sql, not enabled)
                self.assertIn("lids.report_period_id IN", sql)
                self.assertIn("cte_update_labels as (", sql)
                self.assertEqual(
                    sum(
                        call_.args[1] == "cost-management.backend.ocp_tag_mapping_materialized_candidates"
                        for call_ in flag.call_args_list
                    ),
                    1,
                )
                if enabled:
                    with connection.cursor() as cursor:
                        cursor.db.set_schema(self.schema)
                        cursor.execute(f"EXPLAIN (FORMAT JSON) {sql}", params=bind_params)
                        plan = cursor.fetchone()[0][0]["Plan"]
                    nodes = [plan]
                    for node in nodes:
                        nodes.extend(node.get("Plans", []))
                    self.assertEqual(sum(node.get("Subplan Name") == "CTE cte_labels_to_update" for node in nodes), 1)
                    self.assertTrue(any(node.get("Node Type") == "CTE Scan" for node in nodes))

    def test_tag_mapping_materialization_preserves_disjoint_label_rows(self):
        """The new plan must write the same pod, volume, and combined labels for normal rows."""
        self._assert_tag_mapping_materialization_preserves_disjoint_label_rows()

    @override_settings(ONPREM=True)
    def test_tag_mapping_materialization_preserves_disjoint_label_rows_onprem(self):
        """The shared PostgreSQL UPDATE behaves identically on the on-prem path."""
        self._assert_tag_mapping_materialization_preserves_disjoint_label_rows()

    def _assert_tag_mapping_materialization_preserves_disjoint_label_rows(self):
        first_day = self.dh.this_month_start
        second_day = first_day + timedelta(days=1)
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
            row_ids = {}
            for day in (first_day, second_day):
                row_ids[day] = []
                for label_type in ("pod_labels", "volume_labels"):
                    row = baker.make(
                        OCPUsageLineItemDailySummary,
                        uuid=uuid.uuid4(),
                        usage_start=day,
                        usage_end=day,
                        pod_labels={child.key: "child-value"} if label_type == "pod_labels" else None,
                        volume_labels={child.key: "child-value"} if label_type == "volume_labels" else None,
                        all_labels={child.key: "child-value"},
                    )
                    row_ids[day].append(row.uuid)

        results = []
        for day, enabled in ((first_day, False), (second_day, True)):
            with patch(
                "masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema",
                side_effect=lambda schema, name, **kwargs: enabled
                and name == "cost-management.backend.ocp_tag_mapping_materialized_candidates",
            ):
                self.accessor.update_line_item_daily_summary_with_tag_mapping(day, day)
            with schema_context(self.schema):
                rows = OCPUsageLineItemDailySummary.objects.filter(uuid__in=row_ids[day], usage_start=day)
                results.append(
                    sorted(
                        ((row.pod_labels, row.volume_labels, row.all_labels) for row in rows),
                        key=lambda labels: labels[0] is None,
                    )
                )
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[1][0], ({parent.key: "child-value"}, None, {parent.key: "child-value"}))
        self.assertEqual(results[1][1], (None, {parent.key: "child-value"}, {parent.key: "child-value"}))

    def test_tag_mapping_guardrail_flags_are_independent(self):
        """Each flag changes only its own database work, and the UPDATE runs once."""
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)

        for diagnostics, timeout in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(diagnostics=diagnostics, timeout=timeout):

                def flag_enabled(schema, flag, dev_fallback=False):
                    self.assertEqual(schema, self.schema)
                    self.assertTrue(dev_fallback)
                    if flag.endswith("ocp_tag_mapping_diagnostics"):
                        return diagnostics
                    return timeout if flag.endswith("ocp_tag_mapping_statement_timeout") else False

                with (
                    patch(
                        "masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema",
                        side_effect=flag_enabled,
                    ),
                    patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
                    CaptureQueriesContext(connection) as captured,
                ):
                    self.accessor.update_line_item_daily_summary_with_tag_mapping(
                        self.dh.this_month_start, self.dh.today, [1]
                    )
                update.assert_called_once()
                queries = [query["sql"] for query in captured.captured_queries]
                self.assertEqual(sum("EXPLAIN" in query for query in queries), int(diagnostics))
                self.assertEqual(sum("set_config('statement_timeout'" in query for query in queries), 2 * int(timeout))

    @override_settings(ONPREM=True)
    def test_tag_mapping_guardrails_use_shared_postgresql_path_onprem(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=True),
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
            CaptureQueriesContext(connection) as captured,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today)
        update.assert_called_once()
        queries = [query["sql"] for query in captured.captured_queries]
        self.assertEqual(sum("EXPLAIN" in query for query in queries), 1)
        self.assertEqual(sum("set_config('statement_timeout'" in query for query in queries), 2)

    def test_tag_mapping_timeout_restores_after_update_error(self):
        """An UPDATE exception propagates after restoring the connection setting."""
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            original = cursor.fetchone()[0]

        def flag_enabled(schema, flag, dev_fallback=False):
            return flag.endswith("ocp_tag_mapping_statement_timeout")

        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", side_effect=flag_enabled),
            patch.object(
                self.accessor, "_prepare_and_execute_raw_sql_query", side_effect=RuntimeError("update failed")
            ),
            self.assertLogs("masu.database.ocp_report_db_accessor", level="ERROR"),
            self.assertRaisesRegex(RuntimeError, "update failed"),
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today)
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], original)

    @override_settings(OCP_TAG_MAPPING_STATEMENT_TIMEOUT_MS=17)
    def test_tag_mapping_timeout_uses_configured_value(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema") as flag,
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
            CaptureQueriesContext(connection) as captured,
        ):
            flag.side_effect = lambda schema, name, **kwargs: name.endswith("ocp_tag_mapping_statement_timeout")
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today)
        update.assert_called_once()
        self.assertTrue(any("set_config('statement_timeout', '17'" in q["sql"] for q in captured.captured_queries))

    def test_tag_mapping_diagnostics_failure_does_not_skip_update(self):
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)
        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema") as flag,
            patch.object(self.accessor, "prepare_query", return_value=("SELECT * FROM missing_tag_mapping_table", {})),
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
            self.assertLogs("masu.database.ocp_report_db_accessor", level="WARNING"),
        ):
            flag.side_effect = lambda schema, name, **kwargs: name.endswith("ocp_tag_mapping_diagnostics")
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today)
        update.assert_called_once()
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            self.assertEqual(cursor.fetchone()[0], 1)

    def test_tag_mapping_no_mappings_skips_flags(self):
        with (
            patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema") as flag,
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as update,
        ):
            self.accessor.update_line_item_daily_summary_with_tag_mapping(self.dh.this_month_start, self.dh.today)
        flag.assert_not_called()
        update.assert_not_called()

    def test_update_line_item_daily_summary_with_tag_mapping(self):
        """
        This tests the tag mapping feature.
        """
        populated_keys = []
        with schema_context(self.schema):
            enabled_tags = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)
            for enabled_tag in enabled_tags:
                tag_count = OCPUsageLineItemDailySummary.objects.filter(
                    all_labels__has_key=enabled_tag.key,
                    usage_start__gte=self.dh.this_month_start,
                    usage_start__lte=self.dh.today,
                ).count()
                if tag_count > 0:
                    key_metadata = [enabled_tag.key, enabled_tag, tag_count]
                    populated_keys.append(key_metadata)
            parent_key, parent_obj, parent_count = populated_keys[0]
            child_key, child_obj, child_count = populated_keys[1]
            # Check to see how many of our keys where the parent & child key
            # were present in the data.
            value_precedence_count = OCPUsageLineItemDailySummary.objects.filter(
                Q(all_labels__has_key=parent_key) & Q(all_labels__has_key=child_key),
                usage_start__gte=self.dh.this_month_start,
                usage_start__lte=self.dh.today,
            ).count()
            TagMapping.objects.create(parent=parent_obj, child=child_obj)
            # Usage and infrastructure rows are mapped by separate ownership paths.
            self.accessor.update_line_item_daily_summary_with_tag_mapping(
                self.dh.this_month_start, self.dh.today, infrastructure_only=False
            )
            self.accessor.update_line_item_daily_summary_with_tag_mapping(
                self.dh.this_month_start, self.dh.today, infrastructure_only=True
            )
            expected_parent_count = (parent_count + child_count) - value_precedence_count
            actual_parent_count = OCPUsageLineItemDailySummary.objects.filter(
                all_labels__has_key=parent_key,
                usage_start__gte=self.dh.this_month_start,
                usage_start__lte=self.dh.today,
            )
            self.assertEqual(expected_parent_count, actual_parent_count.count())
            actual_child_count = OCPUsageLineItemDailySummary.objects.filter(
                all_labels__has_key=child_key,
                usage_start__gte=self.dh.this_month_start,
                usage_start__lte=self.dh.today,
            ).count()
            self.assertEqual(0, actual_child_count)

            # Test correct value presedence
            tested = False
            distinct_values = (
                OCPUsageLineItemDailySummary.objects.filter(
                    usage_start__gte=self.dh.this_month_start,
                    usage_start__lte=self.dh.today,
                )
                .values_list(f"volume_labels__{parent_key}", flat=True)
                .distinct()
            )
            parent_values = []
            child_values = []
            for dikt in OCP_PVC_LABELS:
                parent_values.append(dikt.get(parent_key))
                child_values.append(dikt.get(child_key))
            for distinct_value in distinct_values:
                if distinct_value is None:
                    continue
                self.assertIn(distinct_value, parent_values)
                self.assertNotIn(distinct_value, child_values)
                tested = True
            self.assertTrue(tested)

    @patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=False)
    def test_update_line_item_daily_summary_with_tag_mapping_row_ownership_filters(self, _mock_flag):
        """OCP and cloud summaries partition tag mapping by infrastructure_raw_cost."""
        with schema_context(self.schema):
            parent, child = EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP, enabled=True)[:2]
            TagMapping.objects.create(parent=parent, child=child)

        # Default (OCP summary): usage rows only
        with CaptureQueriesContext(connection) as captured:
            self.accessor.update_line_item_daily_summary_with_tag_mapping(
                self.dh.this_month_start, self.dh.today, infrastructure_only=False
            )
        updates = [
            q["sql"] for q in captured.captured_queries if "UPDATE" in q["sql"] and "cte_update_labels" in q["sql"]
        ]
        self.assertEqual(len(updates), 1)
        self.assertEqual(
            updates[0].count("infrastructure_raw_cost IS NULL OR lids.infrastructure_raw_cost = 0"),
            2,
        )
        self.assertNotIn("infrastructure_raw_cost IS NOT NULL", updates[0])

        # Cloud summary: infrastructure rows only
        with CaptureQueriesContext(connection) as captured:
            self.accessor.update_line_item_daily_summary_with_tag_mapping(
                self.dh.this_month_start, self.dh.today, infrastructure_only=True
            )
        updates = [
            q["sql"] for q in captured.captured_queries if "UPDATE" in q["sql"] and "cte_update_labels" in q["sql"]
        ]
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0].count("infrastructure_raw_cost IS NOT NULL"), 2)
        self.assertEqual(updates[0].count("infrastructure_raw_cost != 0"), 2)
        self.assertNotIn("infrastructure_raw_cost IS NULL OR", updates[0])

    def test_no_report_period_populate_vm_tag_based_costs(self):
        """
        Test that if a valid report period is not found.
        """
        with self.accessor as acc:
            result = acc.populate_tag_based_costs("1970-10-01", "1970-10-31", self.ocp_provider_uuid, {}, {})
            self.assertFalse(result)

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=False)
    def test_monthly_populate_vm_tag_based_costs(self, mock_trino_exists, mock_psql):
        """Test monthly populated of vm count tag based costs."""
        test_mapping = {
            metric_constants.OCP_VM_MONTH: [
                {
                    "rate_type": "Supplementary",
                    "tag_key": "group",
                    "value_rates": {"Engineering": 0.05},
                }
            ]
        }
        with self.accessor as acc:
            acc.populate_tag_based_costs(
                self.start_date,
                self.dh.this_month_end,
                self.ocp_provider_uuid,
                test_mapping,
                {"cluster_id": "test", "cluster_alias": "test"},
            )
            mock_psql.assert_called()

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=False)
    def test_hourly_populate_vm_tag_based_costs(self, mock_trino_exists, mock_trino):
        """Test hourly populated of vm count tag based costs."""
        cluster_params = {"cluster_id": "test", "cluster_alias": "test"}
        test_mapping = {
            metric_constants.OCP_VM_HOUR: [
                {
                    "rate_type": "Supplementary",
                    "tag_key": "group",
                    "value_rates": {"Engineering": 0.05},
                }
            ]
        }
        with self.accessor as acc:
            acc.populate_tag_based_costs(
                self.start_date,
                self.dh.this_month_end,
                self.ocp_provider_uuid,
                test_mapping,
                cluster_params,
            )
            mock_trino.assert_called()

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    def test_no_tag_rates(self, mock_psql):
        """Test monthly populated of vm count tag based costs."""
        with self.accessor as acc:
            acc.populate_tag_based_costs(
                self.start_date,
                self.dh.this_month_end,
                self.ocp_provider_uuid,
                {},
                {"cluster_id": "test", "cluster_alias": "test"},
            )
            mock_psql.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._populate_virtualization_ui_summary_table")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._populate_gpu_ui_summary_table_with_usage_only")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    def test_populate_ui_summary_tables_skips_virtualization_for_previous_month(
        self, mock_psql, mock_gpu_populate, mock_virt_populate
    ):
        """Test that virtualization UI table is not populated when summarizing previous month (not current month)."""
        start_date = self.dh.last_month_start.date()
        end_date = self.dh.last_month_end.date()
        summary_range = SummaryRangeConfig(start_date=start_date, end_date=end_date, summarize_previous_month=True)
        source_uuid = self.ocp_provider_uuid
        with self.accessor as acc:
            acc.populate_ui_summary_tables(summary_range, source_uuid, tables=[])
        mock_psql.assert_not_called()
        mock_gpu_populate.assert_called_once()
        mock_virt_populate.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._populate_cost_breakdown_ui_summary_table")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._populate_virtualization_ui_summary_table")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._populate_gpu_ui_summary_table_with_usage_only")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    def test_populate_ui_summary_tables_rebuilds_cost_breakdown_only_when_asked(
        self, mock_psql, mock_gpu_populate, mock_virt_populate, mock_breakdown
    ):
        """By default (report summaries) the cost breakdown is left alone; the cost model update asks for it."""
        summary_range = SummaryRangeConfig(start_date=self.dh.this_month_start.date(), end_date=self.dh.today.date())
        with self.accessor as acc:
            acc.populate_ui_summary_tables(summary_range, self.ocp_provider_uuid)
            mock_breakdown.assert_not_called()
            rebuilt = {call.args[0] for call in mock_psql.call_args_list}
            self.assertNotIn(COST_BREAKDOWN_UI_SUMMARY_TABLE, rebuilt)
            self.assertIn("reporting_ocp_cost_summary_p", rebuilt)

            acc.populate_ui_summary_tables(summary_range, self.ocp_provider_uuid, tables=UI_SUMMARY_TABLES)
            mock_breakdown.assert_called_once()

    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino",
        return_value=False,
    )
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    def test__populate_virtualization_ui_summary_table_no_trino_schema(self, mock_psql, mock_schema_exists):
        """Test that sql is not run when the trino schema does not exist."""
        with self.accessor as acc:
            acc._populate_virtualization_ui_summary_table({})
            mock_psql.assert_not_called()

    @patch(
        "masu.database.ocp_report_db_accessor.trino_table_exists",
        return_value=[True, False],
    )
    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino",
        return_value=True,
    )
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    def test__populate_virtualization_ui_summary_table_no_trino_table(self, mock_psql, *args):
        """Test that sql is not run when the trino table does not exist."""
        with self.accessor as acc:
            acc._populate_virtualization_ui_summary_table({})
            mock_psql.assert_not_called()

    @patch(
        "masu.database.ocp_report_db_accessor.trino_table_exists",
        return_value=[True, True],
    )
    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino",
        return_value=True,
    )
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    def test__populate_virtualization_ui_summary_table_no_sql_param(self, mock_psql, *args):
        """Test that sql is not run when sql params are not provided."""
        with self.accessor as acc:
            acc._populate_virtualization_ui_summary_table({})
            mock_psql.assert_not_called()

    @patch(
        "masu.database.ocp_report_db_accessor.trino_table_exists",
        return_value=[True, True],
    )
    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino",
        return_value=True,
    )
    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query",
        side_effect=Exception,
    )
    def test__populate_virtualization_ui_summary_table_all_true_raise_error(self, mock_psql, *args):
        """Test that sql is run when all requirements are met. Test uses an exception to show that sql would be run."""
        with self.accessor as acc:
            with self.assertRaises(Exception):
                acc._populate_virtualization_ui_summary_table({"start_date": "1970-01-01"})
            mock_psql.assert_called()

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_monthly_populate_gpu_tag_based_costs(self, mock_trino_exec, mock_trino_exists):
        """Test monthly population of GPU tag based costs."""
        # Tag key is the GPU vendor, value_rates contains model-specific rates
        test_mapping = {
            metric_constants.OCP_GPU_MONTH: [
                {
                    "rate_type": "Infrastructure",
                    "tag_key": "nvidia",
                    "value_rates": {"Tesla T4": 1000, "A100": 2500, "H100": 5000},
                    "default_rate": 5000,
                },
            ]
        }
        with self.accessor as acc:
            acc.populate_tag_based_costs(
                self.start_date,
                self.dh.this_month_end,
                self.ocp_provider_uuid,
                test_mapping,
                {"cluster_id": "test", "cluster_alias": "test"},
            )
            mock_trino_exec.assert_called()

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    @patch("masu.database.ocp_report_db_accessor.pkgutil.get_data", wraps=pkgutil.get_data)
    def test_populate_tag_based_costs_use_rtu(self, mock_get_data, mock_trino_exec, mock_trino_exists):
        """Test that use_rtu=True selects the rates_to_usage SQL template variants."""
        test_mapping = {
            metric_constants.OCP_GPU_MONTH: [
                {
                    "rate_type": "Infrastructure",
                    "tag_key": "nvidia",
                    "value_rates": {"Tesla T4": 1000},
                    "default_rate": 1000,
                },
            ]
        }
        with self.accessor as acc:
            acc.populate_tag_based_costs(
                self.start_date,
                self.dh.this_month_end,
                self.ocp_provider_uuid,
                test_mapping,
                {"cluster_id": "test", "cluster_alias": "test"},
                use_rtu=True,
            )
        used_paths = [call_args.args[1] for call_args in mock_get_data.call_args_list]
        self.assertTrue(used_paths)
        for path in used_paths:
            self.assertTrue(path.endswith("_rtu.sql"), f"expected rtu SQL file, got {path}")

    @patch("masu.database.ocp_report_db_accessor.is_feature_flag_enabled_by_schema", return_value=False)
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_gpu_cost_model_disabled_by_unleash(self, mock_trino_exec, mock_trino_exists, mock_feature_flag):
        """Test that GPU cost model is skipped when Unleash flag is disabled."""
        # Tag key is the GPU vendor, value_rates contains model-specific rates
        test_mapping = {
            metric_constants.OCP_GPU_MONTH: [
                {
                    "rate_type": "Infrastructure",
                    "tag_key": "nvidia",
                    "value_rates": {"Tesla T4": 1000},
                    "default_rate": 1000,
                }
            ]
        }
        with self.accessor as acc:
            acc.populate_tag_based_costs(
                self.start_date,
                self.dh.this_month_end,
                self.ocp_provider_uuid,
                test_mapping,
                {"cluster_id": "test", "cluster_alias": "test"},
            )
            # Should not call SQL execution when flag is disabled
            mock_trino_exec.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=True)
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_multipart_sql_query")
    def test_gpu_tag_based_costs_skipped_when_no_cluster_id(self, mock_trino_exec, mock_trino_exists):
        """Test that GPU tag based costs are skipped when cluster_id is None."""
        test_mapping = {
            metric_constants.OCP_GPU_MONTH: [
                {
                    "rate_type": "Infrastructure",
                    "tag_key": "nvidia",
                    "value_rates": {"Tesla T4": 1000},
                    "default_rate": 1000,
                }
            ]
        }
        for empty_cluster_id in (None, ""):
            with self.subTest(cluster_id=empty_cluster_id):
                mock_trino_exec.reset_mock()
                with self.accessor as acc:
                    acc.populate_tag_based_costs(
                        self.start_date,
                        self.dh.this_month_end,
                        self.ocp_provider_uuid,
                        test_mapping,
                        {"cluster_id": empty_cluster_id, "cluster_alias": None},
                    )
                    mock_trino_exec.assert_not_called()

    def test_gpu_sql_template_includes_unmatched_models_with_zero_cost(self):
        """COST-7243: GPU models without a matching rate must NOT be filtered out.

        When value_rates is defined (per-model rates in the cost model) but a GPU
        model has no matching entry, the SQL must still insert a row for it with
        calculated_cost = 0.  Previously the template added a WHERE filter that
        silently dropped those rows.
        """
        from jinjasql import JinjaSql

        sql_template = pkgutil.get_data("masu.database", "trino_sql/openshift/cost_model/monthly_cost_gpu.sql")
        sql_template = sql_template.decode("utf-8")

        params = {
            "schema": "test_schema",
            "cost_model_id": "00000000-0000-0000-0000-000000000001",
            "report_period_id": 1,
            "source_uuid": "00000000-0000-0000-0000-000000000002",
            "start_date": "2024-01-01",
            "end_date": "2024-01-31",
            "year": "2024",
            "month": "01",
            "cluster_id": "'test-cluster'",
            "cluster_alias": "'test-alias'",
            "tag_key": "nvidia",
            "rate_type": "'gpu_distributed'",
            "metric_type": "'OCP_GPU_MONTH'",
            "custom_name": "'custom'",
            "amortized_denominator": 31,
            "rate_uuid": "00000000-0000-0000-0000-000000000003",
            # value_rates with one known model — other GPU models are unmatched
            "value_rates": {"A100": 5000},
            # no default_rate — this is the case that previously caused rows to vanish
        }

        rendered_sql, _ = JinjaSql(param_style="named").prepare_query(sql_template, params)

        # gpu.gpu_model_name = 'A100' must appear exactly once: in the CASE WHEN expression.
        # Any additional occurrence means the restrictive WHERE filter was not removed.
        self.assertEqual(rendered_sql.count("gpu.gpu_model_name = 'A100'"), 1)
        # The CASE must fall back to 0 for unmatched models (ELSE 0)
        self.assertIn("ELSE 0", rendered_sql)

    def test_self_hosted_gpu_sql_template_includes_unmatched_models_with_zero_cost(
        self,
    ):
        """COST-7243: on-prem (self-hosted/PG) GPU template must not filter unmatched models."""
        from jinjasql import JinjaSql

        sql_template = pkgutil.get_data("masu.database", "self_hosted_sql/openshift/cost_model/monthly_cost_gpu.sql")
        sql_template = sql_template.decode("utf-8")

        params = {
            "schema": "test_schema",
            "cost_model_id": "00000000-0000-0000-0000-000000000001",
            "report_period_id": 1,
            "source_uuid": "00000000-0000-0000-0000-000000000002",
            "start_date": "2024-01-01",
            "end_date": "2024-01-31",
            "year": "2024",
            "month": "01",
            "cluster_id": "'test-cluster'",
            "cluster_alias": "'test-alias'",
            "tag_key": "nvidia",
            "rate_type": "'gpu_distributed'",
            "metric_type": "'OCP_GPU_MONTH'",
            "custom_name": "'custom'",
            "amortized_denominator": 31,
            "rate_uuid": "00000000-0000-0000-0000-000000000003",
            "value_rates": {"A100": 5000},
        }

        rendered_sql, _ = JinjaSql(param_style="named").prepare_query(sql_template, params)

        # gpu.gpu_model_name = 'A100' must appear exactly once: in the CASE WHEN expression.
        self.assertEqual(rendered_sql.count("gpu.gpu_model_name = 'A100'"), 1)
        # The CASE must fall back to 0 for unmatched models (ELSE 0)
        self.assertIn("ELSE 0", rendered_sql)

    def test_cleanup_ocp_tags_values_removes_orphans_keeps_referenced(self):
        """COST-7904: orphan tag values deleted; rows still in label summaries kept."""
        from model_bakery import baker

        from reporting.provider.ocp.models import OCPTagsValues
        from reporting.provider.ocp.models import OCPUsagePodLabelSummary

        orphan_key = "cost7904_orphan_key"
        orphan_value = "cost7904_orphan_value"
        live_key = "cost7904_live_key"
        live_value = "cost7904_live_value"

        with schema_context(self.schema):
            OCPTagsValues.objects.filter(key__in=[orphan_key, live_key]).delete()
            report_period = OCPUsageReportPeriod.objects.filter(provider_id=self.ocp_provider_uuid).first()
            self.assertIsNotNone(report_period)

            baker.make(
                OCPTagsValues,
                key=orphan_key,
                value=orphan_value,
                cluster_ids=["cost7904-cluster"],
                cluster_aliases=["cost7904-alias"],
                namespaces=["cost7904-ns"],
                nodes=["cost7904-node"],
            )
            baker.make(
                OCPTagsValues,
                key=live_key,
                value=live_value,
                cluster_ids=["cost7904-cluster"],
                cluster_aliases=["cost7904-alias"],
                namespaces=["cost7904-ns"],
                nodes=["cost7904-node"],
            )
            baker.make(
                OCPUsagePodLabelSummary,
                key=live_key,
                values=[live_value],
                report_period=report_period,
                namespace="cost7904-ns",
                node="cost7904-node",
            )

        with OCPReportDBAccessor(self.schema) as accessor:
            accessor.cleanup_ocp_tags_values()

        with schema_context(self.schema):
            self.assertFalse(
                OCPTagsValues.objects.filter(key=orphan_key, value=orphan_value).exists(),
                "Orphan tag value should be deleted",
            )
            self.assertTrue(
                OCPTagsValues.objects.filter(key=live_key, value=live_value).exists(),
                "Referenced tag value should be retained",
            )
            OCPUsagePodLabelSummary.objects.filter(key=live_key, namespace="cost7904-ns").delete()
            OCPTagsValues.objects.filter(key__in=[orphan_key, live_key]).delete()


@override_settings(ONPREM=False)
class OCPReportDBAccessorGPUUITest(MasuTestCase):
    """Test Cases for GPU UI summary table population."""

    def setUp(self):
        """Set up test fixtures."""
        super().setUp()
        self.accessor = OCPReportDBAccessor(schema=self.schema)
        self.sql_params = {
            "start_date": self.dh.this_month_start.date(),
            "end_date": self.dh.this_month_end.date(),
            "source_uuid": self.ocp_provider.uuid,
            "year": "2026",
            "month": "01",
        }

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    def test_reporting_period_has_gpu_data_returns_false_when_no_table(self, mock_trino_table_exists):
        """Test that _reporting_period_has_gpu_data returns False when GPU table does not exist."""
        mock_trino_table_exists.return_value = False
        with self.accessor as acc:
            self.assertFalse(acc._reporting_period_has_gpu_data(self.ocp_provider.uuid, self.dh.last_month_start))

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    def test_reporting_period_has_gpu_data_returns_false_when_source_not_in_partitions(
        self, mock_trino_table_exists, mock_trino_raw_sql
    ):
        """Test that _reporting_period_has_gpu_data returns False when source has no GPU data for the period."""
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[0]]
        with self.accessor as acc:
            self.assertFalse(acc._reporting_period_has_gpu_data(self.ocp_provider.uuid, self.dh.last_month_start))

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    def test_reporting_period_has_gpu_data_returns_true_when_source_has_data(
        self, mock_trino_table_exists, mock_trino_raw_sql
    ):
        """Test that _reporting_period_has_gpu_data returns True when source has GPU data for the period."""
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[3]]
        with self.accessor as acc:
            self.assertTrue(acc._reporting_period_has_gpu_data(self.ocp_provider.uuid, self.dh.last_month_start))

    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    def test_reporting_period_has_gpu_data_filters_by_year_and_month(
        self, mock_trino_table_exists, mock_trino_raw_sql
    ):
        """Test that _reporting_period_has_gpu_data passes year and month in the SQL query."""
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[1]]
        test_date = self.dh.last_month_start
        with self.accessor as acc:
            acc._reporting_period_has_gpu_data(self.ocp_provider.uuid, test_date)
        bound = mock_trino_raw_sql.call_args.kwargs["sql_params"]
        self.assertEqual(bound["year"], str(test_date.year))
        self.assertEqual(bound["month"], str(test_date.month).zfill(2))
        self.assertEqual(
            bound["month_no_zero"],
            str(test_date.month).zfill(2).lstrip("0") or "0",
        )

    @override_settings(ONPREM=True)
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    def test_reporting_period_has_gpu_data_onprem_queries_postgres_not_hive(
        self, mock_trino_table_exists, mock_execute_raw_sql
    ):
        """On-prem must not run Hive $partitions SQL against PostgreSQL."""
        mock_trino_table_exists.return_value = True
        mock_execute_raw_sql.return_value = [(2,)]
        with self.accessor as acc:
            self.assertTrue(acc._reporting_period_has_gpu_data(self.ocp_provider.uuid, self.dh.last_month_start))
        mock_execute_raw_sql.assert_called_once()
        executed_sql = mock_execute_raw_sql.call_args[0][1]
        self.assertIn(f'"{self.schema}"."openshift_gpu_usage_line_items_daily"', executed_sql)
        self.assertNotIn("hive.", executed_sql)
        self.assertNotIn("$partitions", executed_sql)

    @override_settings(ONPREM=True)
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    def test_reporting_period_has_gpu_data_onprem_returns_false_when_zero_rows(
        self, mock_trino_table_exists, mock_execute_raw_sql
    ):
        mock_trino_table_exists.return_value = True
        mock_execute_raw_sql.return_value = [(0,)]
        with self.accessor as acc:
            self.assertFalse(acc._reporting_period_has_gpu_data(self.ocp_provider.uuid, self.dh.last_month_start))

    @patch("masu.database.ocp_report_db_accessor.get_cluster_id_from_provider")
    @patch("masu.database.ocp_report_db_accessor.CostModelDBAccessor")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_populate_gpu_ui_summary_table_with_usage_only_no_cluster_id(
        self,
        mock_trino_raw_sql,
        mock_trino_table_exists,
        mock_cost_model_accessor,
        mock_get_cluster_id,
    ):
        """Test that GPU UI table is not populated when source has no cluster ID."""
        mock_get_cluster_id.return_value = None
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[1]]  # Source has GPU data
        mock_cost_model_instance = Mock()
        mock_cost_model_instance.metric_to_tag_params_map = {}
        mock_cost_model_accessor.return_value = mock_cost_model_instance
        with (
            patch.object(self.accessor, "_execute_trino_multipart_sql_query") as mock_trino_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            mock_trino_exec.assert_not_called()
            mock_get_cluster_id.assert_called_once_with(self.ocp_provider.uuid)

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_populate_gpu_ui_summary_table_with_usage_only_no_gpu_data(
        self, mock_trino_raw_sql, mock_trino_table_exists
    ):
        """Test that GPU UI table is not populated when source has no GPU data in Trino."""
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[0]]  # No GPU data (count is 0)
        with (
            patch.object(self.accessor, "_execute_trino_multipart_sql_query") as mock_trino_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            mock_trino_exec.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.CostModelDBAccessor")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_populate_gpu_ui_summary_table_with_usage_only_has_cost_model(
        self, mock_trino_raw_sql, mock_trino_table_exists, mock_cost_model_accessor
    ):
        """Test that GPU UI table is not populated when source has GPU cost model configured."""
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[5]]  # Source has GPU data (5 partitions)
        mock_cost_model_instance = Mock()
        mock_cost_model_instance.metric_to_tag_params_map = {
            metric_constants.OCP_GPU_MONTH: [{"rate_type": "Infrastructure", "tag_key": "nvidia"}]
        }
        mock_cost_model_accessor.return_value.__enter__ = Mock(return_value=mock_cost_model_instance)
        mock_cost_model_accessor.return_value.__exit__ = Mock(return_value=False)
        with (
            patch.object(self.accessor, "_execute_trino_multipart_sql_query") as mock_trino_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            mock_trino_exec.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.get_cluster_alias_from_cluster_id")
    @patch("masu.database.ocp_report_db_accessor.get_cluster_id_from_provider")
    @patch("masu.database.ocp_report_db_accessor.CostModelDBAccessor")
    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_populate_gpu_ui_summary_table_with_usage_only_no_cost_model(
        self,
        mock_trino_raw_sql,
        mock_trino_table_exists,
        mock_cost_model_accessor,
        mock_get_cluster_id,
        mock_get_cluster_alias,
    ):
        """Test that GPU UI table is populated when source has GPU data but no cost model."""
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[3]]  # Source has GPU data (3 partitions)
        mock_cost_model_instance = Mock()
        mock_cost_model_instance.metric_to_tag_params_map = {}  # No GPU cost model
        mock_cost_model_accessor.return_value = mock_cost_model_instance
        mock_get_cluster_id.return_value = "test-cluster-id"
        mock_get_cluster_alias.return_value = "test-cluster-alias"
        with (
            patch.object(self.accessor, "_execute_trino_multipart_sql_query") as mock_trino_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            mock_trino_exec.assert_called_once()

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_populate_gpu_ui_summary_table_with_usage_only_source_in_trino_returns_zero(
        self, mock_trino_raw_sql, mock_trino_table_exists
    ):
        """Test that GPU UI table is not populated when source check returns zero count."""
        mock_trino_table_exists.return_value = True
        mock_trino_raw_sql.return_value = [[0]]  # Source has no GPU data (count is 0)
        with (
            patch.object(self.accessor, "_execute_trino_multipart_sql_query") as mock_trino_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            # With the fix, 0 is now falsy and function returns early
            mock_trino_exec.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.get_cluster_alias_from_cluster_id")
    @patch("masu.database.ocp_report_db_accessor.get_cluster_id_from_provider")
    @patch("masu.database.ocp_report_db_accessor.CostModelDBAccessor")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_sql_folder_name")
    @patch("reporting.provider.ocp.self_hosted_models.OCPGPUUsageLineItem")
    def test_populate_gpu_ui_summary_table_onprem_no_gpu_data(
        self,
        mock_gpu_model,
        mock_get_sql_folder,
        mock_cost_model_accessor,
        mock_get_cluster_id,
        mock_get_cluster_alias,
    ):
        """Test that GPU UI table is not populated in on-prem mode when no GPU data exists."""
        mock_get_sql_folder.return_value = "self_hosted_sql"
        mock_gpu_model.objects.filter.return_value.exists.return_value = False
        with (
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as mock_psql_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            mock_psql_exec.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.get_cluster_alias_from_cluster_id")
    @patch("masu.database.ocp_report_db_accessor.get_cluster_id_from_provider")
    @patch("masu.database.ocp_report_db_accessor.CostModelDBAccessor")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_sql_folder_name")
    @patch("reporting.provider.ocp.self_hosted_models.OCPGPUUsageLineItem")
    def test_populate_gpu_ui_summary_table_onprem_with_gpu_data(
        self,
        mock_gpu_model,
        mock_get_sql_folder,
        mock_cost_model_accessor,
        mock_get_cluster_id,
        mock_get_cluster_alias,
    ):
        """Test that GPU UI table is populated in on-prem mode when GPU data exists."""
        mock_get_sql_folder.return_value = "self_hosted_sql"
        mock_cost_model_instance = Mock()
        mock_cost_model_instance.metric_to_tag_params_map = {}  # No GPU cost model
        mock_cost_model_accessor.return_value = mock_cost_model_instance
        mock_get_cluster_id.return_value = "test-cluster-id"
        mock_get_cluster_alias.return_value = "test-cluster-alias"
        mock_gpu_model.objects.filter.return_value.exists.return_value = True
        with (
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as mock_psql_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            mock_psql_exec.assert_called_once()

    @patch("masu.database.ocp_report_db_accessor.get_cluster_alias_from_cluster_id")
    @patch("masu.database.ocp_report_db_accessor.get_cluster_id_from_provider")
    @patch("masu.database.ocp_report_db_accessor.CostModelDBAccessor")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_sql_folder_name")
    @patch("reporting.provider.ocp.self_hosted_models.OCPGPUUsageLineItem")
    def test_populate_gpu_ui_summary_table_onprem_with_cost_model(
        self,
        mock_gpu_model,
        mock_get_sql_folder,
        mock_cost_model_accessor,
        mock_get_cluster_id,
        mock_get_cluster_alias,
    ):
        """Test that GPU UI table is not populated in on-prem mode when cost model exists."""
        mock_get_sql_folder.return_value = "self_hosted_sql"
        mock_cost_model_instance = Mock()
        mock_cost_model_instance.metric_to_tag_params_map = {
            metric_constants.OCP_GPU_MONTH: [{"rate_type": "Infrastructure", "tag_key": "nvidia"}]
        }
        mock_cost_model_accessor.return_value = mock_cost_model_instance
        mock_get_cluster_id.return_value = "test-cluster-id"
        mock_get_cluster_alias.return_value = "test-cluster-alias"
        mock_gpu_model.objects.filter.return_value.exists.return_value = True
        with (
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as mock_psql_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            # Should not execute SQL because cost model exists
            mock_psql_exec.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.get_cluster_id_from_provider")
    @patch("masu.database.ocp_report_db_accessor.CostModelDBAccessor")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor.get_sql_folder_name")
    @patch("reporting.provider.ocp.self_hosted_models.OCPGPUUsageLineItem")
    def test_populate_gpu_ui_summary_table_onprem_no_cluster_id(
        self,
        mock_gpu_model,
        mock_get_sql_folder,
        mock_cost_model_accessor,
        mock_get_cluster_id,
    ):
        """Test that GPU UI table is not populated in on-prem mode when no cluster ID exists."""
        mock_get_sql_folder.return_value = "self_hosted_sql"
        mock_cost_model_instance = Mock()
        mock_cost_model_instance.metric_to_tag_params_map = {}
        mock_cost_model_accessor.return_value = mock_cost_model_instance
        mock_get_cluster_id.return_value = None  # No cluster ID
        mock_gpu_model.objects.filter.return_value.exists.return_value = True
        with (
            patch.object(self.accessor, "_prepare_and_execute_raw_sql_query") as mock_psql_exec,
            self.accessor as acc,
        ):
            acc._populate_gpu_ui_summary_table_with_usage_only(self.sql_params)
            mock_psql_exec.assert_not_called()

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino",
        return_value=True,
    )
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_populate_virtualization_ui_summary_table_uses_source_in_trino_table(
        self, mock_trino_sql, mock_psql, mock_schema_exists, mock_trino_table_exists
    ):
        """Test that _populate_virtualization_ui_summary_table uses _execute_trino_raw_sql_query."""
        mock_trino_table_exists.return_value = True
        mock_trino_sql.return_value = [[1]]  # Source found in VM table (count is 1)
        with (
            patch.object(self.accessor, "_execute_trino_multipart_sql_query"),
            self.accessor as acc,
        ):
            acc._populate_virtualization_ui_summary_table(self.sql_params)
            # Verify _execute_trino_raw_sql_query was called for VM usage table
            mock_trino_sql.assert_called()

    @patch("masu.database.ocp_report_db_accessor.trino_table_exists")
    @patch(
        "masu.database.ocp_report_db_accessor.OCPReportDBAccessor.schema_exists_trino",
        return_value=True,
    )
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._prepare_and_execute_raw_sql_query")
    @patch("masu.database.ocp_report_db_accessor.OCPReportDBAccessor._execute_trino_raw_sql_query")
    def test_populate_virtualization_ui_summary_table_vm_table_not_in_source(
        self, mock_trino_sql, mock_psql, mock_schema_exists, mock_trino_table_exists
    ):
        """Test that _populate_virtualization_ui_summary_table uses fallback when VM table has no source data."""
        mock_trino_table_exists.return_value = True
        mock_trino_sql.return_value = [[0]]  # Source NOT found in VM table (count is 0)
        with (
            patch.object(self.accessor, "_execute_trino_multipart_sql_query"),
            patch("masu.database.ocp_report_db_accessor.pkgutil.get_data") as mock_get_data,
            self.accessor as acc,
        ):
            mock_get_data.return_value = b"SELECT 1"
            acc._populate_virtualization_ui_summary_table(self.sql_params)
            # Verify that the fallback SQL file is used when source is not in VM table
            calls = mock_get_data.call_args_list
            # Should use populate_vm_tmp_table.sql (fallback) instead of populate_vm_tmp_table_with_vm_report.sql
            sql_files_used = [str(call) for call in calls]
            self.assertTrue(any("populate_vm_tmp_table.sql" in s for s in sql_files_used))


class EnabledKeysCteTest(MasuTestCase):
    """Tests for the daily-summary enabled-tag CTE keep-list."""

    VM_KEY = "vm_kubevirt_io_name"

    def _enabled_keys(self):
        """Run the UNION CTE used by daily-summary SQL."""
        sql = f"""
            SELECT array_agg(key ORDER BY key)
            FROM (
                SELECT '{self.VM_KEY}' AS key
                UNION ALL
                SELECT key
                FROM {self.schema}.reporting_enabledtagkeys
                WHERE enabled = true
                  AND provider_type = 'OCP'
            ) always_include_vm
        """
        with connection.cursor() as cur:
            cur.execute(sql)
            return cur.fetchone()[0] or []

    def test_vm_label_kept_when_no_ocp_tags_enabled(self):
        """The VM label must remain in the allowlist even with zero enabled OCP tags."""
        with schema_context(self.schema):
            original = dict(
                EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP).values_list("uuid", "enabled")
            )
            try:
                EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP).update(enabled=False)
                keys = self._enabled_keys()
                self.assertIn(self.VM_KEY, keys)
                self.assertEqual(keys.count(self.VM_KEY), 1)
            finally:
                for tag in EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_OCP):
                    tag.enabled = original.get(tag.uuid, False)
                    tag.save(update_fields=["enabled"])

    def test_vm_label_kept_alongside_enabled_ocp_tags(self):
        """The VM label must still be present when other OCP tags are enabled."""
        with schema_context(self.schema):
            extra, created = EnabledTagKeys.objects.get_or_create(
                key="app",
                provider_type=Provider.PROVIDER_OCP,
                defaults={"enabled": True},
            )
            was_enabled = extra.enabled
            extra.enabled = True
            extra.save(update_fields=["enabled"])
            try:
                keys = self._enabled_keys()
                self.assertIn(self.VM_KEY, keys)
                self.assertIn("app", keys)
            finally:
                if created:
                    extra.delete()
                else:
                    extra.enabled = was_enabled
                    extra.save(update_fields=["enabled"])


class OCPMarkupSkipUnchangedTest(MasuTestCase):
    """Test that populate_markup_cost skips rows a 0 markup would not change."""

    def setUp(self):
        """Give some rows of an OCP-on-cloud cluster a stale markup and leave the rest NULL."""
        super().setUp()
        self.cluster_id = "OCP-on-AWS"
        with schema_context(self.schema):
            rows = OCPUsageLineItemDailySummary.objects.filter(cluster_id=self.cluster_id)
            dates = rows.aggregate(start=Min("usage_start"), end=Max("usage_start"))
            self.start_date, self.end_date = dates["start"], dates["end"]
            rows.update(infrastructure_markup_cost=None, infrastructure_project_markup_cost=None)
            self.stale_uuids = list(
                rows.exclude(infrastructure_raw_cost__isnull=True)
                .exclude(infrastructure_raw_cost=0)
                .values_list("uuid", flat=True)[:5]
            )
            rows.filter(uuid__in=self.stale_uuids).update(
                infrastructure_markup_cost=F("infrastructure_raw_cost") * Decimal("0.1"),
                infrastructure_project_markup_cost=Decimal("1.5"),
            )
        self.assertTrue(self.stale_uuids, "test data has no OCP-on-AWS rows with infrastructure cost")

    def _populate(self, markup):
        with OCPReportDBAccessor(self.schema) as accessor:
            accessor.populate_markup_cost(markup, self.start_date, self.end_date, self.cluster_id)

    def _markups(self):
        with schema_context(self.schema):
            return {
                row["uuid"]: (row["infrastructure_markup_cost"], row["infrastructure_project_markup_cost"])
                for row in OCPUsageLineItemDailySummary.objects.filter(cluster_id=self.cluster_id).values(
                    "uuid", "infrastructure_markup_cost", "infrastructure_project_markup_cost"
                )
            }

    def test_zero_markup_clears_stale_markup_and_leaves_null_rows(self):
        """Markup 0 only rewrites rows that still have a non-zero markup."""
        self._populate(Decimal(0))
        markups = self._markups()
        for row_uuid, values in markups.items():
            with self.subTest(row=row_uuid):
                if row_uuid in self.stale_uuids:
                    self.assertEqual(values, (Decimal(0), Decimal(0)))
                else:
                    self.assertEqual(values, (None, None))

    def test_non_zero_markup_writes_every_row(self):
        """A non-zero markup writes raw cost times markup to every row."""
        self._populate(Decimal("0.25"))
        with schema_context(self.schema):
            rows = OCPUsageLineItemDailySummary.objects.filter(cluster_id=self.cluster_id)
            for row in rows.values(
                "infrastructure_raw_cost",
                "infrastructure_project_raw_cost",
                "infrastructure_markup_cost",
                "infrastructure_project_markup_cost",
            ):
                # The columns keep 15 decimal places, rounded by the database.
                expected = (row["infrastructure_raw_cost"] or 0) * Decimal("0.25")
                expected_project = (row["infrastructure_project_raw_cost"] or 0) * Decimal("0.25")
                self.assertAlmostEqual(row["infrastructure_markup_cost"], expected, delta=Decimal("1e-14"))
                self.assertAlmostEqual(
                    row["infrastructure_project_markup_cost"], expected_project, delta=Decimal("1e-14")
                )

    def test_only_zero_markup_update_is_filtered(self):
        """The UPDATE carries the non-zero filter for markup 0 only."""
        for markup, filtered in ((Decimal(0), True), (Decimal("0.25"), False)):
            with self.subTest(markup=markup):
                with CaptureQueriesContext(connection) as captured:
                    self._populate(markup)
                updates = [q["sql"] for q in captured.captured_queries if q["sql"].startswith("UPDATE")]
                self.assertEqual(len(updates), 1)
                self.assertEqual('infrastructure_markup_cost" IS NOT NULL' in updates[0], filtered)


class OCPTagMappingTimeoutPostgreSQLTest(SimpleTestCase):
    """Exercise statement cancellation on a real autocommit PostgreSQL connection."""

    databases = {"default"}

    @override_settings(OCP_TAG_MAPPING_STATEMENT_TIMEOUT_MS=0)
    def test_nonpositive_configured_timeout_is_rejected(self):
        accessor = OCPReportDBAccessor(schema="public")
        with self.assertRaisesRegex(ValueError, "OCP_TAG_MAPPING_STATEMENT_TIMEOUT_MS"):
            with accessor._tag_mapping_statement_timeout():
                self.fail("invalid timeout entered the guarded statement")

    @override_settings(OCP_TAG_MAPPING_STATEMENT_TIMEOUT_MS=10)
    def test_cancelled_statement_restores_timeout_and_connection(self):
        accessor = OCPReportDBAccessor(schema="public")
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            original = cursor.fetchone()[0]
        with self.assertRaises(OperationalError):
            with accessor._tag_mapping_statement_timeout():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_sleep(0.1)")
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            self.assertEqual(cursor.fetchone()[0], original)
            cursor.execute("SELECT 1")
            self.assertEqual(cursor.fetchone()[0], 1)

    @override_settings(OCP_TAG_MAPPING_STATEMENT_TIMEOUT_MS=20)
    def test_existing_shorter_timeout_is_preserved(self):
        accessor = OCPReportDBAccessor(schema="public")
        with connection.cursor() as cursor:
            cursor.execute("SHOW statement_timeout")
            original = cursor.fetchone()[0]
            cursor.execute("SELECT set_config('statement_timeout', %s, false)", ["10ms"])
        try:
            with accessor._tag_mapping_statement_timeout() as effective_ms:
                self.assertEqual(effective_ms, 10)
                with connection.cursor() as cursor:
                    cursor.execute("SHOW statement_timeout")
                    self.assertEqual(cursor.fetchone()[0], "10ms")
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('statement_timeout', %s, false)", [original])

    @override_settings(OCP_TAG_MAPPING_STATEMENT_TIMEOUT_MS=10)
    def test_cancelled_statement_log_excludes_sql(self):
        accessor = OCPReportDBAccessor(schema="public")
        with (
            self.assertLogs("masu.database.report_db_accessor_base", level="WARNING") as captured,
            self.assertRaises(ExtendedDBException) as raised,
            accessor._tag_mapping_statement_timeout(),
        ):
            accessor._execute_raw_sql_query(
                "tag mapping", "SELECT pg_sleep(0.1) /* secret-tag-value */", redact_query_on_error=True
            )
        self.assertEqual(raised.exception.pgcode, "57014")
        self.assertNotIn("secret-tag-value", " ".join(captured.output))
        self.assertIn("57014", " ".join(captured.output))
