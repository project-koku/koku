#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Metering on rates_to_usage (COST-7529): RTU rows carry metric, quantity and rate.

Runs the real RTU insert templates for one daily summary row. Every row must satisfy
calculated_cost = metered_quantity * rate_value, with the quantity in the metric's unit and the
rate as entered in the price list (per month for monthly rates).
"""
import pkgutil
import uuid
from collections import Counter
from collections import defaultdict
from datetime import date
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django_tenants.utils import schema_context

from cost_models.models import CostModel
from cost_models.models import CostModelMap
from cost_models.models import PriceList
from cost_models.models import PriceListCostModelMap
from cost_models.models import Rate
from cost_models.sql_parameters import BaseCostModelParams
from masu.database.ocp_report_db_accessor import OCPReportDBAccessor
from masu.processor.ocp.ocp_cost_model_cost_updater import OCPCostModelCostUpdater
from masu.test import MasuTestCase
from masu.util.common import SummaryRangeConfig
from masu.util.ocp.common import get_amortized_monthly_cost_model_rate
from reporting.provider.ocp.models import OCPCostUIBreakDownP
from reporting.provider.ocp.models import OCPUsageLineItemDailySummary
from reporting.provider.ocp.models import OCPUsageReportPeriod
from reporting.provider.ocp.models import RatesToUsage
from reporting.provider.ocp.self_hosted_models import OCPGPUUsageLineItemDaily
from reporting.provider.ocp.self_hosted_models import OCPNamespaceLabelsLineItemDaily
from reporting.provider.ocp.self_hosted_models import OCPNodeLabelsLineItem
from reporting.provider.ocp.self_hosted_models import OCPUsageLineItemDailySummaryStaging
from reporting.provider.ocp.self_hosted_models import OCPVMUsageLineItem
from reporting.provider.ocp.self_hosted_models import OCPVMUsageLineItemDaily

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

    def _add_summary_row(self, **fields):
        with schema_context(self.schema):
            base = OCPUsageLineItemDailySummary.objects.filter(report_period=self.report_period).first()
        values = {
            "uuid": uuid.uuid4(),
            "report_period": self.report_period,
            "cluster_id": base.cluster_id,
            "source_uuid": self.ocp_provider_uuid,
            "namespace": base.namespace,
            "node": base.node,
            "usage_start": DAY,
            "usage_end": DAY,
        }
        values.update(fields)
        with schema_context(self.schema):
            return OCPUsageLineItemDailySummary.objects.create(**values)

    def _run_monthly(self, cost_type, metric, monthly_rate):
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema).populate_monthly_cost_sql(
                cost_type,
                "Supplementary",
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
            return list(
                RatesToUsage.objects.filter(report_period_id=self.report_period.id, monthly_cost_type=cost_type)
            )

    def test_pvc_rows_meter_pvc_months(self):
        """Each PVC meters 1 / PVCs in the namespace / days in month pvc-months."""
        for pvc in ("metering-pvc-a", "metering-pvc-b"):
            self._add_summary_row(
                data_source="Storage",
                persistentvolumeclaim=pvc,
                persistentvolumeclaim_capacity_gigabyte_months=Decimal("1"),
                volume_labels={},
            )
        # The namespace has three distinct PVCs: the pod row's metering-pvc and the two above.
        rows = self._run_monthly("PVC", "pvc_cost_per_month", Decimal("90"))
        self.assertEqual(len(rows), 2)
        for row in rows:
            with self.subTest(pvc=row.persistentvolumeclaim):
                self.assertEqual(row.metric, "pvc_cost_per_month")
                self.assertEqual(row.rate_value, Decimal("90"))
                self.assertAlmostEqual(row.metered_quantity, Decimal("1") / Decimal("3") / Decimal("30"), places=12)
                self.assertAlmostEqual(row.calculated_cost, row.metered_quantity * row.rate_value, places=9)

    def test_vm_rows_meter_vm_months(self):
        """Each VM and day meters 1 / days in month vm-months."""
        self._add_summary_row(
            data_source="Pod",
            pod_labels={"vm_kubevirt_io_name": "metering-vm"},
            all_labels={"vm_kubevirt_io_name": "metering-vm"},
            pod_request_cpu_core_hours=Decimal("2"),
        )
        rows = self._run_monthly("OCP_VM", "vm_cost_per_month", Decimal("60"))
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.metric, "vm_cost_per_month")
        self.assertEqual(row.rate_value, Decimal("60"))
        self.assertAlmostEqual(row.metered_quantity, Decimal("1") / Decimal("30"), places=12)
        self.assertAlmostEqual(row.calculated_cost, row.metered_quantity * row.rate_value, places=9)


class VirtualMachineRatesToUsageMeteringTest(_MeteringFixture):
    """The VM templates in self_hosted_sql/ (plain PostgreSQL) meter vm-hours, core-hours, core-months.

    They run here against the PostgreSQL line item tables, the same path on-prem uses. Their
    trino_sql/ twins carry the same expressions; the ephemeral check covers them.
    """

    VM = "metering-vm"
    CORES = 4.0

    def setUp(self):
        super().setUp()
        with schema_context(self.schema):
            base = OCPUsageLineItemDailySummary.objects.filter(report_period=self.report_period).first()
            OCPUsageLineItemDailySummary.objects.create(
                uuid=uuid.uuid4(),
                report_period=self.report_period,
                cluster_id=base.cluster_id,
                source_uuid=self.ocp_provider_uuid,
                namespace=base.namespace,
                node=base.node,
                data_source="Pod",
                usage_start=DAY,
                usage_end=DAY,
                pod_labels={"vm_kubevirt_io_name": self.VM},
                all_labels={"vm_kubevirt_io_name": self.VM},
                pod_usage_cpu_core_hours=Decimal("1"),
                pod_request_cpu_core_hours=Decimal("2"),
            )
            # Two hourly intervals of one hour each: 2 hours of uptime, 4 requested cores.
            for hour in (0, 1):
                OCPVMUsageLineItem.objects.create(
                    source=str(self.ocp_provider_uuid),
                    year="2026",
                    month="06",
                    usage_start=DAY,
                    interval_start=datetime(2026, 6, 1, hour, tzinfo=settings.UTC),
                    node=base.node,
                    namespace=base.namespace,
                    vm_name=self.VM,
                    vm_uptime_total_seconds=3600.0,
                    vm_cpu_request_cores=self.CORES,
                )

    def _run(self, template, context, single=True):
        params = BaseCostModelParams(
            schema_name=self.schema,
            start_date=DAY,
            end_date=DAY,
            source_uuid=self.ocp_provider_uuid,
            report_period_id=self.report_period.id,
        ).build_parameters(
            context_params={
                "rate_type": "Infrastructure",
                "cost_model_id": self.cost_model.uuid,
                "rate_uuid": None,
                "custom_name": context["metric"],
                "metric_type": "cpu",
                **context,
            }
        )
        sql = pkgutil.get_data("masu.database", f"self_hosted_sql/openshift/cost_model/{template}").decode("utf-8")
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema)._prepare_and_execute_raw_sql_query(
                "rates_to_usage", sql, params, operation="INSERT"
            )
            if single:
                return RatesToUsage.objects.get(report_period_id=self.report_period.id, metric=context["metric"])

    def assertMetered(self, row, metric, rate, quantity):
        self.assertEqual(row.metric, metric)
        self.assertEqual(row.rate_value, rate)
        self.assertAlmostEqual(row.metered_quantity, quantity, places=12)
        self.assertAlmostEqual(row.calculated_cost, row.metered_quantity * row.rate_value, places=9)

    def test_vm_hourly_rows_meter_vm_hours(self):
        row = self._run(
            "hourly_cost_virtual_machine_rtu.sql",
            {"metric": "vm_cost_per_hour", "hourly_rate": Decimal("0.5"), "use_fractional_hours": True},
        )
        self.assertMetered(row, "vm_cost_per_hour", Decimal("0.5"), Decimal("2"))

    def test_vm_core_hourly_rows_meter_core_hours(self):
        row = self._run("hourly_vm_core_rtu.sql", {"metric": "vm_core_cost_per_hour", "hourly_rate": Decimal("0.07")})
        self.assertMetered(row, "vm_core_cost_per_hour", Decimal("0.07"), Decimal("8"))

    def test_vm_core_monthly_rows_meter_core_months(self):
        monthly_rate = Decimal("30")
        row = self._run(
            "monthly_vm_core_rtu.sql",
            {
                "metric": "vm_core_cost_per_month",
                "cost_type": "OCP_VM_CORE",
                "rate": get_amortized_monthly_cost_model_rate(monthly_rate, DAY),
                "monthly_rate": monthly_rate,
                "amortized_denominator": 30,
            },
        )
        self.assertMetered(row, "vm_core_cost_per_month", monthly_rate, Decimal("4") / Decimal("30"))

    def _tag(self, rate, default_rate=None):
        context = {"tag_key": "vm_kubevirt_io_name", "value_rates": {self.VM: rate}}
        if default_rate is not None:
            context["default_rate"] = default_rate
        return context

    def test_vm_tag_hourly_rows_meter_vm_hours(self):
        row = self._run(
            "hourly_cost_vm_tag_based_rtu.sql",
            {"metric": "vm_cost_per_hour", "use_fractional_hours": True, **self._tag(Decimal("0.5"), Decimal("0.1"))},
        )
        self.assertMetered(row, "vm_cost_per_hour", Decimal("0.5"), Decimal("2"))

    def test_vm_core_tag_hourly_rows_meter_core_hours(self):
        row = self._run(
            "hourly_vm_core_tag_based_rtu.sql", {"metric": "vm_core_cost_per_hour", **self._tag(Decimal("0.07"))}
        )
        self.assertMetered(row, "vm_core_cost_per_hour", Decimal("0.07"), Decimal("8"))

    def test_vm_core_tag_monthly_rows_meter_core_months(self):
        # This template reads the daily VM table.
        with schema_context(self.schema):
            OCPVMUsageLineItemDaily.objects.create(
                source=str(self.ocp_provider_uuid),
                year="2026",
                month="06",
                usage_start=DAY,
                vm_name=self.VM,
                vm_cpu_request_cores=self.CORES,
            )
        row = self._run(
            "monthly_vm_core_tag_based_rtu.sql",
            {"metric": "vm_core_cost_per_month", "amortized_denominator": 30, **self._tag(Decimal("30"))},
        )
        self.assertMetered(row, "vm_core_cost_per_month", Decimal("30"), Decimal("4") / Decimal("30"))

    def test_project_tag_rows_meter_project_months(self):
        """A project rate is split across the namespace's nodes: each row meters 1 / nodes / days."""
        with schema_context(self.schema):
            OCPNamespaceLabelsLineItemDaily.objects.create(
                source=str(self.ocp_provider_uuid),
                year="2026",
                month="06",
                usage_start=DAY,
                namespace="metering-ns",
                namespace_labels='{"team": "a"}',
            )
            for node in ("metering-node-a", "metering-node-b"):
                OCPUsageLineItemDailySummaryStaging.objects.create(
                    source=str(self.ocp_provider_uuid),
                    year="2026",
                    month="6",
                    usage_start=DAY,
                    namespace="metering-ns",
                    node=node,
                    cluster_id="metering-cluster",
                )
        row_metric = "project_per_month"
        self._run(
            "monthly_project_tag_based_rtu.sql",
            {
                "metric": row_metric,
                "amortized_denominator": 30,
                "cluster_id": "metering-cluster",
                "cluster_alias": "metering-cluster",
                "tag_key": "team",
                "value_rates": {"a": Decimal("60")},
            },
            single=False,
        )
        with schema_context(self.schema):
            rows = list(RatesToUsage.objects.filter(report_period_id=self.report_period.id, metric=row_metric))
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertMetered(row, row_metric, Decimal("60"), Decimal(1) / 2 / 30)

    def test_gpu_rows_meter_gpu_months(self):
        """A pod on 2 of 7 MIG slices for 12 hours; the node reports 24 hours with one GPU.

        Allocated: 0.5 GPU-days * 2/7 / 30 days. Unallocated: 24 * 7 - 12 * 2 = 144 unused slice-hours,
        / (30 days * 24 hours * 7 slices).
        """
        node = "metering-gpu-node"
        with schema_context(self.schema):
            OCPGPUUsageLineItemDaily.objects.create(
                source=str(self.ocp_provider_uuid),
                year="2026",
                month="06",
                usage_start=DAY,
                node=node,
                namespace="metering-ns",
                pod="metering-gpu-pod",
                gpu_uuid="GPU-metering",
                gpu_model_name="A100",
                gpu_vendor_name="nvidia_com_gpu",
                gpu_pod_uptime=43200.0,
                mig_profile="2g.20gb",
                mig_slice_count=2,
                gpu_max_slices=7,
            )
            labels = (
                '{"nvidia_com_gpu_present": "True", "nvidia_com_gpu_count": "1", "nvidia_com_gpu_product": "A100"}'
            )
            for hour in range(24):
                OCPNodeLabelsLineItem.objects.create(
                    source=str(self.ocp_provider_uuid),
                    year="2026",
                    month="06",
                    usage_start=DAY,
                    interval_start=datetime(2026, 6, 1, hour, tzinfo=settings.UTC),
                    node=node,
                    node_labels=labels,
                )
        metric = "gpu_cost_per_month"
        self._run(
            "monthly_cost_gpu_rtu.sql",
            {
                "metric": metric,
                "amortized_denominator": 30,
                "cluster_id": "metering-cluster",
                "cluster_alias": "metering-cluster",
                "tag_key": "nvidia_com_gpu",
                "value_rates": {"A100": Decimal("700")},
            },
            single=False,
        )
        with schema_context(self.schema):
            rows = {
                row.namespace: row
                for row in RatesToUsage.objects.filter(report_period_id=self.report_period.id, metric=metric)
            }
        self.assertEqual(set(rows), {"metering-ns", "GPU unallocated"})
        # The cost rounds rate / days to 9 places (decimal(24,9)); the metered values are exact.
        allocated, unallocated = rows["metering-ns"], rows["GPU unallocated"]
        self.assertEqual(allocated.rate_value, Decimal("700"))
        self.assertAlmostEqual(allocated.metered_quantity, Decimal("0.5") * 2 / 7 / 30, places=12)
        self.assertAlmostEqual(allocated.calculated_cost, allocated.metered_quantity * allocated.rate_value, places=6)
        self.assertEqual(unallocated.rate_value, Decimal("700"))
        self.assertAlmostEqual(unallocated.metered_quantity, Decimal(144) / (30 * 24 * 7), places=12)
        self.assertAlmostEqual(
            unallocated.calculated_cost, unallocated.metered_quantity * unallocated.rate_value, places=6
        )


