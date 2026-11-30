"""Tests for the BigQuery REST client."""
import datetime
from unittest.mock import call
from unittest.mock import MagicMock

from django.test import SimpleTestCase

from providers.gcp.bigquery_rest import BigQueryRESTClient


class BigQueryRESTClientTest(SimpleTestCase):
    """Tests for BigQuery REST response decoding."""

    def test_decode_timestamp_formats(self):
        """Decode REST epoch seconds precisely and retain ISO timestamp support."""
        cases = (
            (
                "1704067200.123456",
                datetime.datetime(2024, 1, 1, 0, 0, 0, 123456, tzinfo=datetime.timezone.utc),
            ),
            (
                "2024-01-01T00:00:00.123456Z",
                datetime.datetime(2024, 1, 1, 0, 0, 0, 123456, tzinfo=datetime.timezone.utc),
            ),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                actual = BigQueryRESTClient._decode_scalar({"type": "TIMESTAMP"}, value)
                self.assertEqual(actual, expected)

    def test_query_polls_and_pages_with_job_location(self):
        """Keep job location when polling incomplete results and reading another page."""
        client = BigQueryRESTClient.__new__(BigQueryRESTClient)
        client.project_id = "project"
        client.service = MagicMock()
        client._execute = MagicMock(
            side_effect=[
                {
                    "jobComplete": False,
                    "jobReference": {"jobId": "job-123", "projectId": "project", "location": "US"},
                    "location": "US",
                },
                {
                    "jobComplete": True,
                    "jobReference": {"jobId": "job-123", "projectId": "project"},
                    "schema": {"fields": [{"name": "count", "type": "INTEGER"}]},
                    "rows": [{"f": [{"v": "1"}]}],
                    "pageToken": "next-page",
                },
                {"rows": [{"f": [{"v": "2"}]}]},
            ]
        )

        rows = list(client.query("SELECT count"))

        self.assertEqual([row.get("count") for row in rows], [1, 2])
        self.assertEqual(
            client.service.jobs.return_value.getQueryResults.call_args_list,
            [
                call(
                    projectId="project",
                    jobId="job-123",
                    timeoutMs=10000,
                    maxResults=1000,
                    location="US",
                ),
                call(
                    projectId="project",
                    jobId="job-123",
                    pageToken="next-page",
                    maxResults=1000,
                    location="US",
                ),
            ],
        )

    def test_iter_query_rows_decodes_date_and_datetime(self):
        """Decode DATE and DATETIME values while turning REST rows into Python values."""
        client = BigQueryRESTClient.__new__(BigQueryRESTClient)
        schema = [
            {"name": "usage_date", "type": "DATE"},
            {"name": "export_time", "type": "DATETIME"},
        ]
        response = {"rows": [{"f": [{"v": "2024-01-01"}, {"v": "2024-01-01 12:34:56.123456"}]}]}

        rows = list(client._iter_query_rows(response, {"jobId": "job-123"}, schema, None))

        self.assertEqual(rows[0].get("usage_date"), datetime.date(2024, 1, 1))
        self.assertEqual(rows[0].get("export_time"), datetime.datetime(2024, 1, 1, 12, 34, 56, 123456))
