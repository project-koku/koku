#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Tests for Catalog, CatalogItem, CatalogItemRate, v1_effective_catalog_rates, and reporting schema."""
from datetime import date
from decimal import Decimal
from uuid import uuid4

from django.db import connection
from django.db import IntegrityError
from django.db import transaction
from django.db.models import ProtectedError
from django.utils import timezone
from django_tenants.utils import tenant_context

from cost_models.models import Catalog
from cost_models.models import CatalogItem
from cost_models.models import CatalogItemRate
from cost_models.models import CostModel
from cost_models.models import CostModelMap
from cost_models.models import PriceList
from cost_models.models import PriceListCostModelMap
from masu.test import MasuTestCase
from reporting.provider.events.models import EventsCostEntryLineItemDailySummary
from reporting.provider.events.models import EventsCostSummaryByCatalogP
from reporting.provider.ocp.models import RatesToUsage


class CatalogModelsTest(MasuTestCase):
    """Schema, constraint, soft-delete, and effective-rate view tests for PRD-COST-8021 S1."""

    def setUp(self):
        super().setUp()
        with tenant_context(self.tenant):
            self.catalog = Catalog.objects.create(
                name="Default Manual Catalog",
                description="Manual SKUs",
                source="manual",
            )
            self.price_list = PriceList.objects.create(
                name="2026 Q4 List",
                description="Catalog pricing",
                currency="USD",
                effective_start_date=date(2026, 10, 1),
                effective_end_date=date(2026, 12, 31),
                rates=[],
            )
            self.cost_model = CostModel.objects.create(
                name="Events Cost Model",
                description="Test events model",
                source_type="Events",
                rates=[],
                currency="USD",
            )
            self.provider_uuid = uuid4()
            CostModelMap.objects.create(
                provider_uuid=self.provider_uuid,
                cost_model=self.cost_model,
            )
            PriceListCostModelMap.objects.create(
                price_list=self.price_list,
                cost_model=self.cost_model,
                priority=1,
            )

    def test_no_on_delete_cascade_and_no_partition_fks(self):
        """All catalog FKs use ON DELETE NO ACTION and partitioned catalog summary has zero FKs."""
        with tenant_context(self.tenant):
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT conrelid::regclass::text, conname, confdeltype
                    FROM pg_constraint
                    WHERE contype = 'f'
                      AND connamespace = current_schema()::regnamespace
                      AND conrelid::regclass::text IN (
                          'cost_model_catalog',
                          'cost_model_catalog_item',
                          'cost_model_catalog_item_rate',
                          'reporting_events_cost_summary_by_catalog_p'
                      )
                    ORDER BY 1, 2
                    """
                )
                fk_rows = cursor.fetchall()

            self.assertEqual(len(fk_rows), 3)
            for table_name, constraint_name, del_type in fk_rows:
                self.assertNotEqual(
                    table_name,
                    "reporting_events_cost_summary_by_catalog_p",
                    f"Partitioned table must not have FK {constraint_name}",
                )
                # PostgreSQL confdeltype: 'a' = NO ACTION (never 'c' = CASCADE)
                self.assertEqual(
                    del_type,
                    "a",
                    f"Expected NO ACTION on {table_name}.{constraint_name}, got {del_type!r}",
                )

    def test_protect_prevents_implicit_orm_cascade_delete(self):
        """ORM delete on parent Catalog, CatalogItem, or PriceList raises ProtectedError."""
        with tenant_context(self.tenant):
            item = CatalogItem.objects.create(
                catalog=self.catalog,
                external_sku="vm-gold-4c",
                name="Gold VM 4c",
                object_type="VM",
            )
            CatalogItemRate.objects.create(
                price_list=self.price_list,
                catalog_item=item,
                measurement="hour",
                rate=Decimal("0.36"),
                cost_type="Infrastructure",
            )

            with self.assertRaises(ProtectedError):
                self.catalog.delete()
            with self.assertRaises(ProtectedError):
                item.delete()
            with self.assertRaises(ProtectedError):
                self.price_list.delete()

    def test_soft_delete_allows_sku_and_name_reuse_and_tenant_scoping(self):
        """Partial unique indexes block active duplicates while allowing post-soft-delete reuse."""
        with tenant_context(self.tenant):
            item = CatalogItem.objects.create(
                catalog=self.catalog,
                external_sku="vm-silver-2c",
                name="Silver VM 2c",
                object_type="VM",
            )

            # Duplicate active global SKU fails
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    CatalogItem.objects.create(
                        catalog=self.catalog,
                        external_sku="vm-silver-2c",
                        name="Different Name",
                        object_type="VM",
                    )

            # Duplicate active global Name fails
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    CatalogItem.objects.create(
                        catalog=self.catalog,
                        external_sku="different-sku",
                        name="Silver VM 2c",
                        object_type="VM",
                    )

            # Scoped OSAC tenant SKU can coexist with global/other tenant SKU
            tenant_item = CatalogItem.objects.create(
                catalog=self.catalog,
                external_sku="vm-silver-2c",
                name="Silver VM 2c",
                osac_tenant_id="acme-ai",
                object_type="VM",
                source="osac",
                external_type="compute_instance",
                external_id="osac-id-1",
            )
            self.assertEqual(tenant_item.osac_tenant_id, "acme-ai")

            # Soft-deleting frees global SKU & name immediately
            item.deleted_at = timezone.now()
            item.save(update_fields=["deleted_at"])

            recreated = CatalogItem.objects.create(
                catalog=self.catalog,
                external_sku="vm-silver-2c",
                name="Silver VM 2c",
                object_type="VM",
            )
            self.assertNotEqual(recreated.uuid, item.uuid)

    def test_check_constraints_reject_invalid_values(self):
        """DB CHECK constraints enforce valid source, object_type, measurement, and non-negative rate."""
        with tenant_context(self.tenant):
            item = CatalogItem.objects.create(
                catalog=self.catalog,
                external_sku="vm-check",
                name="Check VM",
                object_type="VM",
            )

            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    CatalogItemRate.objects.create(
                        price_list=self.price_list,
                        catalog_item=item,
                        measurement="hour",
                        rate=Decimal("-1.00"),
                    )

            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    CatalogItemRate.objects.create(
                        price_list=self.price_list,
                        catalog_item=item,
                        measurement="week",
                        rate=Decimal("1.00"),
                    )

            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    CatalogItem.objects.create(
                        catalog=self.catalog,
                        external_sku="bad-obj",
                        name="Bad Obj",
                        object_type="invalid",
                    )

    def test_v1_effective_catalog_rates_view(self):
        """v1_effective_catalog_rates projects hourly/monthly rates and filters disabled/deleted catalogs."""
        with tenant_context(self.tenant):
            vm_item = CatalogItem.objects.create(
                catalog=self.catalog,
                external_sku="vm-hourly-1",
                name="Hourly VM",
                object_type="VM",
            )
            node_item = CatalogItem.objects.create(
                catalog=self.catalog,
                external_sku="bm-monthly-1",
                name="Monthly Node",
                object_type="node",
            )
            CatalogItemRate.objects.create(
                price_list=self.price_list,
                catalog_item=vm_item,
                measurement="hour",
                rate=Decimal("3.60"),
                cost_type="Infrastructure",
            )
            CatalogItemRate.objects.create(
                price_list=self.price_list,
                catalog_item=node_item,
                measurement="month",
                rate=Decimal("900.00"),
                cost_type="Supplementary",
            )

            def fetch_view():
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        SELECT external_sku, measurement, rate, per_second_rate, cost_type, priority
                        FROM v1_effective_catalog_rates
                        WHERE provider_uuid = %s
                        ORDER BY external_sku
                        """,
                        [self.provider_uuid],
                    )
                    return cursor.fetchall()

            rows = fetch_view()
            self.assertEqual(len(rows), 2)
            bm_row, vm_row = rows[0], rows[1]
            self.assertEqual(bm_row[0], "bm-monthly-1")
            self.assertEqual(bm_row[1], "month")
            self.assertEqual(bm_row[2], Decimal("900"))
            self.assertIsNone(bm_row[3])
            self.assertEqual(bm_row[4], "Supplementary")
            self.assertEqual(bm_row[5], 1)

            self.assertEqual(vm_row[0], "vm-hourly-1")
            self.assertEqual(vm_row[1], "hour")
            self.assertEqual(vm_row[2], Decimal("3.60"))
            self.assertEqual(vm_row[3], Decimal("0.001"))
            self.assertEqual(vm_row[4], "Infrastructure")

            # Attached price_list with enabled=False still participates (PRD / PriceListManager parity)
            self.price_list.enabled = False
            self.price_list.save(update_fields=["enabled"])
            self.assertEqual(len(fetch_view()), 2)

            # Disabling catalog hides all its rates non-destructively; re-enabling restores them
            self.catalog.enabled = False
            self.catalog.save(update_fields=["enabled"])
            self.assertEqual(len(fetch_view()), 0)

            self.catalog.enabled = True
            self.catalog.save(update_fields=["enabled"])
            self.assertEqual(len(fetch_view()), 2)

            # Soft-deleting one item hides only that item
            node_item.deleted_at = timezone.now()
            node_item.save(update_fields=["deleted_at"])
            remaining = fetch_view()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0][0], "vm-hourly-1")

    def test_reporting_partitioned_catalog_table_and_columns(self):
        """reporting_events_cost_summary_by_catalog_p is RANGE partitioned and new columns exist."""
        with tenant_context(self.tenant):
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT pt.partstrat
                    FROM pg_partitioned_table pt
                    JOIN pg_class c ON c.oid = pt.partrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = current_schema()
                      AND c.relname = 'reporting_events_cost_summary_by_catalog_p'
                    """
                )
                row = cursor.fetchone()
            self.assertIsNotNone(row, "reporting_events_cost_summary_by_catalog_p must be partitioned")
            self.assertEqual(row[0], "r")

            # Model field checks
            daily_fields = {f.name for f in EventsCostEntryLineItemDailySummary._meta.get_fields()}
            self.assertIn("catalog_item_uuid", daily_fields)
            self.assertIn("billing_mode", daily_fields)

            rtu_fields = {f.name for f in RatesToUsage._meta.get_fields()}
            self.assertIn("catalog_item_uuid", rtu_fields)

            cat_summary_fields = {f.name for f in EventsCostSummaryByCatalogP._meta.get_fields()}
            self.assertTrue(
                {"catalog_uuid", "catalog_item_uuid", "external_sku", "billing_mode", "source_uuid"}.issubset(
                    cat_summary_fields
                )
            )
