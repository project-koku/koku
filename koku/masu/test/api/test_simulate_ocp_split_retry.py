#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Tests for simulate_ocp_split_retry Masu endpoint."""
import tempfile
from http import HTTPStatus
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APIRequestFactory

from masu.api import simulate_ocp_split_retry as mod
from masu.api.simulate_ocp_split_retry import _clear_parquet_cleared_tracker
from masu.api.simulate_ocp_split_retry import _collect_split_keys
from masu.api.simulate_ocp_split_retry import _parse_daily_stem
from masu.api.simulate_ocp_split_retry import _reprocess_sibling_csv
from masu.api.simulate_ocp_split_retry import _resolve_manifest
from masu.api.simulate_ocp_split_retry import _schema_for_provider
from masu.api.simulate_ocp_split_retry import simulate_ocp_split_retry
from masu.processor.parquet.parquet_report_processor import ReportsAlreadyProcessed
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
    def test_rejects_missing_manifest(self):
        response = self._post(f"?provider_uuid={self.ocp_provider_uuid}&manifest_id=999999999")
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("manifest not found", response.data["error"])

    @override_settings(DEBUG=True)
    def test_rejects_invalid_start_date(self):
        response = self._post(
            f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={self.manifest.id}&start_date=not-a-date"
        )
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("start_date", response.data["error"])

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

        response = self._post(f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={mid}&start_date={day_str}")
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
    @patch("masu.api.simulate_ocp_split_retry.update_summary_tables")
    @patch("masu.api.simulate_ocp_split_retry._reprocess_sibling_csv")
    @patch("masu.api.simulate_ocp_split_retry.delete_s3_objects")
    @patch("masu.api.simulate_ocp_split_retry._collect_split_keys")
    def test_requires_reportnumhours_when_part_zero_missing(
        self, mock_collect, mock_delete, mock_reprocess, mock_summary
    ):
        """On-prem often has no part-zero parquet; do not invent hours coverage."""
        day = self.dh.today.date()
        day_str = day.strftime("%Y-%m-%d")
        mid = self.manifest.id
        csv_key = f"data/csv/.../pod_usage.{day_str}.{mid}.1.csv"
        mock_collect.return_value = ([], [csv_key], None)

        response = self._post(f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={mid}&start_date={day_str}")
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("reportnumhours", response.data["error"])
        mock_delete.assert_not_called()
        mock_reprocess.assert_not_called()
        mock_summary.s.assert_not_called()
        self.manifest.refresh_from_db()
        self.assertTrue(self.manifest.s3_parquet_cleared)

    @override_settings(DEBUG=True)
    @patch("masu.api.simulate_ocp_split_retry.update_summary_tables")
    @patch("masu.api.simulate_ocp_split_retry._reprocess_sibling_csv")
    @patch("masu.api.simulate_ocp_split_retry.delete_s3_objects")
    @patch("masu.api.simulate_ocp_split_retry._collect_split_keys")
    def test_uses_reportnumhours_query_param_when_part_zero_missing(
        self, mock_collect, mock_delete, mock_reprocess, mock_summary
    ):
        day = self.dh.today.date()
        day_str = day.strftime("%Y-%m-%d")
        mid = self.manifest.id
        csv_key = f"data/csv/.../pod_usage.{day_str}.{mid}.1.csv"
        mock_collect.return_value = ([], [csv_key], None)
        mock_reprocess.return_value = {"file": Path(csv_key).name, "status": "reprocessed"}
        mock_summary.s.return_value.apply_async.return_value = MagicMock(__str__=lambda s: "task-hours")

        response = self._post(
            f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={mid}" f"&start_date={day_str}&reportnumhours=14"
        )
        self.assertEqual(response.status_code, HTTPStatus.OK, response.data)
        self.assertEqual(response.data["reportnumhours"], "14")
        mock_reprocess.assert_called_once()
        self.assertEqual(mock_reprocess.call_args.kwargs["reportnumhours"], "14")

    @override_settings(DEBUG=True)
    def test_rejects_non_daily_manifest(self):
        CostUsageReportManifest.objects.filter(id=self.manifest.id).update(operator_daily_reports=False)
        response = self._post(f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={self.manifest.id}")
        self.assertEqual(response.status_code, HTTPStatus.BAD_REQUEST)
        self.assertIn("operator_daily_reports", response.data["error"])

    @override_settings(IQE_TEST_RUN=True, DEBUG=False)
    @patch("masu.api.simulate_ocp_split_retry.update_summary_tables")
    @patch("masu.api.simulate_ocp_split_retry._collect_split_keys", return_value=([], [], None))
    def test_available_with_iqe_test_run(self, _mock_collect, mock_summary):
        mock_summary.s.return_value.apply_async.return_value = MagicMock(__str__=lambda s: "task-2")
        response = self._post(f"?provider_uuid={self.ocp_provider_uuid}&manifest_id={self.manifest.id}")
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

        daily_match = _parse_daily_stem("pod_usage.2026-11-27.75.1_daily_0.parquet")
        self.assertIsNotNone(daily_match)
        self.assertEqual(daily_match.group("counter"), "1")
        self.assertEqual(daily_match.group("manifest_id"), "75")

        self.assertIsNone(_parse_daily_stem("random_file.csv"))


class SchemaAndManifestHelperTests(MasuTestCase):
    """Helper coverage for schema/manifest resolution."""

    def test_schema_for_provider_prefers_account_schema_name(self):
        provider = MagicMock()
        provider.account = {"schema_name": "acct_schema"}
        provider.customer.schema_name = "customer_schema"
        self.assertEqual(_schema_for_provider(provider), "acct_schema")

    def test_schema_for_provider_falls_back_to_customer(self):
        provider = MagicMock()
        provider.account = {}
        provider.customer.schema_name = "customer_schema"
        self.assertEqual(_schema_for_provider(provider), "customer_schema")

    def test_resolve_manifest_by_id_and_latest(self):
        manifest = CostUsageReportManifest.objects.filter(provider=self.ocp_provider).first()
        self.assertIsNotNone(manifest)
        found = _resolve_manifest(str(self.ocp_provider_uuid), str(manifest.id))
        self.assertEqual(found.id, manifest.id)

        latest = _resolve_manifest(str(self.ocp_provider_uuid), None)
        self.assertIsNotNone(latest)

        self.assertIsNone(_resolve_manifest(str(self.ocp_provider_uuid), "not-an-int"))
        self.assertIsNone(_resolve_manifest(str(self.ocp_provider_uuid), "999999999"))

    def test_clear_parquet_cleared_tracker(self):
        manifest = CostUsageReportManifest.objects.filter(provider=self.ocp_provider).first()
        CostUsageReportManifest.objects.filter(id=manifest.id).update(
            s3_parquet_cleared=True,
            s3_parquet_cleared_tracker={"x": True},
        )
        manifest.refresh_from_db()
        _clear_parquet_cleared_tracker(manifest)
        manifest.refresh_from_db()
        self.assertFalse(manifest.s3_parquet_cleared)
        self.assertEqual(manifest.s3_parquet_cleared_tracker, {})


class S3HelperTests(MasuTestCase):
    """Thin wrappers around S3 resource helpers."""

    @patch("masu.api.simulate_ocp_split_retry._get_s3_objects")
    def test_list_keys_for_prefix(self, mock_get):
        mock_get.return_value = [MagicMock(key="a/b.csv"), MagicMock(key="a/c.parquet")]
        self.assertEqual(mod._list_keys_for_prefix("a/"), ["a/b.csv", "a/c.parquet"])
        mock_get.assert_called_once_with("a/")

    @patch("masu.api.simulate_ocp_split_retry.get_s3_resource")
    def test_s3_object_metadata(self, mock_resource):
        mock_obj = MagicMock()
        mock_obj.metadata = {"reportnumhours": "12"}
        mock_resource.return_value.Object.return_value = mock_obj
        self.assertEqual(mod._s3_object_metadata("key"), {"reportnumhours": "12"})

    @patch("masu.api.simulate_ocp_split_retry.get_s3_resource")
    def test_download_s3_key(self, mock_resource):
        mock_obj = MagicMock()
        mock_resource.return_value.Object.return_value = mock_obj
        with tempfile.TemporaryDirectory(prefix="simulate-ocp-split-") as tmp:
            dest = Path(tmp) / "nested" / "file.csv"
            mod._download_s3_key("s3/key.csv", dest)
            self.assertTrue(dest.parent.is_dir())
        mock_obj.download_file.assert_called_once_with(str(dest))


class CollectSplitKeysTests(MasuTestCase):
    """Unit tests for sibling parquet/CSV discovery."""

    @patch("masu.api.simulate_ocp_split_retry._s3_object_metadata")
    @patch("masu.api.simulate_ocp_split_retry._list_keys_for_prefix")
    @patch("masu.api.simulate_ocp_split_retry.get_path_prefix")
    def test_collect_split_keys_keeps_part_zero_deletes_siblings(self, mock_prefix, mock_list_keys, mock_metadata):
        day = self.dh.today.date()
        day_str = day.strftime("%Y-%m-%d")
        mid = 75
        mock_prefix.side_effect = [
            "parquet/prefix",
            "parquet/daily/prefix",
            "csv/prefix",
        ]
        parquet_keys = [
            f"parquet/prefix/pod_usage.{day_str}.{mid}.0_0.parquet",
            f"parquet/prefix/pod_usage.{day_str}.{mid}.1_0.parquet",
            f"parquet/daily/prefix/pod_usage.{day_str}.{mid}.1_daily_0.parquet",
            f"parquet/prefix/storage_usage.{day_str}.{mid}.1_0.parquet",  # wrong report type
            f"parquet/prefix/pod_usage.{day_str}.999.1_0.parquet",  # wrong manifest
            "parquet/prefix/not-a-split.parquet",
        ]
        csv_keys = [
            f"csv/prefix/pod_usage.{day_str}.{mid}.0.csv",
            f"csv/prefix/pod_usage.{day_str}.{mid}.1.csv",
            f"csv/prefix/pod_usage.{day_str}.{mid}.2.csv.gz",  # not .csv
        ]

        def list_side_effect(prefix):
            if prefix == "parquet/prefix":
                return [k for k in parquet_keys if k.startswith("parquet/prefix/")]
            if prefix == "parquet/daily/prefix":
                return [k for k in parquet_keys if k.startswith("parquet/daily/prefix/")]
            return csv_keys

        mock_list_keys.side_effect = list_side_effect
        mock_metadata.return_value = {"reportnumhours": "18"}

        parquet_to_delete, sibling_csvs, hours = _collect_split_keys(
            self.schema, str(self.ocp_provider_uuid), day, mid, "pod_usage"
        )

        self.assertEqual(hours, "18")
        self.assertEqual(
            parquet_to_delete,
            [
                f"parquet/prefix/pod_usage.{day_str}.{mid}.1_0.parquet",
                f"parquet/daily/prefix/pod_usage.{day_str}.{mid}.1_daily_0.parquet",
            ],
        )
        self.assertEqual(sibling_csvs, [f"csv/prefix/pod_usage.{day_str}.{mid}.1.csv"])
        mock_metadata.assert_called_once()

    @patch("masu.api.simulate_ocp_split_retry._list_keys_for_prefix", return_value=[])
    @patch("masu.api.simulate_ocp_split_retry.get_path_prefix", return_value=None)
    def test_collect_split_keys_handles_empty_prefixes(self, _mock_prefix, _mock_list):
        day = self.dh.today.date()
        parquet_to_delete, sibling_csvs, hours = _collect_split_keys(
            self.schema, str(self.ocp_provider_uuid), day, 1, "pod_usage"
        )
        self.assertEqual(parquet_to_delete, [])
        self.assertEqual(sibling_csvs, [])
        self.assertIsNone(hours)


class ReprocessSiblingCsvTests(MasuTestCase):
    """Unit tests for sibling CSV download + convert paths."""

    @patch("masu.api.simulate_ocp_split_retry.ParquetReportProcessor")
    @patch("masu.api.simulate_ocp_split_retry._download_s3_key")
    def test_reprocess_success(self, mock_download, mock_processor_cls):
        day = self.dh.today.date()
        mock_processor_cls.return_value.process.return_value = None
        result = _reprocess_sibling_csv(
            schema_name=self.schema,
            provider_uuid=str(self.ocp_provider_uuid),
            manifest_id=1,
            start_date=day,
            csv_key="path/pod_usage.2024-01-15.1.1.csv",
            reportnumhours="24",
            tracing_id="trace",
        )
        self.assertEqual(result["status"], "reprocessed")
        mock_download.assert_called_once()
        mock_processor_cls.return_value.process.assert_called_once()

    @patch("masu.api.simulate_ocp_split_retry._download_s3_key", side_effect=RuntimeError("boom"))
    def test_reprocess_download_error(self, _mock_download):
        day = self.dh.today.date()
        result = _reprocess_sibling_csv(
            schema_name=self.schema,
            provider_uuid=str(self.ocp_provider_uuid),
            manifest_id=1,
            start_date=day,
            csv_key="path/pod_usage.2024-01-15.1.1.csv",
            reportnumhours="24",
            tracing_id="trace",
        )
        self.assertEqual(result["status"], "download_error")
        self.assertIn("RuntimeError", result["error"])

    @patch("masu.api.simulate_ocp_split_retry.ParquetReportProcessor")
    @patch("masu.api.simulate_ocp_split_retry._download_s3_key")
    def test_reprocess_skipped_already_processed(self, _mock_download, mock_processor_cls):
        day = self.dh.today.date()
        mock_processor_cls.return_value.process.side_effect = ReportsAlreadyProcessed()
        result = _reprocess_sibling_csv(
            schema_name=self.schema,
            provider_uuid=str(self.ocp_provider_uuid),
            manifest_id=1,
            start_date=day,
            csv_key="path/pod_usage.2024-01-15.1.1.csv",
            reportnumhours="24",
            tracing_id="trace",
        )
        self.assertEqual(result["status"], "skipped_already_processed")

    @patch("masu.api.simulate_ocp_split_retry.ParquetReportProcessor")
    @patch("masu.api.simulate_ocp_split_retry._download_s3_key")
    def test_reprocess_process_error(self, _mock_download, mock_processor_cls):
        day = self.dh.today.date()
        mock_processor_cls.return_value.process.side_effect = ValueError("bad frame")
        result = _reprocess_sibling_csv(
            schema_name=self.schema,
            provider_uuid=str(self.ocp_provider_uuid),
            manifest_id=1,
            start_date=day,
            csv_key="path/pod_usage.2024-01-15.1.1.csv",
            reportnumhours="24",
            tracing_id="trace",
        )
        self.assertEqual(result["status"], "process_error")
        self.assertIn("ValueError", result["error"])
