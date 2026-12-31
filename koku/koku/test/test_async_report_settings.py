#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test the limits of async report jobs and their database connection."""
from unittest import TestCase
from unittest.mock import Mock
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured

from koku import database
from koku.async_report_settings import load_async_report_settings
from koku.async_report_settings import parse_submit_rate
from koku.async_report_settings import read_tag_query_rate
from koku.configurator import ClowderConfigurator
from koku.configurator import EnvConfigurator


def load(**variables):
    env = Mock()
    env.get_value.side_effect = lambda name, default=None: variables.get(name, default)
    return load_async_report_settings(env)


class AsyncReportSettingsTest(TestCase):
    """Test reading limits."""

    def test_defaults(self):
        values = load()
        self.assertEqual(values["ASYNC_REPORT_MAX_RUN_SECONDS"], 300)
        self.assertEqual(values["ASYNC_REPORT_MAX_QUEUE_SECONDS"], 900)
        self.assertEqual(values["ASYNC_REPORT_SUBMIT_RATE"], "6/m")

    def test_queue_time_follows_run_time_unless_set(self):
        variables = {"ASYNC_REPORT_MAX_RUN_SECONDS": "600", "ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER": "4"}
        self.assertEqual(load(**variables)["ASYNC_REPORT_MAX_QUEUE_SECONDS"], 3000)
        self.assertEqual(load(**variables, ASYNC_REPORT_MAX_QUEUE_SECONDS="")["ASYNC_REPORT_MAX_QUEUE_SECONDS"], 3000)
        self.assertEqual(load(**variables, ASYNC_REPORT_MAX_QUEUE_SECONDS="60")["ASYNC_REPORT_MAX_QUEUE_SECONDS"], 60)

    def test_queue_limits_may_be_zero(self):
        self.assertEqual(load(ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER="0")["ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER"], 0)

    def test_invalid_values(self):
        cases = (
            {"ASYNC_REPORT_MAX_RUN_SECONDS": "0"},
            {"ASYNC_REPORT_MAX_RUN_SECONDS": "five"},
            {"ASYNC_REPORT_MAX_QUEUED_TOTAL": "-1"},
            {"ASYNC_REPORT_SUBMIT_RATE": "6"},
            {"ASYNC_REPORT_SUBMIT_RATE": "0/m"},
            {"ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER": "4"},
        )
        for variables in cases:
            with self.subTest(variables=variables), self.assertRaisesRegex(ImproperlyConfigured, "ASYNC_REPORT_"):
                load(**variables)

    def test_submit_rate(self):
        self.assertEqual(parse_submit_rate("6/m"), (6, 60))
        self.assertEqual(parse_submit_rate("100/h"), (100, 3600))

    def test_tag_query_rate(self):
        for value, expected in ((None, "1/12h"), ("", "1/12h"), ("5/1h", "5/1h"), ("1/43200S", "1/43200s")):
            with self.subTest(value=value):
                env = Mock(get_value=Mock(return_value=value))
                self.assertEqual(read_tag_query_rate(env, "TAG_QUERY_THROTTLE_RATE", "1/12h"), expected)
        for value in ("1", "0/1h", "1/h", "1/0h", "1/12w"):
            with self.subTest(value=value), self.assertRaises(ImproperlyConfigured):
                read_tag_query_rate(Mock(get_value=Mock(return_value=value)), "TAG_QUERY_THROTTLE_RATE", "1/12h")


class PrimaryConnectionTest(TestCase):
    """Test the connection to the primary next to a read replica."""

    def test_only_one_connection_without_a_replica(self):
        self.assertIsNone(EnvConfigurator.get_primary_database())
        with patch.object(ClowderConfigurator, "_use_read_replica", return_value=False):
            self.assertIsNone(ClowderConfigurator.get_primary_database())
        self.assertEqual(list(database.databases()), ["default"])

    def test_primary_connection_with_a_replica(self):
        clowder = Mock()
        clowder.database.configure_mock(name="koku", username="rw", password="pw", hostname="primary", port=5432)
        with (
            patch.object(ClowderConfigurator, "_use_read_replica", return_value=True),
            patch("koku.configurator.LoadedConfig", clowder, create=True),
        ):
            primary = ClowderConfigurator.get_primary_database()
        with patch.object(database.CONFIGURATOR, "get_primary_database", return_value=primary):
            databases = database.databases()
        self.assertEqual(databases["primary"]["HOST"], "primary")
        self.assertEqual(databases["primary"]["USER"], "rw")
        self.assertNotEqual(databases["default"]["HOST"], "primary")
        self.assertEqual(databases["primary"]["OPTIONS"], databases["default"]["OPTIONS"])
