#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.db.models import Case
from django.db.models import Q
from django.test import override_settings
from django_tenants.utils import schema_context

from api.currency.exceptions import ExchangeRateNotFound
from api.currency.models import ExchangeRateDictionary
from api.currency.utils import build_exchange_dictionary
from api.currency.utils import build_exchange_rate_case
from api.currency.utils import conversion_coverage
from api.currency.utils import currency_conversion_ready
from api.currency.utils import dynamic_fx_available
from api.currency.utils import enablement_blocked_detail
from api.currency.utils import ensure_exchange_rate_dictionary
from api.currency.utils import exchange_dictionary
from api.currency.utils import get_monthly_exchange_rate
from api.currency.utils import required_targets_for_enablement
from api.currency.utils import restrict_enabled_currencies_for_onprem_offline
from api.iam.test.iam_test_case import IamTestCase
from cost_models.models import EnabledCurrency
from cost_models.models import MonthlyExchangeRate
from cost_models.models import StaticExchangeRate
from koku.cache import build_enabled_currency_codes_key
from koku.cache import delete_value_from_cache


class CurrencyUtilsTest(IamTestCase):
    """Tests for the currency utils."""

    def setUp(self):
        ExchangeRateDictionary.objects.all().delete()

    def test_build_exchange_dictionary(self):
        """Test that a list GET call returns the supported currencies."""
        expected = {
            "USD": {"USD": Decimal(1.0), "AUD": Decimal(2.0), "CAD": Decimal(1.25)},
            "AUD": {"USD": Decimal(0.5), "AUD": Decimal(1.0), "CAD": Decimal(0.625)},
            "CAD": {"USD": Decimal(0.8), "AUD": Decimal(1.6), "CAD": Decimal(1.0)},
        }

        output = build_exchange_dictionary({"USD": 1, "AUD": 2, "CAD": 1.25})
        self.assertEqual(output, expected)

    def test_exchange_dictionary(self):
        """Test that the exchange rate dict is sent to the DB."""
        exchange_dictionary({"USD": 1, "AUD": 2, "CAD": 1.25})
        exchanged_data = ExchangeRateDictionary.objects.all().first().currency_exchange_dictionary
        self.assertIsNotNone(exchanged_data)

    def test_ensure_exchange_rate_dictionary_noop_when_populated(self):
        """Existing ERD content skips the remote fetch."""
        ExchangeRateDictionary.objects.create(currency_exchange_dictionary={"USD": {"EUR": Decimal("0.9")}})
        with patch("masu.celery.tasks._fetch_and_store_exchange_rates") as mock_fetch:
            self.assertTrue(ensure_exchange_rate_dictionary())
            mock_fetch.assert_not_called()

    @override_settings(CURRENCY_URL="")
    def test_ensure_exchange_rate_dictionary_false_without_url(self):
        """Empty ERD with no CURRENCY_URL cannot be filled."""
        with patch("masu.celery.tasks._fetch_and_store_exchange_rates") as mock_fetch:
            self.assertFalse(ensure_exchange_rate_dictionary())
            mock_fetch.assert_not_called()

    @override_settings(CURRENCY_URL="https://exchange-rates.example/v6/latest/USD")
    def test_ensure_exchange_rate_dictionary_fetches_when_empty(self):
        """Empty ERD triggers a fetch when CURRENCY_URL is configured."""

        def _store(_url):
            exchange_dictionary({"USD": 1, "EUR": 0.87})
            return {"USD": 1, "EUR": 0.87}

        with patch("masu.celery.tasks._fetch_and_store_exchange_rates", side_effect=_store) as mock_fetch:
            self.assertTrue(ensure_exchange_rate_dictionary())
            mock_fetch.assert_called_once_with("https://exchange-rates.example/v6/latest/USD")
        self.assertTrue(ExchangeRateDictionary.objects.first().currency_exchange_dictionary)

    def test_build_exchange_rate_case_limits_to_provided_bases(self):
        """When clauses are limited to provided bases that exist in ERD."""
        exchange_rates = {
            "USD": {"USD": Decimal("1"), "EUR": Decimal("0.9"), "JPY": Decimal("110")},
            "EUR": {"USD": Decimal("1.1"), "EUR": Decimal("1"), "JPY": Decimal("120")},
            "JPY": {"USD": Decimal("0.009"), "EUR": Decimal("0.008"), "JPY": Decimal("1")},
            "GBP": {"USD": Decimal("1.3"), "EUR": Decimal("1.2"), "JPY": Decimal("140")},
        }
        case = build_exchange_rate_case("raw_currency", "EUR", exchange_rates, base_currencies={"USD", "EUR", "CHF"})
        self.assertIsInstance(case, Case)
        # CHF is enabled-style but absent from ERD; only USD and EUR produce Whens.
        self.assertEqual(len(case.cases), 2)

    def test_build_exchange_rate_case_uses_enabled_currencies_by_default(self):
        """Omitting base_currencies uses the tenant's enabled currency codes."""
        exchange_rates = {
            "USD": {"USD": Decimal("1"), "EUR": Decimal("0.9")},
            "EUR": {"USD": Decimal("1.1"), "EUR": Decimal("1")},
            "JPY": {"USD": Decimal("0.009"), "EUR": Decimal("0.008")},
        }
        with schema_context(self.schema_name):
            EnabledCurrency.objects.all().delete()
            EnabledCurrency.objects.create(currency_code="USD")
            EnabledCurrency.objects.create(currency_code="EUR")
            delete_value_from_cache(build_enabled_currency_codes_key(self.schema_name))

            case = build_exchange_rate_case("raw_currency", "EUR", exchange_rates)
            self.assertEqual(len(case.cases), 2)

    @patch("api.currency.utils.get_enabled_currency_codes", return_value={"USD"})
    def test_build_exchange_rate_case_skips_bases_missing_from_erd(self, _):
        """Enabled codes with no ERD entry do not create When clauses."""
        exchange_rates = {"EUR": {"USD": Decimal("1.1"), "EUR": Decimal("1")}}
        case = build_exchange_rate_case("raw_currency", "USD", exchange_rates)
        self.assertEqual(len(case.cases), 0)

    def test_get_monthly_exchange_rate_returns_one_for_same_currency(self):
        """Same base and target currency returns 1 without a DB lookup."""
        self.assertEqual(get_monthly_exchange_rate("USD", "USD", date(2026, 3, 1)), Decimal("1"))

    def test_get_monthly_exchange_rate_returns_rate(self):
        """Returns the MER row for the requested month."""
        with schema_context(self.schema_name):
            MonthlyExchangeRate.objects.create(
                effective_date=date(2026, 3, 1),
                base_currency="USD",
                target_currency="EUR",
                exchange_rate=Decimal("1.50"),
                rate_type="static",
            )
            rate = get_monthly_exchange_rate("USD", "EUR", date(2026, 3, 15))
        self.assertEqual(rate, Decimal("1.50"))

    def test_get_monthly_exchange_rate_raises_when_missing(self):
        """Raises ExchangeRateNotFound when no MER row exists."""
        with schema_context(self.schema_name), self.assertRaises(ExchangeRateNotFound):
            get_monthly_exchange_rate("USD", "EUR", date(2026, 3, 1))

    @override_settings(CURRENCY_URL="")
    def test_dynamic_fx_available_false_without_url(self):
        """Dynamic FX requires a non-empty CURRENCY_URL."""
        self.assertFalse(dynamic_fx_available())

    @override_settings(CURRENCY_URL="https://exchange-rates.example/v6/latest/USD")
    def test_dynamic_fx_available_true_with_url(self):
        self.assertTrue(dynamic_fx_available())

    def test_restrict_enabled_currencies_for_onprem_offline(self):
        """Keeps USD and account display currency; removes other enabled codes."""
        from reporting.user_settings.models import UserSettings

        with schema_context(self.schema_name):
            EnabledCurrency.objects.all().delete()
            for code in ("USD", "EUR", "NOK"):
                EnabledCurrency.objects.create(currency_code=code)
            UserSettings.objects.all().delete()
            UserSettings.objects.create(settings={"currency": "NOK"})
            delete_value_from_cache(build_enabled_currency_codes_key(self.schema_name))

            removed = restrict_enabled_currencies_for_onprem_offline(self.schema_name)
            self.assertEqual(set(removed), {"EUR"})
            enabled = set(EnabledCurrency.objects.values_list("currency_code", flat=True))
            self.assertEqual(enabled, {"USD", "NOK"})

    @override_settings(CURRENCY_URL="")
    def test_currency_conversion_ready_false_without_static_rates(self):
        with schema_context(self.schema_name):
            EnabledCurrency.objects.all().delete()
            EnabledCurrency.objects.create(currency_code="USD")
            MonthlyExchangeRate.objects.filter(Q(base_currency="EUR") | Q(target_currency="EUR")).delete()
            self.assertFalse(currency_conversion_ready("EUR"))

    @override_settings(CURRENCY_URL="")
    def test_conversion_coverage_uses_static_rate_window(self):
        from api.utils import materialized_view_month_start
        from api.utils import to_date

        month = date(2026, 3, 1)
        with schema_context(self.schema_name):
            StaticExchangeRate.objects.create(
                base_currency="NOK",
                target_currency="USD",
                exchange_rate=Decimal("0.10"),
                start_date=month,
                end_date=date(2026, 3, 31),
            )
            retention = to_date(materialized_view_month_start(schema_name=self.schema_name))
            self.assertTrue(conversion_coverage("NOK", "USD", month, month))
            if retention < month:
                self.assertFalse(conversion_coverage("NOK", "USD", retention, month))

    @override_settings(CURRENCY_URL="")
    def test_currency_conversion_ready_checks_all_targets_bidirectionally(self):
        """Success path visits forward and reverse coverage for every required target."""
        from reporting.user_settings.models import UserSettings

        with schema_context(self.schema_name):
            UserSettings.objects.all().delete()
            UserSettings.objects.create(settings={"currency": "GBP"})

            self.assertEqual(required_targets_for_enablement(), {"USD", "GBP"})
            with patch("api.currency.utils.conversion_coverage", return_value=True) as mock_coverage:
                self.assertTrue(currency_conversion_ready("EUR"))
            self.assertEqual(mock_coverage.call_count, 4)
            called_pairs = {(call.args[0], call.args[1]) for call in mock_coverage.call_args_list}
            self.assertEqual(
                called_pairs,
                {("EUR", "USD"), ("USD", "EUR"), ("EUR", "GBP"), ("GBP", "EUR")},
            )
            detail = enablement_blocked_detail("EUR")
            self.assertIn("GBP", detail)
            self.assertIn("from EUR to GBP and USD", detail)
            self.assertIn("from GBP and USD to EUR", detail)

    @override_settings(CURRENCY_URL="")
    def test_currency_conversion_ready_fails_when_display_currency_uncovered(self):
        """USD coverage alone is not enough when the account display currency differs."""
        from reporting.user_settings.models import UserSettings

        def coverage(base, target, *_args):
            return {base, target} == {"EUR", "USD"}

        with schema_context(self.schema_name):
            UserSettings.objects.all().delete()
            UserSettings.objects.create(settings={"currency": "GBP"})

            with patch("api.currency.utils.conversion_coverage", side_effect=coverage) as mock_coverage:
                self.assertFalse(currency_conversion_ready("EUR"))
            called_pairs = {(call.args[0], call.args[1]) for call in mock_coverage.call_args_list}
            self.assertTrue(called_pairs & {("EUR", "GBP"), ("GBP", "EUR")})
            self.assertTrue(called_pairs <= {("EUR", "USD"), ("USD", "EUR"), ("EUR", "GBP"), ("GBP", "EUR")})

    @override_settings(CURRENCY_URL="")
    def test_currency_conversion_ready_short_circuits_on_first_reverse_gap(self):
        """Bidirectional checks stop after the first failing reverse coverage call."""
        from reporting.user_settings.models import UserSettings

        with schema_context(self.schema_name):
            UserSettings.objects.all().delete()
            UserSettings.objects.create(settings={"currency": "GBP"})

            with patch("api.currency.utils.conversion_coverage", side_effect=[True, False]) as mock_coverage:
                self.assertFalse(currency_conversion_ready("EUR"))
            self.assertEqual(mock_coverage.call_count, 2)
            first_forward = mock_coverage.call_args_list[0].args
            first_reverse = mock_coverage.call_args_list[1].args
            self.assertEqual(first_forward[0], "EUR")
            self.assertIn(first_forward[1], {"USD", "GBP"})
            self.assertEqual(first_reverse[0], first_forward[1])
            self.assertEqual(first_reverse[1], "EUR")

    @override_settings(CURRENCY_URL="")
    def test_currency_conversion_ready_requires_reverse_coverage(self):
        """Forward-only static coverage is not enough to enable offline."""
        import calendar

        from dateutil.relativedelta import relativedelta

        from api.utils import DateHelper
        from api.utils import materialized_view_month_start
        from api.utils import to_date

        date_helper = DateHelper()
        retention_start = to_date(materialized_view_month_start(schema_name=self.schema_name))
        horizon_end = date_helper.this_month_start.date() + relativedelta(months=1)
        coverage_end = horizon_end.replace(day=calendar.monthrange(horizon_end.year, horizon_end.month)[1])

        with schema_context(self.schema_name):
            EnabledCurrency.objects.all().delete()
            EnabledCurrency.objects.create(currency_code="USD")
            MonthlyExchangeRate.objects.filter(Q(base_currency="AED") | Q(target_currency="AED")).delete()
            StaticExchangeRate.objects.filter(Q(base_currency="AED") | Q(target_currency="AED")).delete()

            StaticExchangeRate.objects.create(
                base_currency="AED",
                target_currency="USD",
                exchange_rate=Decimal("0.27"),
                start_date=retention_start,
                end_date=coverage_end,
            )
            self.assertFalse(currency_conversion_ready("AED"))

            StaticExchangeRate.objects.create(
                base_currency="USD",
                target_currency="AED",
                exchange_rate=Decimal("3.67"),
                start_date=retention_start,
                end_date=coverage_end,
            )
            self.assertTrue(currency_conversion_ready("AED"))