class TagRatesToUsageMeteringTest(_MeteringFixture):
    """Tag-based rates: usage rates per tag value and by default, monthly node and PVC rates."""

    def setUp(self):
        super().setUp()
        copied = (
            "cluster_id",
            "source_uuid",
            "namespace",
            "node",
            "resource_id",
            "pod_usage_cpu_core_hours",
            "pod_request_cpu_core_hours",
            "pod_effective_usage_cpu_core_hours",
            "pod_usage_memory_gigabyte_hours",
            "pod_request_memory_gigabyte_hours",
            "pod_effective_usage_memory_gigabyte_hours",
            "node_capacity_cpu_cores",
            "node_capacity_cpu_core_hours",
            "node_capacity_memory_gigabytes",
            "node_capacity_memory_gigabyte_hours",
            "cluster_capacity_cpu_core_hours",
            "cluster_capacity_memory_gigabyte_hours",
        )
        with schema_context(self.schema):
            base = OCPUsageLineItemDailySummary.objects.filter(report_period=self.report_period).first()
            self.cluster_id = base.cluster_id
            common = {field: getattr(base, field) for field in copied}
            for app in ("web", "db"):
                OCPUsageLineItemDailySummary.objects.create(
                    uuid=uuid.uuid4(),
                    report_period=self.report_period,
                    data_source="Pod",
                    usage_start=DAY,
                    usage_end=DAY,
                    pod_labels={"app": app},
                    all_labels={"app": app},
                    **common,
                )
            OCPUsageLineItemDailySummary.objects.create(
                uuid=uuid.uuid4(),
                report_period=self.report_period,
                cluster_id=base.cluster_id,
                source_uuid=base.source_uuid,
                namespace=base.namespace,
                node=base.node,
                data_source="Storage",
                usage_start=DAY,
                usage_end=DAY,
                persistentvolumeclaim="metering-tagged-pvc",
                persistentvolume="metering-tagged-pv",
                volume_labels={"app": "web"},
                persistentvolumeclaim_capacity_gigabyte_months=Decimal("1"),
            )
        self.updater = OCPCostModelCostUpdater(schema=self.schema, provider=self.ocp_provider)
        self.updater._distribution = "cpu"

    def _rows(self, **filters):
        with schema_context(self.schema):
            return list(RatesToUsage.objects.filter(report_period_id=self.report_period.id, **filters))

    def assertInvariant(self, rows, metric):
        self.assertTrue(rows)
        for row in rows:
            with self.subTest(row=row.uuid):
                self.assertEqual(row.metric, metric)
                if row.calculated_cost is None:
                    # A tag value without a rate and no default rate: the cost CASE has no ELSE.
                    self.assertIsNone(row.metered_quantity)
                    self.assertIsNone(row.rate_value)
                    continue
                self.assertIsNotNone(row.metered_quantity)
                self.assertIsNotNone(row.rate_value)
                self.assertAlmostEqual(row.calculated_cost, row.metered_quantity * row.rate_value, places=9)

    def _usage_kwargs(self):
        return {
            "start_date": DAY,
            "end_date": DAY,
            "cluster_id": self.cluster_id,
            "cost_model_id": self.cost_model.uuid,
            "source_uuid": self.ocp_provider_uuid,
            "report_period_id": self.report_period.id,
            "use_rtu": True,
        }

    def test_tag_usage_rows_meter_usage(self):
        metric = "cpu_core_usage_per_hour"
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema).populate_tag_usage_costs(
                {metric: {"app": {"web": Decimal("0.5")}}}, {}, **self._usage_kwargs()
            )
        rows = self._rows(monthly_cost_type="Tag")
        self.assertInvariant(rows, metric)
        self.assertEqual([(row.metered_quantity, row.rate_value) for row in rows], [(Decimal("4"), Decimal("0.5"))])

    def test_default_tag_usage_rows_meter_usage(self):
        metric = "cpu_core_usage_per_hour"
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema).populate_tag_usage_default_costs(
                {},
                {metric: {"app": {"default_value": Decimal("0.2"), "defined_keys": ["web"]}}},
                **self._usage_kwargs(),
            )
        rows = self._rows(monthly_cost_type="Tag")
        self.assertInvariant(rows, metric)
        self.assertEqual([row.pod_labels for row in rows], [{"app": "db"}])
        self.assertEqual(rows[0].metered_quantity, Decimal("4"))
        self.assertEqual(rows[0].rate_value, Decimal("0.2"))

    def _run_tag_cost(self, resource_type, metric, rates, default_rates, case_statements=None):
        statements = case_statements or self.updater._get_all_monthly_tag_based_case_statements(
            resource_type, rates, default_rates, DAY
        )
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema).populate_tag_cost_sql(
                resource_type,
                "Infrastructure",
                "app",
                statements["app"],
                DAY,
                DAY,
                "cpu",
                uuid.UUID(str(self.ocp_provider_uuid)),
                cost_model_id=self.cost_model.uuid,
                custom_name=metric,
                use_rtu=True,
                metric=metric,
            )

    def test_node_tag_rows_meter_node_months(self):
        metric = "node_cost_per_month"
        self._run_tag_cost(
            "Node", metric, {"app": {"web": Decimal("300")}}, {"app": {"default_value": Decimal("150")}}
        )
        rows = self._rows(monthly_cost_type="Node")
        self.assertInvariant(rows, metric)
        allocated = {row.pod_labels["app"]: row for row in rows if row.namespace == "metering-ns"}
        self.assertEqual(allocated["web"].rate_value, Decimal("300"))
        self.assertEqual(allocated["db"].rate_value, Decimal("150"))
        self.assertAlmostEqual(allocated["web"].metered_quantity, Decimal(3) / 192 / 30, places=12)
        # The node's unused capacity is metered on the unallocated rows: (192 - 3) / 192 of a node-month.
        unallocated = [row for row in rows if row.namespace != "metering-ns"]
        self.assertEqual(len(unallocated), 2)
        for row in unallocated:
            self.assertAlmostEqual(row.metered_quantity, Decimal(189) / 192 / 30, places=12)

    def test_node_core_hour_tag_rows_meter_core_hours(self):
        metric = "node_core_cost_per_hour"
        statements = self.updater._get_all_node_hour_tag_based_case_statements(
            {"app": {"web": Decimal("0.19")}}, {}, DAY
        )
        self._run_tag_cost("Node_Core_Hour", metric, None, None, case_statements=statements)
        rows = self._rows(monthly_cost_type="Node_Core_Hour")
        self.assertInvariant(rows, metric)
        # Without a default rate, the app=db pod gets NULL labels and a NULL cost (no ELSE in either CASE).
        allocated = {(row.pod_labels or {}).get("app"): row for row in rows if row.namespace == "metering-ns"}
        self.assertEqual(allocated["web"].metered_quantity, Decimal("3"))
        self.assertEqual(allocated["web"].rate_value, Decimal("0.19"))
        self.assertIsNone(allocated[None].calculated_cost)

    def test_pvc_tag_rows_meter_pvc_months(self):
        metric = "pvc_cost_per_month"
        self._run_tag_cost("PVC", metric, {"app": {"web": Decimal("90")}}, {})
        rows = self._rows(monthly_cost_type="PVC")
        self.assertInvariant(rows, metric)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].rate_value, Decimal("90"))
        self.assertAlmostEqual(rows[0].metered_quantity, Decimal(1) / 30, places=12)


