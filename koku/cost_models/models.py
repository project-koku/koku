#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Models for cost models."""
from uuid import uuid4

from django.contrib.postgres.fields import ArrayField
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.db import models
from django.db.models import F
from django.db.models import JSONField
from django.db.models import Q
from django.db.models import Value
from django.db.models.functions import Coalesce
from django.db.models.signals import post_delete
from django.db.models.signals import post_save
from django.db.models.signals import pre_save
from django.dispatch import receiver

from api.provider.models import Provider
from koku.cache import refresh_sources_cache_on_commit
from koku.settings import KOKU_DEFAULT_CURRENCY

DISTRIBUTION_CHOICES = (("memory", "memory"), ("cpu", "cpu"))
DEFAULT_DISTRIBUTION = "cpu"
COST_TYPE_CHOICES = (
    ("Infrastructure", "Infrastructure"),
    ("Supplementary", "Supplementary"),
)
CATALOG_SOURCE_CHOICES = (
    ("manual", "manual"),
    ("osac", "osac"),
)
CATALOG_OBJECT_TYPE_CHOICES = (
    ("VM", "VM"),
    ("node", "node"),
    ("pod", "pod"),
    ("PVC", "PVC"),
    ("cluster", "cluster"),
)
CATALOG_MEASUREMENT_CHOICES = (
    ("hour", "hour"),
    ("month", "month"),
)


class CostModel(models.Model):
    """A collection of rates used to calculate cost against resource usage data."""

    class Meta:
        """Meta for CostModel."""

        db_table = "cost_model"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["name"], name="name_idx"),
            models.Index(fields=["source_type"], name="source_type_idx"),
            models.Index(fields=["updated_timestamp"], name="updated_timestamp_idx"),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid4)

    name = models.TextField()

    description = models.TextField()

    source_type = models.CharField(max_length=50, null=False, choices=Provider.PROVIDER_CHOICES)

    created_timestamp = models.DateTimeField(auto_now_add=True)

    updated_timestamp = models.DateTimeField(auto_now=True)

    rates = JSONField(default=dict)

    markup = JSONField(encoder=DjangoJSONEncoder, default=dict)

    distribution = models.TextField(choices=DISTRIBUTION_CHOICES, default=DEFAULT_DISTRIBUTION)

    distribution_info = JSONField(default=dict)

    currency = models.TextField(default=KOKU_DEFAULT_CURRENCY)


class CostModelAudit(models.Model):
    """A collection of rates used to calculate cost against resource usage data."""

    class Meta:
        """Meta for CostModel."""

        db_table = "cost_model_audit"

    operation = models.CharField(max_length=16)

    audit_timestamp = models.DateTimeField()

    provider_uuids = ArrayField(models.UUIDField(), null=True)

    uuid = models.UUIDField()

    name = models.TextField()

    description = models.TextField()

    source_type = models.CharField(max_length=50, null=False, choices=Provider.PROVIDER_CHOICES)

    created_timestamp = models.DateTimeField()

    updated_timestamp = models.DateTimeField()

    rates = JSONField(default=dict)

    markup = JSONField(encoder=DjangoJSONEncoder, default=dict)

    distribution = models.TextField(choices=DISTRIBUTION_CHOICES, default=DEFAULT_DISTRIBUTION)

    distribution_info = JSONField(default=dict)

    currency = models.TextField(default=KOKU_DEFAULT_CURRENCY)


class CostModelMap(models.Model):
    """Map for provider and rate objects."""

    provider_uuid = models.UUIDField(editable=False, unique=False, null=False)

    cost_model = models.ForeignKey("CostModel", null=True, blank=True, on_delete=models.CASCADE)

    class Meta:
        """Meta for CostModelMap."""

        ordering = ["-id"]
        unique_together = ("provider_uuid", "cost_model")
        db_table = "cost_model_map"


@receiver(post_save, sender=CostModelMap)
@receiver(post_delete, sender=CostModelMap)
def cost_model_map_refresh_sources_cache(sender, instance, raw=False, **kwargs):
    """Attaching or detaching a cost model changes a source's `cost_models`."""
    if raw:
        return
    refresh_sources_cache_on_commit(connection.schema_name, reason="cost-model-map")


@receiver(pre_save, sender=CostModel)
def cost_model_detect_rename(sender, instance, update_fields=None, raw=False, **kwargs):
    """Remember a rename, which the sources list shows for every mapped source."""
    if raw or instance._state.adding or (update_fields is not None and "name" not in update_fields):
        instance._sources_cache_rename = False
        return
    old_name = sender.objects.filter(pk=instance.pk).values_list("name", flat=True).first()
    instance._sources_cache_rename = old_name is not None and old_name != instance.name


@receiver(post_save, sender=CostModel)
def cost_model_post_save_refresh_sources_cache(sender, instance, raw=False, **kwargs):
    """Only a rename reaches the sources list; rates and markup do not."""
    if raw or not getattr(instance, "_sources_cache_rename", False):
        return
    refresh_sources_cache_on_commit(connection.schema_name, reason="cost-model-rename")


