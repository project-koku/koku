#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""The data changes that GET /sources/ shows refresh its cached responses."""
from contextlib import contextmanager
from unittest.mock import patch

from django.core.cache import caches
from django.db import connection
from django.db import transaction
from django.db.models.signals import post_save
from django_tenants.utils import schema_context

from api.iam.test.iam_test_case import IamTestCase
from api.provider.models import Provider
from api.provider.provider_manager import provider_post_save_refresh_cache
from api.utils import DateHelper
from cost_models.models import CostModel
from cost_models.models import CostModelMap
from koku.cache import get_cache_generation
from koku.cache import SOURCES_CACHE_PREFIX
from koku.settings import CacheEnum
from reporting_common.models import CostUsageReportManifest


class SourcesCacheTriggerTests(IamTestCase):
    """Ingestion and cost model changes drop the tenant's cached sources list."""

    def setUp(self):
        """Give the tenant a provider with a manifest to act on."""
        super().setUp()
        cache = caches[CacheEnum.generation]
        cache.clear()
        self.addCleanup(cache.clear)
        # CI does not run as `development`, so the flag has to be mocked at the
        # import site rather than left to `dev_fallback`.
        flag = patch("koku.cache.is_feature_flag_enabled_by_schema", return_value=True)
        self.mock_flag = flag.start()
        self.addCleanup(flag.stop)
        # IamTestCase disconnects this one for every test case, and the filter
        # it gained is part of what is under test here.
        post_save.connect(provider_post_save_refresh_cache, sender=Provider)
        self.addCleanup(post_save.disconnect, provider_post_save_refresh_cache, sender=Provider)
        self.provider = self.baker.make(Provider, type=Provider.PROVIDER_OCP, customer=self.customer)
        self.manifest = self.baker.make(
            CostUsageReportManifest,
            provider=self.provider,
            billing_period_start_datetime=DateHelper().this_month_start,
        )
        # Creating the manifest registered a refresh of its own, and the test
        # case is one transaction, so leaving it there would dedupe away the
        # refresh under test.
        self._end_the_transaction()

    @property
    def generation(self):
        """Return the generation that scopes the tenant's cached sources list."""
        return get_cache_generation(self.schema_name, SOURCES_CACHE_PREFIX)

    @contextmanager
    def one_transaction(self):
        """Run a block as a transaction of its own, callbacks included.

        A test case is one transaction that never commits, and
        `captureOnCommitCallbacks` leaves behind the callbacks it ran, so
        without this the deduplication would read a previous block's refresh
        as the current one's.
        """
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            yield callbacks
        self._end_the_transaction()

    @staticmethod
    def _end_the_transaction():
        """Forget the refreshes already registered, the way a commit would."""
        connection.run_on_commit = [
            entry for entry in connection.run_on_commit if not hasattr(entry[1], "sources_cache_refresh")
        ]

    def test_manifest_state_change_refreshes_the_cache(self):
        """A step that starts or ends changes the status the list shows."""
        before = self.generation
        with self.one_transaction():
            self.manifest.state = {"download": {"start": "2026-11-27T00:00:00"}}
            self.manifest.save(update_fields=["state"])

        self.assertGreater(self.generation, before)

    def test_manifest_completion_refreshes_the_cache(self):
        """Completing ingestion changes the data flags the list shows."""
        before = self.generation
        with self.one_transaction():
            self.manifest.completed_datetime = DateHelper().now_utc
            self.manifest.save(update_fields=["completed_datetime"])

        self.assertGreater(self.generation, before)

    def test_manifest_housekeeping_keeps_the_cache(self):
        """File counts and trackers never reach the list, so they must not drop it."""
        before = self.generation
        with self.one_transaction():
            self.manifest.num_total_files = 7
            self.manifest.save(update_fields=["num_total_files"])
            self.manifest.report_tracker = {"2026-11-27": 1}
            self.manifest.save(update_fields=["report_tracker"])

        self.assertEqual(self.generation, before)

    def test_manifest_save_without_update_fields_refreshes_the_cache(self):
        """A save that rewrites every column counts as a visible change."""
        before = self.generation
        with self.one_transaction():
            self.manifest.save()

        self.assertGreater(self.generation, before)

    def test_manifest_delete_refreshes_the_cache(self):
        """Removing a manifest can change which one is the latest for a source."""
        before = self.generation
        with self.one_transaction():
            self.manifest.delete()

        self.assertGreater(self.generation, before)

    def test_manifest_change_refreshes_the_cache_only_after_the_commit(self):
        """Dropping the responses before the commit would recache the old state."""
        before = self.generation
        with self.one_transaction() as callbacks:
            self.manifest.save(update_fields=["state"])
            self.assertEqual(self.generation, before)

        self.assertEqual(len(callbacks), 1)
        self.assertGreater(self.generation, before)

    def test_rolled_back_manifest_change_keeps_the_cache(self):
        """A change that never lands must not drop anything."""
        before = self.generation
        with self.one_transaction():
            with transaction.atomic():
                self.manifest.save(update_fields=["state"])
                transaction.set_rollback(True)

        self.assertEqual(self.generation, before)

    def test_triggers_are_disabled_outside_the_flag(self):
        """A tenant outside the flag keeps the invalidation it has today."""
        self.mock_flag.return_value = False
        before = self.generation
        with self.one_transaction():
            self.manifest.save(update_fields=["state"])

        self.assertEqual(self.generation, before)

    def test_cost_model_mapping_refreshes_the_cache(self):
        """Attaching and detaching a cost model changes a source's `cost_models`."""
        with schema_context(self.schema_name):
            cost_model = self.baker.make(CostModel, name="original", source_type=Provider.PROVIDER_OCP)

            before = self.generation
            with self.one_transaction():
                mapping = CostModelMap.objects.create(provider_uuid=self.provider.uuid, cost_model=cost_model)
            self.assertGreater(self.generation, before)

            before = self.generation
            with self.one_transaction():
                mapping.delete()
            self.assertGreater(self.generation, before)

    def test_cost_model_rename_refreshes_the_cache(self):
        """The list shows the cost model name, so a rename has to reach it."""
        with schema_context(self.schema_name):
            cost_model = self.baker.make(CostModel, name="original", source_type=Provider.PROVIDER_OCP)

            before = self.generation
            with self.one_transaction():
                cost_model.name = "renamed"
                cost_model.save()

            self.assertGreater(self.generation, before)

    def test_cost_model_rate_change_keeps_the_cache(self):
        """Rates and markup are not part of the list, so they must not drop it."""
        with schema_context(self.schema_name):
            cost_model = self.baker.make(CostModel, name="original", source_type=Provider.PROVIDER_OCP)

            before = self.generation
            with self.one_transaction():
                cost_model.markup = {"value": 10, "unit": "percent"}
                cost_model.save(update_fields=["markup"])

            self.assertEqual(self.generation, before)

    def test_one_change_spread_over_many_rows_drops_the_cache_once(self):
        """The counter has to measure changes, and a cost model maps one row per source."""
        with schema_context(self.schema_name):
            cost_model = self.baker.make(CostModel, name="original", source_type=Provider.PROVIDER_OCP)
            providers = [self.provider] + [
                self.baker.make(Provider, type=Provider.PROVIDER_OCP, customer=self.customer) for _ in range(3)
            ]

            before = self.generation
            with self.one_transaction() as callbacks:
                for provider in providers:
                    CostModelMap.objects.create(provider_uuid=provider.uuid, cost_model=cost_model)

            self.assertEqual(len(callbacks), 1)
            self.assertEqual(self.generation, before + 1)

    def test_provider_save_of_a_hidden_field_keeps_the_cache(self):
        """`setup_complete` is not part of the list output."""
        before = self.generation
        self.provider.save(update_fields=["setup_complete"])

        self.assertEqual(self.generation, before)

    def test_provider_polling_save_refreshes_the_cache(self):
        """`last_polling_time` is part of the list output."""
        before = self.generation
        self.provider.polling_timestamp = DateHelper().now_utc
        self.provider.save(update_fields=["polling_timestamp"])

        self.assertGreater(self.generation, before)

    def test_a_provider_save_outside_the_flag_keeps_invalidating(self):
        """Skipping the hidden fields is flagged behaviour too, so off it has to invalidate as before."""
        self.mock_flag.return_value = False
        before = self.generation
        self.provider.save(update_fields=["setup_complete"])

        self.assertGreater(self.generation, before)