USAGE_METRICS_IN_FIXTURE_COST_MODEL = (
    "cpu_core_usage_per_hour",
    "cpu_core_request_per_hour",
    "cpu_core_effective_usage_per_hour",
    "memory_gb_usage_per_hour",
    "memory_gb_request_per_hour",
    "memory_gb_effective_usage_per_hour",
    "storage_gb_usage_per_month",
    "storage_gb_request_per_month",
)


class WholeRunMeteringTest(MasuTestCase):
    """Run the cost model updater with RTU on for the test provider: every rate row is metered.

    Distribution and markup rows are not rates and stay unmetered; distribution is not run here and
    markup rows are excluded. With ONPREM=False the VM, GPU and project templates run on Trino, which
    the unit test stack does not have, so they are only covered with ONPREM=True.
    """

    def test_every_rate_row_is_metered(self):
        updater = OCPCostModelCostUpdater(schema=self.schema, provider=self.ocp_provider)
        self.assertIsNotNone(updater._cost_model_id, "the test provider has a cost model")
        start = self.dh.this_month_start
        summary_range = SummaryRangeConfig(
            schema=self.schema,
            provider_uuid=self.ocp_provider_uuid,
            start_date=start,
            end_date=self.dh.this_month_end,
            cost_model_update=True,
        )
        patches = [
            patch(
                "masu.processor.ocp.ocp_cost_model_cost_updater.is_feature_flag_enabled_by_schema",
                return_value=True,
            ),
            patch.object(updater, "distribute_costs_and_update_ui_summary"),
        ]
        if not settings.ONPREM:
            patches += [
                patch.object(updater, "_update_vm_usage_costs"),
                patch.object(OCPReportDBAccessor, "populate_tag_based_costs"),
                patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=False),
            ]
        for active in patches:
            active.start()
            self.addCleanup(active.stop)
        updater.update_summary_cost_model_costs(summary_range)

        with schema_context(self.schema):
            rows = list(
                RatesToUsage.objects.filter(source_uuid=self.ocp_provider_uuid, usage_start__gte=start.date())
                .exclude(metric_type="markup")
                .values(
                    "uuid",
                    "metric",
                    "custom_name",
                    "monthly_cost_type",
                    "calculated_cost",
                    "metered_quantity",
                    "rate_value",
                )
            )
        written = Counter(row["metric"] for row in rows)
        # The test provider's cost model: every usage rate plus monthly node, cluster and PVC rates.
        for metric in (
            *USAGE_METRICS_IN_FIXTURE_COST_MODEL,
            "node_cost_per_month",
            "cluster_cost_per_month",
            "pvc_cost_per_month",
        ):
            self.assertIn(metric, written)
        for row in rows:
            with self.subTest(custom_name=row["custom_name"], monthly_cost_type=row["monthly_cost_type"]):
                self.assertIsNotNone(row["metric"])
                if row["calculated_cost"] is None:
                    self.assertIsNone(row["rate_value"])
                    continue
                product = row["metered_quantity"] * row["rate_value"]
                # GPU costs round rate / days to 9 places before multiplying.
                self.assertLessEqual(abs(row["calculated_cost"] - product), Decimal("1e-6") * max(1, abs(product)))


