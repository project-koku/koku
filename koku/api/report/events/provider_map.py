#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Provider Mapper for Events Reports."""
from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Case
from django.db.models import CharField
from django.db.models import DecimalField
from django.db.models import F
from django.db.models import Max
from django.db.models import Q
from django.db.models import Sum
from django.db.models import Value
from django.db.models import When
from django.db.models.functions import Coalesce

from api.models import Provider
from api.report.provider_map import ProviderMap
from reporting.provider.events.models import EventsCostEntryLineItemDailySummary
from reporting.provider.events.models import EventsCostSummaryByProjectP
from reporting.provider.events.models import EventsCostSummaryByServiceP
from reporting.provider.events.models import EventsCostSummaryByTenantP
from reporting.provider.events.models import EventsCostSummaryP
from reporting.provider.events.models import EventsUsageSummaryByMeterP

_ZERO_DECIMAL = Value(0, output_field=DecimalField())
_ONE_DECIMAL = Value(1, output_field=DecimalField())


def _exchange_rate():
    return Coalesce("exchange_rate", _ONE_DECIMAL)


def _field_sum(field_name, cost_type=None):
    expr = Coalesce(F(field_name), _ZERO_DECIMAL)
    if cost_type is not None:
        expr = Case(When(cost_type=cost_type, then=expr), default=_ZERO_DECIMAL)
    return Sum(expr * _exchange_rate())


def _total_sum(cost_type=None):
    expr = Coalesce(F("raw_cost"), _ZERO_DECIMAL) + Coalesce(F("markup_cost"), _ZERO_DECIMAL)
    if cost_type is not None:
        expr = Case(When(cost_type=cost_type, then=expr), default=_ZERO_DECIMAL)
    return Sum(expr * _exchange_rate())


def _build_cost_aggregates():
    return {
        "infra_raw": _field_sum("raw_cost", "Infrastructure"),
        "infra_usage": Sum(_ZERO_DECIMAL),
        "infra_markup": _field_sum("markup_cost", "Infrastructure"),
        "infra_total": _total_sum("Infrastructure"),
        "sup_raw": _field_sum("raw_cost", "Supplementary"),
        "sup_usage": Sum(_ZERO_DECIMAL),
        "sup_markup": _field_sum("markup_cost", "Supplementary"),
        "sup_total": _total_sum("Supplementary"),
        "cost_raw": _field_sum("raw_cost"),
        "cost_usage": Sum(_ZERO_DECIMAL),
        "cost_markup": _field_sum("markup_cost"),
        "cost_total": _total_sum(),
    }


def _build_cost_annotations():
    return {
        "infra_raw": _field_sum("raw_cost", "Infrastructure"),
        "infra_usage": _ZERO_DECIMAL,
        "infra_markup": _field_sum("markup_cost", "Infrastructure"),
        "infra_total": _total_sum("Infrastructure"),
        "sup_raw": _field_sum("raw_cost", "Supplementary"),
        "sup_usage": _ZERO_DECIMAL,
        "sup_markup": _field_sum("markup_cost", "Supplementary"),
        "sup_total": _total_sum("Supplementary"),
        "cost_raw": _field_sum("raw_cost"),
        "cost_usage": _ZERO_DECIMAL,
        "cost_markup": _field_sum("markup_cost"),
        "cost_total": _total_sum(),
        "cost_units": Coalesce("currency_annotation", Value("USD", output_field=CharField())),
        "source_uuid": ArrayAgg(
            F("source_uuid"), filter=Q(source_uuid__isnull=False), distinct=True, default=Value([])
        ),
    }


_METER_VIEW_KEYS = (
    ("meter",),
    ("instance_type",),
    ("cost_type", "meter"),
    ("cost_type", "instance_type"),
    ("instance_type", "meter"),
    ("cost_type", "instance_type", "meter"),
    ("meter", "service"),
    ("cost_type", "meter", "service"),
    ("instance_type", "service"),
    ("cost_type", "instance_type", "service"),
    ("instance_type", "meter", "service"),
    ("cost_type", "instance_type", "meter", "service"),
)


