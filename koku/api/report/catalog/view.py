#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Unified Cost Explorer -> Catalog report view (OSAC Events + OCP/KubeVirt rhcm_sku).

Always groups by catalog_item_uuid so distinct SKUs are never merged by display name
(PRD-COST-8021 line 151) and combines both Events (reporting_events_cost_summary_by_catalog_p)
and OCP/KubeVirt (rates_to_usage WHERE metric_type = 'catalog_sku') in one product surface.
"""
import datetime
from calendar import monthrange
from collections import defaultdict
from decimal import Decimal

from django.db import connection
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django_tenants.utils import tenant_context
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from api.common.permissions.cost_models_access import CostModelsAccessPermission
from api.common.permissions.events_access import EventsAccessPermission
from api.common.permissions.openshift_access import OpenShiftAccessPermission


def _resolve_date_window(params):
    """Resolve [start_date, end_date] from explicit dates or filter[time_scope_value]."""
    today = datetime.date.today()
    raw_start = params.get("start_date")
    raw_end = params.get("end_date")
    if raw_start and raw_end:
        return datetime.date.fromisoformat(raw_start), datetime.date.fromisoformat(raw_end)

    scope = params.get("filter[time_scope_value]", "-1")
    if scope == "-2":
        prev_last = today.replace(day=1) - datetime.timedelta(days=1)
        return prev_last.replace(day=1), prev_last
    if scope in ("-10", "-30", "-90"):
        days = abs(int(scope))
        return today - datetime.timedelta(days=days - 1), today
    # Default "-1": month-to-date (full current calendar month so amortized monthly_presence sums cleanly)
    last_day = monthrange(today.year, today.month)[1]
    return today.replace(day=1), today.replace(day=last_day)


def _fetch_events_catalog_rows(start_date, end_date, *, catalog_uuid=None, object_type=None):
    """Read catalog-attributed daily costs from reporting_events_cost_summary_by_catalog_p."""
    clauses = ["usage_start >= %s", "usage_start <= %s"]
    args = [start_date, end_date]
    if catalog_uuid:
        clauses.append("s.catalog_uuid = %s::uuid")
        args.append(catalog_uuid)
    if object_type:
        clauses.append("COALESCE(ci.object_type, s.object_type) = %s")
        args.append(object_type)

    where_sql = " AND ".join(clauses)
    sql = f"""
        SELECT
            s.usage_start,
            COALESCE(s.catalog_item_uuid::text, s.external_sku, 'unmapped') AS item_key,
            s.catalog_item_uuid::text,
            COALESCE(ci.external_sku, s.external_sku, '') AS external_sku,
            COALESCE(ci.name, s.catalog_item_name, s.external_sku, 'Unknown SKU') AS item_name,
            COALESCE(c.uuid, s.catalog_uuid)::text AS catalog_uuid,
            COALESCE(c.name, s.catalog_name, 'Unassigned') AS catalog_name,
            COALESCE(ci.object_type, s.object_type, '') AS object_type,
            COALESCE(s.billing_mode, 'hourly') AS billing_mode,
            COALESCE(s.cost_type, 'Infrastructure') AS cost_type,
            'events' AS origin,
            SUM(COALESCE(s.raw_cost, 0)) AS raw_cost,
            SUM(COALESCE(s.markup_cost, 0)) AS markup_cost,
            MAX(COALESCE(s.currency, 'USD')) AS currency
        FROM reporting_events_cost_summary_by_catalog_p s
        LEFT JOIN cost_model_catalog_item ci ON ci.uuid = s.catalog_item_uuid
        LEFT JOIN cost_model_catalog c ON c.uuid = COALESCE(ci.catalog_id, s.catalog_uuid)
        WHERE {where_sql}
        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
        ORDER BY 1 ASC, 2 ASC
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, args)
        return cursor.fetchall()


