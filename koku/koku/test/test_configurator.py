#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test Clowder Redis credential configuration."""
import os
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

import koku.settings as koku_settings
from koku.configurator import ClowderConfigurator


class RedisCredentialConfigurationTest(SimpleTestCase):
    """Redis credentials come from Clowder unless explicitly overridden by the environment."""

    def test_clowder_configurator_reads_credentials(self):
        """The Clowder in-memory DB config exposes the Redis username and password."""
        loaded_config = SimpleNamespace(
            inMemoryDb=SimpleNamespace(username="clowder-user", password="clowder-password")
        )
        with patch("koku.configurator.LoadedConfig", loaded_config, create=True):
            self.assertEqual(ClowderConfigurator.get_in_memory_db_username(), "clowder-user")
            self.assertEqual(ClowderConfigurator.get_in_memory_db_password(), "clowder-password")

    def test_redis_credentials_fall_back_to_clowder_config(self):
        """Clowder credentials are used when no Redis credential environment variable is set."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("REDIS_USERNAME", None)
            os.environ.pop("REDIS_PASSWORD", None)
            self.assertEqual(koku_settings._get_redis_credential("REDIS_USERNAME", "clowder-user"), "clowder-user")
            self.assertEqual(
                koku_settings._get_redis_credential("REDIS_PASSWORD", "clowder-password"), "clowder-password"
            )

    def test_redis_credential_environment_variable_overrides_clowder(self):
        """An explicit Redis credential environment variable retains precedence."""
        with patch.dict(os.environ, {"REDIS_PASSWORD": "environment-password"}):
            self.assertEqual(
                koku_settings._get_redis_credential("REDIS_PASSWORD", "clowder-password"), "environment-password"
            )

    def test_empty_redis_password_falls_back_to_clowder(self):
        """An empty environment value must not suppress the Clowder Redis password."""
        with patch.dict(os.environ, {"REDIS_PASSWORD": ""}):
            self.assertEqual(
                koku_settings._get_redis_credential("REDIS_PASSWORD", "clowder-password"), "clowder-password"
            )