class EventsProviderMap(ProviderMap):
    """Events Provider Map (OSAC-agnostic pre-rated CloudEvents source)."""

    def __init__(self, provider, report_type, schema_name):
        """Constructor."""
        self._mapping = [
            {
                "provider": Provider.PROVIDER_EVENTS,
                "annotations": {},
                "group_by_annotations": {
                    "tenant": {"tenant": "tenant_id"},
                    "project": {"project": "project_id"},
                    "user": {"user": "user_id"},
                },
                "end_date": "usage_start",
                "filters": {
                    "tenant": [
                        {"field": "tenant_name", "operation": "icontains", "composition_key": "tenant_filter"},
                        {"field": "tenant_id", "operation": "icontains", "composition_key": "tenant_filter"},
                    ],
                    "project": [
                        {"field": "project_name", "operation": "icontains", "composition_key": "project_filter"},
                        {"field": "project_id", "operation": "icontains", "composition_key": "project_filter"},
                    ],
                    "service": {"field": "service", "operation": "icontains"},
                    "meter": {"field": "meter", "operation": "icontains"},
                    "catalog_item": {"field": "catalog_item", "operation": "icontains"},
                    "instance_type": {"field": "instance_type", "operation": "icontains"},
                    "deployment": {"field": "deployment", "operation": "icontains"},
                    "user": {"field": "user_id", "operation": "icontains"},
                    "cost_type": {"field": "cost_type", "operation": "iexact"},
                    "resource_id": [
                        {"field": "resource_name", "operation": "icontains", "composition_key": "resource_filter"},
                        {"field": "resource_id", "operation": "icontains", "composition_key": "resource_filter"},
                    ],
                    "cluster_id": {"field": "cluster_id", "operation": "icontains"},
                },
                "group_by_options": [
                    "tenant",
                    "project",
                    "service",
                    "meter",
                    "catalog_item",
                    "instance_type",
                    "deployment",
                    "user",
                ],
                "tag_column": "tags",
                "report_type": {
                    "costs": {
                        "aggregates": _build_cost_aggregates(),
                        "aggregate_key": "raw_cost",
                        "annotations": _build_cost_annotations(),
                        "delta_key": {"cost_total": _total_sum()},
                        "filter": [{}],
                        "cost_units_key": "currency",
                        "cost_units_fallback": "USD",
                        "sum_columns": ["cost_total", "infra_total", "sup_total"],
                        "default_ordering": {"cost_total": "desc"},
                    },
                    "usage": {
                        "aggregates": {
                            **_build_cost_aggregates(),
                            "usage": Sum("usage_amount"),
                        },
                        "aggregate_key": "usage_amount",
                        "annotations": {
                            **_build_cost_annotations(),
                            "usage": Sum("usage_amount"),
                            "usage_units": Coalesce(Max("unit"), Value("seconds")),
                        },
                        "delta_key": {"usage": Sum("usage_amount")},
                        "filter": [{}],
                        "cost_units_key": "currency",
                        "cost_units_fallback": "USD",
                        "usage_units_key": "unit",
                        "usage_units_fallback": "seconds",
                        "sum_columns": ["usage", "cost_total", "infra_total", "sup_total"],
                        "default_ordering": {"usage": "desc"},
                    },
                    "tags": {"default_ordering": {"cost_total": "desc"}},
                },
                "start_date": "usage_start",
                "tables": {"query": EventsCostEntryLineItemDailySummary},
            }
        ]

        # Keys MUST be alphabetically sorted tuples matching ReportQueryHandler.query_table.
        # Combinations needing columns absent from a lean summary table (e.g. tenant_name
        # alongside project/service, catalog_item, user, resource_id, cluster_id, tag:*)
        # fall back automatically to EventsCostEntryLineItemDailySummary.
        costs_views = {
            "default": EventsCostSummaryP,
            ("cost_type",): EventsCostSummaryP,
            ("tenant",): EventsCostSummaryByTenantP,
            ("cost_type", "tenant"): EventsCostSummaryByTenantP,
            ("project",): EventsCostSummaryByProjectP,
            ("cost_type", "project"): EventsCostSummaryByProjectP,
            ("service",): EventsCostSummaryByServiceP,
            ("deployment",): EventsCostSummaryByServiceP,
            ("deployment", "service"): EventsCostSummaryByServiceP,
            ("cost_type", "service"): EventsCostSummaryByServiceP,
            ("cost_type", "deployment"): EventsCostSummaryByServiceP,
            ("cost_type", "deployment", "service"): EventsCostSummaryByServiceP,
            **{key: EventsUsageSummaryByMeterP for key in _METER_VIEW_KEYS},
        }
        usage_views = {
            "default": EventsUsageSummaryByMeterP,
            ("cost_type",): EventsUsageSummaryByMeterP,
            ("service",): EventsUsageSummaryByMeterP,
            ("cost_type", "service"): EventsUsageSummaryByMeterP,
            **{key: EventsUsageSummaryByMeterP for key in _METER_VIEW_KEYS},
        }
        self.views = {
            "costs": costs_views,
            "usage": usage_views,
        }
        super().__init__(provider, report_type, schema_name)