def _fetch_ocp_catalog_rows(start_date, end_date, *, catalog_uuid=None, object_type=None):
    """Read OCP/KubeVirt rhcm_sku catalog-attributed costs from rates_to_usage."""
    clauses = [
        "rtu.usage_start >= %s",
        "rtu.usage_start <= %s",
        "rtu.metric_type = 'catalog_sku'",
        "rtu.catalog_item_uuid IS NOT NULL",
    ]
    args = [start_date, end_date]
    if catalog_uuid:
        clauses.append("c.uuid = %s::uuid")
        args.append(catalog_uuid)
    if object_type:
        clauses.append("ci.object_type = %s")
        args.append(object_type)

    where_sql = " AND ".join(clauses)
    sql = f"""
        SELECT
            rtu.usage_start,
            rtu.catalog_item_uuid::text AS item_key,
            rtu.catalog_item_uuid::text,
            COALESCE(ci.external_sku, rtu.custom_name, '') AS external_sku,
            COALESCE(ci.name, rtu.custom_name, 'Unknown SKU') AS item_name,
            c.uuid::text AS catalog_uuid,
            COALESCE(c.name, 'Unassigned') AS catalog_name,
            COALESCE(ci.object_type, '') AS object_type,
            'catalog_sku' AS billing_mode,
            COALESCE(rtu.cost_model_rate_type, 'Infrastructure') AS cost_type,
            'openshift' AS origin,
            SUM(COALESCE(rtu.calculated_cost, 0)) AS raw_cost,
            0::numeric AS markup_cost,
            COALESCE(MAX(cm.currency), 'USD') AS currency
        FROM rates_to_usage rtu
        LEFT JOIN cost_model_catalog_item ci ON ci.uuid = rtu.catalog_item_uuid
        LEFT JOIN cost_model_catalog c ON c.uuid = ci.catalog_id
        LEFT JOIN cost_model cm ON cm.uuid = rtu.cost_model_id
        WHERE {where_sql}
        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10
        ORDER BY 1 ASC, 2 ASC
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, args)
        return cursor.fetchall()


def _money_block(value, currency):
    return {"value": float(round(value, 6)), "units": currency}


def _aggregate_catalog_rows(raw_rows, resolution):
    """Aggregate combined Events + OCP catalog rows by period and catalog_item_uuid."""
    by_period = defaultdict(dict)
    by_item = {}
    totals = {"infra": Decimal(0), "supp": Decimal(0), "raw": Decimal(0), "markup": Decimal(0)}
    currency = "USD"

    for row in raw_rows:
        (
            usage_date,
            item_key,
            item_uuid,
            ext_sku,
            item_name,
            cat_uuid,
            cat_name,
            obj_type,
            billing_mode,
            cost_type,
            origin,
            raw_cost,
            markup_cost,
            row_currency,
        ) = row
        currency = row_currency or currency
        raw_d = Decimal(str(raw_cost or 0))
        markup_d = Decimal(str(markup_cost or 0))
        total_d = raw_d + markup_d
        is_supp = cost_type == "Supplementary"

        totals["raw"] += raw_d
        totals["markup"] += markup_d
        if is_supp:
            totals["supp"] += total_d
        else:
            totals["infra"] += total_d

        period_key = usage_date.strftime("%Y-%m") if resolution == "monthly" else usage_date.isoformat()

        for bucket in (by_period[period_key], by_item):
            rec = bucket.get(item_key)
            if rec is None:
                rec = {
                    "catalog_item_uuid": item_uuid,
                    "external_sku": ext_sku,
                    "name": item_name,
                    "catalog_uuid": cat_uuid,
                    "catalog_name": cat_name,
                    "object_type": obj_type,
                    "billing_mode": billing_mode,
                    "sources": set(),
                    "raw": Decimal(0),
                    "markup": Decimal(0),
                    "infra": Decimal(0),
                    "supp": Decimal(0),
                }
                bucket[item_key] = rec
            rec["sources"].add(origin)
            rec["raw"] += raw_d
            rec["markup"] += markup_d
            if is_supp:
                rec["supp"] += total_d
            else:
                rec["infra"] += total_d

    def _format_entry(rec):
        total = rec["raw"] + rec["markup"]
        return {
            "catalog_item_uuid": rec["catalog_item_uuid"],
            "external_sku": rec["external_sku"],
            "name": rec["name"],
            "catalog_uuid": rec["catalog_uuid"],
            "catalog_name": rec["catalog_name"],
            "object_type": rec["object_type"],
            "billing_mode": rec["billing_mode"],
            "sources": sorted(rec["sources"]),
            "cost": {
                "raw": _money_block(rec["raw"], currency),
                "markup": _money_block(rec["markup"], currency),
                "total": _money_block(total, currency),
            },
            "infrastructure": {"total": _money_block(rec["infra"], currency)},
            "supplementary": {"total": _money_block(rec["supp"], currency)},
        }

    data = []
    for period_key in sorted(by_period.keys()):
        entries = [_format_entry(r) for r in by_period[period_key].values()]
        entries.sort(key=lambda e: e["cost"]["total"]["value"], reverse=True)
        data.append({"date": period_key, "values": entries})

    items_summary = [_format_entry(r) for r in by_item.values()]
    items_summary.sort(key=lambda e: e["cost"]["total"]["value"], reverse=True)

    grand_total = totals["raw"] + totals["markup"]
    meta_total = {
        "cost": {
            "raw": _money_block(totals["raw"], currency),
            "markup": _money_block(totals["markup"], currency),
            "total": _money_block(grand_total, currency),
        },
        "infrastructure": {"total": _money_block(totals["infra"], currency)},
        "supplementary": {"total": _money_block(totals["supp"], currency)},
    }
    return data, items_summary, meta_total, currency


class CatalogCostReportView(APIView):
    """Unified Cost Explorer -> Catalog endpoint across OSAC Events and OCP/KubeVirt rhcm_sku."""

    permission_classes = [EventsAccessPermission | OpenShiftAccessPermission | CostModelsAccessPermission]

    @method_decorator(never_cache)
    def get(self, request):
        params = request.query_params
        try:
            start_date, end_date = _resolve_date_window(params)
        except ValueError as err:
            return Response({"error": f"Invalid date parameter: {err}"}, status=status.HTTP_400_BAD_REQUEST)

        resolution = params.get("filter[resolution]", "daily")
        if resolution not in ("daily", "monthly"):
            resolution = "daily"
        catalog_uuid = params.get("filter[catalog]")
        object_type = params.get("filter[object_type]")
        source_filter = params.get("filter[source]", "all").lower()

        raw_rows = []
        with tenant_context(request.user.customer):
            if source_filter in ("all", "events"):
                raw_rows.extend(
                    _fetch_events_catalog_rows(
                        start_date, end_date, catalog_uuid=catalog_uuid, object_type=object_type
                    )
                )
            if source_filter in ("all", "openshift"):
                raw_rows.extend(
                    _fetch_ocp_catalog_rows(start_date, end_date, catalog_uuid=catalog_uuid, object_type=object_type)
                )

        data, items_summary, meta_total, currency = _aggregate_catalog_rows(raw_rows, resolution)
        return Response(
            {
                "meta": {
                    "count": len(items_summary),
                    "currency": currency,
                    "start_date": start_date.isoformat(),
                    "end_date": end_date.isoformat(),
                    "resolution": resolution,
                    "total": meta_total,
                },
                "items": items_summary,
                "data": data,
            },
            status=status.HTTP_200_OK,
        )
