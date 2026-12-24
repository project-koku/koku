#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Views for currency list and enablement."""
import logging
from collections import defaultdict

from django.db.models import Q
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from querystring_parser import parser
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_csv.renderers import CSVRenderer

from api.common import log_json
from api.common.pagination import ListPaginator
from api.common.permissions.settings_access import SettingsAccessPermission
from api.currency.currencies import get_active_iso_currency_codes
from api.currency.currencies import get_currency_info
from api.currency.currencies import get_dynamic_rate_currencies
from api.currency.currencies import get_enabled_currency_codes
from api.currency.currencies import is_active_iso_currency
from api.currency.currencies import is_valid_iso_currency
from api.currency.utils import build_enablement_coverage
from api.currency.utils import currency_conversion_ready
from api.currency.utils import dynamic_fx_available
from api.currency.utils import enablement_blocked_detail
from api.provider.models import Provider
from api.report.constants import URL_ENCODED_SAFE
from api.settings.utils import ListField
from api.utils import DateHelper
from cost_models.models import CostModel
from cost_models.models import EnabledCurrency
from cost_models.models import PriceList
from cost_models.models import StaticExchangeRate
from cost_models.monthly_exchange_rate_utils import populate_dynamic_monthly_rates
from cost_models.monthly_exchange_rate_utils import rematerialize_open_static_monthly_rates
from cost_models.monthly_exchange_rate_utils import remove_monthly_rates
from cost_models.static_exchange_rate_serializer import StaticExchangeRateSerializer
from koku.cache import build_enabled_currency_codes_key
from koku.cache import delete_value_from_cache
from koku.cache import invalidate_view_cache_for_tenant_and_all_source_types
from koku.settings import KOKU_DEFAULT_CURRENCY
from reporting.provider.aws.models import AWSCostSummaryP
from reporting.provider.azure.models import AzureCostSummaryP
from reporting.provider.gcp.models import GCPCostSummaryP
from reporting.user_settings.models import UserSettings

LOG = logging.getLogger(__name__)

VALID_PARAMS = {"filter", "limit", "offset", "order_by"}
VALID_FILTER_PARAMS = {"enabled", "currency"}
VALID_ORDER_BY_FIELDS = {"code"}
VALID_ORDER_BY_DIRECTIONS = {"asc", "desc"}

# Flat CSV columns for Accept: text/csv on GET /settings/currency/ (COST-7994).
# Nested static_rates / full ISO catalog are intentionally not exported.
# Order is explicit — do not rely on the CSV renderer to infer/sort headers.
CSV_STATIC_RATE_FIELDS = (
    "base_currency",
    "target_currency",
    "exchange_rate",
    "start_date",
    "end_date",
    "uuid",
    "name",
)

ACTIVE_RATE_TYPE_STATIC = "static"
ACTIVE_RATE_TYPE_DYNAMIC = "dynamic"
ACTIVE_RATE_TYPE_NONE = "none"


def static_rate_covers_current_month(start_date, end_date, month_start, month_end):
    """True when the validity window overlaps the current UTC month."""
    return start_date <= month_end and end_date >= month_start


def compute_active_rate_type(*, enabled, has_dynamic_rate, static_rates, month_start=None, month_end=None):
    """Return static, dynamic, or none for a settings catalog currency row.

    Disabled currencies are always ``none``. A static window that overlaps the
    current UTC month wins over dynamic. ``enabled`` is how the UI distinguishes
    disabled vs enabled-with-no-rate when the type is ``none``.
    """
    if not enabled:
        return ACTIVE_RATE_TYPE_NONE
    date_helper = DateHelper()
    month_start = month_start or date_helper.this_month_start.date()
    month_end = month_end or date_helper.this_month_end.date()
    for rate in static_rates:
        if static_rate_covers_current_month(
            date_helper.parse_to_date(rate["start_date"]),
            date_helper.parse_to_date(rate["end_date"]),
            month_start,
            month_end,
        ):
            return ACTIVE_RATE_TYPE_STATIC
    if has_dynamic_rate:
        return ACTIVE_RATE_TYPE_DYNAMIC
    return ACTIVE_RATE_TYPE_NONE


def _wants_csv(request):
    """Return True when DRF negotiated the CSV renderer for this request.

    Branch on ``accepted_renderer`` (not a raw Accept substring) so a mixed
    Accept such as ``application/json, text/csv`` keeps the JSON catalog shape
    when JSON wins content negotiation.
    """
    return isinstance(getattr(request, "accepted_renderer", None), CSVRenderer)


