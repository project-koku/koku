#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Serializers for unified Catalogs, Catalog Items, and Catalog Item Rates (PRD-COST-8021)."""
from decimal import Decimal

from rest_framework import serializers

from cost_models.models import Catalog
from cost_models.models import CATALOG_MEASUREMENT_CHOICES
from cost_models.models import CATALOG_OBJECT_TYPE_CHOICES
from cost_models.models import CatalogItem
from cost_models.models import CatalogItemRate
from cost_models.models import COST_TYPE_CHOICES


class CatalogItemSerializer(serializers.ModelSerializer):
    """Serializer for CatalogItem records."""

    uuid = serializers.UUIDField(read_only=True)
    catalog_uuid = serializers.UUIDField(source="catalog_id", read_only=True)
    external_sku = serializers.CharField(max_length=255)
    name = serializers.CharField(max_length=255)
    description = serializers.CharField(allow_blank=True, required=False, default="")
    object_type = serializers.ChoiceField(choices=CATALOG_OBJECT_TYPE_CHOICES)
    external_id = serializers.CharField(read_only=True, allow_null=True)
    external_type = serializers.CharField(read_only=True, allow_null=True)
    osac_tenant_id = serializers.CharField(read_only=True, allow_null=True)
    published = serializers.BooleanField(read_only=True)
    source = serializers.CharField(read_only=True)
    osac_version = serializers.IntegerField(read_only=True, allow_null=True)
    created_timestamp = serializers.DateTimeField(read_only=True)
    updated_timestamp = serializers.DateTimeField(read_only=True)

    class Meta:
        model = CatalogItem
        fields = (
            "uuid",
            "catalog_uuid",
            "external_sku",
            "external_id",
            "osac_tenant_id",
            "name",
            "description",
            "object_type",
            "external_type",
            "published",
            "source",
            "osac_version",
            "created_timestamp",
            "updated_timestamp",
        )


class CatalogSerializer(serializers.ModelSerializer):
    """Serializer for Catalog records."""

    uuid = serializers.UUIDField(read_only=True)
    name = serializers.CharField(max_length=255, required=False)
    description = serializers.CharField(allow_blank=True, required=False, default="")
    enabled = serializers.BooleanField(required=False, default=True)
    version = serializers.IntegerField(read_only=True)
    source = serializers.CharField(read_only=True)
    external_id = serializers.CharField(read_only=True, allow_null=True)
    created_timestamp = serializers.DateTimeField(read_only=True)
    updated_timestamp = serializers.DateTimeField(read_only=True)
    item_count = serializers.SerializerMethodField()

    class Meta:
        model = Catalog
        fields = (
            "uuid",
            "name",
            "description",
            "enabled",
            "version",
            "source",
            "external_id",
            "item_count",
            "created_timestamp",
            "updated_timestamp",
        )

    def get_item_count(self, obj):
        if hasattr(obj, "active_item_count"):
            return obj.active_item_count
        return obj.items.filter(deleted_at__isnull=True).count()


class CatalogDetailSerializer(CatalogSerializer):
    """Catalog detail serializer embedding active items."""

    items = serializers.SerializerMethodField()

    class Meta(CatalogSerializer.Meta):
        fields = CatalogSerializer.Meta.fields + ("items",)

    def get_items(self, obj):
        qs = obj.items.filter(deleted_at__isnull=True).order_by("name")
        return CatalogItemSerializer(qs, many=True).data


class CatalogItemRateInputSerializer(serializers.Serializer):
    """Input/output serializer for a catalog SKU rate attached to a PriceList."""

    uuid = serializers.UUIDField(read_only=True)
    catalog_item_uuid = serializers.UUIDField()
    measurement = serializers.ChoiceField(choices=CATALOG_MEASUREMENT_CHOICES)
    rate = serializers.DecimalField(max_digits=33, decimal_places=15, min_value=Decimal("0"))
    cost_type = serializers.ChoiceField(choices=COST_TYPE_CHOICES, required=False, default="Infrastructure")


def serialize_catalog_item_rate(rate_obj: CatalogItemRate):
    """Render a CatalogItemRate with enriched catalog & item metadata."""
    ci = rate_obj.catalog_item
    cat = ci.catalog
    return {
        "uuid": str(rate_obj.uuid),
        "catalog_item_uuid": str(ci.uuid),
        "catalog_uuid": str(cat.uuid),
        "catalog_name": cat.name,
        "catalog_enabled": cat.enabled,
        "external_sku": ci.external_sku,
        "item_name": ci.name,
        "object_type": ci.object_type,
        "source": ci.source,
        "measurement": rate_obj.measurement,
        "rate": str(rate_obj.rate.normalize()) if rate_obj.rate is not None else "0",
        "cost_type": rate_obj.cost_type,
        "created_timestamp": rate_obj.created_timestamp.isoformat() if rate_obj.created_timestamp else None,
        "updated_timestamp": rate_obj.updated_timestamp.isoformat() if rate_obj.updated_timestamp else None,
    }
