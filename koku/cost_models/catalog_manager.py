#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Management layer for unified Catalogs, Catalog Items, and Catalog Item Rates (PRD-COST-8021)."""
import logging
from decimal import Decimal

from django.db import connection
from django.db import IntegrityError
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from cost_models.models import Catalog
from cost_models.models import CatalogItem
from cost_models.models import CatalogItemRate
from cost_models.models import PriceList

LOG = logging.getLogger(__name__)

CATALOG_RATES_NOTIFY_CHANNEL = "koku_catalog_rates_changed"
MONTH_ONLY_OBJECT_TYPES = frozenset(("node", "PVC"))
VALID_OBJECT_TYPES = frozenset(("VM", "node", "pod", "PVC", "cluster"))
VALID_MEASUREMENTS = frozenset(("hour", "month"))
VALID_COST_TYPES = frozenset(("Infrastructure", "Supplementary"))


class CatalogException(Exception):
    """Base error for catalog operations."""


class CatalogReadOnlyError(CatalogException):
    """Raised when attempting to modify or delete a read-only OSAC-synced catalog/item."""


def notify_catalog_rates_changed(schema_name=None):
    """Emit PostgreSQL NOTIFY koku_catalog_rates_changed after current transaction commits."""
    target_schema = schema_name or connection.schema_name

    def _emit():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_notify(%s, %s)", [CATALOG_RATES_NOTIFY_CHANNEL, target_schema])
        except Exception as exc:
            LOG.warning("Failed to emit pg_notify(%s, %s): %s", CATALOG_RATES_NOTIFY_CHANNEL, target_schema, exc)

    transaction.on_commit(_emit)


def validate_catalog_item_rate_measurement(object_type, measurement):
    """Enforce PRD-COST-8021 MVP measurement rules by object_type."""
    if measurement not in VALID_MEASUREMENTS:
        raise CatalogException(f"Invalid measurement '{measurement}'. Must be one of: hour, month.")
    if object_type in MONTH_ONLY_OBJECT_TYPES and measurement != "month":
        raise CatalogException(f"Catalog items with object_type '{object_type}' only support 'month' measurement.")


def _trigger_recalculation_for_price_lists(price_list_uuids):
    """Trigger current-month OCP recalculation for affected price lists and notify Go rater."""
    from cost_models.price_list_manager import PriceListManager

    notify_catalog_rates_changed()
    for pl_uuid in price_list_uuids:
        try:
            mgr = PriceListManager(pl_uuid)
            if mgr.instance is not None:
                mgr._trigger_recalculation()
        except Exception as exc:
            LOG.warning("Failed to trigger recalculation for price list %s: %s", pl_uuid, exc)


def _explicit_delete_rates_for_items(item_uuids):
    """Explicitly delete CatalogItemRate rows without DB CASCADE and bump affected price lists.

    Returns the deduplicated list of affected price_list UUIDs.
    """
    if not item_uuids:
        return []
    str_uuids = [str(u) for u in item_uuids]
    with connection.cursor() as cursor:
        cursor.execute(
            """
            DELETE FROM cost_model_catalog_item_rate
            WHERE catalog_item_id = ANY(%s::uuid[])
            RETURNING price_list_id
            """,
            [str_uuids],
        )
        affected = list({row[0] for row in cursor.fetchall()})
        if affected:
            cursor.execute(
                """
                UPDATE price_list
                SET version = version + 1,
                    updated_timestamp = NOW()
                WHERE uuid = ANY(%s::uuid[])
                """,
                [[str(u) for u in affected]],
            )
    return affected


def _apply_catalog_fields(catalog, *, name=None, description=None, enabled=None):
    """Apply validated changes to a Catalog instance; return (meta_changed, enabled_changed)."""
    if catalog.source == "osac" and (
        (name is not None and name != catalog.name) or (description is not None and description != catalog.description)
    ):
        raise CatalogReadOnlyError("OSAC-synced catalogs are read-only; only the enabled status can be changed.")

    enabled_changed = enabled is not None and bool(enabled) != catalog.enabled
    meta_changed = False
    if name is not None:
        cleaned = name.strip()
        if not cleaned:
            raise CatalogException("Catalog name cannot be empty.")
        if cleaned != catalog.name:
            catalog.name = cleaned
            meta_changed = True
    if description is not None and description != catalog.description:
        catalog.description = description
        meta_changed = True
    if enabled_changed:
        catalog.enabled = bool(enabled)
    return meta_changed, enabled_changed