class PriceList(models.Model):
    """A standalone rate collection with validity period, versioning, and enabled/disabled status."""

    class Meta:
        db_table = "price_list"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["name"], name="price_list_name_idx"),
            models.Index(
                fields=["effective_start_date", "effective_end_date"],
                name="price_list_validity_idx",
            ),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid4)

    name = models.TextField()

    description = models.TextField()

    currency = models.TextField()

    effective_start_date = models.DateField()

    effective_end_date = models.DateField()

    enabled = models.BooleanField(default=True)

    version = models.PositiveIntegerField(default=1)

    rates = JSONField()

    created_timestamp = models.DateTimeField(auto_now_add=True)

    updated_timestamp = models.DateTimeField(auto_now=True)


class Rate(models.Model):
    """A normalized rate row linked to a PriceList."""

    class Meta:
        db_table = "cost_model_rate"
        unique_together = ("price_list", "custom_name")
        indexes = [
            models.Index(fields=["price_list"], name="rate_price_list_idx"),
            models.Index(fields=["custom_name"], name="rate_custom_name_idx"),
            models.Index(fields=["metric"], name="rate_metric_idx"),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid4)

    price_list = models.ForeignKey("PriceList", on_delete=models.CASCADE, related_name="rate_rows")

    custom_name = models.CharField(max_length=50)

    description = models.TextField(blank=True, default="")

    metric = models.CharField(max_length=100)

    metric_type = models.CharField(max_length=20)

    cost_type = models.CharField(max_length=20, choices=COST_TYPE_CHOICES)

    default_rate = models.DecimalField(max_digits=33, decimal_places=15, null=True)

    tag_key = models.CharField(max_length=253, blank=True, default="")

    tag_values = JSONField(default=list)

    created_timestamp = models.DateTimeField(auto_now_add=True)

    updated_timestamp = models.DateTimeField(auto_now=True)


class PriceListCostModelMap(models.Model):
    """Links price lists to cost models with priority ordering."""

    class Meta:
        db_table = "price_list_cost_model_map"
        ordering = ["priority"]
        unique_together = ("price_list", "cost_model")

    price_list = models.ForeignKey("PriceList", on_delete=models.CASCADE, related_name="cost_model_maps")

    cost_model = models.ForeignKey("CostModel", on_delete=models.CASCADE, related_name="price_list_maps")

    priority = models.PositiveIntegerField()


class EnabledCurrency(models.Model):
    """Per-tenant enabled currencies: presence in this table means the currency is enabled."""

    class Meta:
        db_table = "enabled_currency"
        ordering = ["currency_code"]

    currency_code = models.CharField(max_length=5, unique=True)
    created_timestamp = models.DateTimeField(auto_now_add=True)


class RateType(models.TextChoices):
    STATIC = "static", "Static"
    DYNAMIC = "dynamic", "Dynamic"


class StaticExchangeRate(models.Model):
    """User-defined exchange rates with validity periods."""

    class Meta:
        db_table = "static_exchange_rate"
        ordering = ["-start_date"]
        unique_together = [("base_currency", "target_currency", "start_date", "end_date")]
        constraints = [
            models.CheckConstraint(
                check=models.Q(end_date__gte=models.F("start_date")),
                name="static_rate_end_gte_start",
            ),
        ]
        indexes = [
            models.Index(
                fields=["base_currency", "target_currency"],
                name="static_rate_pair_idx",
            ),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid4)
    base_currency = models.CharField(max_length=5)
    target_currency = models.CharField(max_length=5)
    exchange_rate = models.DecimalField(max_digits=33, decimal_places=15)
    start_date = models.DateField()
    end_date = models.DateField()
    created_timestamp = models.DateTimeField(auto_now_add=True)
    updated_timestamp = models.DateTimeField(auto_now=True)

    @property
    def name(self):
        return f"{self.base_currency}-{self.target_currency}"


class MonthlyExchangeRate(models.Model):
    """Single source of truth for exchange rates used in reports.

    Stores both static and dynamic rates as per-pair rows, one row per month.
    The query handler reads from this table for all months.
    """

    class Meta:
        db_table = "monthly_exchange_rate"
        unique_together = ("base_currency", "target_currency", "effective_date")

    effective_date = models.DateField()
    base_currency = models.CharField(max_length=5)
    target_currency = models.CharField(max_length=5)
    exchange_rate = models.DecimalField(max_digits=33, decimal_places=15)
    rate_type = models.CharField(max_length=10, choices=RateType.choices)
    created_timestamp = models.DateTimeField(auto_now_add=True)
    updated_timestamp = models.DateTimeField(auto_now=True)


