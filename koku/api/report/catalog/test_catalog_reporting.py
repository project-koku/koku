#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""End-to-end PostgreSQL tests for S6 catalog reporting, amortization, and rhcm_sku RTU suppression."""
import datetime
from decimal import Decimal
from uuid import uuid4

from django.urls import reverse
from django_tenants.utils import tenant_context
from rest_framework import status
from rest_framework.test import APIClient

from api.iam.test.iam_test_case import IamTestCase
from api.provider.models import Provider
from cost_models.models import Catalog
from cost_models.models import CatalogItem
from cost_models.models import CatalogItemRate
from cost_models.models import CostModel
from cost_models.models import CostModelMap
from cost_models.models import PriceList
from cost_models.models import PriceListCostModelMap
from koku.pg_partition import PartitionHandlerMixin
from masu.database.events_report_db_accessor import EventsReportDBAccessor
from masu.database.ocp_report_db_accessor import OCPReportDBAccessor
from reporting.provider.events.models import EventsCostSummaryByCatalogP
from reporting.provider.models import TenantAPIProvider
from reporting.provider.ocp.models import OCPUsageLineItemDailySummary
from reporting.provider.ocp.models import OCPUsageReportPeriod
from reporting.provider.ocp.models import RatesToUsage


class CatalogReportingAndRTUSuppressionTests(IamTestCase):
    """Verify calendar-day amortization, unified Catalog Explorer API, and rhcm_sku RTU suppression."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def test_events_monthly_presence_amortization_and_unified_catalog_api(self):
        """Monthly presence costs spread evenly across calendar days and surface in /reports/catalog/costs/."""
        provider_uuid = uuid4()
        with tenant_context(self.tenant):
            cat = Catalog.objects.create(name="OSAC Catalog", source="osac", external_id="osac-default")
            vm_item = CatalogItem.objects.create(
                catalog=cat,
                external_sku="sku-vm-gold",
                name="Gold VM",
                object_type="VM",
                source="osac",
                external_type="compute_instance",
                external_id="osac-vm-1",
            )
            bm_item = CatalogItem.objects.create(
                catalog=cat,
                external_sku="sku-bm-h100",
                name="H100 Bare Metal",
                object_type="node",
                source="osac",
                external_type="bare_metal_instance",
                external_id="osac-bm-1",
            )

        rows = [
            {
                "usage_date": "2026-12-01",
                "tenant_id": "acme-ai",
                "project_id": "proj-1",
                "service": "compute_instance",
                "meter": "compute",
                "catalog_item": "sku-vm-gold",
                "catalog_item_uuid": str(vm_item.uuid),
                "billing_mode": "hourly",
                "cost_type": "Infrastructure",
                "usage_amount": "3600",
                "unit": "seconds",
                "cost_amount": "12.50",
                "currency": "USD",
                "tags": {},
                "entry_count": 1,
            },
            {
                "usage_date": "2026-12-01",
                "tenant_id": "acme-ai",
                "project_id": "proj-1",
                "service": "bare_metal_instance",
                "meter": "allocation",
                "catalog_item": "sku-bm-h100",
                "catalog_item_uuid": str(bm_item.uuid),
                "billing_mode": "monthly_presence",
                "cost_type": "Supplementary",
                "usage_amount": "3600",
                "unit": "seconds",
                "cost_amount": "620.00",
                "currency": "USD",
                "tags": {},
                "entry_count": 1,
            },
        ]

        with EventsReportDBAccessor(self.schema_name) as accessor:
            accessor.replace_daily_summary_for_dates(
                provider_uuid=provider_uuid,
                dirty_dates=["2026-12-01"],
                rows=rows,
                markup_value=Decimal("0"),
            )
            accessor.populate_ui_summary_tables(
                start_date="2026-12-01",
                end_date="2026-12-01",
                source_uuid=provider_uuid,
            )

        with tenant_context(self.tenant):
            bm_rows = list(
                EventsCostSummaryByCatalogP.objects.filter(
                    catalog_item_uuid=bm_item.uuid,
                    usage_start__gte=datetime.date(2026, 12, 1),
                    usage_start__lte=datetime.date(2026, 12, 31),
                ).order_by("usage_start")
            )
            # Dec 2026 has 31 calendar days: $620 / 31 = $20.00 per day, exact sum = $620.00
            self.assertEqual(len(bm_rows), 31)
            self.assertEqual(bm_rows[0].raw_cost, Decimal("20"))
            self.assertEqual(sum(r.raw_cost for r in bm_rows), Decimal("620"))

        # Query unified Cost Explorer -> Catalog endpoint
        url = reverse("reports-catalog-costs")
        resp = self.client.get(
            f"{url}?start_date=2026-12-01&end_date=2026-12-31&filter[resolution]=monthly",
            **self.headers,
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["meta"]["count"], 2)
        self.assertAlmostEqual(resp.data["meta"]["total"]["cost"]["total"]["value"], 632.5, places=4)
        self.assertAlmostEqual(resp.data["meta"]["total"]["infrastructure"]["total"]["value"], 12.5, places=4)
        self.assertAlmostEqual(resp.data["meta"]["total"]["supplementary"]["total"]["value"], 620.0, places=4)

        # Renaming a catalog item display name updates report label immediately without touching costs
        with tenant_context(self.tenant):
            vm_item.name = "Gold VM Renamed"
            vm_item.save(update_fields=["name"])

        resp2 = self.client.get(
            f"{url}?start_date=2026-12-01&end_date=2026-12-31",
            **self.headers,
        )
        names_by_uuid = {item["catalog_item_uuid"]: item["name"] for item in resp2.data["items"]}
        self.assertEqual(names_by_uuid[str(vm_item.uuid)], "Gold VM Renamed")

    def test_ocp_rhcm_sku_rtu_suppression_rules(self):
        """rhcm_sku suppresses VM + virt-launcher + boot PVC + labeled PVC, preserving extra unlabeled PVC."""
        ocp_provider_uuid = uuid4()
        day = datetime.date(2026, 12, 10)

        with tenant_context(self.tenant):
            tp, _ = TenantAPIProvider.objects.get_or_create(
                uuid=ocp_provider_uuid,
                defaults={"name": "Test OCP", "type": Provider.PROVIDER_OCP},
            )
            rp = OCPUsageReportPeriod.objects.create(
                cluster_id="cluster-rhcm-1",
                cluster_alias="Cluster 1",
                report_period_start=datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc),
                report_period_end=datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc),
                provider=tp,
            )

            cat = Catalog.objects.create(name="KubeVirt Catalog", source="manual")
            vm_sku = CatalogItem.objects.create(
                catalog=cat, external_sku="kv-vm-gold", name="KV Gold VM", object_type="VM"
            )
            pvc_sku = CatalogItem.objects.create(
                catalog=cat, external_sku="kv-pvc-fast", name="KV Fast PVC", object_type="PVC"
            )
            pl = PriceList.objects.create(
                name="Dec OCP Catalog List",
                description="",
                currency="USD",
                effective_start_date=datetime.date(2026, 12, 1),
                effective_end_date=datetime.date(2026, 12, 31),
                rates=[],
            )
            CatalogItemRate.objects.create(
                price_list=pl, catalog_item=vm_sku, measurement="month", rate=Decimal("310.00")
            )
            CatalogItemRate.objects.create(
                price_list=pl, catalog_item=pvc_sku, measurement="month", rate=Decimal("62.00")
            )
            cm = CostModel.objects.create(
                name="OCP Model", description="", source_type="OCP", rates=[], currency="USD"
            )
            CostModelMap.objects.create(provider_uuid=ocp_provider_uuid, cost_model=cm)
            PriceListCostModelMap.objects.create(price_list=pl, cost_model=cm, priority=1)

            PartitionHandlerMixin()._handle_partitions(
                self.schema_name,
                ["reporting_ocpusagelineitem_daily_summary", "rates_to_usage"],
                day,
                day,
            )

            base_kwargs = dict(
                report_period=rp,
                source_uuid=ocp_provider_uuid,
                cluster_id="cluster-rhcm-1",
                cluster_alias="Cluster 1",
                namespace="vm-ns",
                node="worker-1",
                usage_start=day,
                usage_end=day,
            )
            # 1. SKU-matched VM pod row
            OCPUsageLineItemDailySummary.objects.create(
                uuid=uuid4(),
                **base_kwargs,
                data_source="Pod",
                pod_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-vm-gold"},
                all_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-vm-gold"},
                pod_usage_cpu_core_hours=Decimal("10"),
            )
            # 2. Included boot PVC (same rhcm_sku + vm_kubevirt_io_name)
            OCPUsageLineItemDailySummary.objects.create(
                uuid=uuid4(),
                **base_kwargs,
                data_source="Storage",
                persistentvolumeclaim="vm-1-boot",
                volume_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-vm-gold"},
                all_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-vm-gold"},
            )
            # 3. Extra unlabeled data PVC attached to vm-1
            OCPUsageLineItemDailySummary.objects.create(
                uuid=uuid4(),
                **base_kwargs,
                data_source="Storage",
                persistentvolumeclaim="vm-1-extra-unlabeled",
                volume_labels={"vm_kubevirt_io_name": "vm-1"},
                all_labels={"vm_kubevirt_io_name": "vm-1"},
            )
            # 4. Extra labeled PVC matched to kv-pvc-fast
            OCPUsageLineItemDailySummary.objects.create(
                uuid=uuid4(),
                **base_kwargs,
                data_source="Storage",
                persistentvolumeclaim="vm-1-extra-fast",
                volume_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-pvc-fast"},
                all_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-pvc-fast"},
            )

            # Seed classic RTU rows that would have been produced before SKU suppression
            rtu_common = dict(
                cost_model=cm,
                report_period=rp,
                source_uuid=tp,
                usage_start=day,
                usage_end=day,
                node="worker-1",
                namespace="vm-ns",
                cluster_id="cluster-rhcm-1",
                cost_model_rate_type="Infrastructure",
                calculated_cost=Decimal("5.00"),
            )
            # Classic CPU row on virt-launcher pod (even WITHOUT rhcm_sku label!) -> MUST BE SUPPRESSED
            RatesToUsage.objects.create(
                **rtu_common,
                data_source="Pod",
                pod_labels={"vm_kubevirt_io_name": "vm-1"},
                custom_name="classic_cpu_virt_launcher",
                metric_type="cpu",
            )
            # Classic storage row on included boot PVC -> MUST BE SUPPRESSED
            RatesToUsage.objects.create(
                **rtu_common,
                data_source="Storage",
                persistentvolumeclaim="vm-1-boot",
                volume_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-vm-gold"},
                custom_name="classic_storage_boot_pvc",
                metric_type="storage",
            )
            # Classic storage row on extra UNLABELED PVC -> MUST BE PRESERVED
            RatesToUsage.objects.create(
                **rtu_common,
                data_source="Storage",
                persistentvolumeclaim="vm-1-extra-unlabeled",
                volume_labels={"vm_kubevirt_io_name": "vm-1"},
                custom_name="classic_storage_extra_unlabeled",
                metric_type="storage",
            )
            # Classic storage row on extra LABELED PVC -> MUST BE SUPPRESSED
            RatesToUsage.objects.create(
                **rtu_common,
                data_source="Storage",
                persistentvolumeclaim="vm-1-extra-fast",
                volume_labels={"vm_kubevirt_io_name": "vm-1", "rhcm_sku": "kv-pvc-fast"},
                custom_name="classic_storage_extra_labeled",
                metric_type="storage",
            )
            # Classic CPU row on regular unlabeled pod -> MUST BE PRESERVED
            RatesToUsage.objects.create(
                **rtu_common,
                data_source="Pod",
                pod_labels={"app": "regular-web"},
                custom_name="classic_cpu_regular_pod",
                metric_type="cpu",
            )

        with OCPReportDBAccessor(self.schema_name) as accessor:
            accessor.populate_catalog_sku_rates_to_usage(day, day, ocp_provider_uuid, rp.id, cm.uuid)

        with tenant_context(self.tenant):
            remaining_classic = set(
                RatesToUsage.objects.filter(source_uuid=tp, metric_type__in=["cpu", "storage"]).values_list(
                    "custom_name", flat=True
                )
            )
            self.assertEqual(
                remaining_classic,
                {"classic_storage_extra_unlabeled", "classic_cpu_regular_pod"},
            )

            sku_rows = {
                str(r.catalog_item_uuid): r.calculated_cost
                for r in RatesToUsage.objects.filter(source_uuid=tp, metric_type="catalog_sku")
            }
            # 310 / 31 = 10.00/day for KV Gold VM; 62 / 31 = 2.00/day for KV Fast PVC
            self.assertEqual(sku_rows[str(vm_sku.uuid)], Decimal("10"))
            self.assertEqual(sku_rows[str(pvc_sku.uuid)], Decimal("2"))

        # Verify OCP rhcm_sku rows appear in unified /reports/catalog/costs/?filter[source]=openshift
        url = reverse("reports-catalog-costs")
        resp = self.client.get(
            f"{url}?start_date=2026-12-01&end_date=2026-12-31&filter[source]=openshift",
            **self.headers,
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertAlmostEqual(resp.data["meta"]["total"]["cost"]["total"]["value"], 12.0, places=4)
