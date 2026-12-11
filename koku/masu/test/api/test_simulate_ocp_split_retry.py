#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Tests for simulate_ocp_split_retry Masu endpoint."""
from http import HTTPStatus
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APIRequestFactory

from masu.api.simulate_ocp_split_retry import _parse_daily_stem
from masu.api.simulate_ocp_split_retry import simulate_ocp_split_retry
from masu.test import MasuTestCase
from reporting_common.models import CostUsageReportManifest


class SimulateOcpSplitRetryTests(MasuTestCase):
    """Unit tests for POST /simulate_ocp_split_retry/."""

    def setUp(self):
        super().setUp()
        self.factory = APIRequestFactory()
        self.manifest = CostUsageReportManifest.objects.filter(provider=self.ocp_provider).first()
        self.assertIsNotNone(self.manifest)
        CostUsageReportManifest.objects.filter(id=self.manifest.id).update(
            operator_daily_reports=True,
            s3_parquet_cleared=True,
            s3_parquet_cleared_tracker={"pod_usage.2023-01-01": True},
        )
        self.manifest.refresh_from_db()

    def _post(self, query: str = ""):
        return simulate_ocp_split_retry(self.factory.post(f"/simulate_ocp_split_retry/{query}"))

    @override_settings(DEBUG=False, IQE_TEST_RUN=False)
    def test_unavailable_without_debug_or_iqe(self):
        response = self._post(f"?provider_uuid={self.ocp_provider_uuid}")
        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)

    @override_settings(DEBUG=True)
    def test_requires_provider_uuid(self):
        response = self._post()
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("provider_uuid", response.data["error"])

    @override_settings(DEBUG=True)
    def test_rejects_non_ocp_provider(self):
        response = self._post(f"?provider_uuid={self.aws_provider_uuid}")
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("OCP", response.data["error"])

    @override_settings(DEBUG=True)
    def test_rejects_unknown_provider(self):
        response = self._post(f"?provider_uuid={uuid4()}")
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)

    @override_settings(DEBUG=True)
    @patch("masu.api.simulate_ocp_split_retry.update_summary_tables")
    @patch("masu.api.simulate_ocp_split_retry._reprocess_sibling_csv")
    @patch("masu.api.simulate_ocp_split_retry.delete_s3_objects")
    @patch("masu.api.simulate_ocp_split_retry._collect_split_keys")
    def test_happy_path_clears_tracker_deletes_and_reprocesses(
        self, mock_collect, mock_delete, mock_reprocess, mock_summary
    ):
        day = self.dh.today.date()
        day_str = day.strftime("%Y-%m-%d")
        mid = self.manifest.id
        parquet_key = f"data/parquet/.../pod_usage.{day_str}.{mid}.1_0.parquet"
        csv_key = f"data/csv/.../pod_usage.{day_str}.{mid}.1.csv"
        mock_collect.return_value = ([parquet_key], [csv_key], "14")
        mock_reprocess.return_value = {"file": f"pod_usage.{day_str}.{mid}.1.csv", "status": "reprocessed"}
        mock_summary.s.return_value.apply_async.return_value = MagicMock(__str__=lambda s: "task-1")

        response = self._post(
            f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={mid}&start_date={day_str}"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK, response.data)
        self.assertTrue(response.data["cleared_tracker_reset"])
        self.assertEqual(response.data["deleted_parquet_keys"], [parquet_key])
        self.assertEqual(len(response.data["reprocessed"]), 1)
        self.assertEqual(response.data["reprocessed"][0]["status"], "reprocessed")
        self.assertEqual(response.data["reportnumhours"], "14")
        mock_delete.assert_called_once()
        mock_reprocess.assert_called_once()

        self.manifest.refresh_from_db()
        self.assertFalse(self.manifest.s3_parquet_cleared)
        self.assertEqual(self.manifest.s3_parquet_cleared_tracker, {})

    @override_settings(DEBUG=True)
    def test_rejects_non_daily_manifest(self):
        CostUsageReportManifest.objects.filter(id=self.manifest.id).update(operator_daily_reports=False)
        response = self._post(
            f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={self.manifest.id}"
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("operator_daily_reports", response.data["error"])

    @override_settings(IQE_TEST_RUN=True, DEBUG=False)
    @patch("masu.api.simulate_ocp_split_retry.update_summary_tables")
    @patch("masu.api.simulate_ocp_split_retry._collect_split_keys", return_value=([], [], None))
    def test_available_with_iqe_test_run(self, _mock_collect, mock_summary):
        mock_summary.s.return_value.apply_async.return_value = MagicMock(__str__=lambda s: "task-2")
        response = self._post(
            f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={self.manifest.id}"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK, response.data)


class ParseDailyStemTests(MasuTestCase):
    """Filename parsing for daily split counters."""

    def test_parse_csv_and_parquet_part(self):
        csv_match = _parse_daily_stem("pod_usage.2026-11-27.75.1.csv")
        self.assertIsNotNone(csv_match)
        self.assertEqual(csv_match.group("counter"), "1")
        self.assertEqual(csv_match.group("manifest_id"), "75")

        pq_match = _parse_daily_stem("pod_usage.2026-11-27.75.1_0.parquet")
        self.assertIsNotNone(pq_match)
        self.assertEqual(pq_match.group("counter"), "1")

        self.assertIsNone(_parse_daily_stem("random_file.csv"))
