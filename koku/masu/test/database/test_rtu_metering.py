#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Metering on rates_to_usage (COST-7529): RTU rows carry metric, quantity and rate.

Runs the real RTU insert templates for one daily summary row. Every row must satisfy
calculated_cost = metered_quantity * rate_value, with the quantity in the metric's unit and the
rate as entered in the price list (per month for monthly rates).
"""
import uuid
from datetime import date
from datetime import datetime
from decimal import Decimal

from django.conf import settings
from django_tenants.utils import schema_context

from cost_models.models import CostModel
from cost_models.models import PriceList
from cost_models.models import PriceListCostModelMap
from cost_models.models import Rate
from masu.database.ocp_report_db_accessor import OCPReportDBAccessor
from masu.test import MasuTestCase
from masu.util.ocp.common import get_amortized_monthly_cost_model_rate
from reporting.provider.ocp.models import OCPUsageLineItemDailySummary
from reporting.provider.ocp.models import OCPUsageReportPeriod
from reporting.provider.ocp.models import RatesToUsage

DAY = date(2026, 6, 1)

# metric -> (metric_type, rate, expected quantity for the daily summary row in setUp)
USAGE_RATES = {
    "cpu_core_usage_per_hour": ("cpu", Decimal("0.11"), Decimal("4")),
    "cpu_core_request_per_hour": ("cpu", Decimal("0.13"), Decimal("5")),
    "cpu_core_effective_usage_per_hour": ("cpu", Decimal("0.17"), Decimal("3")),
    # cpu distribution: the pod's effective core-hours
    "node_core_cost_per_hour": ("node", Decimal("0.19"), Decimal("3")),
    "cluster_core_cost_per_hour": ("cluster", Decimal("0.23"), Decimal("3")),
    # pod share of the node (3/3) * node share of the cluster (192/768) * hours (192/8): 6 cluster-hours
    "cluster_cost_per_hour": ("cluster", Decimal("2.5"), Decimal("6")),
    "memory_gb_usage_per_hour": ("memory", Decimal("0.029"), Decimal("10")),
    "memory_gb_request_per_hour": ("memory", Decimal("0.031"), Decimal("12")),
    "memory_gb_effective_usage_per_hour": ("memory", Decimal("0.037"), Decimal("11")),
    "storage_gb_usage_per_month": ("storage", Decimal("0.41"), Decimal("0.5")),
    "storage_gb_request_per_month": ("storage", Decimal("0.43"), Decimal("0.75")),
}


class _MeteringFixture(MasuTestCase):
    """A cost model with one usage rate per metric and one daily summary row (June 2026)."""

    def setUp(self):
        super().setUp()
        with schema_context(self.schema):
            self.cost_model = CostModel.objects.create(
                name=f"metering-{uuid.uuid4().hex[:8]}",
                description="metering test",
                source_type="OCP",
                rates=[],
                distribution="cpu",
                distribution_info={"distribution_type": "cpu"},
            )
            price_list = PriceList.objects.create(
                name=f"metering-{uuid.uuid4().hex[:8]}",
                description="metering test",
                currency="USD",
                effective_start_date=date(2026, 1, 1),
                effective_end_date=date(2099, 12, 31),
                rates=[],
            )
            PriceListCostModelMap.objects.create(price_list=price_list, cost_model=self.cost_model, priority=1)
            for metric, (metric_type, rate, _) in USAGE_RATES.items():
                Rate.objects.create(
                    price_list=price_list,
                    custom_name=metric[:50],
                    metric=metric,
                    metric_type=metric_type,
                    cost_type="Infrastructure",
                    default_rate=rate,
                )
            cluster_id = f"metering-{uuid.uuid4().hex[:8]}"
            self.report_period = OCPUsageReportPeriod.objects.create(
                cluster_id=cluster_id,
                report_period_start=datetime(2026, 6, 1, tzinfo=settings.UTC),
                report_period_end=datetime(2026, 7, 1, tzinfo=settings.UTC),
                provider_id=self.ocp_provider_uuid,
            )
            OCPUsageLineItemDailySummary.objects.create(
                uuid=uuid.uuid4(),
                report_period=self.report_period,
                cluster_id=cluster_id,
                source_uuid=self.ocp_provider_uuid,
                namespace="metering-ns",
                node=f"metering-node-{uuid.uuid4().hex[:8]}",
                persistentvolumeclaim="metering-pvc",
                data_source="Pod",
                usage_start=DAY,
                usage_end=DAY,
                pod_usage_cpu_core_hours=Decimal("4"),
                pod_request_cpu_core_hours=Decimal("5"),
                pod_effective_usage_cpu_core_hours=Decimal("3"),
                pod_usage_memory_gigabyte_hours=Decimal("10"),
                pod_request_memory_gigabyte_hours=Decimal("12"),
                pod_effective_usage_memory_gigabyte_hours=Decimal("11"),
                persistentvolumeclaim_usage_gigabyte_months=Decimal("0.5"),
                volume_request_storage_gigabyte_months=Decimal("0.75"),
                node_capacity_cpu_cores=Decimal("8"),
                node_capacity_cpu_core_hours=Decimal("192"),
                node_capacity_memory_gigabytes=Decimal("32"),
                node_capacity_memory_gigabyte_hours=Decimal("768"),
                cluster_capacity_cpu_core_hours=Decimal("768"),
                cluster_capacity_memory_gigabyte_hours=Decimal("3072"),
            )


class RatesToUsageMeteringTest(_MeteringFixture):
    """insert_usage_rates_to_usage.sql writes metric, metered_quantity and rate_value."""

    def _rows(self):
        with schema_context(self.schema):
            # The pipeline passes uuid.UUID values; a plain string would bind as text.
            OCPReportDBAccessor(self.schema).populate_usage_rates_to_usage(
                DAY, DAY, uuid.UUID(str(self.ocp_provider_uuid)), self.report_period.id, self.cost_model.uuid
            )
            return {
                row.metric: row
                for row in RatesToUsage.objects.filter(
                    report_period_id=self.report_period.id, cost_model_id=self.cost_model.uuid
                )
            }

    def test_every_usage_rate_row_is_metered(self):
        """One row per usage metric, with the quantity in the metric's unit and the rate as entered."""
        rows = self._rows()
        self.assertEqual(set(rows), set(USAGE_RATES))
        for metric, (_, rate, quantity) in USAGE_RATES.items():
            with self.subTest(metric=metric):
                row = rows[metric]
                self.assertEqual(row.rate_value, rate)
                self.assertAlmostEqual(row.metered_quantity, quantity, places=9)

    def test_cost_is_quantity_times_rate(self):
        """The metering invariant: calculated_cost = metered_quantity * rate_value on every row."""
        for metric, row in self._rows().items():
            with self.subTest(metric=metric):
                self.assertAlmostEqual(row.calculated_cost, row.metered_quantity * row.rate_value, places=9)