class Catalog(models.Model):
    """A service catalog grouping catalog items (manual or synced from OSAC).

    Uses soft-delete (deleted_at) and NO database-level ON DELETE CASCADE so
    historical closed-month reports keep resolving catalog labels safely.
    """

    class Meta:
        db_table = "cost_model_catalog"
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(source__in=["manual", "osac"]),
                name="chk_catalog_source",
            ),
            models.UniqueConstraint(
                fields=["name"],
                condition=Q(deleted_at__isnull=True),
                name="uq_catalog_name_active",
            ),
            models.UniqueConstraint(
                fields=["source", "external_id"],
                condition=Q(external_id__isnull=False, deleted_at__isnull=True),
                name="uq_catalog_source_ext_active",
            ),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid4)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="", db_default="")
    enabled = models.BooleanField(default=True, db_default=True)
    version = models.PositiveIntegerField(default=1, db_default=1)
    source = models.CharField(
        max_length=16,
        choices=CATALOG_SOURCE_CHOICES,
        default="manual",
        db_default="manual",
    )
    external_id = models.CharField(max_length=255, null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_timestamp = models.DateTimeField(auto_now_add=True)
    updated_timestamp = models.DateTimeField(auto_now=True)


class CatalogItem(models.Model):
    """A billable SKU inside a Catalog (manual or synced from OSAC).

    Protected FK (ON DELETE NO ACTION) + soft-delete (deleted_at) ensure no
    implicit DB cascades while allowing immediate SKU/name reuse after removal.
    """

    class Meta:
        db_table = "cost_model_catalog_item"
        ordering = ["name"]
        indexes = [
            models.Index(fields=["catalog"], name="idx_catalog_item_catalog_id"),
            models.Index(fields=["external_sku"], name="idx_catalog_item_external_sku"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(object_type__in=["VM", "node", "pod", "PVC", "cluster"]),
                name="chk_catalog_item_object_type",
            ),
            models.CheckConstraint(
                condition=Q(source__in=["manual", "osac"]),
                name="chk_catalog_item_source",
            ),
            models.UniqueConstraint(
                F("external_sku"),
                Coalesce("osac_tenant_id", Value("")),
                condition=Q(deleted_at__isnull=True),
                name="uq_catalog_item_sku_active",
            ),
            models.UniqueConstraint(
                F("name"),
                Coalesce("osac_tenant_id", Value("")),
                condition=Q(deleted_at__isnull=True),
                name="uq_catalog_item_name_active",
            ),
            models.UniqueConstraint(
                fields=["source", "external_type", "external_id"],
                condition=Q(external_id__isnull=False, deleted_at__isnull=True),
                name="uq_catalog_item_source_ext_active",
            ),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid4)
    catalog = models.ForeignKey("Catalog", on_delete=models.PROTECT, related_name="items")
    external_sku = models.CharField(max_length=255)
    external_id = models.CharField(max_length=255, null=True, blank=True)
    osac_tenant_id = models.CharField(max_length=255, null=True, blank=True)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="", db_default="")
    object_type = models.CharField(max_length=16, choices=CATALOG_OBJECT_TYPE_CHOICES)
    external_type = models.CharField(max_length=32, null=True, blank=True)
    published = models.BooleanField(default=True, db_default=True)
    source = models.CharField(
        max_length=16,
        choices=CATALOG_SOURCE_CHOICES,
        default="manual",
        db_default="manual",
    )
    osac_version = models.IntegerField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_timestamp = models.DateTimeField(auto_now_add=True)
    updated_timestamp = models.DateTimeField(auto_now=True)


class CatalogItemRate(models.Model):
    """Normalized catalog SKU rate row attached to an existing PriceList.

    Uses ON DELETE NO ACTION (models.PROTECT) so catalog/item/price-list
    deletions always execute explicit ordered SQL instead of DB cascades.
    """

    class Meta:
        db_table = "cost_model_catalog_item_rate"
        indexes = [
            models.Index(fields=["catalog_item"], name="idx_cir_catalog_item"),
            models.Index(fields=["price_list"], name="idx_cir_price_list"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(measurement__in=["hour", "month"]),
                name="chk_cir_measurement",
            ),
            models.CheckConstraint(
                condition=Q(rate__gte=0),
                name="chk_cir_rate_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(cost_type__in=["Infrastructure", "Supplementary"]),
                name="chk_cir_cost_type",
            ),
            models.UniqueConstraint(
                fields=["price_list", "catalog_item"],
                name="uq_price_list_catalog_item",
            ),
        ]

    uuid = models.UUIDField(primary_key=True, default=uuid4)
    price_list = models.ForeignKey("PriceList", on_delete=models.PROTECT, related_name="catalog_item_rates")
    catalog_item = models.ForeignKey("CatalogItem", on_delete=models.PROTECT, related_name="price_list_rates")
    measurement = models.CharField(max_length=16, choices=CATALOG_MEASUREMENT_CHOICES)
    rate = models.DecimalField(max_digits=33, decimal_places=15)
    cost_type = models.CharField(
        max_length=20,
        choices=COST_TYPE_CHOICES,
        default="Infrastructure",
        db_default="Infrastructure",
    )
    created_timestamp = models.DateTimeField(auto_now_add=True)
    updated_timestamp = models.DateTimeField(auto_now=True)
