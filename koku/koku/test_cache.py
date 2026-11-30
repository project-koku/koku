#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test view caching functions."""
import random
from unittest.mock import patch

from django.core.cache import caches
from django.test.utils import override_settings

from api.iam.test.iam_test_case import IamTestCase
from api.provider.models import Provider
from koku.cache import AWS_CACHE_PREFIX
from koku.cache import AZURE_CACHE_PREFIX
from koku.cache import build_cache_generation_key
from koku.cache import build_enabled_currency_codes_key
from koku.cache import build_ocp_on_cloud_matched_tags_key
from koku.cache import bump_cache_generation
from koku.cache import CacheEnum
from koku.cache import delete_cached_ocp_on_cloud_matched_tags
from koku.cache import delete_value_from_cache
from koku.cache import get_cache_generation
from koku.cache import get_cached_infra_map
from koku.cache import get_cached_ocp_on_cloud_matched_tags
from koku.cache import get_cached_tag_rate_map
from koku.cache import get_value_from_cache
from koku.cache import invalidate_cache_for_tenant_and_cache_key
from koku.cache import invalidate_ocp_on_cloud_matched_tags
from koku.cache import invalidate_sources_cache
from koku.cache import invalidate_view_cache_for_tenant_and_all_source_types
from koku.cache import invalidate_view_cache_for_tenant_and_source_type
from koku.cache import invalidate_view_cache_for_tenant_and_source_types
from koku.cache import is_key_in_cache
from koku.cache import KokuCacheError
from koku.cache import OCP_ON_CLOUD_MATCHED_TAGS_PREFIX
from koku.cache import OPENSHIFT_ALL_CACHE_PREFIX
from koku.cache import OPENSHIFT_AWS_CACHE_PREFIX
from koku.cache import OPENSHIFT_AZURE_CACHE_PREFIX
from koku.cache import OPENSHIFT_CACHE_PREFIX
from koku.cache import set_cached_infra_map
from koku.cache import set_cached_ocp_on_cloud_matched_tags
from koku.cache import set_cached_tag_rate_map
from koku.cache import set_value_in_cache
from koku.cache import SOURCES_CACHE_PREFIX

CACHE_PREFIXES = (
    AWS_CACHE_PREFIX,
    AZURE_CACHE_PREFIX,
    OPENSHIFT_CACHE_PREFIX,
    OPENSHIFT_AWS_CACHE_PREFIX,
    OPENSHIFT_AZURE_CACHE_PREFIX,
    OPENSHIFT_ALL_CACHE_PREFIX,
)


