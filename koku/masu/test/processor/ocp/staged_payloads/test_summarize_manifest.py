#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test which days are summarized after an OCP payload is processed."""
import tempfile
from datetime import datetime
from datetime import time
from datetime import timedelta
from datetime import timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from api.utils import DateHelper
from masu.processor.ocp.staged_payloads import processing
from masu.processor.tasks import summarize_reports
from masu.test import MasuTestCase
from reporting_common.models import CostUsageReportManifest

PROCESSING = "masu.processor.ocp.staged_payloads.processing"


class SummarizeManifestDaysTest(MasuTestCase):
    """Every day written from an upload must be summarized, whatever range the manifest claims."""

    def setUp(self):
        """Create a manifest without any split files."""
        super().setUp()
        self.this_month = DateHelper().this_month_start.date()
        self.last_month = DateHelper().last_month_start.date()
        self.last_month_end = self.this_month - timedelta(days=1)
        self.manifest = CostUsageReportManifest.objects.create(
            assembly_id="summarize-days",
            provider_id=self.ocp_provider_uuid,
            billing_period_start_datetime=DateHelper().last_month_start,
            num_total_files=1,
            operator_daily_reports=True,
        )

    def _split(self, report_type, days):
        """Split a CSV with one row per day, in the given row order, and return its report meta."""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, f"{report_type}.csv")
            pd.DataFrame({"interval_start": [f"{day} 00:00:00 +0000 UTC" for day in days]}).to_csv(path, index=False)
            with patch(f"{PROCESSING}.utils.detect_type", return_value=(report_type, None)):
                split_files = processing.divide_csv_daily(path, self.manifest.id, {})
        return {
            "ocp_files_to_process": {
                item["filepath"].stem: {"meta_reportdatestart": str(item["date"].date())} for item in split_files
            }
        }

    def _summarized_ranges(self, file_metas, claimed_start, claimed_end):
        """Process the files and return the (start, end) dates queued for summary."""
        common = {
            "schema_name": self.schema,
            "manifest_id": self.manifest.id,
            "provider_uuid": self.ocp_provider_uuid,
            "provider_type": "OCP",
            "start": datetime.combine(claimed_start, time.min, tzinfo=timezone.utc),
            "end": datetime.combine(claimed_end, time(17, 59, 59), tzinfo=timezone.utc),
        }
        with (
            patch(f"{PROCESSING}.process_report", return_value=True),
            patch(f"{PROCESSING}.MANIFEST_ACCESSOR.manifest_ready_for_summary", return_value=True),
            patch(f"{PROCESSING}.summarize_reports.s") as queue_summary,
        ):
            processing.process_extracted_reports("request", [common | meta for meta in file_metas], "tracing")
        queue_summary.assert_called_once()
        with (
            patch(
                "masu.processor.tasks.ReportManifestDBAccessor.manifest_ready_for_summary",
                return_value=True,
            ),
            patch("masu.processor.tasks.update_summary_tables.s") as update,
        ):
            summarize_reports(*queue_summary.call_args.args)
        return [(call.kwargs["start_date"], call.kwargs["end_date"]) for call in update.call_args_list]

    def test_older_days_appended_after_claimed_day(self):
        """The operator appended missed hours, so the first and last row are both from the last day."""
        first, second, third = (self.last_month + timedelta(days=n) for n in (6, 7, 8))
        meta = self._split("pod_usage", [third, first, second, third])
        self.assertEqual(self._summarized_ranges([meta], third, third), [(first, third)])

    def test_days_only_in_later_file(self):
        """Labels for an older day must be summarized even when the first file does not have that day."""
        first, second = (self.last_month + timedelta(days=n) for n in (6, 7))
        metas = [self._split("pod_usage", [second]), self._split("namespace_labels", [first])]
        self.assertEqual(self._summarized_ranges(metas, second, second), [(first, second)])

    def test_one_file_per_month(self):
        """The operator writes one file per month, so no single file shows that the upload crosses months."""
        previous = [self.last_month_end - timedelta(days=1), self.last_month_end]
        metas = [self._split("pod_usage", previous), self._split("pod_usage", [self.this_month])]
        expected = [(previous[0], self.last_month_end), (self.this_month, self.this_month)]
        for name, ordered in (("older first", metas), ("newer first", metas[::-1])):
            with self.subTest(order=name):
                self.assertEqual(self._summarized_ranges(ordered, self.this_month, self.this_month), expected)

    def test_days_from_earlier_tarball(self):
        """A split payload is summarized from its last tarball, but covers the days of all of them."""
        first, second = (self.last_month + timedelta(days=n) for n in (6, 7))
        self._split("pod_usage", [first])
        meta = self._split("pod_usage", [second])
        self.assertEqual(self._summarized_ranges([meta], second, second), [(first, second)])

    def test_claimed_range_wider_than_files(self):
        """Days claimed by the manifest are still summarized when the files have fewer days."""
        first, second = (self.last_month + timedelta(days=n) for n in (6, 7))
        meta = self._split("pod_usage", [second])
        self.assertEqual(self._summarized_ranges([meta], first, second), [(first, second)])

    def test_operator_without_daily_reports(self):
        """Files that are not split carry the manifest date, which must not extend the claimed range."""
        meta = {"ocp_files_to_process": {"report": {"meta_reportdatestart": str(self.this_month)}}}
        ranges = self._summarized_ranges([meta], self.last_month_end, self.last_month_end)
        self.assertEqual(ranges, [(self.last_month_end, self.last_month_end)])
