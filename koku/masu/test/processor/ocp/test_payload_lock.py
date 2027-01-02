#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Tests for the OCP payload processing lock (COST-8751)."""
from unittest.mock import patch

from django.db import connections
from django.db import DEFAULT_DB_ALIAS
from django.db import OperationalError
from django.test import TestCase

from masu.processor.ocp.staged_payloads import payload_lock
from masu.processor.ocp.staged_payloads.payload_lock import payload_lock_key
from masu.processor.ocp.staged_payloads.payload_lock import payload_lock_scope
from masu.processor.ocp.staged_payloads.payload_lock import try_lock_payload

PROVIDER_UUID = "7c3d1f40-5e2a-4b8c-9d6e-1f2a3b4c5d6e"
MANIFEST_UUID = "2b1e1b55-8d9a-4f0f-9c7e-6a0f5f1f1a11"
FILES = ["cm-openshift-pod-usage-202612.0.csv", "cm-openshift-storage-usage-202612.1.csv"]


class OtherWorker:
    """A second database session, standing in for another listener pod."""

    def __init__(self):
        self.connection = connections.create_connection(DEFAULT_DB_ALIAS)

    def try_lock(self, key):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
            return cursor.fetchone()[0]

    def unlock(self, key):
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])

    def close(self):
        self.connection.close()


class PayloadLockKeyTest(TestCase):
    def test_key_is_independent_of_file_order(self):
        self.assertEqual(
            payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES),
            payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES[::-1]),
        )

    def test_size_split_payloads_of_one_manifest_get_different_keys(self):
        """Each split tarball carries one file of the manifest; they must not exclude each other."""
        self.assertNotEqual(
            payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES[:1]),
            payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES[1:]),
        )

    def test_other_manifest_gets_a_different_key(self):
        other = "9f0c3d0e-1d2b-4a5c-8e7f-0a1b2c3d4e5f"
        self.assertNotEqual(
            payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES), payload_lock_key(PROVIDER_UUID, other, FILES)
        )

    def test_same_manifest_under_another_provider_gets_a_different_key(self):
        """Uploads resolved to different providers must not wait on each other."""
        other_provider = "0e9d8c7b-6a5f-4e3d-8c2b-1a0f9e8d7c6b"
        self.assertNotEqual(
            payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES),
            payload_lock_key(other_provider, MANIFEST_UUID, FILES),
        )

    def test_key_fits_a_postgres_bigint(self):
        key = payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES)
        self.assertGreaterEqual(key, -(2**63))
        self.assertLess(key, 2**63)


class PayloadLockTest(TestCase):
    def setUp(self):
        self.other = OtherWorker()
        self.addCleanup(self.other.close)
        self.key = payload_lock_key(PROVIDER_UUID, MANIFEST_UUID, FILES)

    def test_outside_a_scope_no_lock_is_taken(self):
        """The staged path calls extract_payload without a scope: nothing is locked."""
        self.assertTrue(try_lock_payload(PROVIDER_UUID, MANIFEST_UUID, FILES))
        self.assertTrue(self.other.try_lock(self.key))
        self.other.unlock(self.key)

    def test_lock_is_held_until_the_scope_ends(self):
        with payload_lock_scope():
            self.assertTrue(try_lock_payload(PROVIDER_UUID, MANIFEST_UUID, FILES))
            self.assertFalse(self.other.try_lock(self.key))
        self.assertTrue(self.other.try_lock(self.key))
        self.other.unlock(self.key)

    def test_payload_held_by_another_worker_is_not_acquired(self):
        self.assertTrue(self.other.try_lock(self.key))
        try:
            with payload_lock_scope():
                self.assertFalse(try_lock_payload(PROVIDER_UUID, MANIFEST_UUID, FILES))
        finally:
            self.other.unlock(self.key)

    def test_lock_is_released_when_processing_raises(self):
        with self.assertRaises(RuntimeError):
            with payload_lock_scope():
                self.assertTrue(try_lock_payload(PROVIDER_UUID, MANIFEST_UUID, FILES))
                raise RuntimeError("processing failed")
        self.assertTrue(self.other.try_lock(self.key))
        self.other.unlock(self.key)

    def test_lock_of_a_dead_worker_is_released_with_its_session(self):
        """When the holding session ends, PostgreSQL releases the lock: the redelivery can proceed."""
        self.assertTrue(self.other.try_lock(self.key))
        self.other.close()
        with payload_lock_scope():
            self.assertTrue(try_lock_payload(PROVIDER_UUID, MANIFEST_UUID, FILES))

    def test_unlock_failure_is_logged_not_raised(self):
        """If the connection was closed, the session's locks are already gone; the scope still ends."""
        with patch.object(payload_lock, "connection") as mock_connection:
            mock_connection.cursor.return_value.__enter__.return_value.fetchone.return_value = [True]
            with self.assertLogs("masu.processor.ocp.staged_payloads.payload_lock", level="WARNING") as logs:
                with payload_lock_scope():
                    self.assertTrue(try_lock_payload(PROVIDER_UUID, MANIFEST_UUID, FILES))
                    mock_connection.cursor.side_effect = OperationalError("connection closed")
        self.assertIn("could not release OCP payload lock", logs.output[0])