@override_settings(
    CACHES={
        CacheEnum.default: {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "unique-snowflake-default",
            "KEY_FUNCTION": "django_tenants.cache.make_key",
            "REVERSE_KEY_FUNCTION": "django_tenants.cache.reverse_key",
        },
        CacheEnum.api: {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "unique-snowflake-api",
            "KEY_FUNCTION": "django_tenants.cache.make_key",
            "REVERSE_KEY_FUNCTION": "django_tenants.cache.reverse_key",
        },
    }
)
class KokuCacheTest(IamTestCase):
    """Test the cache functionality."""

    def setUp(self):
        """Set up cache tests."""
        super().setUp()

        self.cache = caches[CacheEnum.api]
        self.cache_key_prefix = random.choice(CACHE_PREFIXES)

    def tearDown(self):
        """Tear down the test."""
        super().tearDown()
        self.cache.clear()

    def test_invalidate_cache_for_tenant_and_cache_key(self):
        """Test that specific cache data is deleted."""
        key_to_clear = f"{self.schema_name}:{self.cache_key_prefix}"
        remaining_key = f"keeper:{self.cache_key_prefix}"
        cache_data = {key_to_clear: "value", remaining_key: "value"}
        self.cache.set_many(cache_data)

        self.assertIsNotNone(self.cache.get(key_to_clear))
        self.assertIsNotNone(self.cache.get(remaining_key))

        invalidate_cache_for_tenant_and_cache_key(self.schema_name, self.cache_key_prefix)

        self.assertIsNone(self.cache.get(key_to_clear))
        self.assertIsNotNone(self.cache.get(remaining_key))

    @override_settings(
        CACHES={
            CacheEnum.default: {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "unique-snowflake-default",
                "KEY_FUNCTION": "django_tenants.cache.make_key",
                "REVERSE_KEY_FUNCTION": "django_tenants.cache.reverse_key",
            },
            "non-default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "unique-snowflake-non-default",
                "KEY_FUNCTION": "django_tenants.cache.make_key",
                "REVERSE_KEY_FUNCTION": "django_tenants.cache.reverse_key",
            },
        }
    )
    def test_invalidate_cache_for_tenant_and_cache_key_non_default(self):
        """Test that specific cache data is deleted."""
        cache = caches["non-default"]
        key_to_clear = f"{self.schema_name}:{self.cache_key_prefix}"
        remaining_key = f"keeper:{self.cache_key_prefix}"
        cache_data = {key_to_clear: "value", remaining_key: "value"}
        cache.set_many(cache_data)

        self.assertIsNotNone(cache.get(key_to_clear))
        self.assertIsNotNone(cache.get(remaining_key))

        invalidate_cache_for_tenant_and_cache_key(self.schema_name, self.cache_key_prefix, cache_name="non-default")

        self.assertIsNone(cache.get(key_to_clear))
        self.assertIsNotNone(cache.get(remaining_key))

    @override_settings(CACHES={CacheEnum.api: {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}})
    def test_invalidate_cache_for_tenant_and_cache_key_dummy_cache(self):
        """Test that using DummyCache logs correctly."""
        with self.assertLogs(logger="koku.cache", level="INFO"):
            invalidate_cache_for_tenant_and_cache_key(self.schema_name, self.cache_key_prefix)

    @override_settings(
        CACHES={
            CacheEnum.api: {
                "BACKEND": "django.core.cache.backends.db.DatabaseCache",
                "LOCATION": "worker_cache_table",
            }
        }
    )
    def test_invalidate_cache_for_tenant_and_cache_key_unsupported_backend(self):
        """Test that an unsupported cache backend raises an error."""
        with self.assertRaises(KokuCacheError):
            invalidate_cache_for_tenant_and_cache_key(self.schema_name, self.cache_key_prefix)

    def test_invalidate_view_cache_for_tenant_and_source_type(self):
        """Test that all views for a source type and tenant are invalidated."""
        aws_cache_key_prefixes = (AWS_CACHE_PREFIX, OPENSHIFT_AWS_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX)
        aws_cache_data = {}
        for prefix in aws_cache_key_prefixes:
            aws_cache_data.update({f"{self.schema_name}:{prefix}": "value"})
        self.cache.set_many(aws_cache_data)

        invalidate_view_cache_for_tenant_and_source_type(self.schema_name, "AWS")

        for key in aws_cache_data:
            self.assertIsNone(self.cache.get(key))

        openshift_cache_key_prefixes = (
            OPENSHIFT_CACHE_PREFIX,
            OPENSHIFT_AWS_CACHE_PREFIX,
            OPENSHIFT_AZURE_CACHE_PREFIX,
            OPENSHIFT_ALL_CACHE_PREFIX,
        )

        openshift_cache_data = {}
        for prefix in openshift_cache_key_prefixes:
            openshift_cache_data.update({f"{self.schema_name}:{prefix}": "value"})
        self.cache.set_many(openshift_cache_data)

        invalidate_view_cache_for_tenant_and_source_type(self.schema_name, "OCP")

        for key in openshift_cache_data:
            self.assertIsNone(self.cache.get(key))

        azure_cache_key_prefixes = (AZURE_CACHE_PREFIX, OPENSHIFT_AZURE_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX)

        azure_cache_data = {}
        for prefix in azure_cache_key_prefixes:
            azure_cache_data.update({f"{self.schema_name}:{prefix}": "value"})
        self.cache.set_many(azure_cache_data)

        invalidate_view_cache_for_tenant_and_source_type(self.schema_name, "Azure")

        for key in azure_cache_data:
            self.assertIsNone(self.cache.get(key))

    def test_invalidate_view_cache_for_tenant_and_source_types(self):
        """Test that all views for a all source types and tenant are invalidated."""
        sources = {
            "openshift": {
                "source_type": Provider.PROVIDER_OCP,
                "cache_keys": (
                    OPENSHIFT_CACHE_PREFIX,
                    OPENSHIFT_AWS_CACHE_PREFIX,
                    OPENSHIFT_AZURE_CACHE_PREFIX,
                    OPENSHIFT_ALL_CACHE_PREFIX,
                ),
                "cache_data": {},
            },
            "aws": {
                "source_type": Provider.PROVIDER_AWS,
                "cache_keys": (AWS_CACHE_PREFIX, OPENSHIFT_AWS_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX),
                "cache_data": {},
            },
        }

        # initialize data
        for source in sources:
            cache_keys = sources[source]["cache_keys"]
            cache_data = sources[source]["cache_data"]

            for prefix in cache_keys:
                cache_data.update({f"{self.schema_name}:{prefix}": "value"})
            self.cache.set_many(cache_data)

        # clear data based on given sources
        source_types = []
        for source in sources:
            source_types.append(sources[source]["source_type"])

        invalidate_view_cache_for_tenant_and_source_types(self.schema_name, source_types)

        # test to make sure data is cleared
        for source in sources:
            cache_data = sources[source]["cache_data"]

            for key in cache_data:
                self.assertIsNone(self.cache.get(key))

        # test for log warning on invalid source type
        with self.assertLogs() as captured:
            result = "unable to invalidate cache, not a valid source type"
            source_types = ["bogus"]
            invalidate_view_cache_for_tenant_and_source_types(self.schema_name, source_types)
            self.assertEqual(len(captured.records), 1)
            self.assertIn(result, captured.records[0].getMessage())

    def test_invalidate_view_cache_for_tenant_and_all_source_type(self):
        """Test that all views for a all source types and tenant are invalidated."""
        sources = {
            "openshift": {
                "source_type": Provider.PROVIDER_OCP,
                "cache_keys": (
                    OPENSHIFT_CACHE_PREFIX,
                    OPENSHIFT_AWS_CACHE_PREFIX,
                    OPENSHIFT_AZURE_CACHE_PREFIX,
                    OPENSHIFT_ALL_CACHE_PREFIX,
                ),
                "cache_data": {},
            },
            "aws": {
                "source_type": Provider.PROVIDER_AWS,
                "cache_keys": (AWS_CACHE_PREFIX, OPENSHIFT_AWS_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX),
                "cache_data": {},
            },
            "azure": {
                "source_type": Provider.PROVIDER_AZURE,
                "cache_keys": (AZURE_CACHE_PREFIX, OPENSHIFT_AZURE_CACHE_PREFIX, OPENSHIFT_ALL_CACHE_PREFIX),
                "cache_data": {},
            },
        }

        # initialize data
        for source in sources:
            cache_keys = sources[source]["cache_keys"]
            cache_data = sources[source]["cache_data"]

            for prefix in cache_keys:
                cache_data.update({f"{self.schema_name}:{prefix}": "value"})
            self.cache.set_many(cache_data)

        # clear all cached data
        invalidate_view_cache_for_tenant_and_all_source_types(self.schema_name)

        # test to make sure data is cleared
        for source in sources:
            cache_data = sources[source]["cache_data"]

            for key in cache_data:
                self.assertIsNone(self.cache.get(key))

    def test_infra_map_cache(self):
        """Test that getting/setting infra_map works."""
        provider_type = Provider.PROVIDER_AWS
        schema = "org1234567"
        p_uuid = "1234"
        infra_map = {}
        initial = set_cached_infra_map(schema, provider_type, p_uuid, infra_map)
        self.assertIsNone(initial)
        cached = get_cached_infra_map(schema, provider_type, p_uuid)
        self.assertEqual(cached, infra_map)

    def test_build_ocp_on_cloud_matched_tags_key(self):
        """Test the month-wide matched-tags cache key includes the cloud source."""
        expected = "ocp-on-cloud-matched-tags:org1234567:ocp-uuid:cloud-uuid:2026-09"
        actual = build_ocp_on_cloud_matched_tags_key("org1234567", "ocp-uuid", "cloud-uuid", "2026-09")
        self.assertEqual(actual, expected)

    @patch("koku.cache.caches")
    def test_ocp_on_cloud_matched_tags_cache_roundtrip(self, mock_caches):
        """Test that month-wide matched tags can be stored and read, including empty lists."""
        store = {}
        cache = mock_caches.__getitem__.return_value
        cache.get.side_effect = lambda key: store.get(key)

        def _set(key, value, timeout=None):
            store[key] = value

        cache.set.side_effect = _set
        self.assertIsNone(get_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09"))
        set_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09", ['"app": "x"'])
        self.assertEqual(
            get_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09"),
            ['"app": "x"'],
        )
        set_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09", [])
        self.assertEqual(get_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09"), [])
        set_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "other-cloud", "2026-09", ['"app": "other"'])
        self.assertEqual(get_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09"), [])
        self.assertEqual(
            get_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "other-cloud", "2026-09"),
            ['"app": "other"'],
        )

    @patch("koku.cache.caches")
    def test_delete_cached_ocp_on_cloud_matched_tags(self, mock_caches):
        """Test that one cluster/cloud/month entry can be dropped without touching others."""
        store = {}
        cache = mock_caches.__getitem__.return_value
        cache.get.side_effect = lambda key: store.get(key)

        def _set(key, value, timeout=None):
            store[key] = value

        def _delete(key):
            return store.pop(key, None) is not None

        cache.set.side_effect = _set
        cache.delete.side_effect = _delete
        set_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09", ['"app": "x"'])
        set_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "other-cloud", "2026-09", ['"app": "other"'])
        delete_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09")
        self.assertIsNone(get_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "cloud-uuid", "2026-09"))
        self.assertEqual(
            get_cached_ocp_on_cloud_matched_tags("org1234567", "ocp-uuid", "other-cloud", "2026-09"),
            ['"app": "other"'],
        )

    @patch("koku.cache.invalidate_cache_for_tenant_and_cache_key")
    def test_invalidate_ocp_on_cloud_matched_tags(self, mock_invalidate):
        """Tenant-wide matched-tags invalidation must use the default cache and prefix."""
        invalidate_ocp_on_cloud_matched_tags("org1234567")
        mock_invalidate.assert_called_once_with(
            "org1234567", OCP_ON_CLOUD_MATCHED_TAGS_PREFIX, cache_name=CacheEnum.default
        )

    def test_tag_rate_map_cache(self):
        """Test that getting/setting tag rate map works."""
        schema = "org1234567"
        tag_map = {"test_key": {"provider_uuid": self.provider_uuid, "cost_model_id": "fake-id"}}
        initial = set_cached_tag_rate_map(schema, tag_map)
        self.assertIsNone(initial)
        cached = get_cached_tag_rate_map(schema)
        self.assertEqual(cached, tag_map)

    def test_build_enabled_currency_codes_key(self):
        """Test that the enabled currency codes key is constructed properly."""
        expected = f"enabled-currency-codes-{self.schema_name}"
        actual = build_enabled_currency_codes_key(self.schema_name)
        self.assertEqual(expected, actual)

    def test_get_and_set_value_from_cache(self):
        """Test that getting a value from the cache and setting a value in the cache works as intended."""
        cache_key = "my-fake-key-get-test"
        expected_value = "my-fake-value"

        actual = get_value_from_cache(cache_key)
        self.assertIsNone(actual)

        set_value_in_cache(cache_key, expected_value)
        actual = get_value_from_cache(cache_key)
        self.assertEqual(expected_value, actual)

    def test_is_key_in_cache(self):
        """Test that checking the cache for key presence works as intended"""
        cache_key = "fake-key-for-bool-test"
        self.assertFalse(is_key_in_cache(cache_key))

        set_value_in_cache(cache_key, "fake-value")
        self.assertTrue(is_key_in_cache(cache_key))

    def test_delete_value_from_cache(self):
        """Test that getting a value from the cache and setting a value in the cache works as intended."""
        cache_key = "my-fake-key-get-test"
        expected_value = "my-fake-value"

        self.assertFalse(is_key_in_cache(cache_key))
        # basically, test that this does not cause an issue when the key does not exist
        self.assertFalse(delete_value_from_cache(cache_key))

        set_value_in_cache(cache_key, expected_value)
        self.assertTrue(delete_value_from_cache(cache_key))


