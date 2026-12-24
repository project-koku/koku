#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""API tests for Catalog CRUD, OSAC read-only guard, ordered delete, and PriceList SKU rates (S4/S5)."""
from unittest.mock import patch

from django.urls import reverse
from django_tenants.utils import tenant_context
from rest_framework import status
from rest_framework.test import APIClient

from api.iam.test.iam_test_case import IamTestCase
from cost_models.models import Catalog
from cost_models.models import CatalogItem
from cost_models.models import CatalogItemRate
from cost_models.models import PriceList


class CatalogAndPriceListSKUTests(IamTestCase):
    """End-to-end DRF tests for /catalogs/ and /price-lists/ catalog_item_rates."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()

    def _post_created(self, url_name, data, **url_kwargs):
        resp = self.client.post(
            reverse(url_name, kwargs=url_kwargs or None),
            data=data,
            format="json",
            **self.headers,
        )
        self.assertEqual(resp.status_code, status.HTTP_201_CREATED, resp.data)
        return resp.data

    def _create_catalog(self, name="Manual Catalog", description="Custom SKUs"):
        return self._post_created("catalogs-list", {"name": name, "description": description})

    def _create_item(self, catalog_uuid, sku, name, object_type="VM"):
        return self._post_created(
            "catalogs-items",
            {"external_sku": sku, "name": name, "object_type": object_type, "description": f"SKU {sku}"},
            uuid=catalog_uuid,
        )

    def _create_price_list(self, name="Q4 Price List", catalog_item_rates=None):
        body = {
            "name": name,
            "description": "Catalog price list",
            "currency": "USD",
            "effective_start_date": "2026-10-01",
            "effective_end_date": "2026-12-31",
            "rates": [],
            **({"catalog_item_rates": catalog_item_rates} if catalog_item_rates is not None else {}),
        }
        return self._post_created("price-lists-list", body)

    def test_manual_catalog_and_item_crud_and_ordered_delete(self):
        """Manual catalog/item CRUD, affected-price-lists preview, and explicit ordered delete."""
        cat = self._create_catalog("App Team Catalog")
        vm = self._create_item(cat["uuid"], "app-vm-small", "App VM Small", "VM")
        node = self._create_item(cat["uuid"], "app-bm-1", "App Bare Metal", "node")

        # Create a PriceList rating both items
        pl = self._create_price_list(
            "App List",
            catalog_item_rates=[
                {
                    "catalog_item_uuid": vm["uuid"],
                    "measurement": "hour",
                    "rate": "0.25",
                    "cost_type": "Infrastructure",
                },
                {
                    "catalog_item_uuid": node["uuid"],
                    "measurement": "month",
                    "rate": "400.00",
                    "cost_type": "Supplementary",
                },
            ],
        )
        self.assertEqual(len(pl["catalog_item_rates"]), 2)

        # Affected price list preview on item & catalog
        item_aff_url = reverse(
            "catalogs-item-affected-price-lists",
            kwargs={"uuid": cat["uuid"], "item_uuid": vm["uuid"]},
        )
        resp = self.client.get(item_aff_url, **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual([r["uuid"] for r in resp.data], [pl["uuid"]])

        cat_aff_url = reverse("catalogs-affected-price-lists", kwargs={"uuid": cat["uuid"]})
        resp = self.client.get(cat_aff_url, **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data[0]["rate_count"], 2)

        # Display-only rename does NOT trigger recalculation
        item_detail_url = reverse("catalogs-item-detail", kwargs={"uuid": cat["uuid"], "item_uuid": vm["uuid"]})
        with patch("cost_models.catalog_manager._trigger_recalculation_for_price_lists") as mock_recalc:
            resp = self.client.patch(
                item_detail_url,
                data={"name": "App VM Small Renamed"},
                format="json",
                **self.headers,
            )
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            self.assertEqual(resp.data["name"], "App VM Small Renamed")
            mock_recalc.assert_not_called()

        # External SKU rename DOES trigger recalculation
        with patch("cost_models.catalog_manager._trigger_recalculation_for_price_lists") as mock_recalc:
            resp = self.client.patch(
                item_detail_url,
                data={"external_sku": "app-vm-small-v2"},
                format="json",
                **self.headers,
            )
            self.assertEqual(resp.status_code, status.HTTP_200_OK)
            mock_recalc.assert_called_once()

        # Delete single item -> explicit ordered delete removes its rate and bumps price list version
        resp = self.client.delete(item_detail_url, **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)
        with tenant_context(self.tenant):
            pl_obj = PriceList.objects.get(uuid=pl["uuid"])
            self.assertEqual(pl_obj.version, 2)
            self.assertEqual(CatalogItemRate.objects.filter(price_list=pl_obj).count(), 1)
            self.assertIsNotNone(CatalogItem.objects.get(uuid=vm["uuid"]).deleted_at)

        # Delete entire catalog -> removes remaining rate, bumps price list version again, soft-deletes catalog
        cat_detail_url = reverse("catalogs-detail", kwargs={"uuid": cat["uuid"]})
        resp = self.client.delete(cat_detail_url, **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_204_NO_CONTENT)
        with tenant_context(self.tenant):
            pl_obj = PriceList.objects.get(uuid=pl["uuid"])
            self.assertEqual(pl_obj.version, 3)
            self.assertEqual(CatalogItemRate.objects.filter(price_list=pl_obj).count(), 0)
            self.assertIsNotNone(Catalog.objects.get(uuid=cat["uuid"]).deleted_at)

    def test_osac_catalog_read_only_except_enabled_toggle(self):
        """OSAC catalogs reject metadata/item edits and delete, but allow toggling enabled."""
        with tenant_context(self.tenant):
            osac_cat = Catalog.objects.create(
                name="OSAC Catalog",
                source="osac",
                external_id="osac-default",
            )
            osac_item = CatalogItem.objects.create(
                catalog=osac_cat,
                external_sku="osac-vm-gold",
                external_id="osac-id-1",
                name="OSAC Gold VM",
                object_type="VM",
                source="osac",
                external_type="compute_instance",
            )

        cat_url = reverse("catalogs-detail", kwargs={"uuid": str(osac_cat.uuid)})
        # Renaming OSAC catalog -> 403
        resp = self.client.patch(cat_url, data={"name": "Hacked"}, format="json", **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Deleting OSAC catalog -> 403
        resp = self.client.delete(cat_url, **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Adding item to OSAC catalog -> 403
        items_url = reverse("catalogs-items", kwargs={"uuid": str(osac_cat.uuid)})
        resp = self.client.post(
            items_url,
            data={"external_sku": "x", "name": "X", "object_type": "VM"},
            format="json",
            **self.headers,
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Editing OSAC item -> 403
        item_url = reverse(
            "catalogs-item-detail",
            kwargs={"uuid": str(osac_cat.uuid), "item_uuid": str(osac_item.uuid)},
        )
        resp = self.client.patch(item_url, data={"name": "Nope"}, format="json", **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

        # Toggling enabled on OSAC catalog -> 200 OK (non-destructive)
        pl = self._create_price_list(
            "OSAC List",
            catalog_item_rates=[{"catalog_item_uuid": str(osac_item.uuid), "measurement": "hour", "rate": "0.50"}],
        )
        resp = self.client.patch(cat_url, data={"enabled": False}, format="json", **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertFalse(resp.data["enabled"])
        with tenant_context(self.tenant):
            self.assertEqual(CatalogItemRate.objects.filter(price_list_id=pl["uuid"]).count(), 1)

    def test_price_list_catalog_items_validation_duplicate_and_delete(self):
        """PriceList enforces node/PVC=month, exposes rated+unrated items, duplicates, and deletes cleanly."""
        cat = self._create_catalog("Infra SKUs")
        vm = self._create_item(cat["uuid"], "vm-std", "Standard VM", "VM")
        node = self._create_item(cat["uuid"], "node-std", "Standard Node", "node")

        # Reject hour measurement on node object_type
        url = reverse("price-lists-list")
        resp = self.client.post(
            url,
            data={
                "name": "Bad Node Hour List",
                "description": "",
                "currency": "USD",
                "effective_start_date": "2026-10-01",
                "effective_end_date": "2026-12-31",
                "rates": [],
                "catalog_item_rates": [{"catalog_item_uuid": node["uuid"], "measurement": "hour", "rate": "1.00"}],
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

        # Valid price list rating only vm (leaving node unrated)
        pl = self._create_price_list(
            "Partial SKU List",
            catalog_item_rates=[{"catalog_item_uuid": vm["uuid"], "measurement": "hour", "rate": "0.40"}],
        )

        # GET /price-lists/{uuid}/catalog-items/ shows BOTH rated vm and unrated node
        cat_items_url = reverse("price-lists-catalog-items", kwargs={"uuid": pl["uuid"]})
        resp = self.client.get(cat_items_url, **self.headers)
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        by_sku = {row["external_sku"]: row for row in resp.data["data"]}
        self.assertTrue(by_sku["vm-std"]["rated"])
        self.assertEqual(by_sku["vm-std"]["rate"], "0.4")
        self.assertFalse(by_sku["node-std"]["rated"])
        self.assertIsNone(by_sku["node-std"]["rate"])

        # Duplicate copies catalog_item_rates
        dup_url = reverse("price-lists-duplicate", kwargs={"uuid": pl["uuid"]})
        dup_resp = self.client.post(dup_url, **self.headers)
        self.assertEqual(dup_resp.status_code, status.HTTP_201_CREATED)
        self.assertEqual(len(dup_resp.data["catalog_item_rates"]), 1)

        # Deleting unassigned price list with CatalogItemRate rows succeeds (explicit ordered delete)
        del_url = reverse("price-lists-detail", kwargs={"uuid": dup_resp.data["uuid"]})
        del_resp = self.client.delete(del_url, **self.headers)
        self.assertEqual(del_resp.status_code, status.HTTP_204_NO_CONTENT)
