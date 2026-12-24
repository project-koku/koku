#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Tests for MockUnleashClient ONPREM flag defaults."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings

from koku.configurator import ClowderConfigurator
from koku.feature_flags import fallback_development_true
from koku.feature_flags import MockUnleashClient


class MockUnleashClientTest(TestCase):
    """Test MockUnleashClient behavior."""

    def setUp(self):
        self.client = MockUnleashClient(
            app_name="Cost Management",
            environment="development",
            instance_id="test-instance",
        )

    def test_onprem_gpu_flag_returns_true(self):
        """Override map returns True for ocp_gpu_cost_model regardless of fallback."""
        result = self.client.is_enabled("cost-management.backend.ocp_gpu_cost_model")
        self.assertTrue(result)

    def test_onprem_ingress_rate_limit_flag_returns_true(self):
        """Override map returns True for disable-ingress-rate-limit."""
        result = self.client.is_enabled("cost-management.backend.disable-ingress-rate-limit")
        self.assertTrue(result)

    def test_onprem_constant_currency_returns_true(self):
        """Static exchange rates (constant-currency) are always enabled on-prem."""
        result = self.client.is_enabled("cost-management.backend.constant-currency")
        self.assertTrue(result)

    @override_settings(IQE_TEST_RUN=True)
    def test_onprem_constant_currency_ignores_iqe_test_run(self):
        """IQE_TEST_RUN no longer gates constant-currency; on-prem stays enabled."""
        result = self.client.is_enabled("cost-management.backend.constant-currency")
        self.assertTrue(result)

    def test_override_takes_precedence_over_fallback(self):
        """Override map is checked before the fallback function."""

        def always_false(name, ctx):
            return False

        result = self.client.is_enabled(
            "cost-management.backend.ocp_gpu_cost_model",
            fallback_function=always_false,
        )
        self.assertTrue(result)

    def test_unlisted_flag_with_fallback_uses_fallback(self):
        """Flags not in the override map still delegate to fallback_function."""
        result = self.client.is_enabled(
            "cost-management.backend.some-other-flag",
            fallback_function=fallback_development_true,
        )
        self.assertTrue(result)

    def test_unlisted_flag_without_fallback_returns_false(self):
        """Flags not in the override map and with no fallback return False."""
        result = self.client.is_enabled("cost-management.backend.some-other-flag")
        self.assertFalse(result)

    def test_unlisted_flag_non_development_fallback_returns_false(self):
        """fallback_development_true returns False when environment is not development."""
        client = MockUnleashClient(
            app_name="Cost Management",
            environment="production",
            instance_id="test-instance",
        )
        result = client.is_enabled(
            "cost-management.backend.some-other-flag",
            fallback_function=fallback_development_true,
        )
        self.assertFalse(result)

    def test_context_merging_preserved_for_unlisted_flags(self):
        """Runtime context is merged with static context for unlisted flags."""
        captured = {}

        def capture_fallback(name, ctx):
            captured.update(ctx)
            return True

        self.client.is_enabled(
            "cost-management.backend.some-other-flag",
            context={"schema": "org1234567"},
            fallback_function=capture_fallback,
        )
        self.assertEqual(captured["appName"], "Cost Management")
        self.assertEqual(captured["environment"], "development")
        self.assertEqual(captured["schema"], "org1234567")

    def test_initialize_client_is_noop(self):
        """initialize_client does not raise."""
        self.client.initialize_client()

    def test_destroy_is_noop(self):
        """destroy does not raise."""
        self.client.destroy()