class CacheGenerationTest(IamTestCase):
    """Test the per tenant cache generation that scopes cached responses."""

    def setUp(self):
        """Start every test without a counter."""
        super().setUp()
        self.cache = caches[CacheEnum.generation]
        self.cache.clear()
        self.addCleanup(self.cache.clear)

    def test_generation_is_stable_until_bumped(self):
        """Repeated reads must return the same generation."""
        generation = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        self.assertEqual(generation, get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX))
        self.assertEqual(
            generation, self.cache.get(build_cache_generation_key(self.schema_name, SOURCES_CACHE_PREFIX))
        )

    def test_bump_moves_the_generation_forward(self):
        """A bump must leave every key built from the old generation behind."""
        before = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        after = bump_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        self.assertGreater(after, before)
        self.assertEqual(after, get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX))

    def test_bump_seeds_a_missing_counter(self):
        """Bumping before anything is cached must not fail."""
        key = build_cache_generation_key(self.schema_name, SOURCES_CACHE_PREFIX)
        self.assertIsNone(self.cache.get(key))

        generation = bump_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        self.assertEqual(generation, self.cache.get(key))

    def test_a_bump_that_does_not_land_is_not_reported_as_one(self):
        """`IGNORE_EXCEPTIONS` hides a Redis failure behind a None, the log must not."""
        with patch.object(self.cache, "incr", return_value=None):
            with self.assertLogs("koku.cache", level="WARNING") as logs:
                generation = bump_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        self.assertIsNone(generation)
        self.assertIn("failed to bump cache generation", logs.output[0])

    def test_generations_do_not_leak_across_tenants_or_prefixes(self):
        """Each tenant and prefix owns its own counter."""
        other_schema = "org2222222"
        mine = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)
        theirs = get_cache_generation(other_schema, SOURCES_CACHE_PREFIX)
        other_prefix = get_cache_generation(self.schema_name, AWS_CACHE_PREFIX)

        bump_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        self.assertGreater(get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX), mine)
        self.assertEqual(get_cache_generation(other_schema, SOURCES_CACHE_PREFIX), theirs)
        self.assertEqual(get_cache_generation(self.schema_name, AWS_CACHE_PREFIX), other_prefix)

    def test_a_lost_counter_reseeds_above_the_generations_it_used(self):
        """An evicted counter must not send the keys back to a used generation."""
        for _ in range(5):
            bump_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)
        lost = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)
        self.cache.clear()

        with patch("koku.cache.time.time", return_value=lost / 1_000_000 + 1):
            reseeded = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        self.assertGreater(reseeded, lost)

    def test_a_reseed_outruns_the_bumps_it_has_to_clear(self):
        """The clock only has to grow faster than the counter does.

        A microsecond seed buys a million bumps a second, so the generations a
        burst of invalidations used are behind the re-seed well before the
        counter could be lost and read again.
        """
        seeded = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)
        for _ in range(1000):
            bump_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)
        used = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)
        self.cache.clear()

        # Two milliseconds of clock clear the thousand bumps above.
        with patch("koku.cache.time.time", return_value=seeded / 1_000_000 + 0.002):
            reseeded = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        self.assertGreater(reseeded, used)

    def test_invalidate_sources_cache_bumps_the_sources_generation(self):
        """The sources helper must only move its own counter."""
        before = get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

        invalidate_sources_cache(self.schema_name)

        self.assertGreater(get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX), before)

    def test_invalidate_sources_cache_without_a_schema_does_nothing(self):
        """A provider without a customer must not raise."""
        invalidate_sources_cache(None)

        self.assertEqual(self.cache.get(build_cache_generation_key(None, SOURCES_CACHE_PREFIX)), None)
