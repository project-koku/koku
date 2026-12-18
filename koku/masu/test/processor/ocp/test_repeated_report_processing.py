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
from masu.processor import OCP_IDEMPOTENT_REPORT_PARTS_FLAG
from masu.processor.ocp.staged_payloads import processing
from masu.processor.parquet.parquet_report_processor import ParquetReportProcessor
from masu.test import MasuTestCase
from masu.util.ocp import common as ocp_utils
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
        # The daily CSV archive upload is not under test.
        csv_upload_patch = patch("masu.processor.ocp.staged_payloads.processing.copy_local_report_file_to_s3_bucket")
        csv_upload_patch.start()
        self.addCleanup(csv_upload_patch.stop)
        self.flags = {OCP_IDEMPOTENT_REPORT_PARTS_FLAG: True}
        flag_patch = patch(
            "masu.processor.ocp.staged_payloads.processing.is_feature_flag_enabled_by_schema",
            side_effect=lambda schema, flag, **kwargs: self.flags.get(flag, False),
        )
        flag_patch.start()
        self.addCleanup(flag_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.report_dir = Path(self.tmp.name)

    def _write_original_report(self, part=0):
        """Write one operator report file the way it is extracted from the payload."""
        name = f"{self.manifest.assembly_id}-cm-openshift-storage-usage-{self.day:%Y%m}.{part}.csv"
        path = self.report_dir / name
        _storage_report_frame(self.day).to_csv(path, index=False)
        return path

    def _payload_info(self, original_report):
        manifest = ocp_utils.Manifest(
            uuid=self.manifest.assembly_id,
            manifest_id=self.manifest.id,
            cluster_id=self.ocp_cluster_id,
            date=self.day,
            files=[original_report.name],
            hours_per_day={self.day_str: HOURS},
        )
        return ocp_utils.PayloadInfo(
            request_id=str(uuid.uuid4()),
            manifest=manifest,
            source_id=1,
            provider_uuid=self.ocp_provider_uuid,
            provider_type=Provider.PROVIDER_OCP,
            cluster_alias="test-cluster",
            account_id="10001",
            org_id="1234567",
            schema_name=self.schema,
            trino_schema=self.schema,
        )

    def _split(self, original_report):
        """Split the report into daily files the way extract_payload does."""
        return processing.create_daily_archives(self._payload_info(original_report), original_report, {})

    def _process(self, original_report):
        """One processing pass: daily split (create_daily_archives), then convert each daily file.

        The report processing task runs ParquetReportProcessor per daily file with the metadata
        create_daily_archives returns (ocp_files_to_process).
        """
        daily_files = self._split(original_report)
        for filepath, meta in daily_files.items():
            context = {
                "tracing_id": str(uuid.uuid4()),
                "start_date": self.day_str,
                "ocp_files_to_process": {filepath.stem: meta},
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
        return sorted(filepath.name for filepath in daily_files)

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

    def test_repeated_split_produces_the_same_daily_file_names(self):
        """A second split of the same report must name its daily files like the first one.

        The daily file name becomes the Parquet object name (SaaS), so a different name on the
        second pass means the second copy is stored next to the first instead of replacing it.
        """
        original = self._write_original_report()
        first = self._split(original)
        second = self._split(original)
        self.assertEqual(sorted(f.name for f in first), sorted(f.name for f in second))
        meta = next(iter(second.values()))
        self.assertEqual(meta["report_part"], processing.report_part_id(original))
        self.assertEqual(meta["source_file"], original.name)

    def test_split_without_flag_keeps_counter_names(self):
        """With the flag off, the daily file names keep the per-split counter (legacy behaviour)."""
        self.flags[OCP_IDEMPOTENT_REPORT_PARTS_FLAG] = False
        original = self._write_original_report()
        first = self._split(original)
        second = self._split(original)
        prefix = f"storage_usage.{self.day_str}.{self.manifest.id}"
        self.assertEqual([f.name for f in first], [f"{prefix}.0.csv"])
        self.assertEqual([f.name for f in second], [f"{prefix}.1.csv"])
        self.assertNotIn("report_part", next(iter(second.values())))

    def test_report_part_id_depends_on_the_file_name_only(self):
        """The part id ignores the per-attempt directory and differs between size-split files."""
        name = f"{self.manifest.assembly_id}-cm-openshift-storage-usage-{self.day:%Y%m}.0.csv"
        self.assertEqual(
            processing.report_part_id(Path("/tmp/a") / name), processing.report_part_id(Path("/tmp/b") / name)
        )
        self.assertNotEqual(
            processing.report_part_id(Path("/tmp/a") / name),
            processing.report_part_id(Path("/tmp/a") / name.replace(".0.csv", ".1.csv")),
        )
        self.assertRegex(processing.report_part_id(Path(name)), r"^[0-9a-f]{16}$")

    # The on-prem part of the fix (per-part delete under a session lock) needs the report_part
    # column, which comes in a separate migration PR; until then the rows are still duplicated.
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

    @override_settings(ONPREM=False)
    def test_saas_repeated_pass_prunes_leftover_chunks_of_the_part(self):
        """SaaS: chunks of the part that the repeated pass did not write are removed."""
        fake_s3 = FakeS3()
        for p in self._saas_patches(fake_s3):
            p.start()
            self.addCleanup(p.stop)

        original = self._write_original_report()
        self._process(original)
        after_first = fake_s3.keys_for(self.day_str)
        raw_key = next(key for key in after_first if "/daily/" not in key)
        leftover = raw_key.replace("_0.parquet", "_7.parquet")
        fake_s3.objects[leftover] = dict(fake_s3.objects[raw_key])

        self._process(original)
        self.assertNotIn(leftover, fake_s3.objects)
        self.assertEqual(fake_s3.keys_for(self.day_str), after_first)

    @override_settings(ONPREM=False)
    def test_saas_objects_carry_the_report_part(self):
        """SaaS: Parquet objects record the part id and the original report file name."""
        fake_s3 = FakeS3()
        for p in self._saas_patches(fake_s3):
            p.start()
            self.addCleanup(p.stop)

        original = self._write_original_report()
        self._process(original)
        for key in fake_s3.keys_for(self.day_str):
            self.assertEqual(fake_s3.objects[key]["reportpart"], processing.report_part_id(original))
            self.assertEqual(fake_s3.objects[key]["sourcefile"], original.name)