def _apply_item_object_type(item, object_type):
    if object_type is None or object_type == item.object_type:
        return False
    if object_type not in VALID_OBJECT_TYPES:
        raise CatalogException(f"Invalid object_type '{object_type}'.")
    if (
        object_type in MONTH_ONLY_OBJECT_TYPES
        and CatalogItemRate.objects.filter(catalog_item=item, measurement="hour").exists()
    ):
        raise CatalogException(
            f"Cannot change object_type to '{object_type}' while hourly rates exist on price lists."
        )
    item.object_type = object_type
    return True


def _apply_item_fields(item, *, external_sku=None, name=None, object_type=None, description=None):
    """Apply validated changes to a CatalogItem; return (changed, sku_or_type_changed)."""
    changed = False
    sku_or_type_changed = False

    if external_sku is not None:
        cleaned_sku = external_sku.strip()
        if not cleaned_sku:
            raise CatalogException("external_sku cannot be empty.")
        if cleaned_sku != item.external_sku:
            item.external_sku = cleaned_sku
            sku_or_type_changed = True
            changed = True

    if name is not None:
        cleaned_name = name.strip()
        if not cleaned_name:
            raise CatalogException("name cannot be empty.")
        if cleaned_name != item.name:
            item.name = cleaned_name
            changed = True

    if description is not None and description != item.description:
        item.description = description
        changed = True

    if _apply_item_object_type(item, object_type):
        sku_or_type_changed = True
        changed = True

    return changed, sku_or_type_changed


def _parse_desired_catalog_item_rates(catalog_item_rates_data):
    """Validate incoming catalog_item_rates payload and return (desired_map, items_by_uuid)."""
    desired = {}
    items_by_uuid = {}
    if not catalog_item_rates_data:
        return desired, items_by_uuid

    requested_ids = [str(entry["catalog_item_uuid"]) for entry in catalog_item_rates_data]
    active_items = CatalogItem.objects.filter(uuid__in=requested_ids, deleted_at__isnull=True)
    items_by_uuid = {str(ci.uuid): ci for ci in active_items}

    for entry in catalog_item_rates_data:
        ci_id = str(entry["catalog_item_uuid"])
        ci = items_by_uuid.get(ci_id)
        if ci is None:
            raise CatalogException(f"Active catalog item '{ci_id}' does not exist.")
        measurement = entry["measurement"]
        validate_catalog_item_rate_measurement(ci.object_type, measurement)
        rate_val = Decimal(str(entry["rate"]))
        if rate_val < 0:
            raise CatalogException("Catalog item rate must be non-negative.")
        cost_type = entry.get("cost_type") or "Infrastructure"
        if cost_type not in VALID_COST_TYPES:
            raise CatalogException(f"Invalid cost_type '{cost_type}'.")
        if ci_id in desired:
            raise CatalogException(f"Duplicate catalog_item_uuid '{ci_id}' in request.")
        desired[ci_id] = (measurement, rate_val, cost_type)

    return desired, items_by_uuid


