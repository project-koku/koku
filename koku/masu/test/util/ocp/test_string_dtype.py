#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Verify OCP ingestion with each deployment's pandas string backend."""
import tarfile
import tempfile
from pathlib import Path

import pandas as pd
from django.conf import settings
from django.test import override_settings
from django.test import SimpleTestCase

from masu.util.ocp.common import get_string_dtype


class OCPStringDtypeTest(SimpleTestCase):
    """Keep nullable strings available without PyArrow in on-prem images."""

    @override_settings(ONPREM=True)
    def test_onprem_uses_python_strings(self):
        dtype = get_string_dtype()
        self.assertEqual(dtype.storage, "python")
        values = pd.Series(["worker-1", None, "", "wørker-2"], dtype=dtype)
        self.assertTrue(pd.isna(values.iloc[1]))
        self.assertEqual(values.iloc[2], "")
        self.assertEqual(values.str.upper().iloc[3], "WØRKER-2")

    @override_settings(ONPREM=False)
    def test_saas_keeps_arrow_strings(self):
        self.assertEqual(get_string_dtype().storage, "pyarrow")

    @override_settings(ONPREM=True)
    def test_onprem_csv_preserves_identifiers_nulls_and_unicode(self):
        from masu.processor.ocp.staged_payloads.processing import get_data_frame

        csv = (
            "node,namespace,pod,resource_id\n"
            "worker-1,ns-1,pod-1,001\n"
            "worker-2,ns-1,,002\n"
            "wørker-3,ns-2,pod-3,003\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.csv"
            path.write_text(csv, encoding="utf-8")
            frame = get_data_frame(path)
            self.assertEqual(frame.shape, (3, 4))
            self.assertEqual({dtype.storage for dtype in frame.dtypes}, {"python"})
            self.assertEqual(frame["resource_id"].tolist(), ["001", "002", "003"])
            self.assertTrue(pd.isna(frame.iloc[1]["pod"]))
            self.assertEqual(frame.iloc[2]["node"], "wørker-3")
            self.assertEqual(path.read_text(encoding="utf-8"), csv)

    def test_aggregates_real_storage_payload(self):
        from masu.util.ocp.ocp_post_processor import OCPPostProcessor

        path = Path(__file__).resolve().parents[2] / "data" / "ocp" / "payload.tar.gz"
        processor = OCPPostProcessor("test_schema", "storage_usage")
        with tarfile.open(path) as archive:
            member = next(member for member in archive.getmembers() if member.name.endswith("_storage.csv"))
            with archive.extractfile(member) as source:
                columns = pd.read_csv(source, nrows=0).columns
            converters, kwargs = processor.get_column_converters(columns, {})
            with archive.extractfile(member) as source:
                frame = pd.read_csv(source, converters=converters, **kwargs)

        daily = processor._generate_daily_data(frame)
        self.assertFalse(daily.empty)
        expected_usage = frame["persistentvolumeclaim_usage_byte_seconds"].sum()
        self.assertAlmostEqual(
            daily["persistentvolumeclaim_usage_byte_seconds"].sum(),
            expected_usage,
            delta=abs(expected_usage) * 1e-12,
        )
        expected_storage = "python" if settings.ONPREM else "pyarrow"
        for column in ("node", "csi_driver", "csi_volume_handle"):
            with self.subTest(column=column):
                self.assertEqual(daily[column].dtype.storage, expected_storage)
                self.assertTrue(daily[column].isna().all())
