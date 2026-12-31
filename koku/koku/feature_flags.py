#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Create Unleash Client."""
import logging

from django.conf import settings

from .env import ENVIRONMENT

LOG = logging.getLogger(__name__)

log_level = getattr(logging, "WARNING")
if isinstance(getattr(logging, settings.UNLEASH_LOGGING_LEVEL), int):
    log_level = getattr(logging, settings.UNLEASH_LOGGING_LEVEL)
else:
    LOG.info(f"invalid UNLEASH_LOG_LEVEL: {settings.UNLEASH_LOGGING_LEVEL}. using default: `WARNING`")


def fallback_true(feature_name: str, context: dict) -> bool:
    return True


def fallback_development_true(feature_name: str, context: dict) -> bool:
    return context.get("environment", "").lower() == "development"


class MockUnleashClient:
    """Use flag fallbacks when Unleash is disabled, with optional on-prem defaults."""

    ONPREM_FLAG_DEFAULTS = {
        "cost-management.backend.currency-discovery-optimization": False,
        "cost-management.backend.ocp_gpu_cost_model": True,
        "cost-management.backend.disable-ingress-rate-limit": True,
        "cost-management.backend.override_customer_group_by_limit": False,
        "cost-management.backend.constant-currency": False,
        # No Hive rolling-deploy race on-prem; keep partition writes aligned with SaaS.
        "cost-management.backend.ocp_hive_zero_pad_partitions": True,
    }

    def __init__(self, app_name, environment, instance_id, onprem=True, **kwargs):
        """Initialize mock client with static context."""
        LOG.info("Using MockUnleashClient - Unleash is disabled")
        self.onprem = onprem
        self.unleash_instance_id = instance_id
        self.unleash_static_context = {"appName": app_name, "environment": environment}

    def initialize_client(self):
        """No-op initialization."""
        pass

    def is_enabled(self, feature_name: str, context: dict = None, fallback_function=None, **kwargs):
        """Return fallback value for feature flags."""
        # ONPREM IQE test setting for constant-currency feature flag
        # Set to True to enable constant-currency in ONPREM IQE test runs
        # Set to False to disable (current setting)
        if self.onprem and settings.IQE_TEST_RUN and feature_name == "cost-management.backend.constant-currency":
            return True

        if self.onprem and feature_name in self.ONPREM_FLAG_DEFAULTS:
            return self.ONPREM_FLAG_DEFAULTS[feature_name]

        merged_context = self.unleash_static_context.copy()
        merged_context.update(context or {})

        if fallback_function:
            return fallback_function(feature_name, merged_context)
        return False

    def get_variant(self, feature_name: str, context: dict = None):
        """Return the variant of a flag that has no value."""
        return {"name": "disabled", "enabled": False, "feature_enabled": False}

    def destroy(self):
        """No-op destroy."""
        pass


# Create the appropriate client based on settings
if settings.ONPREM or not settings.UNLEASH_URL:
    LOG.info("Unleash is disabled by on-prem mode or absent provider configuration")
    UNLEASH_CLIENT = MockUnleashClient(
        app_name="Cost Management",
        environment=ENVIRONMENT.get_value("KOKU_SENTRY_ENVIRONMENT", default="development"),
        instance_id=ENVIRONMENT.get_value("APP_POD_NAME", default="unleash-client-python"),
        onprem=settings.ONPREM,
    )
else:
    LOG.info("Unleash is enabled - connecting to Unleash server")
    from UnleashClient import UnleashClient

    headers = {}
    if settings.UNLEASH_TOKEN:
        headers["Authorization"] = settings.UNLEASH_TOKEN

    UNLEASH_CLIENT = UnleashClient(
        url=settings.UNLEASH_URL,
        app_name="Cost Management",
        environment=ENVIRONMENT.get_value("KOKU_SENTRY_ENVIRONMENT", default="development"),
        instance_id=ENVIRONMENT.get_value("APP_POD_NAME", default="unleash-client-python"),
        custom_headers=headers,
        cache_directory=settings.UNLEASH_CACHE_DIR,
        verbose_log_level=log_level,
    )