def _build_static_rate_csv_rows(*, enabled_filter=None, currency_filter=None):
    """Build flat static-rate rows for CSV export (no pagination)."""
    rates = StaticExchangeRate.objects.all().order_by("base_currency", "target_currency", "start_date")
    serialized = StaticExchangeRateSerializer(rates, many=True).data

    if enabled_filter is not None:
        enabled_codes = get_enabled_currency_codes()
        if enabled_filter in ("true", "1"):
            serialized = [rate for rate in serialized if rate["base_currency"] in enabled_codes]
        else:
            serialized = [rate for rate in serialized if rate["base_currency"] not in enabled_codes]

    if currency_filter:
        serialized = [
            rate
            for rate in serialized
            if (
                _currency_matches_filter(rate["base_currency"], currency_filter)
                or _currency_matches_filter(rate["target_currency"], currency_filter)
            )
        ]

    return [{field: rate[field] for field in CSV_STATIC_RATE_FIELDS} for rate in serialized]


def _parse_filter_list(value):
    """Normalize a filter value to a flat list of strings."""
    if value is None:
        return []
    return ListField().to_python(value)


def _parse_order_by_code(order_by_params):
    """Parse ``order_by[code]=asc|desc``; default ascending by code."""
    if order_by_params is None:
        return "asc"

    if not isinstance(order_by_params, dict) or not order_by_params:
        raise ValidationError({"order_by": "Unsupported parameter or invalid value"})

    invalid_fields = set(order_by_params.keys()) - VALID_ORDER_BY_FIELDS
    if invalid_fields:
        raise ValidationError({invalid_fields.pop(): "Unsupported parameter or invalid value"})

    direction = order_by_params.get("code")
    if isinstance(direction, list):
        direction = direction[0]
    direction = str(direction).lower() if direction is not None else None
    if direction not in VALID_ORDER_BY_DIRECTIONS:
        raise ValidationError({"order_by": "Unsupported parameter or invalid value"})
    return direction


def _parse_currency_list_filters(request):
    """Parse and validate filter and order_by params for the currency list endpoint."""
    query_params = parser.parse(request.query_params.urlencode(safe=URL_ENCODED_SAFE))

    invalid_params = set(query_params.keys()) - VALID_PARAMS
    if invalid_params:
        raise ValidationError({invalid_params.pop(): "Unsupported parameter or invalid value"})

    filter_params = query_params.get("filter") or {}
    if not isinstance(filter_params, dict):
        filter_params = {}

    invalid_filters = set(filter_params.keys()) - VALID_FILTER_PARAMS
    if invalid_filters:
        raise ValidationError({invalid_filters.pop(): "Unsupported parameter or invalid value"})

    enabled_filter = filter_params.get("enabled")
    if enabled_filter is not None:
        if isinstance(enabled_filter, list):
            enabled_filter = enabled_filter[0]
        enabled_filter = str(enabled_filter).lower()
        if enabled_filter not in ("true", "1", "false", "0"):
            raise ValidationError({"enabled": "Unsupported parameter or invalid value"})

    currency_filter = _parse_filter_list(filter_params.get("currency"))
    if currency_filter:
        currency_filter = [code.upper() for code in currency_filter]

    code_order = _parse_order_by_code(query_params.get("order_by"))
    return enabled_filter, currency_filter, code_order


def _currency_matches_filter(code, currency_filter):
    """Return True if ``code`` contains any filter term (case-insensitive substring)."""
    code_upper = code.upper()
    return any(term in code_upper for term in currency_filter)


def _sort_currency_codes(codes, code_order):
    """Sort currency codes ascending or descending by ISO code."""
    return sorted(codes, reverse=(code_order == "desc"))


def _get_cloud_providers_using_currency(code, customer):
    """Return cloud providers whose billing data uses ``code`` as a base currency."""
    if not customer or not customer.pk:
        return []
    aws_uuids = AWSCostSummaryP.objects.filter(currency_code=code).values_list("source_uuid", flat=True).distinct()
    azure_uuids = AzureCostSummaryP.objects.filter(currency=code).values_list("source_uuid", flat=True).distinct()
    gcp_uuids = GCPCostSummaryP.objects.filter(currency=code).values_list("source_uuid", flat=True).distinct()

    return list(
        Provider.objects.filter(
            Q(uuid__in=aws_uuids) | Q(uuid__in=azure_uuids) | Q(uuid__in=gcp_uuids),
            customer=customer,
        ).values("uuid", "name", "type")
    )