# cost_type -> (metric, monthly rate, expected quantity). The row in setUp used 3 of the node's
# 192 effective core-hours (cpu distribution), the cluster has 768, the node 8 cores; June has 30
# days. A whole node for a whole month would meter exactly 1 node-month.
MONTHLY_RATES = {
    "Node": ("node_cost_per_month", Decimal("300"), Decimal("3") / Decimal("192") / Decimal("30")),
    "Cluster": ("cluster_cost_per_month", Decimal("1000"), Decimal("3") / Decimal("768") / Decimal("30")),
    "Node_Core_Month": (
        "node_core_cost_per_month",
        Decimal("12"),
        Decimal("3") / Decimal("192") * Decimal("8") / Decimal("30"),
    ),
}


class MonthlyRatesToUsageMeteringTest(_MeteringFixture):
    """monthly_cost_cluster_and_node_rtu.sql meters fractions of the monthly unit."""

    def _monthly_row(self, cost_type):
        metric, monthly_rate, _ = MONTHLY_RATES[cost_type]
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema).populate_monthly_cost_sql(
                cost_type,
                "Infrastructure",
                get_amortized_monthly_cost_model_rate(monthly_rate, DAY),
                DAY,
                DAY,
                "cpu",
                uuid.UUID(str(self.ocp_provider_uuid)),
                cost_model_id=self.cost_model.uuid,
                custom_name=metric,
                use_rtu=True,
                metric=metric,
                monthly_rate=monthly_rate,
            )
            return RatesToUsage.objects.get(report_period_id=self.report_period.id, monthly_cost_type=cost_type)

    def test_monthly_rows_meter_fractions_of_the_monthly_unit(self):
        """Quantity = usage share / days in month; rate = the monthly rate as entered."""
        for cost_type, (metric, monthly_rate, quantity) in MONTHLY_RATES.items():
            with self.subTest(cost_type=cost_type):
                row = self._monthly_row(cost_type)
                self.assertEqual(row.metric, metric)
                self.assertEqual(row.rate_value, monthly_rate)
                self.assertAlmostEqual(row.metered_quantity, quantity, places=12)
                self.assertAlmostEqual(row.calculated_cost, row.metered_quantity * row.rate_value, places=9)
