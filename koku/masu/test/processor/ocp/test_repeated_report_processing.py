#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Reproducer for COST-8751: processing the same OCP report twice duplicates its usage data.

Production delivers the same payload more than once (redelivered or re-uploaded payloads,
retries after a failure). Every pass splits the report into daily files again, and the
daily file name carries a per-pass counter, so the second pass writes the same rows under
new names (SaaS) or appends them again (on-prem) instead of replacing the first copy.

These tests drive the real code from the daily split through the write, with only the
external stores replaced: the PostgreSQL test database is real, S3 is an in-memory fake.
"""
import tempfile
import unittest
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import sqlalchemy
from django.test import override_settings
from django_tenants.utils import schema_context
from model_bakery import baker

from api.provider.models import Provider
from api.utils import DateHelper
from masu.processor.ocp.staged_payloads import processing
from masu.processor.parquet.parquet_report_processor import ParquetReportProcessor
from masu.test import MasuTestCase
from reporting.provider.ocp.self_hosted_models import OCPStorageUsageLineItem
from reporting.provider.ocp.self_hosted_models import OCPStorageUsageLineItemDaily
from reporting_common.models import CostUsageReportManifest

PVCS = ("pvc-a", "pvc-b")
HOURS = 24


def _storage_report_frame(day):
    """Hourly storage usage rows for two PVCs over one day, in operator CSV format."""
    period_start = day.replace(day=1)
    period_end = (period_start + timedelta(days=32)).replace(day=1)
    fmt = "%Y-%m-%d %H:%M:%S +0000 UTC"
    rows = []
    for hour in range(HOURS):
        start = day + timedelta(hours=hour)
        for pvc in PVCS:
            rows.append(
                {
                    "report_period_start": period_start.strftime(fmt),
                    "report_period_end": period_end.strftime(fmt),
                    "interval_start": start.strftime(fmt),
                    "interval_end": (start + timedelta(minutes=59, seconds=59)).strftime(fmt),
                    "namespace": "namespace-a",
                    "pod": f"pod-{pvc}",
                    "persistentvolumeclaim": pvc,
                    "persistentvolume": f"pv-{pvc}",
                    "storageclass": "gp3",
                    "persistentvolumeclaim_capacity_bytes": 10 * 2**30,
                    "persistentvolumeclaim_capacity_byte_seconds": 10 * 2**30 * 3600,
                    "volume_request_storage_byte_seconds": 10 * 2**30 * 3600,
                    "persistentvolumeclaim_usage_byte_seconds": 5 * 2**30 * 3600,
                    "persistentvolume_labels": "label_app:test",
                    "persistentvolumeclaim_labels": "label_app:test",
                }
            )
    return pd.DataFrame(rows)


_real_create_engine = sqlalchemy.create_engine


def _create_engine_in_caller_transaction(*args, **kwargs):
    """Engine that leaves commit and rollback of the shared connection to the caller.

    The on-prem writer (write_to_self_hosted_table) hands Django's own connection to a new
    SQLAlchemy engine, which rolls back on first use and commits after the insert. Inside a
    test that rolls back the test's transaction and commits the rows permanently. Here the
    engine's commit and rollback are no-ops, so the rows stay in the test transaction, as
    they would if the writer used Django's cursor; the writes themselves are unchanged.
    """
    kwargs["pool_reset_on_return"] = None
    engine = _real_create_engine(*args, **kwargs)
    engine.dialect.do_commit = lambda dbapi_connection: None
    engine.dialect.do_rollback = lambda dbapi_connection: None
    return engine


class _FakeS3Object:
    def __init__(self, store, key):
        self.key = key
        self._store = store

    @property
    def metadata(self):
        return self._store[self.key]

    def Object(self):  # noqa: N802 - mirrors the boto3 ObjectSummary API
        return self


class _FakeS3Objects:
    def __init__(self, store):
        self._store = store

    def filter(self, Prefix):  # noqa: N803 - mirrors the boto3 API
        return [_FakeS3Object(self._store, key) for key in sorted(self._store) if key.startswith(Prefix)]


class _FakeS3Bucket:
    def __init__(self, store):
        self._store = store
        self.objects = _FakeS3Objects(store)

    def delete_objects(self, Delete):  # noqa: N803 - mirrors the boto3 API
        for item in Delete["Objects"]:
            self._store.pop(item["Key"], None)


class FakeS3:
    """In-memory S3 bucket: object key -> user metadata (lower-cased keys, as S3 returns them)."""

    def __init__(self):
        self.objects = {}

    def resource(self, *args, **kwargs):
        return self

    def Bucket(self, name):  # noqa: N802 - mirrors the boto3 API
        return _FakeS3Bucket(self.objects)

    def Object(self, bucket, key):  # noqa: N802 - mirrors the boto3 API
        return _FakeS3Object(self.objects, key)

    def upload(self, request_id, s3_path, file_name, data, metadata=None, context=None):
        self.objects[f"{s3_path}/{file_name}"] = {k.lower(): v for k, v in (metadata or {}).items()}

    def keys_for(self, day):
        return sorted(key for key in self.objects if f".{day}." in key.rsplit("/", 1)[-1])


class RepeatedReportProcessingTest(MasuTestCase):
    """Processing the same OCP report more than once must not duplicate its data (COST-8751)."""

    maxDiff = None

    def setUp(self):
        super().setUp()
        self.day = DateHelper().this_month_start.replace(tzinfo=None)
        self.day_str = self.day.strftime("%Y-%m-%d")
        self.manifest = baker.make(
            CostUsageReportManifest,
            provider_id=self.ocp_provider_uuid,
            assembly_id=str(uuid.uuid4()),
            cluster_id=self.ocp_cluster_id,
            operator_daily_reports=True,
            billing_period_start_datetime=self.day.replace(day=1),
            num_total_files=1,
            report_tracker={},
            s3_parquet_cleared_tracker={},
        )
        engine_patch = patch("sqlalchemy.create_engine", side_effect=_create_engine_in_caller_transaction)
        engine_patch.start()
        self.addCleanup(engine_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.report_dir = Path(self.tmp.name)

    def _write_original_report(self, part=0):
        """Write one operator report file the way it is extracted from the payload."""
        name = f"{self.manifest.assembly_id}-cm-openshift-storage-usage-{self.day:%Y%m}.{part}.csv"
        path = self.report_dir / name
        _storage_report_frame(self.day).to_csv(path, index=False)
        return path

    def _process(self, original_report):
        """One processing pass: split into daily files, then convert each daily file.

        Mirrors create_daily_archives (daily split and per-file metadata) followed by the
        report processing task, which runs ParquetReportProcessor per daily file.
        """
        daily_files = processing.divide_csv_daily(
            original_report,
            self.manifest.id,
            {self.day_str: HOURS},
            data_frame=processing.get_data_frame(original_report),
        )
        for daily_file in daily_files:
            filepath = daily_file["filepath"]
            context = {
                "tracing_id": str(uuid.uuid4()),
                "start_date": self.day_str,
                "ocp_files_to_process": {
                    filepath.stem: {
                        "meta_reportdatestart": str(daily_file["date"].date()),
                        "meta_reportnumhours": str(daily_file["num_hours"]),
                    }
                },
            }
            processor = ParquetReportProcessor(
                schema_name=self.schema,
                report_path=filepath,
                provider_uuid=self.ocp_provider_uuid,
                provider_type=Provider.PROVIDER_OCP,
                manifest_id=self.manifest.id,
                context=context,
            )
            self.assertTrue(processor.convert_to_parquet())
        return [daily_file["filepath"].name for daily_file in daily_files]

    def _onprem_row_counts(self):
        with schema_context(self.schema):
            raw = OCPStorageUsageLineItem.objects.filter(
                source=str(self.ocp_provider_uuid), usage_start=self.day.date()
            ).count()
            daily = OCPStorageUsageLineItemDaily.objects.filter(
                source=str(self.ocp_provider_uuid), usage_start=self.day.date()
            ).count()
        return raw, daily

    def _saas_patches(self, fake_s3):
        return [
            patch(
                "masu.processor.parquet.parquet_report_processor.copy_data_to_s3_bucket", side_effect=fake_s3.upload
            ),
            patch("masu.util.aws.common.get_s3_resource", side_effect=fake_s3.resource),
            patch("masu.util.ocp.common.get_s3_resource", side_effect=fake_s3.resource),
            patch.object(ParquetReportProcessor, "create_parquet_table"),
        ]

    # Fixed by the stable report part id (COST-8751 phase 2), which follows in a separate PR.
    @unittest.expectedFailure
    def test_repeated_split_produces_the_same_daily_file_names(self):
        """A second split of the same report must name its daily files like the first one.

        The daily file name becomes the Parquet object name (SaaS), so a different name on the
        second pass means the second copy is stored next to the first instead of replacing it.
        """
        original = self._write_original_report()
        frame = processing.get_data_frame(original)
        first = processing.divide_csv_daily(original, self.manifest.id, {self.day_str: HOURS}, data_frame=frame)
        second = processing.divide_csv_daily(original, self.manifest.id, {self.day_str: HOURS}, data_frame=frame)
        self.assertEqual([f["filepath"].name for f in first], [f["filepath"].name for f in second])

    # Fixed by the stable report part id (COST-8751 phase 2), which follows in a separate PR.
    @unittest.expectedFailure
    @override_settings(ONPREM=True)
    def test_onprem_processing_same_report_twice_does_not_duplicate_rows(self):
        """On-prem: the second pass must replace the first pass's rows, not add to them."""
        original = self._write_original_report()
        self._process(original)
        after_first = self._onprem_row_counts()
        self.assertEqual(after_first[0], HOURS * len(PVCS))

        self._process(original)
        self.assertEqual(self._onprem_row_counts(), after_first)

    # Fixed by the stable report part id (COST-8751 phase 2), which follows in a separate PR.
    @unittest.expectedFailure
    @override_settings(ONPREM=False)
    def test_saas_processing_same_report_twice_does_not_duplicate_objects(self):
        """SaaS: the second pass must overwrite the first pass's Parquet objects, not add new ones."""
        fake_s3 = FakeS3()
        patches = self._saas_patches(fake_s3)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        original = self._write_original_report()
        self._process(original)
        after_first = fake_s3.keys_for(self.day_str)
        self.assertTrue(after_first)

        self._process(original)
        self.assertEqual(fake_s3.keys_for(self.day_str), after_first)

    @override_settings(ONPREM=True)
    def test_onprem_size_split_siblings_are_both_kept(self):
        """Two size-split pieces of one report for the same day are different data: both stay."""
        self._process(self._write_original_report(part=0))
        self._process(self._write_original_report(part=1))
        self.assertEqual(self._onprem_row_counts()[0], 2 * HOURS * len(PVCS))

    @override_settings(ONPREM=False)
    def test_saas_size_split_siblings_are_both_kept(self):
        """Two size-split pieces of one report for the same day are different data: both stay."""
        fake_s3 = FakeS3()
        patches = self._saas_patches(fake_s3)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        self._process(self._write_original_report(part=0))
        after_first = fake_s3.keys_for(self.day_str)
        self._process(self._write_original_report(part=1))
        self.assertEqual(len(fake_s3.keys_for(self.day_str)), 2 * len(after_first))