class CatalogManager:
    """Service layer managing Catalog and CatalogItem lifecycle without DB ON DELETE CASCADE."""

    @staticmethod
    def create_catalog(*, name, description="", enabled=True):
        """Create a manual service catalog."""
        name = (name or "").strip()
        if not name:
            raise CatalogException("Catalog name is required.")
        try:
            with transaction.atomic():
                return Catalog.objects.create(
                    name=name,
                    description=description or "",
                    enabled=bool(enabled),
                    source="manual",
                )
        except IntegrityError:
            raise CatalogException(f"An active catalog named '{name}' already exists.")

    @staticmethod
    def update_catalog(catalog, *, name=None, description=None, enabled=None):
        """Update a catalog. OSAC-synced catalogs only allow toggling `enabled`."""
        if catalog.deleted_at is not None:
            raise CatalogException("Cannot update a deleted catalog.")

        meta_changed, enabled_changed = _apply_catalog_fields(
            catalog, name=name, description=description, enabled=enabled
        )
        if not (enabled_changed or meta_changed):
            return catalog

        catalog.version += 1
        try:
            with transaction.atomic():
                catalog.save()
                if enabled_changed:
                    affected_pl_ids = list(
                        CatalogItemRate.objects.filter(
                            catalog_item__catalog=catalog,
                            catalog_item__deleted_at__isnull=True,
                        )
                        .values_list("price_list_id", flat=True)
                        .distinct()
                    )
                    _trigger_recalculation_for_price_lists(affected_pl_ids)
        except IntegrityError:
            raise CatalogException(f"An active catalog named '{catalog.name}' already exists.")
        return catalog

    @staticmethod
    def affected_price_lists_for_catalog(catalog):
        """Return price lists holding SKU rates for items inside this catalog."""
        rows = (
            PriceList.objects.filter(
                catalog_item_rates__catalog_item__catalog=catalog,
                catalog_item_rates__catalog_item__deleted_at__isnull=True,
            )
            .annotate(rate_count=Count("catalog_item_rates", distinct=True))
            .order_by("name")
        )
        return [{"uuid": str(pl.uuid), "name": pl.name, "rate_count": pl.rate_count} for pl in rows]

    @staticmethod
    def delete_catalog(catalog):
        """Soft-delete a manual catalog and explicitly delete its SKU rates across all price lists."""
        if catalog.source == "osac":
            raise CatalogReadOnlyError("OSAC-synced catalogs cannot be deleted manually.")
        if catalog.deleted_at is not None:
            return []

        now = timezone.now()
        with transaction.atomic():
            item_uuids = list(
                CatalogItem.objects.filter(catalog=catalog, deleted_at__isnull=True).values_list("uuid", flat=True)
            )
            affected_pl_ids = _explicit_delete_rates_for_items(item_uuids)
            if item_uuids:
                CatalogItem.objects.filter(uuid__in=item_uuids, deleted_at__isnull=True).update(
                    deleted_at=now, updated_timestamp=now
                )
            catalog.deleted_at = now
            catalog.version += 1
            catalog.save(update_fields=["deleted_at", "version", "updated_timestamp"])
            _trigger_recalculation_for_price_lists(affected_pl_ids)
        return affected_pl_ids

    @staticmethod
    def create_item(catalog, *, external_sku, name, object_type, description=""):
        """Create a manual catalog item inside a manual catalog."""
        if catalog.source == "osac":
            raise CatalogReadOnlyError("Items cannot be manually added to an OSAC-synced catalog.")
        if catalog.deleted_at is not None:
            raise CatalogException("Cannot add items to a deleted catalog.")

        external_sku = (external_sku or "").strip()
        name = (name or "").strip()
        if not external_sku:
            raise CatalogException("external_sku is required.")
        if not name:
            raise CatalogException("name is required.")
        if object_type not in VALID_OBJECT_TYPES:
            raise CatalogException(f"Invalid object_type '{object_type}'.")

        try:
            with transaction.atomic():
                item = CatalogItem.objects.create(
                    catalog=catalog,
                    external_sku=external_sku,
                    name=name,
                    description=description or "",
                    object_type=object_type,
                    source="manual",
                )
                catalog.version += 1
                catalog.save(update_fields=["version", "updated_timestamp"])
                return item
        except IntegrityError:
            raise CatalogException(
                f"An active catalog item with external_sku '{external_sku}' or name '{name}' already exists."
            )

    @staticmethod
    def update_item(catalog, item, *, external_sku=None, name=None, object_type=None, description=None):
        """Update a manual catalog item. Display-only renames avoid re-rating; SKU changes trigger recalc."""
        if catalog.source == "osac" or item.source == "osac":
            raise CatalogReadOnlyError("OSAC-synced catalog items are read-only.")
        if item.deleted_at is not None:
            raise CatalogException("Cannot update a deleted catalog item.")

        changed, sku_or_type_changed = _apply_item_fields(
            item,
            external_sku=external_sku,
            name=name,
            object_type=object_type,
            description=description,
        )
        if not changed:
            return item

        try:
            with transaction.atomic():
                item.save()
                catalog.version += 1
                catalog.save(update_fields=["version", "updated_timestamp"])
                if sku_or_type_changed:
                    affected_pl_ids = list(
                        CatalogItemRate.objects.filter(catalog_item=item)
                        .values_list("price_list_id", flat=True)
                        .distinct()
                    )
                    _trigger_recalculation_for_price_lists(affected_pl_ids)
        except IntegrityError:
            raise CatalogException(
                f"An active catalog item with external_sku '{item.external_sku}' or name '{item.name}' already exists."
            )
        return item

    @staticmethod
    def affected_price_lists_for_item(item):
        """Return price lists currently holding a SKU rate for this catalog item."""
        rows = PriceList.objects.filter(catalog_item_rates__catalog_item=item).distinct().order_by("name")
        return [{"uuid": str(pl.uuid), "name": pl.name} for pl in rows]

    @staticmethod
    def delete_item(catalog, item):
        """Soft-delete a manual catalog item and explicitly delete its rates across all price lists."""
        if catalog.source == "osac" or item.source == "osac":
            raise CatalogReadOnlyError("OSAC-synced catalog items cannot be deleted manually.")
        if item.deleted_at is not None:
            return []

        now = timezone.now()
        with transaction.atomic():
            affected_pl_ids = _explicit_delete_rates_for_items([item.uuid])
            item.deleted_at = now
            item.save(update_fields=["deleted_at", "updated_timestamp"])
            catalog.version += 1
            catalog.save(update_fields=["version", "updated_timestamp"])
            _trigger_recalculation_for_price_lists(affected_pl_ids)
        return affected_pl_ids


