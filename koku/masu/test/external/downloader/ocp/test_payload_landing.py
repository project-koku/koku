#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test staged ingress claim and reconciliation."""
import io
import json
import tempfile
import uuid
from datetime import timedelta
from unittest.mock import MagicMock
from unittest.mock import patch

import requests_mock
from botocore.exceptions import ClientError
from botocore.exceptions import EndpointConnectionError
from django.conf import settings
from django.db import IntegrityError
from django.db import OperationalError
from django.test import SimpleTestCase
from django.utils import timezone
from kombu.exceptions import OperationalError as KombuOperationalError

from common.queues import get_customer_queue
from common.queues import OCPQueue
from masu.config import Config
from masu.external.downloader.ocp.exceptions import FAILURE_CONFIRM_STATUS
from masu.external.downloader.ocp.exceptions import KafkaMsgHandlerError
from masu.external.downloader.ocp.exceptions import SUCCESS_CONFIRM_STATUS
from masu.external.downloader.ocp.payload_landing import claim_ingress_staging_row
from masu.external.downloader.ocp.payload_landing import expire_ingress_staging
from masu.external.downloader.ocp.payload_landing import mark_processed
from masu.external.downloader.ocp.payload_landing import PROCESS_STAGED_INGRESS_TASK
from masu.external.downloader.ocp.payload_landing import reconcile_ingress_staging
from masu.external.downloader.ocp.payload_landing import record_line_item_handoff
from masu.external.downloader.ocp.payload_landing import register_ingress_staging_marker
from masu.external.downloader.ocp.payload_landing import REGISTER_INGRESS_STAGING_TASK
from masu.external.downloader.ocp.payload_landing import release_for_retry
from masu.external.downloader.ocp.payload_landing import stage_ingress_s3_inbox
from masu.external.downloader.ocp.payload_landing.constants import INGRESS_STAGING_RECONCILE_BATCH
from masu.external.downloader.ocp.payload_landing.keys import _inbox_tar_key
from masu.external.downloader.ocp.payload_landing.keys import _pending_marker_key
from masu.external.downloader.ocp.payload_landing.keys import _pending_marker_prefix
from masu.external.downloader.ocp.payload_landing.keys import _receipt_key
from masu.external.downloader.ocp.payload_landing.objects import _list_pending_markers
from masu.external.downloader.ocp.payload_landing.objects import _read_marker_json
from masu.external.downloader.ocp.payload_landing.objects import _s3_key_exists
from masu.test import MasuTestCase
from reporting_common.models import IngressStagingPayload
from reporting_common.models import IngressStagingState