class ZeroRateMeteringTest(_MeteringFixture):
    """A rate of 0 writes RTU rows with the quantity at cost 0, on the RTU path only (COST-7529)."""

    def _set_rate(self, metric, value):
        with schema_context(self.schema):
            Rate.objects.filter(price_list__cost_model_maps__cost_model=self.cost_model, metric=metric).update(
                default_rate=value
            )

    def test_zero_usage_rate_is_metered(self):
        self._set_rate("cpu_core_usage_per_hour", Decimal("0"))
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema).populate_usage_rates_to_usage(
                DAY, DAY, uuid.UUID(str(self.ocp_provider_uuid)), self.report_period.id, self.cost_model.uuid
            )
            row = RatesToUsage.objects.get(report_period_id=self.report_period.id, metric="cpu_core_usage_per_hour")
        self.assertEqual(row.rate_value, Decimal("0"))
        self.assertEqual(row.calculated_cost, Decimal("0"))
        self.assertEqual(row.metered_quantity, Decimal("4"))

    def _monthly(self, use_rtu):
        with schema_context(self.schema):
            OCPReportDBAccessor(self.schema).populate_monthly_cost_sql(
                "Node",
                "Infrastructure",
                get_amortized_monthly_cost_model_rate(Decimal("0"), DAY),
                DAY,
                DAY,
                "cpu",
                uuid.UUID(str(self.ocp_provider_uuid)),
                cost_model_id=self.cost_model.uuid,
                custom_name="node_cost_per_month",
                use_rtu=use_rtu,
                metric="node_cost_per_month",
                monthly_rate=Decimal("0"),
            )
            return (
                list(RatesToUsage.objects.filter(report_period_id=self.report_period.id, monthly_cost_type="Node")),
                OCPUsageLineItemDailySummary.objects.filter(
                    report_period=self.report_period, monthly_cost_type="Node"
                ).count(),
            )

    def test_zero_monthly_rate_is_metered_on_the_rtu_path(self):
        rtu_rows, _ = self._monthly(use_rtu=True)
        self.assertEqual(len(rtu_rows), 1)
        row = rtu_rows[0]
        self.assertEqual((row.metric, row.rate_value, row.calculated_cost), ("node_cost_per_month", 0, 0))
        self.assertAlmostEqual(row.metered_quantity, Decimal(3) / 192 / 30, places=12)

    def test_zero_monthly_rate_writes_nothing_on_the_legacy_path(self):
        rtu_rows, daily_rows = self._monthly(use_rtu=False)
        self.assertEqual((rtu_rows, daily_rows), ([], 0))

    def _monthly_choice(self, infra, supplementary, use_rtu):
        updater = OCPCostModelCostUpdater(schema=self.schema, provider=self.ocp_provider)
        updater._infra_rates = infra
        updater._supplementary_rates = supplementary
        with patch.object(OCPReportDBAccessor, "populate_monthly_cost_sql") as populate:
            updater._update_monthly_cost(DAY, DAY, use_rtu=use_rtu)
        calls = {call.args[0]: (call.args[1], call.kwargs["monthly_rate"]) for call in populate.call_args_list}
        return calls["Node"]

    def test_monthly_choice_prefers_a_nonzero_rate(self):
        """Infrastructure 0 and Supplementary 5: Supplementary is charged, as before."""
        metric = "node_cost_per_month"
        self.assertEqual(self._monthly_choice({metric: 0}, {metric: 5}, use_rtu=True), ("Supplementary", 5))
        self.assertEqual(self._monthly_choice({metric: 0}, {metric: 5}, use_rtu=False), ("Supplementary", 5))

    def test_monthly_choice_applies_a_lone_zero_rate_on_the_rtu_path_only(self):
        metric = "node_cost_per_month"
        self.assertEqual(self._monthly_choice({}, {metric: 0}, use_rtu=True), ("Supplementary", 0))
        self.assertEqual(self._monthly_choice({}, {metric: 0}, use_rtu=False), (None, None))

    def _default_tag_rows(self, has_default, use_rtu):
        metric = "cpu_core_usage_per_hour"
        with schema_context(self.schema):
            base = OCPUsageLineItemDailySummary.objects.filter(report_period=self.report_period).first()
            base.pod_labels = {"app": "db"}
            base.save()
            OCPReportDBAccessor(self.schema).populate_tag_usage_default_costs(
                {metric: {"app": {"default_value": 0, "defined_keys": ["web"], "has_default": has_default}}},
                {},
                DAY,
                DAY,
                base.cluster_id,
                cost_model_id=self.cost_model.uuid,
                source_uuid=self.ocp_provider_uuid,
                report_period_id=self.report_period.id,
                use_rtu=use_rtu,
            )
            return list(RatesToUsage.objects.filter(report_period_id=self.report_period.id, monthly_cost_type="Tag"))

    def test_explicit_zero_tag_default_is_metered(self):
        rows = self._default_tag_rows(has_default=True, use_rtu=True)
        self.assertEqual([(row.metered_quantity, row.rate_value, row.calculated_cost) for row in rows], [(4, 0, 0)])

    def test_missing_tag_default_writes_nothing(self):
        self.assertEqual(self._default_tag_rows(has_default=False, use_rtu=True), [])