def sync_price_list_catalog_item_rates(price_list, catalog_item_rates_data):
    """Replace CatalogItemRate rows for price_list atomically and return whether any changed."""
    if catalog_item_rates_data is None:
        return False

    existing = {
        str(r.catalog_item_id): (r.measurement, Decimal(r.rate), r.cost_type)
        for r in CatalogItemRate.objects.filter(price_list=price_list)
    }
    desired, items_by_uuid = _parse_desired_catalog_item_rates(catalog_item_rates_data)

    if existing == desired:
        return False

    to_delete = [ci_id for ci_id in existing if ci_id not in desired]
    if to_delete:
        CatalogItemRate.objects.filter(price_list=price_list, catalog_item_id__in=to_delete).delete()

    now = timezone.now()
    for ci_id, (measurement, rate_val, cost_type) in desired.items():
        if ci_id not in existing:
            CatalogItemRate.objects.create(
                price_list=price_list,
                catalog_item=items_by_uuid[ci_id],
                measurement=measurement,
                rate=rate_val,
                cost_type=cost_type,
            )
        elif existing[ci_id] != (measurement, rate_val, cost_type):
            CatalogItemRate.objects.filter(price_list=price_list, catalog_item_id=ci_id).update(
                measurement=measurement,
                rate=rate_val,
                cost_type=cost_type,
                updated_timestamp=now,
            )
    return True


def catalog_item_rates_unchanged(price_list, incoming_rates):
    """Return True when incoming catalog_item_rates match the stored rows for price_list."""
    existing_cir = {
        (str(r.catalog_item_id), r.measurement, str(r.rate.normalize()), r.cost_type)
        for r in CatalogItemRate.objects.filter(price_list=price_list)
    }
    incoming_cir = {
        (
            str(r["catalog_item_uuid"]),
            r["measurement"],
            str(r["rate"].normalize()) if hasattr(r["rate"], "normalize") else str(r["rate"]),
            r.get("cost_type") or "Infrastructure",
        )
        for r in (incoming_rates or [])
    }
    return existing_cir == incoming_cir


def build_price_list_catalog_items(price_list):
    """Return active items from enabled catalogs annotated with price_list's SKU rate (or unrated)."""
    items_qs = (
        CatalogItem.objects.filter(
            deleted_at__isnull=True,
            catalog__deleted_at__isnull=True,
            catalog__enabled=True,
        )
        .select_related("catalog")
        .order_by("catalog__name", "name")
    )
    rates_by_item = {str(r.catalog_item_id): r for r in CatalogItemRate.objects.filter(price_list=price_list)}
    rows = []
    for ci in items_qs:
        r = rates_by_item.get(str(ci.uuid))
        rows.append(
            {
                "catalog_uuid": str(ci.catalog_id),
                "catalog_name": ci.catalog.name,
                "catalog_source": ci.catalog.source,
                "catalog_item_uuid": str(ci.uuid),
                "external_sku": ci.external_sku,
                "item_name": ci.name,
                "object_type": ci.object_type,
                "rated": r is not None,
                "rate_uuid": str(r.uuid) if r else None,
                "measurement": r.measurement if r else None,
                "rate": str(r.rate.normalize()) if r and r.rate is not None else None,
                "cost_type": r.cost_type if r else None,
            }
        )
    return rows