class IngressStagingTests(MasuTestCase):
    """Tests for the ingress staging row."""

    def setUp(self):
        super().setUp()
        list_markers = patch(
            "masu.external.downloader.ocp.payload_landing.register._list_pending_markers",
            return_value=([], None),
        )
        self.list_markers = list_markers.start()
        self.addCleanup(list_markers.stop)

    def _pending_row(self, request_id, **kwargs):
        stored_at = timezone.now() - timedelta(minutes=5)
        defaults = {
            "request_id": request_id,
            "payload": {"request_id": request_id, "b64_identity": "secret-identity", "url": "http://example"},
            "s3_key": f"data/ingress_staging/{request_id}.tar.gz",
            "org_id": self.org_id,
            "cluster_id": "cluster-1",
            "assembly_id": f"assembly-{request_id}",
            "account": self.acct,
            "state": IngressStagingState.PENDING,
            "attempts": 0,
            "stored_at": stored_at,
            "not_before": stored_at,
        }
        defaults.update(kwargs)
        return IngressStagingPayload.objects.create(**defaults)

    def test_claim_is_single_winner(self):
        """Test that a second claim loses while the first lease is active."""
        row = self._pending_row("claim-one")
        first = claim_ingress_staging_row(row.request_id)
        second = claim_ingress_staging_row(row.request_id)

        self.assertEqual(first.state, IngressStagingState.PROCESSING)
        self.assertEqual(first.attempts, 1)
        self.assertIsNotNone(first.claim_token)
        self.assertIsNone(second)
        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.PROCESSING)
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.claim_token, first.claim_token)

    def test_claim_leaves_exhausted_row_unchanged(self):
        """Test that a row at the retry limit is not claimed and is not marked failed here."""
        row = self._pending_row("claim-max", attempts=settings.MAX_UPDATE_RETRIES)
        self.assertIsNone(claim_ingress_staging_row(row.request_id))
        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.PENDING)
        self.assertEqual(row.attempts, settings.MAX_UPDATE_RETRIES)
        self.assertIsNone(row.last_error)

    def test_lost_claim_cannot_finish_the_row(self):
        """Test that a worker whose lease was taken cannot write processed or pending."""
        row = self._pending_row("fence-lost")
        first = claim_ingress_staging_row(row.request_id)
        stolen = claim_ingress_staging_row(row.request_id, now=timezone.now() + timedelta(hours=3))

        self.assertIsNotNone(stolen)
        self.assertNotEqual(stolen.claim_token, first.claim_token)
        self.assertFalse(mark_processed(row.request_id, first.claim_token))
        self.assertFalse(release_for_retry(row.request_id, first.claim_token, RuntimeError("late")))
        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.PROCESSING)
        self.assertEqual(row.claim_token, stolen.claim_token)
        self.assertEqual(row.attempts, stolen.attempts)
        self.assertIsNotNone(row.payload)

    def test_release_marks_exhausted_claim_failed(self):
        """Test that the retry limit is applied by the worker that still holds the token."""
        row = self._pending_row("release-max", attempts=settings.MAX_UPDATE_RETRIES - 1)
        claimed = claim_ingress_staging_row(row.request_id)
        self.assertTrue(release_for_retry(row.request_id, claimed.claim_token, RuntimeError("hive down")))
        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.FAILED)
        self.assertIn("RuntimeError", row.last_error)
        self.assertIsNone(row.claim_token)
        self.assertIsNotNone(row.payload)

    def test_release_returns_row_to_pending_with_backoff(self):
        """Test that a retriable failure sets pending state and exponential not_before."""
        row = self._pending_row("release-retry")
        claimed = claim_ingress_staging_row(row.request_id)
        before = timezone.now()
        self.assertTrue(release_for_retry(row.request_id, claimed.claim_token, ValueError("transient")))
        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.PENDING)
        self.assertIsNone(row.claim_token)
        self.assertIsNone(row.reconciled_at)
        self.assertEqual(row.attempts, 1)
        self.assertIn("ValueError", row.last_error)
        self.assertGreaterEqual(row.not_before, before + timedelta(minutes=1) - timedelta(seconds=2))
        self.assertLessEqual(row.not_before, before + timedelta(minutes=1) + timedelta(seconds=2))

    @patch("masu.external.downloader.ocp.payload_landing.claim._log_lost_claim")
    @patch("masu.external.downloader.ocp.payload_landing.claim._claim_filter")
    def test_release_for_retry_lost_during_retry_update(self, mock_claim_filter, mock_log_lost):
        """Test that a lost token during the pending update does not write retry state."""
        row = MagicMock()
        row.attempts = 2
        claim_token = uuid.uuid4()
        mock_qs = MagicMock()
        mock_qs.first.return_value = row
        mock_qs.update.return_value = 0
        mock_claim_filter.return_value = mock_qs

        self.assertFalse(release_for_retry("retry-lost", claim_token, RuntimeError("race")))
        mock_log_lost.assert_called_once_with("retry-lost", "retry")
        mock_qs.update.assert_called_once()
        update_kwargs = mock_qs.update.call_args.kwargs
        self.assertEqual(update_kwargs["state"], IngressStagingState.PENDING)
        self.assertEqual(update_kwargs["last_error"], "RuntimeError: race")
        self.assertIsNone(update_kwargs["claim_token"])
        self.assertIsNone(update_kwargs["reconciled_at"])
        expected_not_before = timezone.now() + timedelta(minutes=2)
        self.assertAlmostEqual(
            update_kwargs["not_before"].timestamp(),
            expected_not_before.timestamp(),
            delta=2,
        )

    def test_reconcile_fails_exhausted_expired_lease(self):
        """Test that reconciler fails processing rows stuck after max retries and lease expiry."""
        row = self._pending_row(
            "stuck-max",
            state=IngressStagingState.PROCESSING,
            claimed_at=timezone.now() - timedelta(hours=3),
            attempts=settings.MAX_UPDATE_RETRIES,
            claim_token=uuid.uuid4(),
        )
        with patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue:
            reconcile_ingress_staging()

        mock_enqueue.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.FAILED)
        self.assertIn("LeaseExpired", row.last_error)
        self.assertIsNone(row.claim_token)

    def test_reconcile_skips_processing_rows_waiting_on_ocp_handoff(self):
        """Test that an expired worker lease does not reclaim a row handed off to OCP."""
        handoff = self._pending_row(
            "ocp-handoff",
            state=IngressStagingState.PROCESSING,
            claimed_at=timezone.now() - timedelta(hours=3),
            enqueued_at=timezone.now() - timedelta(hours=1),
            attempts=1,
            claim_token=uuid.uuid4(),
        )
        with patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue:
            reconcile_ingress_staging()

        mock_enqueue.assert_not_called()
        handoff.refresh_from_db()
        self.assertEqual(handoff.state, IngressStagingState.PROCESSING)
        self.assertEqual(handoff.attempts, 1)

    def test_claim_respects_ocp_handoff_window(self):
        """Test that a second claim loses while line items wait on the OCP queue."""
        row = self._pending_row("handoff-claim")
        first = claim_ingress_staging_row(row.request_id)
        record_line_item_handoff(row.request_id, first.claim_token, now=timezone.now() - timedelta(hours=1))
        row.claimed_at = timezone.now() - timedelta(hours=3)
        row.save(update_fields=["claimed_at"])
        self.assertIsNone(claim_ingress_staging_row(row.request_id))

    def test_reconcile_enqueues_after_release_for_retry(self):
        """Test that delayed pending rows are published once backoff and grace pass."""
        row = self._pending_row(
            "retry-pending",
            state=IngressStagingState.PROCESSING,
            attempts=1,
            claim_token=uuid.uuid4(),
            claimed_at=timezone.now() - timedelta(minutes=10),
            reconciled_at=timezone.now() - timedelta(minutes=5),
        )
        release_for_retry(row.request_id, row.claim_token, RuntimeError("transient"))
        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.PENDING)
        self.assertIsNone(row.reconciled_at)
        row.not_before = timezone.now() - timedelta(minutes=1)
        row.save(update_fields=["not_before"])
        with patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue:
            reconcile_ingress_staging()
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[row.request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_reconcile_enqueues_stale_rows_only(self):
        """Test that the beat skips fresh pending rows and rows waiting on backoff."""
        stale = self._pending_row("stale-row")
        self._pending_row("fresh-row", stored_at=timezone.now(), not_before=timezone.now())
        self._pending_row("waiting-row", not_before=timezone.now() + timedelta(hours=1))
        expired = self._pending_row(
            "expired-lease",
            state=IngressStagingState.PROCESSING,
            claimed_at=timezone.now() - timedelta(hours=3),
            attempts=1,
        )
        with patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue:
            reconcile_ingress_staging()

        enqueued = [enqueued_call.kwargs["args"][0] for enqueued_call in mock_enqueue.call_args_list]
        self.assertCountEqual(enqueued, [stale.request_id, expired.request_id])

    def test_reconcile_enqueues_each_stale_row_once(self):
        """Test that a second beat does not publish a row it already handed off."""
        stale = self._pending_row("enqueue-once")
        expired = self._pending_row(
            "enqueue-once-expired",
            state=IngressStagingState.PROCESSING,
            claimed_at=timezone.now() - timedelta(hours=3),
            attempts=1,
        )
        with patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue:
            reconcile_ingress_staging()
            reconcile_ingress_staging()

        enqueued = [enqueued_call.kwargs["args"][0] for enqueued_call in mock_enqueue.call_args_list]
        self.assertCountEqual(enqueued, [stale.request_id, expired.request_id])

    def test_reconcile_swallows_broker_errors(self):
        """Test that a broker error on one row does not fail the reconciler."""
        self._pending_row("broker-down")
        with patch(
            "masu.external.downloader.ocp.payload_landing.register.celery_app.send_task",
            side_effect=KombuOperationalError("broker down"),
        ):
            reconcile_ingress_staging()
        row = IngressStagingPayload.objects.get(request_id="broker-down")
        self.assertIsNone(row.reconciled_at)

    def test_reconcile_does_not_block_claim_after_expired_processing(self):
        """Test that reconciler publish-once does not set the OCP handoff lease."""
        row = self._pending_row(
            "reconcile-then-claim",
            state=IngressStagingState.PROCESSING,
            claimed_at=timezone.now() - timedelta(hours=3),
            attempts=1,
            claim_token=uuid.uuid4(),
        )
        with patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"):
            reconcile_ingress_staging()

        row.refresh_from_db()
        self.assertIsNotNone(row.reconciled_at)
        self.assertIsNone(row.enqueued_at)
        claimed = claim_ingress_staging_row(row.request_id)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.state, IngressStagingState.PROCESSING)

    def test_stage_http_429_rewinds(self):
        """Test that a rate-limited quarantine download is retried by the consumer."""
        url = "http://insights-upload.example/quarantine/file"
        with (
            requests_mock.Mocker() as mock_download,
            patch("masu.external.downloader.ocp.payload_landing.listener._s3_key_exists", return_value=False),
        ):
            mock_download.get(url, status_code=429)
            with tempfile.TemporaryDirectory() as fake_data_dir:
                with patch.object(Config, "DATA_DIR", fake_data_dir):
                    with self.assertRaises(KafkaMsgHandlerError):
                        stage_ingress_s3_inbox(
                            "retry-429", {"url": url, "org_id": self.org_id}, {"org_id": self.org_id}
                        )

    def test_stage_http_404_confirms_failure(self):
        """Test that a missing quarantine object is confirmed as a failure."""
        url = "http://insights-upload.example/quarantine/missing"
        with (
            requests_mock.Mocker() as mock_download,
            patch("masu.external.downloader.ocp.payload_landing.listener._s3_key_exists", return_value=False),
        ):
            mock_download.get(url, status_code=404)
            with tempfile.TemporaryDirectory() as fake_data_dir:
                with patch.object(Config, "DATA_DIR", fake_data_dir):
                    status = stage_ingress_s3_inbox(
                        "gone-404", {"url": url, "org_id": self.org_id}, {"org_id": self.org_id}
                    )
        self.assertEqual(status, FAILURE_CONFIRM_STATUS)

    def test_expire_deletes_old_processed_rows_only(self):
        """Test that retention removes processed rows and leaves failed rows."""
        old = self._pending_row(
            "expire-old",
            state=IngressStagingState.PROCESSED,
            stored_at=timezone.now() - timedelta(days=8),
        )
        self._pending_row(
            "expire-recent",
            state=IngressStagingState.PROCESSED,
            stored_at=timezone.now() - timedelta(days=1),
        )
        failed = self._pending_row(
            "expire-failed",
            state=IngressStagingState.FAILED,
            stored_at=timezone.now() - timedelta(days=8),
        )
        with patch(
            "masu.external.downloader.ocp.payload_landing.expire.delete_s3_objects",
            return_value=[{"Key": old.s3_key}],
        ) as mock_delete:
            expire_ingress_staging()

        self.assertCountEqual(mock_delete.call_args.args[1], [old.s3_key, _receipt_key(old.request_id)])

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=old.request_id).exists())
        self.assertTrue(IngressStagingPayload.objects.filter(request_id="expire-recent").exists())
        failed.refresh_from_db()
        self.assertEqual(failed.state, IngressStagingState.FAILED)

    def test_expire_leaves_rows_when_s3_delete_fails(self):
        """Test that a failed object delete keeps processed rows for a later run."""
        old = self._pending_row(
            "expire-s3-fail",
            state=IngressStagingState.PROCESSED,
            stored_at=timezone.now() - timedelta(days=8),
        )
        with patch(
            "masu.external.downloader.ocp.payload_landing.expire.delete_s3_objects",
            return_value=[],
        ) as mock_delete:
            deleted = expire_ingress_staging()

        self.assertEqual(deleted, 0)
        mock_delete.assert_called_once()
        self.assertTrue(IngressStagingPayload.objects.filter(request_id=old.request_id).exists())

    def test_expire_loops_until_backlog_drained(self):
        """Test that one hourly run deletes more than a single reconcile batch."""
        old_stored = timezone.now() - timedelta(days=8)
        row_count = INGRESS_STAGING_RECONCILE_BATCH + 25
        for index in range(row_count):
            self._pending_row(
                f"expire-batch-{index}",
                state=IngressStagingState.PROCESSED,
                stored_at=old_stored,
            )
        with patch(
            "masu.external.downloader.ocp.payload_landing.expire.delete_s3_objects",
            return_value=[{"Key": "deleted"}],
        ) as mock_delete:
            deleted = expire_ingress_staging()

        self.assertEqual(deleted, row_count)
        self.assertEqual(mock_delete.call_count, 2)
        self.assertFalse(
            IngressStagingPayload.objects.filter(
                state=IngressStagingState.PROCESSED,
                stored_at__lte=old_stored,
            ).exists()
        )

    def _marker_document(self, request_id, s3_key, identity="secret-identity"):
        return {
            "request_id": request_id,
            "s3_key": s3_key,
            "org_id": self.org_id,
            "cluster_id": "cluster-1",
            "assembly_id": "assembly-1",
            "account": self.acct,
            "payload": {
                "request_id": request_id,
                "org_id": self.org_id,
                "account": self.acct,
                "url": "http://example",
                "b64_identity": identity,
            },
        }

    def test_s3_inbox_redelivery_heads_receipt_and_skips_upload(self):
        """Test that a stored receipt confirms without another quarantine download or tar upload."""
        request_id = "inbox-redelivery"
        with (
            patch(
                "masu.external.downloader.ocp.payload_landing.listener._s3_key_exists", return_value=True
            ) as mock_head,
            patch("masu.external.downloader.ocp.payload_landing.listener._copy_s3_key") as mock_copy_key,
            patch("masu.external.downloader.ocp.payload_landing.objects.copy_data_to_s3_bucket") as mock_upload,
            patch("masu.external.downloader.ocp.download.download_payload") as mock_download,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
            patch.object(IngressStagingPayload.objects, "get_or_create", side_effect=OperationalError("db down")),
        ):
            status = stage_ingress_s3_inbox(
                request_id,
                {"url": "http://example/quarantine", "org_id": self.org_id, "b64_identity": "secret-identity"},
                {"org_id": self.org_id},
            )

        self.assertEqual(status, SUCCESS_CONFIRM_STATUS)
        self.assertEqual(mock_head.call_args.args[1], _receipt_key(request_id))
        mock_copy_key.assert_called_once()
        self.assertEqual(mock_copy_key.call_args.args[1], _receipt_key(request_id))
        mock_upload.assert_not_called()
        mock_download.assert_not_called()
        mock_enqueue.assert_called_once_with(
            REGISTER_INGRESS_STAGING_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_register_leaves_marker_when_upsert_fails(self):
        """Test that a database error keeps the pending marker and does not enqueue extract."""
        request_id = "marker-db-down"
        document = self._marker_document(request_id, f"data/ingress_staging/{request_id}.tar.gz")
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch("masu.external.downloader.ocp.payload_landing.register.delete_s3_objects") as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
            patch("masu.external.kafka_msg_handler.close_and_set_db_connection"),
            patch.object(IngressStagingPayload.objects, "get_or_create", side_effect=OperationalError("db down")),
        ):
            register_ingress_staging_marker(request_id)

        mock_delete.assert_not_called()
        mock_enqueue.assert_not_called()
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_register_leaves_marker_when_enqueue_fails(self):
        """Test that a broker error keeps the pending marker so registration can retry."""
        request_id = "marker-enqueue-down"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch("masu.external.downloader.ocp.payload_landing.register.delete_s3_objects") as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            mock_enqueue.side_effect = KombuOperationalError("broker down")
            register_ingress_staging_marker(request_id)

        row = IngressStagingPayload.objects.get(request_id=request_id)
        self.assertEqual(row.s3_key, s3_key)
        mock_delete.assert_not_called()
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_register_falls_back_to_receipt_when_pending_gone(self):
        """Test that a missing pending marker still registers from the receipt."""
        request_id = "marker-receipt-fallback"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)

        def read_marker(key):
            if key == _pending_marker_key(request_id):
                return None
            if key == _receipt_key(request_id):
                return document
            self.fail(f"unexpected marker key {key}")

        with (
            patch(
                "masu.external.downloader.ocp.payload_landing.register._read_marker_json",
                side_effect=read_marker,
            ),
            patch("masu.external.downloader.ocp.payload_landing.register.delete_s3_objects") as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        row = IngressStagingPayload.objects.get(request_id=request_id)
        self.assertEqual(row.s3_key, s3_key)
        self.assertEqual(row.state, IngressStagingState.PENDING)
        mock_delete.assert_not_called()
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_register_returns_when_markers_gone(self):
        """Test that registration is a no-op when pending and receipt markers are missing."""
        request_id = "marker-gone"
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=None),
            patch("masu.external.downloader.ocp.payload_landing.register.delete_s3_objects") as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
            patch("masu.external.downloader.ocp.payload_landing.register.LOG.info") as mock_info,
        ):
            register_ingress_staging_marker(request_id)

        mock_info.assert_called_once()
        logged = mock_info.call_args.args[0]
        self.assertEqual(logged["message"], "ingress staging marker is gone")
        self.assertEqual(logged["tracing_id"], request_id)
        mock_delete.assert_not_called()
        mock_enqueue.assert_not_called()
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_register_fills_row_missing_s3_key(self):
        """Test that registration updates a placeholder row that has no S3 key yet."""
        request_id = "register-fill-s3"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        row = self._pending_row(
            request_id,
            s3_key=None,
            payload={"request_id": request_id, "url": "http://example"},
            cluster_id=None,
            assembly_id=None,
        )
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "pending"}],
            ),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"),
        ):
            register_ingress_staging_marker(request_id)

        row.refresh_from_db()
        self.assertEqual(row.s3_key, s3_key)
        self.assertEqual(row.cluster_id, "cluster-1")
        self.assertEqual(row.assembly_id, "assembly-1")
        self.assertEqual(row.payload["b64_identity"], "secret-identity")
        self.assertEqual(row.state, IngressStagingState.PENDING)

    def test_register_leaves_marker_when_row_fill_fails(self):
        """Test that a database error on update keeps the pending marker and resets the connection."""
        request_id = "marker-save-db-down"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        self._pending_row(request_id, s3_key=None, payload={"request_id": request_id})
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch("masu.external.downloader.ocp.payload_landing.register.delete_s3_objects") as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
            patch("masu.external.kafka_msg_handler.close_and_set_db_connection") as mock_reset_db,
            patch("django.db.models.query.QuerySet.update", side_effect=OperationalError("db down")) as mock_update,
        ):
            register_ingress_staging_marker(request_id)

        mock_update.assert_called_once()
        mock_reset_db.assert_called_once()
        mock_delete.assert_not_called()
        mock_enqueue.assert_not_called()
        row = IngressStagingPayload.objects.get(request_id=request_id)
        self.assertIsNone(row.s3_key)

    def test_register_fill_does_not_reset_claimed_row(self):
        """Test that filling a placeholder row never overwrites a live claim.

        Two registrars can see the same keyless row. Once one fills it and a
        worker claims it, the other's write must match nothing instead of
        saving a stale pending instance over the claim.
        """
        request_id = "register-fill-claim"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        self._pending_row(request_id, s3_key=None, payload={"request_id": request_id})
        document = self._marker_document(request_id, s3_key)
        # The stale instance this registrar read before another registrar
        # filled the row and a worker claimed it.
        stale = IngressStagingPayload(
            request_id=request_id,
            state=IngressStagingState.PENDING,
            s3_key=None,
            payload={"request_id": request_id},
        )

        def fill_and_claim(*args, **kwargs):
            IngressStagingPayload.objects.filter(request_id=request_id, s3_key__isnull=True).update(
                s3_key=s3_key, state=IngressStagingState.PENDING
            )
            claim_ingress_staging_row(request_id)
            return stale, False

        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch.object(IngressStagingPayload.objects, "get_or_create", side_effect=fill_and_claim),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        row = IngressStagingPayload.objects.get(request_id=request_id)
        self.assertEqual(row.state, IngressStagingState.PROCESSING)
        self.assertIsNotNone(row.claim_token)
        self.assertEqual(row.s3_key, s3_key)
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_register_does_not_reset_processed_row(self):
        """Test that registering a request that is already processed leaves that row alone."""
        request_id = "register-processed"
        row = self._pending_row(
            request_id,
            state=IngressStagingState.PROCESSED,
            payload={"request_id": request_id, "b64_identity": "original-secret"},
        )
        document = self._marker_document(request_id, row.s3_key, identity="replacement-secret")
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "pending"}],
            ),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)
            register_ingress_staging_marker(request_id)

        row.refresh_from_db()
        self.assertEqual(row.state, IngressStagingState.PROCESSED)
        self.assertEqual(row.payload["b64_identity"], "original-secret")
        self.assertEqual(row.s3_key, document["s3_key"])
        mock_enqueue.assert_not_called()

    def test_register_drops_duplicate_assembly_in_flight(self):
        """Test that a second copy of an in-flight assembly is dropped instead of staged."""
        original = self._pending_row("assembly-original", assembly_id="assembly-1")
        request_id = "assembly-duplicate"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ) as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register._s3_key_exists", return_value=False),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())
        original.refresh_from_db()
        self.assertEqual(original.state, IngressStagingState.PENDING)
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[original.request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )
        deleted_keys = [call.args[1] for call in mock_delete.call_args_list]
        self.assertIn([s3_key, _receipt_key(request_id)], deleted_keys)
        self.assertIn([_pending_marker_key(request_id)], deleted_keys)

    def test_register_keeps_duplicate_objects_when_enqueue_fails(self):
        """Test that a broker failure keeps the duplicate's objects and marker.

        The winner is published before this copy's tar and receipt are
        removed, so a publish that never happened must not delete the only
        other durable copy of the assembly.
        """
        original = self._pending_row("assembly-enqueue-original", assembly_id="assembly-1")
        request_id = "assembly-enqueue-duplicate"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch("masu.external.downloader.ocp.payload_landing.register.delete_s3_objects") as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            mock_enqueue.side_effect = KombuOperationalError("broker down")
            register_ingress_staging_marker(request_id)

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())
        original.refresh_from_db()
        self.assertEqual(original.state, IngressStagingState.PENDING)
        mock_delete.assert_not_called()

    def test_register_keeps_marker_when_duplicate_receipt_survives(self):
        """Test that a duplicate marker stays until its receipt is confirmed gone.

        A surviving receipt would let a redelivery confirm an upload whose tar
        was already deleted. The winner is still published; the beat retries
        the deletion.
        """
        original = self._pending_row("assembly-receipt-original", assembly_id="assembly-1")
        request_id = "assembly-receipt-duplicate"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ) as mock_delete,
            patch(
                "masu.external.downloader.ocp.payload_landing.register._s3_key_exists", return_value=True
            ) as mock_exists,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())
        original.refresh_from_db()
        self.assertEqual(original.state, IngressStagingState.PENDING)
        deleted_keys = [call.args[1] for call in mock_delete.call_args_list]
        self.assertIn([s3_key, _receipt_key(request_id)], deleted_keys)
        self.assertNotIn([_pending_marker_key(request_id)], deleted_keys)
        mock_exists.assert_called_once_with(request_id, _receipt_key(request_id), {})
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[original.request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_register_drops_duplicate_assembly_processed(self):
        """Test that a redelivered already-processed assembly confirms without reprocessing."""
        original = self._pending_row(
            "assembly-processed-original", state=IngressStagingState.PROCESSED, assembly_id="assembly-1"
        )
        request_id = "assembly-processed-duplicate"
        document = self._marker_document(request_id, f"data/ingress_staging/{request_id}.tar.gz")
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ) as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register._s3_key_exists", return_value=False),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())
        original.refresh_from_db()
        self.assertEqual(original.state, IngressStagingState.PROCESSED)
        mock_enqueue.assert_not_called()
        self.assertEqual(mock_delete.call_count, 2)

    def test_register_keeps_marker_when_winner_is_keyless(self):
        """Test that a keyless in-flight lock does not consume a durable copy.

        The winning row is only the upload view's reservation; its tar is not
        staged yet, and dropping this copy for it could leave neither request
        with the report if the reservation fails. The marker stays so the beat
        retries after the winner stages or stale-lock cleanup frees the key.
        """
        self._pending_row("assembly-keyless-winner", s3_key=None, assembly_id="assembly-1")
        request_id = "assembly-keyless-duplicate"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ) as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())
        mock_delete.assert_not_called()
        mock_enqueue.assert_not_called()

    def test_register_batch_continues_past_keyless_winner(self):
        """Test that one in-flight assembly lock does not halt the marker batch.

        The duplicate marker sorts before the lock's own marker. Registration
        leaves the duplicate's marker for a later beat and still reaches the
        lock's marker, so the lock gains its S3 key and stops blocking the
        assembly instead of stalling every marker behind it on each beat.
        """
        lock = self._pending_row("batch-keyless-lock", s3_key=None, assembly_id="assembly-1")
        duplicate_id = "batch-keyless-duplicate"
        lock_document = self._marker_document(lock.request_id, f"data/ingress_staging/{lock.request_id}.tar.gz")
        duplicate_document = self._marker_document(duplicate_id, f"data/ingress_staging/{duplicate_id}.tar.gz")
        duplicate_key = _pending_marker_key(duplicate_id)
        lock_key = _pending_marker_key(lock.request_id)
        self.list_markers.return_value = ([duplicate_key, lock_key], timezone.now())

        def read_marker(key):
            return {duplicate_key: duplicate_document, lock_key: lock_document}[key]

        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", side_effect=read_marker),
            patch("masu.external.downloader.ocp.payload_landing.register.delete_s3_objects") as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            reconcile_ingress_staging()

        lock.refresh_from_db()
        self.assertEqual(lock.s3_key, lock_document["s3_key"])
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=duplicate_id).exists())
        deleted_keys = [call.args[1] for call in mock_delete.call_args_list]
        self.assertNotIn([duplicate_key], deleted_keys)
        self.assertIn([lock_key], deleted_keys)
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[lock.request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_register_resolves_assembly_uniqueness_race(self):
        """Test that an insert losing the assembly race takes the duplicate path.

        The pre-registration lookup sees nothing, so the insert runs and the
        uniqueness constraint fires for a different request ID: no row for
        this request exists, the conflicting row wins and this copy is
        dropped instead of crashing the registration worker.
        """
        original = self._pending_row("race-original", assembly_id="assembly-1")
        request_id = "race-loser"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.find_assembly_staging_row",
                side_effect=[None, original],
            ),
            patch.object(
                IngressStagingPayload.objects, "get_or_create", side_effect=IntegrityError("assembly conflict")
            ),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ) as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register._s3_key_exists", return_value=False),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())
        original.refresh_from_db()
        self.assertEqual(original.state, IngressStagingState.PENDING)
        self.assertEqual(original.s3_key, f"data/ingress_staging/{original.request_id}.tar.gz")
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[original.request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )
        deleted_keys = [call.args[1] for call in mock_delete.call_args_list]
        self.assertIn([s3_key, _receipt_key(request_id)], deleted_keys)
        self.assertIn([_pending_marker_key(request_id)], deleted_keys)

    def test_register_rewinds_when_race_winner_vanishes(self):
        """Test that a constraint conflict with no visible row leaves the marker.

        The beat retries the marker instead of crashing into a poison loop or
        staging a second copy.
        """
        request_id = "race-vanished"
        document = self._marker_document(request_id, f"data/ingress_staging/{request_id}.tar.gz")
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch.object(
                IngressStagingPayload.objects, "get_or_create", side_effect=IntegrityError("phantom conflict")
            ),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ) as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())
        mock_delete.assert_not_called()
        mock_enqueue.assert_not_called()

    def test_reconcile_cleans_stale_locks_when_marker_race_rewinds(self):
        """Test that a vanished uniqueness winner does not abort stale-lock cleanup."""
        stale = self._pending_row(
            "stale-lock-after-race", s3_key=None, stored_at=timezone.now() - timedelta(minutes=11)
        )
        request_id = "race-vanished-during-beat"
        document = self._marker_document(request_id, f"data/ingress_staging/{request_id}.tar.gz")
        pending_key = f"data/ingress_staging/pending/{request_id}.json"
        self.list_markers.return_value = ([pending_key], timezone.now())
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch.object(
                IngressStagingPayload.objects, "get_or_create", side_effect=IntegrityError("phantom conflict")
            ),
            patch("masu.external.downloader.ocp.payload_landing.reconcile._s3_key_exists", return_value=False),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"),
        ):
            reconcile_ingress_staging()

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=stale.request_id).exists())
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_register_stages_new_copy_after_failure(self):
        """Test that a failed assembly does not block a fresh request ID from staging."""
        self._pending_row("assembly-failed-original", state=IngressStagingState.FAILED, assembly_id="assembly-1")
        request_id = "assembly-failed-retry"
        s3_key = f"data/ingress_staging/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": "deleted"}],
            ),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            register_ingress_staging_marker(request_id)

        row = IngressStagingPayload.objects.get(request_id=request_id)
        self.assertEqual(row.state, IngressStagingState.PENDING)
        self.assertEqual(row.s3_key, s3_key)
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_reconcile_removes_stale_locks(self):
        """Test that dead upload locks stop blocking their assembly after the grace."""
        fresh = self._pending_row("fresh-lock", s3_key=None, stored_at=timezone.now())
        stale = self._pending_row("stale-lock", s3_key=None, stored_at=timezone.now() - timedelta(minutes=11))
        with (
            patch("masu.external.downloader.ocp.payload_landing.reconcile._s3_key_exists", return_value=False),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"),
        ):
            reconcile_ingress_staging()

        self.assertTrue(IngressStagingPayload.objects.filter(request_id=fresh.request_id).exists())
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=stale.request_id).exists())

    def test_reconcile_keeps_lock_with_staged_objects(self):
        """Test that a lock whose pending marker is durable is never garbage collected.

        Staging finished and only the row's S3 key update was lost. Deleting
        the lock would reopen the assembly key so a retry could stage a second
        copy and orphan the first tar.
        """
        stale = self._pending_row(
            "stale-lock-with-marker", s3_key=None, stored_at=timezone.now() - timedelta(minutes=11)
        )
        with (
            patch(
                "masu.external.downloader.ocp.payload_landing.reconcile._s3_key_exists",
                return_value=True,
            ) as mock_exists,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"),
        ):
            reconcile_ingress_staging()

        self.assertTrue(IngressStagingPayload.objects.filter(request_id=stale.request_id).exists())
        # The pending marker check answers True, so the receipt is not probed.
        mock_exists.assert_called_once()
        self.assertEqual(mock_exists.call_args.args[1], _pending_marker_key(stale.request_id))

    def test_reconcile_keeps_lock_when_storage_check_fails(self):
        """Test that a lock survives an S3 failure during the stale-lock check."""
        stale = self._pending_row("stale-lock-s3-error", s3_key=None, stored_at=timezone.now() - timedelta(minutes=11))
        with (
            patch(
                "masu.external.downloader.ocp.payload_landing.reconcile._s3_key_exists",
                side_effect=KafkaMsgHandlerError("s3 unavailable"),
            ),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"),
        ):
            reconcile_ingress_staging()

        self.assertTrue(IngressStagingPayload.objects.filter(request_id=stale.request_id).exists())

    def test_reconcile_recovers_receipt_only_lock(self):
        """Test that a lock with a receipt but no marker is queued for registration.

        The upload died between the receipt and marker writes. Registration
        from the receipt fills in the row's S3 key so processing can start;
        without it the keyless row would never be claimable and the assembly
        key would never reopen.
        """
        stale = self._pending_row(
            "stale-lock-receipt-only", s3_key=None, stored_at=timezone.now() - timedelta(minutes=11)
        )
        with (
            patch(
                "masu.external.downloader.ocp.payload_landing.reconcile._s3_key_exists",
                side_effect=[False, True],
            ) as mock_exists,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
        ):
            reconcile_ingress_staging()

        self.assertTrue(IngressStagingPayload.objects.filter(request_id=stale.request_id).exists())
        self.assertEqual(
            [call.args[1] for call in mock_exists.call_args_list],
            [_pending_marker_key(stale.request_id), _receipt_key(stale.request_id)],
        )
        mock_enqueue.assert_called_once_with(
            REGISTER_INGRESS_STAGING_TASK,
            args=[stale.request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )

    def test_reconcile_stale_lock_scan_is_bounded(self):
        """Test that one beat checks at most one reconcile batch of stale locks."""
        oldest = self._pending_row("stale-lock-oldest", s3_key=None, stored_at=timezone.now() - timedelta(minutes=12))
        newer = self._pending_row("stale-lock-newer", s3_key=None, stored_at=timezone.now() - timedelta(minutes=11))
        with (
            patch("masu.external.downloader.ocp.payload_landing.reconcile.INGRESS_STAGING_RECONCILE_BATCH", 1),
            patch("masu.external.downloader.ocp.payload_landing.reconcile._s3_key_exists", return_value=False),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"),
        ):
            reconcile_ingress_staging()

        self.assertFalse(IngressStagingPayload.objects.filter(request_id=oldest.request_id).exists())
        self.assertTrue(IngressStagingPayload.objects.filter(request_id=newer.request_id).exists())

    def test_reconcile_registers_pending_markers(self):
        """Test that the beat inserts a row from a pending marker and records the marker gauges."""
        request_id = "marker-from-beat"
        s3_key = f"data/ingress_staging/{self.org_id}/cluster-1/{request_id}.tar.gz"
        document = self._marker_document(request_id, s3_key)
        pending_key = f"data/ingress_staging/pending/{request_id}.json"
        self.list_markers.return_value = ([pending_key], timezone.now() - timedelta(minutes=10))
        with (
            patch("masu.external.downloader.ocp.payload_landing.register._read_marker_json", return_value=document),
            patch(
                "masu.external.downloader.ocp.payload_landing.register.delete_s3_objects",
                return_value=[{"Key": pending_key}],
            ) as mock_delete,
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
            patch(
                "masu.external.downloader.ocp.payload_landing.register.INGRESS_STAGING_PENDING_MARKERS"
            ) as mock_count,
            patch(
                "masu.external.downloader.ocp.payload_landing.register.INGRESS_STAGING_PENDING_MARKER_OLDEST_AGE"
            ) as mock_age,
        ):
            reconcile_ingress_staging()

        row = IngressStagingPayload.objects.get(request_id=request_id)
        self.assertEqual(row.state, IngressStagingState.PENDING)
        self.assertEqual(row.s3_key, s3_key)
        self.assertEqual(row.cluster_id, "cluster-1")
        self.assertEqual(row.payload["b64_identity"], "secret-identity")
        mock_delete.assert_called_once_with(request_id, [pending_key], {})
        mock_enqueue.assert_called_once_with(
            PROCESS_STAGED_INGRESS_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )
        mock_count.set.assert_called_once_with(1)
        self.assertGreater(mock_age.set.call_args.args[0], 0)


class S3KeyExistsTests(SimpleTestCase):
    """Tests for ingress staging receipt existence checks on S3."""

    _RECEIPT_KEY = "data/ingress_staging/receipts/exists-check.json"
    _REQUEST_ID = "exists-check"
    _CONTEXT = {"org_id": "1234567"}

    def test_s3_key_exists_returns_true_when_object_present(self):
        """Test that a successful head/load means the receipt is already stored."""
        mock_object = MagicMock()
        with patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object):
            self.assertTrue(_s3_key_exists(self._REQUEST_ID, self._RECEIPT_KEY, self._CONTEXT))
        mock_object.load.assert_called_once_with()

    def test_s3_key_exists_missing_object_returns_false(self):
        """Test that missing-object S3 errors mean the receipt is not present."""
        for code in ("404", "NoSuchKey", "NotFound"):
            error = ClientError({"Error": {"Code": code}}, "HeadObject")
            mock_object = MagicMock()
            mock_object.load.side_effect = error
            with (
                patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
                patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
            ):
                self.assertFalse(_s3_key_exists(self._REQUEST_ID, self._RECEIPT_KEY, self._CONTEXT))
            mock_warning.assert_not_called()

    def test_s3_key_exists_s3_client_error_rewinds(self):
        """Test that other S3 read failures rewind the Kafka consumer."""
        error = ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")
        mock_object = MagicMock()
        mock_object.load.side_effect = error
        with (
            patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            with self.assertRaises(KafkaMsgHandlerError) as raised:
                _s3_key_exists(self._REQUEST_ID, self._RECEIPT_KEY, self._CONTEXT)
        self.assertIn("Unable to read ingress staging receipt.", str(raised.exception))
        mock_warning.assert_called_once()

    def test_s3_key_exists_endpoint_error_rewinds(self):
        """Test that endpoint connection errors rewind the Kafka consumer."""
        mock_object = MagicMock()
        mock_object.load.side_effect = EndpointConnectionError(endpoint_url="http://s3.example")
        with (
            patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            with self.assertRaises(KafkaMsgHandlerError) as raised:
                _s3_key_exists(self._REQUEST_ID, self._RECEIPT_KEY, self._CONTEXT)
        self.assertIn("Unable to read ingress staging receipt.", str(raised.exception))
        mock_warning.assert_called_once()


class ReadMarkerJsonTests(SimpleTestCase):
    """Tests for ingress staging marker reads from S3."""

    _MARKER_KEY = "data/ingress_staging/pending/marker-read.json"

    def _s3_object_with_body(self, body):
        mock_object = MagicMock()
        mock_object.get.return_value = {"Body": io.BytesIO(body)}
        return mock_object

    def test_read_marker_json_returns_parsed_document(self):
        """Test that a valid marker object is parsed and returned."""
        document = {"request_id": "marker-read", "s3_key": "data/ingress_staging/marker-read.tar.gz"}
        mock_object = self._s3_object_with_body(json.dumps(document).encode("utf-8"))
        with patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object):
            self.assertEqual(_read_marker_json(self._MARKER_KEY), document)

    def test_read_marker_json_missing_object_returns_none(self):
        """Test that missing-object S3 errors return None without treating them as fatal."""
        for code in ("404", "NoSuchKey", "NotFound"):
            error = ClientError({"Error": {"Code": code}}, "GetObject")
            mock_object = MagicMock()
            mock_object.get.side_effect = error
            with (
                patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
                patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
            ):
                self.assertIsNone(_read_marker_json(self._MARKER_KEY))
            mock_warning.assert_not_called()

    def test_read_marker_json_s3_client_error_returns_none(self):
        """Test that other S3 read failures return None."""
        error = ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        mock_object = MagicMock()
        mock_object.get.side_effect = error
        with (
            patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            self.assertIsNone(_read_marker_json(self._MARKER_KEY))
        mock_warning.assert_called_once()

    def test_read_marker_json_endpoint_error_returns_none(self):
        """Test that endpoint connection errors return None."""
        mock_object = MagicMock()
        mock_object.get.side_effect = EndpointConnectionError(endpoint_url="http://s3.example")
        with (
            patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            self.assertIsNone(_read_marker_json(self._MARKER_KEY))
        mock_warning.assert_called_once()

    def test_read_marker_json_invalid_json_returns_none(self):
        """Test that non-JSON marker bodies return None."""
        mock_object = self._s3_object_with_body(b"not-json")
        with (
            patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            self.assertIsNone(_read_marker_json(self._MARKER_KEY))
        mock_warning.assert_called_once()

    def test_read_marker_json_non_object_json_returns_none(self):
        """Test that JSON arrays are rejected."""
        mock_object = self._s3_object_with_body(json.dumps(["not", "a", "marker"]).encode("utf-8"))
        with (
            patch("masu.external.downloader.ocp.payload_landing.objects._s3_object", return_value=mock_object),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            self.assertIsNone(_read_marker_json(self._MARKER_KEY))
        mock_warning.assert_called_once()


class ListPendingMarkersTests(SimpleTestCase):
    """Tests for listing pending ingress staging markers on S3."""

    _PREFIX = _pending_marker_prefix()

    @staticmethod
    def _object_summary(key, last_modified):
        summary = MagicMock()
        summary.key = key
        summary.last_modified = last_modified
        return summary

    def _bucket_listing(self, summaries):
        mock_filter = MagicMock()
        mock_filter.__iter__ = MagicMock(return_value=iter(summaries))
        mock_objects = MagicMock()
        mock_objects.filter.return_value = mock_filter
        mock_bucket = MagicMock()
        mock_bucket.objects = mock_objects
        mock_resource = MagicMock()
        mock_resource.Bucket.return_value = mock_bucket
        return mock_resource, mock_objects

    def test_list_pending_markers_returns_keys_and_oldest(self):
        """Test that .json keys are collected and the oldest LastModified is returned."""
        older = timezone.now() - timedelta(hours=2)
        newer = timezone.now() - timedelta(minutes=5)
        summaries = [
            self._object_summary(f"{self._PREFIX}older.json", older),
            self._object_summary(f"{self._PREFIX}scratch.tmp", newer),
            self._object_summary(f"{self._PREFIX}newer.json", newer),
        ]
        mock_resource, mock_objects = self._bucket_listing(summaries)
        with patch(
            "masu.external.downloader.ocp.payload_landing.objects.get_s3_resource",
            return_value=mock_resource,
        ):
            keys, oldest = _list_pending_markers(10)

        mock_objects.filter.assert_called_once_with(Prefix=self._PREFIX)
        self.assertCountEqual(
            keys,
            [f"{self._PREFIX}older.json", f"{self._PREFIX}newer.json"],
        )
        self.assertEqual(oldest, older)

    def test_list_pending_markers_stops_at_limit(self):
        """Test that listing returns at most ``limit`` marker keys."""
        summaries = [
            self._object_summary(f"{self._PREFIX}one.json", timezone.now()),
            self._object_summary(f"{self._PREFIX}two.json", timezone.now()),
            self._object_summary(f"{self._PREFIX}three.json", timezone.now()),
        ]
        mock_resource, _mock_objects = self._bucket_listing(summaries)
        with patch(
            "masu.external.downloader.ocp.payload_landing.objects.get_s3_resource",
            return_value=mock_resource,
        ):
            keys, _oldest = _list_pending_markers(2)

        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], f"{self._PREFIX}one.json")
        self.assertEqual(keys[1], f"{self._PREFIX}two.json")

    def test_list_pending_markers_empty_bucket(self):
        """Test that an empty listing returns no keys and no oldest timestamp."""
        mock_resource, _mock_objects = self._bucket_listing([])
        with patch(
            "masu.external.downloader.ocp.payload_landing.objects.get_s3_resource",
            return_value=mock_resource,
        ):
            keys, oldest = _list_pending_markers(5)

        self.assertEqual(keys, [])
        self.assertIsNone(oldest)

    def test_list_pending_markers_client_error_returns_none(self):
        """Test that S3 list failures return None."""
        error = ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2")
        mock_objects = MagicMock()
        mock_objects.filter.side_effect = error
        mock_bucket = MagicMock()
        mock_bucket.objects = mock_objects
        mock_resource = MagicMock()
        mock_resource.Bucket.return_value = mock_bucket
        with (
            patch(
                "masu.external.downloader.ocp.payload_landing.objects.get_s3_resource",
                return_value=mock_resource,
            ),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            self.assertIsNone(_list_pending_markers(5))
        mock_warning.assert_called_once()

    def test_list_pending_markers_endpoint_error_returns_none(self):
        """Test that endpoint connection errors return None."""
        mock_objects = MagicMock()
        mock_objects.filter.side_effect = EndpointConnectionError(endpoint_url="http://s3.example")
        mock_bucket = MagicMock()
        mock_bucket.objects = mock_objects
        mock_resource = MagicMock()
        mock_resource.Bucket.return_value = mock_bucket
        with (
            patch(
                "masu.external.downloader.ocp.payload_landing.objects.get_s3_resource",
                return_value=mock_resource,
            ),
            patch("masu.external.downloader.ocp.payload_landing.objects.LOG.warning") as mock_warning,
        ):
            self.assertIsNone(_list_pending_markers(5))
        mock_warning.assert_called_once()


class InboxTarKeySecurityTests(SimpleTestCase):
    """Security tests for _inbox_tar_key path-component sanitization."""

    def test_cluster_id_path_traversal_raises(self):
        """cluster_id containing path separators is rejected by validate_safe_path_component."""
        with self.assertRaises(ValueError):
            _inbox_tar_key(org_id="1234567", cluster_id="../../evil", request_id="req-abc")

    def test_cluster_id_absolute_path_raises(self):
        """An absolute path in cluster_id is rejected."""
        with self.assertRaises(ValueError):
            _inbox_tar_key(org_id="1234567", cluster_id="/etc/passwd", request_id="req-abc")

    def test_org_id_path_traversal_raises(self):
        """org_id containing path separators is rejected by validate_safe_path_component."""
        with self.assertRaises(ValueError):
            _inbox_tar_key(org_id="../admin", cluster_id="cluster-1", request_id="req-abc")

    def test_safe_cluster_id_produces_expected_key(self):
        """Valid org_id and cluster_id produce the correct S3 key."""
        key = _inbox_tar_key(org_id="1234567", cluster_id="cluster-1", request_id="req!@#abc")
        # request_id non-alphanum chars stripped; org_id and cluster_id preserved as-is.
        self.assertTrue(key.startswith("data/ingress_staging/1234567/cluster-1/"), key)