def _get_non_disableable_codes(enabled_codes):
    """Return the set of currency codes that cannot be disabled.

    Uses batched queries — one per blocking criterion — to avoid N+1 when
    building the currency list in the GET response. Cloud summary queries are
    scoped to ``enabled_codes`` (billing data only blocks currently enabled
    currencies from being disabled).
    """
    blocked = {KOKU_DEFAULT_CURRENCY}

    account_settings = UserSettings.objects.first()
    if account_settings and isinstance(account_settings.settings, dict):
        account_currency = account_settings.settings.get("currency")
        if account_currency:
            blocked.add(account_currency)

    blocked |= set(CostModel.objects.values_list("currency", flat=True).distinct())
    blocked |= set(PriceList.objects.values_list("currency", flat=True).distinct())
    blocked |= set(
        AWSCostSummaryP.objects.filter(currency_code__in=enabled_codes)
        .values_list("currency_code", flat=True)
        .distinct()
    )
    blocked |= set(
        AzureCostSummaryP.objects.filter(currency__in=enabled_codes).values_list("currency", flat=True).distinct()
    )
    blocked |= set(
        GCPCostSummaryP.objects.filter(currency__in=enabled_codes).values_list("currency", flat=True).distinct()
    )

    return blocked


class CurrencySettingsView(APIView):
    """List current tender ISO 4217 currencies with enabled status and dynamic-rate availability.

    Supports ``filter[enabled]``, ``filter[currency]``, and ``order_by[code]`` query
    params. Default order is ascending by currency code. Already-enabled inactive codes
    are included so legacy enablements remain visible and disableable.

    With ``Accept: text/csv``, returns a flat, unpaginated CSV of static exchange
    rates (not the nested currency catalog).
    """

    permission_classes = [SettingsAccessPermission]

    @method_decorator(never_cache)
    def get(self, request, *args, **kwargs):
        enabled_filter, currency_filter, code_order = _parse_currency_list_filters(request)

        if _wants_csv(request):
            rows = _build_static_rate_csv_rows(
                enabled_filter=enabled_filter,
                currency_filter=currency_filter,
            )
            # Pin column order and keep headers on empty exports.
            request.accepted_renderer.header = list(CSV_STATIC_RATE_FIELDS)
            # PaginatedCSVRenderer reads the ``data`` key; skip ListPaginator so
            # limit/offset do not truncate the export.
            return Response({"data": rows})

        enabled_codes = get_enabled_currency_codes()
        active_codes = get_active_iso_currency_codes()
        dynamic_codes = get_dynamic_rate_currencies()

        static_rates = StaticExchangeRate.objects.all()
        serialized_rates = StaticExchangeRateSerializer(static_rates, many=True, context={"request": request}).data
        rates_by_base = defaultdict(list)
        for rate in serialized_rates:
            code = rate["base_currency"]
            rates_by_base[code].append(rate)

        if enabled_filter is not None and enabled_filter in ("true", "1"):
            codes = enabled_codes
        elif enabled_filter is not None:
            codes = active_codes - enabled_codes
        else:
            codes = enabled_codes | active_codes

        sorted_codes = _sort_currency_codes(codes, code_order)
        if currency_filter:
            sorted_codes = [code for code in sorted_codes if _currency_matches_filter(code, currency_filter)]

        only_one_enabled = len(enabled_codes) == 1
        non_disableable = _get_non_disableable_codes(enabled_codes)
        date_helper = DateHelper()
        month_start = date_helper.this_month_start.date()
        month_end = date_helper.this_month_end.date()
        fx_available = dynamic_fx_available()
        coverage = None if fx_available else build_enablement_coverage(sorted_codes)

        result = []
        for code in sorted_codes:
            info = get_currency_info(code)
            is_enabled = code in enabled_codes
            has_dynamic_rate = code.lower() in dynamic_codes
            static_for_code = rates_by_base.get(code, [])
            info["enabled"] = is_enabled
            info["has_dynamic_rate"] = has_dynamic_rate
            info["static_rates"] = static_for_code
            info["active_rate_type"] = compute_active_rate_type(
                enabled=is_enabled,
                has_dynamic_rate=has_dynamic_rate,
                static_rates=static_for_code,
                month_start=month_start,
                month_end=month_end,
            )
            # Disabled currencies are always toggleable so the UI can re-enable them.
            # Enabled currencies stay False when sole-enabled or blocked by a dependency.
            info["is_disableable"] = (not is_enabled) or (not only_one_enabled and code not in non_disableable)
            # Matches POST /settings/currency/enabled/{code}/, including the active-currency check.
            info["is_enableable"] = (code in active_codes) and (
                is_enabled or fx_available or currency_conversion_ready(code, coverage=coverage)
            )
            result.append(info)

        return ListPaginator(result, request).paginated_response