# The monthly_cost_type of distributed rows (as in the distribution and breakdown templates).
DISTRIBUTED_TYPES = (
    "worker_distributed",
    "platform_distributed",
    "gpu_distributed",
    "unattributed_storage",
    "unattributed_network",
)


class ZeroRateWholeRunTest(MasuTestCase):
    """Adding rates of 0 to a cost model adds metered RTU rows and changes nothing else.

    Runs the cost model updater with RTU on, distribution and aggregation included, before and after
    adding a usage rate and a monthly rate of 0: the daily summary and the distributed rows must be
    identical, and the new rates must have rows with their quantity at cost 0.
    """

    ZERO_RATES = (
        ("cluster_core_cost_per_hour", "cpu"),
        ("node_core_cost_per_month", "node"),
    )
    DAILY_FIELDS = (
        "usage_start",
        "namespace",
        "node",
        "data_source",
        "persistentvolumeclaim",
        "cost_model_rate_type",
        "monthly_cost_type",
        "cost_model_cpu_cost",
        "cost_model_memory_cost",
        "cost_model_volume_cost",
        "distributed_cost",
    )

    def _run(self):
        updater = OCPCostModelCostUpdater(schema=self.schema, provider=self.ocp_provider)
        start = self.dh.this_month_start
        summary_range = SummaryRangeConfig(
            schema=self.schema,
            provider_uuid=self.ocp_provider_uuid,
            start_date=start,
            end_date=self.dh.this_month_end,
            cost_model_update=True,
        )
        patches = [
            patch(
                "masu.processor.ocp.ocp_cost_model_cost_updater.is_feature_flag_enabled_by_schema",
                return_value=True,
            ),
            patch.object(OCPReportDBAccessor, "populate_ui_summary_tables"),
        ]
        if not settings.ONPREM:
            patches += [
                patch.object(updater, "_update_vm_usage_costs"),
                patch.object(OCPReportDBAccessor, "populate_tag_based_costs"),
                patch("masu.database.ocp_report_db_accessor.trino_table_exists", return_value=False),
            ]
        for active in patches:
            active.start()
        try:
            updater.update_summary_cost_model_costs(summary_range)
        finally:
            for active in patches:
                active.stop()
        with schema_context(self.schema):
            daily = sorted(
                map(
                    str,
                    OCPUsageLineItemDailySummary.objects.filter(
                        source_uuid=self.ocp_provider_uuid,
                        usage_start__gte=start.date(),
                        cost_model_rate_type__isnull=False,
                    ).values_list(*self.DAILY_FIELDS),
                )
            )
            distributed = sorted(
                map(
                    str,
                    RatesToUsage.objects.filter(
                        source_uuid=self.ocp_provider_uuid,
                        usage_start__gte=start.date(),
                        distributed_cost__isnull=False,
                    ).values_list("usage_start", "namespace", "node", "monthly_cost_type", "distributed_cost"),
                )
            )
            zero_rows = list(
                RatesToUsage.objects.filter(
                    source_uuid=self.ocp_provider_uuid,
                    usage_start__gte=start.date(),
                    metric__in=[metric for metric, _ in self.ZERO_RATES],
                ).values("metric", "rate_value", "calculated_cost", "metered_quantity")
            )
        return updater._cost_model_id, daily, distributed, zero_rows

    def setUp(self):
        super().setUp()
        with schema_context(self.schema):
            # The fixture's cost model distributes nothing; platform distribution has sources in it.
            cost_model = CostModelMap.objects.get(provider_uuid=self.ocp_provider_uuid).cost_model
            cost_model.distribution_info = {
                "distribution_type": "cpu",
                "platform_cost": True,
                "worker_cost": True,
                "network_unattributed": True,
                "storage_unattributed": True,
            }
            cost_model.save()

    def _cost_model_id(self):
        with schema_context(self.schema):
            return CostModelMap.objects.get(provider_uuid=self.ocp_provider_uuid).cost_model_id

    def test_zero_rates_add_metered_rows_and_change_nothing_else(self):
        cost_model_id, daily_before, distributed_before, zero_before = self._run()
        self.assertIsNotNone(cost_model_id, "the test provider has a cost model")
        self.assertEqual(zero_before, [])
        self.assertTrue(daily_before)
        self.assertTrue(distributed_before, "platform cost is distributed")
        with schema_context(self.schema):
            price_list = PriceListCostModelMap.objects.filter(cost_model_id=cost_model_id).first().price_list
            for metric, metric_type in self.ZERO_RATES:
                Rate.objects.create(
                    price_list=price_list,
                    custom_name=f"zero {metric}"[:50],
                    metric=metric,
                    metric_type=metric_type,
                    cost_type="Supplementary",
                    default_rate=Decimal("0"),
                )
        _, daily_after, distributed_after, zero_after = self._run()
        self.assertEqual(daily_after, daily_before)
        self.assertEqual(distributed_after, distributed_before)
        self.assertEqual({row["metric"] for row in zero_after}, {metric for metric, _ in self.ZERO_RATES})
        for row in zero_after:
            with self.subTest(metric=row["metric"]):
                self.assertEqual((row["rate_value"], row["calculated_cost"]), (0, 0))
                self.assertIsNotNone(row["metered_quantity"])
        self.assertTrue(any(row["metered_quantity"] > 0 for row in zero_after))

    def test_breakdown_leaves_carry_the_metering(self):
        """Each project leaf has its rows' metric, quantity and rate; zero rates have leaves at cost 0."""
        self._run()
        with schema_context(self.schema):
            price_list = PriceListCostModelMap.objects.filter(cost_model_id=self._cost_model_id()).first().price_list
            for metric, metric_type in self.ZERO_RATES:
                Rate.objects.create(
                    price_list=price_list,
                    custom_name=f"zero {metric}"[:50],
                    metric=metric,
                    metric_type=metric_type,
                    cost_type="Supplementary",
                    default_rate=Decimal("0"),
                )
        self._run()
        start, end = self.dh.this_month_start.date(), self.dh.this_month_end.date()
        with schema_context(self.schema):
            # The breakdown step alone: populate_ui_summary_tables also runs Trino queries.
            OCPReportDBAccessor(self.schema)._populate_cost_breakdown_ui_summary_table(
                {"start_date": start, "end_date": end, "schema": self.schema, "source_uuid": self.ocp_provider_uuid}
            )
            expected = defaultdict(lambda: [Decimal(0), set(), set()])
            for row in RatesToUsage.objects.filter(
                source_uuid=self.ocp_provider_uuid, usage_start__gte=start, metric__isnull=False
            ).exclude(monthly_cost_type__in=DISTRIBUTED_TYPES):
                key = (row.usage_start, row.namespace, row.node or "", row.custom_name)
                expected[key][0] += row.metered_quantity
                expected[key][1].add(row.rate_value)
                expected[key][2].add(row.metric)
            leaves = list(
                OCPCostUIBreakDownP.objects.filter(
                    source_uuid=self.ocp_provider_uuid, usage_start__gte=start, depth=4, top_category="project"
                ).exclude(breakdown_category="markup")
            )
            inner = OCPCostUIBreakDownP.objects.filter(
                source_uuid=self.ocp_provider_uuid, usage_start__gte=start, depth__lt=4
            )
            self.assertFalse(inner.filter(metric__isnull=False).exists(), "inner nodes mix units")
        self.assertTrue(leaves)
        for leaf in leaves:
            key = (leaf.usage_start, leaf.namespace, leaf.node or "", leaf.custom_name)
            with self.subTest(leaf=key):
                quantity, rates, metrics = expected[key]
                self.assertEqual({leaf.metric}, metrics)
                self.assertAlmostEqual(leaf.metered_quantity, quantity, places=9)
                self.assertEqual(leaf.rate_value, rates.pop() if len(rates) == 1 else None)
        zero_leaves = [leaf for leaf in leaves if leaf.metric in {metric for metric, _ in self.ZERO_RATES}]
        self.assertTrue(zero_leaves, "rates of 0 have breakdown leaves")
        for leaf in zero_leaves:
            self.assertEqual((leaf.cost_value, leaf.rate_value), (0, 0))