class DisabledFeatureFlagsTest(TestCase):
    """Handle Clowder environments without a feature flag provider."""

    def test_clowder_without_feature_flags(self):
        with patch("koku.configurator.LoadedConfig", SimpleNamespace(featureFlags=None), create=True):
            self.assertIsNone(ClowderConfigurator.get_feature_flag_host())
            self.assertIsNone(ClowderConfigurator.get_feature_flag_port())
            self.assertIsNone(ClowderConfigurator.get_feature_flag_token())

    def test_clowder_with_feature_flags(self):
        feature_flags = SimpleNamespace(hostname="flags.example.test", port=443, clientAccessToken="test-token")
        with patch("koku.configurator.LoadedConfig", SimpleNamespace(featureFlags=feature_flags), create=True):
            self.assertEqual(ClowderConfigurator.get_feature_flag_host(), "flags.example.test")
            self.assertEqual(ClowderConfigurator.get_feature_flag_port(), 443)
            self.assertEqual(ClowderConfigurator.get_feature_flag_token(), "test-token")

    @override_settings(IQE_TEST_RUN=True)
    def test_saas_uses_fallbacks_without_onprem_overrides(self):
        client = MockUnleashClient(
            app_name="Cost Management", environment="production", instance_id="test-instance", onprem=False
        )
        for flag in ("cost-management.backend.ocp_gpu_cost_model", "cost-management.backend.constant-currency"):
            with self.subTest(flag=flag):
                self.assertFalse(client.is_enabled(flag))
                self.assertTrue(client.is_enabled(flag, fallback_function=lambda name, context: True))

    def test_disabled_provider_settings_and_client(self):
        """Real settings and the client factory load with an absent provider."""
        self._run_settings_check(
            """
            import importlib
            import os
            from types import SimpleNamespace
            from unittest.mock import patch

            from koku import configurator
            from koku import settings as application_settings

            os.environ["ONPREM"] = "False"
            with (
                patch.object(configurator, "LoadedConfig", SimpleNamespace(featureFlags=None), create=True),
                patch.multiple(
                    application_settings.CONFIGURATOR,
                    get_feature_flag_host=configurator.ClowderConfigurator.get_feature_flag_host,
                    get_feature_flag_port=configurator.ClowderConfigurator.get_feature_flag_port,
                    get_feature_flag_token=configurator.ClowderConfigurator.get_feature_flag_token,
                ),
            ):
                importlib.reload(application_settings)

            from django.test import override_settings
            import koku.feature_flags as feature_flags
            from koku.celery import _initialize_unleash_for_celery_worker

            assert application_settings.ONPREM is False
            assert application_settings.UNLEASH_URL is None
            with override_settings(ONPREM=False, UNLEASH_URL=application_settings.UNLEASH_URL):
                importlib.reload(feature_flags)
                client = feature_flags.UNLEASH_CLIENT
                assert isinstance(client, feature_flags.MockUnleashClient)
                assert client.onprem is False
                assert client.is_enabled("cost-management.backend.ocp_gpu_cost_model") is False
                _initialize_unleash_for_celery_worker()
            """
        )

    def test_configured_provider_keeps_real_client(self):
        """Configured SaaS environments retain their Unleash client and credentials."""
        self._run_settings_check(
            """
            import importlib
            import os
            import sys
            from types import SimpleNamespace
            from unittest.mock import Mock, patch

            from koku import settings as application_settings

            os.environ["ONPREM"] = "False"
            with patch.multiple(
                application_settings.CONFIGURATOR,
                get_feature_flag_host=lambda: "flags.example.test",
                get_feature_flag_port=lambda: 443,
                get_feature_flag_token=lambda: "test-token",
            ):
                importlib.reload(application_settings)

            from django.test import override_settings
            import koku.feature_flags as feature_flags

            real_client = Mock()
            with (
                patch.dict(sys.modules, {"UnleashClient": SimpleNamespace(UnleashClient=real_client)}),
                override_settings(
                    ONPREM=False,
                    UNLEASH_URL=application_settings.UNLEASH_URL,
                    UNLEASH_TOKEN=application_settings.UNLEASH_TOKEN,
                ),
            ):
                importlib.reload(feature_flags)

            assert feature_flags.UNLEASH_CLIENT is real_client.return_value
            assert real_client.call_args.kwargs["url"] == "https://flags.example.test:443/api"
            assert real_client.call_args.kwargs["custom_headers"] == {"Authorization": "test-token"}
            """
        )

    def _run_settings_check(self, script):
        environment = os.environ | {
            "ONPREM": "True",
            "CLOWDER_ENABLED": "False",
            "DJANGO_SETTINGS_MODULE": "koku.settings",
        }
        result = subprocess.run(
            [sys.executable, "-c", textwrap.dedent(script)],
            cwd=Path(__file__).resolve().parents[1],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