class EnabledCurrencyView(APIView):
    """Enable or disable a single currency for a tenant.

    POST enables the currency; DELETE disables it.
    """

    permission_classes = [SettingsAccessPermission]

    def _validate_code_for_enable(self, code):
        code = code.upper()
        if not is_active_iso_currency(code):
            raise ValidationError({"code": f"Invalid or inactive ISO 4217 currency code: {code}"})
        return code

    def _validate_code_for_disable(self, code):
        code = code.upper()
        if is_valid_iso_currency(code) or EnabledCurrency.objects.filter(currency_code=code).exists():
            return code
        raise ValidationError({"code": f"Invalid ISO 4217 currency code: {code}"})

    @method_decorator(never_cache)
    def post(self, request, *args, **kwargs):
        code = self._validate_code_for_enable(kwargs["code"])
        if EnabledCurrency.objects.filter(currency_code=code).exists():
            LOG.info(log_json(msg="Currency enabled", currency=code))
            return Response(status=status.HTTP_200_OK)

        if not dynamic_fx_available() and not currency_conversion_ready(code):
            detail = enablement_blocked_detail(code)
            LOG.info(log_json(msg="Currency enable blocked", currency=code, detail=detail))
            return Response(
                {
                    "errors": [
                        {
                            "detail": detail,
                            "source": "currency",
                            "status": status.HTTP_400_BAD_REQUEST,
                        }
                    ]
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        EnabledCurrency.objects.create(currency_code=code)
        schema_name = request.user.customer.schema_name
        if dynamic_fx_available():
            populate_dynamic_monthly_rates(code=code)
        else:
            rematerialize_open_static_monthly_rates(code=code)
        invalidate_view_cache_for_tenant_and_all_source_types(schema_name)
        delete_value_from_cache(build_enabled_currency_codes_key(schema_name))
        LOG.info(log_json(msg="Currency enabled", currency=code))
        return Response(status=status.HTTP_200_OK)

    @method_decorator(never_cache)
    def delete(self, request, *args, **kwargs):
        code = self._validate_code_for_disable(kwargs["code"])

        if not EnabledCurrency.objects.filter(currency_code=code).exists():
            return Response(status=status.HTTP_204_NO_CONTENT)

        if EnabledCurrency.objects.count() == 1:
            raise ValidationError({"error": "At least one currency must be enabled."})

        reasons = []

        if code == KOKU_DEFAULT_CURRENCY:
            reasons.append("it is the system default currency")

        account_settings = UserSettings.objects.first()
        if account_settings and account_settings.settings.get("currency") == code:
            reasons.append("it is the account default currency")

        affected_cloud_providers = _get_cloud_providers_using_currency(code, request.user.customer)
        if affected_cloud_providers:
            reasons.append(f"it is currently used by {len(affected_cloud_providers)} cloud provider source(s)")

        affected_cost_models = list(CostModel.objects.filter(currency=code).values("uuid", "name"))
        if affected_cost_models:
            reasons.append(f"it is used by {len(affected_cost_models)} cost model(s)")

        affected_price_lists = list(PriceList.objects.filter(currency=code).values("uuid", "name"))
        if affected_price_lists:
            reasons.append(f"it is used by {len(affected_price_lists)} price list(s)")

        if reasons:
            detail = f"Cannot disable {code} because {'; '.join(reasons)}."
            LOG.info(
                log_json(
                    msg="Currency disable blocked",
                    currency=code,
                    reasons=reasons,
                    affected_cloud_providers=affected_cloud_providers,
                    affected_cost_models=affected_cost_models,
                    affected_price_lists=affected_price_lists,
                )
            )
            return Response(
                {
                    "errors": [
                        {
                            "detail": detail,
                            "source": "currency",
                            "status": status.HTTP_400_BAD_REQUEST,
                        }
                    ],
                    "affected_cloud_providers": affected_cloud_providers,
                    "affected_cost_models": affected_cost_models,
                    "affected_price_lists": affected_price_lists,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        EnabledCurrency.objects.filter(currency_code=code).delete()
        remove_monthly_rates(code=code)
        schema_name = request.user.customer.schema_name
        invalidate_view_cache_for_tenant_and_all_source_types(schema_name)
        delete_value_from_cache(build_enabled_currency_codes_key(schema_name))
        LOG.info(log_json(msg="Currency disabled", currency=code))

        return Response(status=status.HTTP_204_NO_CONTENT)
