"""Tests for the BigQuery REST client."""
import datetime
import decimal
from unittest.mock import call
from unittest.mock import MagicMock
from unittest.mock import patch

import httplib2
from django.test import SimpleTestCase
from googleapiclient.errors import HttpError

from providers.gcp.bigquery_rest import BigQueryRESTClient
from providers.gcp.bigquery_rest import BigQueryRESTError
from providers.gcp.bigquery_rest import BigQueryRow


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
            (
                "2024-01-01T00:00:00.123456",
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
                    location="US",
                ),
                call(
                    projectId="project",
                    jobId="job-123",
                    pageToken="next-page",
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

    @patch("providers.gcp.bigquery_rest.discovery.build")
    @patch("providers.gcp.bigquery_rest.google.auth.default")
    def test_client_lists_tables_and_gets_table(self, mock_auth_default, mock_discovery_build):
        """Use default credentials and follow table-list pages."""
        credentials = MagicMock()
        mock_auth_default.return_value = (credentials, "default-project")
        service = MagicMock()
        mock_discovery_build.return_value = service

        first_page = MagicMock()
        first_page.execute.return_value = {
            "tables": [{"tableReference": {"tableId": "first"}}],
            "nextPageToken": "next-page",
        }
        second_page = MagicMock()
        second_page.execute.return_value = {"tables": [{"tableReference": {"tableId": "second"}}]}
        table_request = MagicMock()
        table_request.execute.return_value = {"tableReference": {"tableId": "selected"}}
        service.tables.return_value.list.side_effect = [first_page, second_page]
        service.tables.return_value.get.return_value = table_request

        client = BigQueryRESTClient()
        tables = client.list_tables("billing")
        table = client.get_table("other-project:billing", "selected")

        mock_auth_default.assert_called_once_with(scopes=["https://www.googleapis.com/auth/bigquery"])
        mock_discovery_build.assert_called_once_with("bigquery", "v2", credentials=credentials, cache_discovery=False)
        self.assertEqual([item["tableReference"]["tableId"] for item in tables], ["first", "second"])
        service.tables.return_value.list.assert_has_calls(
            [
                call(projectId="default-project", datasetId="billing", maxResults=1000),
                call(
                    projectId="default-project",
                    datasetId="billing",
                    maxResults=1000,
                    pageToken="next-page",
                ),
            ]
        )
        service.tables.return_value.get.assert_called_once_with(
            projectId="other-project", datasetId="billing", tableId="selected"
        )
        self.assertEqual(table["tableReference"]["tableId"], "selected")

    @patch("providers.gcp.bigquery_rest.discovery.build")
    @patch("providers.gcp.bigquery_rest.google.auth.default")
    def test_client_requires_project_id_and_valid_dataset_ids(self, mock_auth_default, _):
        """Reject missing projects and malformed dataset references."""
        mock_auth_default.return_value = (MagicMock(), None)

        client = BigQueryRESTClient(project_id="explicit-project")
        self.assertEqual(client.project_id, "explicit-project")
        with self.assertRaisesRegex(ValueError, "Could not determine"):
            BigQueryRESTClient()

        client = BigQueryRESTClient.__new__(BigQueryRESTClient)
        client.project_id = "default-project"
        with self.assertRaisesRegex(ValueError, "Invalid BigQuery dataset ID"):
            client._dataset_reference("project.dataset.extra")
        with self.assertRaisesRegex(ValueError, "Invalid BigQuery dataset ID"):
            client._dataset_reference("")
        client.project_id = None
        with self.assertRaisesRegex(ValueError, "Invalid BigQuery dataset ID"):
            client._dataset_reference("billing")

    def test_query_encodes_parameters_and_requires_job_id(self):
        """Encode date, boolean, and scalar query parameters."""
        client = BigQueryRESTClient.__new__(BigQueryRESTClient)
        client.project_id = "project"
        client.service = MagicMock()
        client._execute = MagicMock(side_effect=[{"jobComplete": True}, {"jobComplete": False, "jobReference": {}}])
        parameters = [
            ("day", "DATE", datetime.date(2024, 1, 1)),
            ("enabled", "BOOL", True),
            ("disabled", "BOOL", False),
            ("limit", "INT64", 5),
        ]

        self.assertEqual(list(client.query("SELECT @day", parameters)), [])
        request_body = client.service.jobs.return_value.query.call_args.kwargs["body"]
        self.assertEqual(request_body["parameterMode"], "NAMED")
        self.assertNotIn("maxResults", request_body)
        self.assertEqual(
            request_body["queryParameters"],
            [
                {
                    "name": "day",
                    "parameterType": {"type": "DATE"},
                    "parameterValue": {"value": "2024-01-01"},
                },
                {
                    "name": "enabled",
                    "parameterType": {"type": "BOOL"},
                    "parameterValue": {"value": "true"},
                },
                {
                    "name": "disabled",
                    "parameterType": {"type": "BOOL"},
                    "parameterValue": {"value": "false"},
                },
                {
                    "name": "limit",
                    "parameterType": {"type": "INT64"},
                    "parameterValue": {"value": "5"},
                },
            ],
        )
        with self.assertRaisesRegex(BigQueryRESTError, "did not include a job ID"):
            list(client.query("SELECT 1"))

        with self.assertRaisesRegex(ValueError, "query parameter 'missing' cannot be None"):
            BigQueryRESTClient._query_parameter(("missing", "STRING", None))

    def test_iter_query_rows_requires_job_id_for_pagination(self):
        """Raise a client error instead of leaking KeyError for incomplete page metadata."""
        client = BigQueryRESTClient.__new__(BigQueryRESTClient)
        response = {"rows": [], "pageToken": "next-page"}

        with self.assertRaisesRegex(BigQueryRESTError, "page token but no job ID"):
            list(client._iter_query_rows(response, {}, [], None))

    def test_decode_field_supports_repeated_nested_and_scalar_values(self):
        """Decode nested, repeated, and JSON fields and expose named row access."""
        self.assertIsNone(BigQueryRESTClient._decode_field({"type": "INTEGER"}, None))
        self.assertIsNone(BigQueryRESTClient._decode_scalar({"type": "INTEGER"}, None))
        self.assertEqual(
            BigQueryRESTClient._decode_field(
                {"type": "INT64", "mode": "REPEATED"},
                [{"v": "1"}, {"v": "2"}],
            ),
            [1, 2],
        )
        self.assertEqual(
            BigQueryRESTClient._decode_field(
                {
                    "type": "RECORD",
                    "fields": [
                        {"name": "count", "type": "INTEGER"},
                        {"name": "label", "type": "STRING"},
                        {"name": "missing", "type": "STRING"},
                    ],
                },
                {"f": [{"v": "4"}, {"v": "ready"}]},
            ),
            {"count": 4, "label": "ready"},
        )
        cases = (
            ({"type": "FLOAT"}, "1.5", 1.5),
            ({"type": "NUMERIC"}, "12.34", decimal.Decimal("12.34")),
            ({"type": "BOOLEAN"}, "false", False),
            ({"type": "BOOLEAN"}, True, True),
            ({"type": "JSON"}, '{"key": "value"}', {"key": "value"}),
            ({"type": "JSON"}, {"key": "value"}, {"key": "value"}),
            ({"type": "BYTES"}, "aGVsbG8=", b"hello"),
            ({"type": "TIME"}, "12:34:56", datetime.time(12, 34, 56)),
        )
        for field, value, expected in cases:
            with self.subTest(field=field):
                self.assertEqual(BigQueryRESTClient._decode_scalar(field, value), expected)

        row = BigQueryRow(["count"], [4])
        self.assertEqual(row["count"], 4)
        self.assertEqual(row[0], 4)
        self.assertEqual(row.get("missing", "default"), "default")

    def test_execute_translates_http_error_responses(self):
        """Translate REST errors and preserve fallback messages for invalid bodies."""
        response = MagicMock()
        response.status = 403
        response.reason = "Forbidden"

        request = MagicMock()
        request.execute.side_effect = HttpError(
            response, b'{"error": {"message": "Access denied"}}', "https://example"
        )
        with self.assertRaises(BigQueryRESTError) as error:
            BigQueryRESTClient._execute(request)
        self.assertEqual(error.exception.message, "Access denied")
        self.assertEqual(error.exception.status_code, 403)
        request.execute.assert_called_once_with(num_retries=3)

        request.execute.side_effect = HttpError(response, b"not-json", "https://example")
        with self.assertRaises(BigQueryRESTError) as fallback_error:
            BigQueryRESTClient._execute(request)
        self.assertEqual(fallback_error.exception.message, "Forbidden")
        request.execute.assert_called_with(num_retries=3)

    def test_execute_translates_transport_errors(self):
        """Convert exhausted transport failures to the downloader's BigQuery error type."""
        request = MagicMock()
        errors = (httplib2.HttpLib2Error("network failure"), OSError("connection reset"))

        for error in errors:
            with self.subTest(error=error):
                request.execute.side_effect = error
                with self.assertRaises(BigQueryRESTError) as raised:
                    BigQueryRESTClient._execute(request)

                self.assertIn("transport error", raised.exception.message)
                self.assertIs(raised.exception.__cause__, error)
                self.assertIsNone(raised.exception.status_code)
                request.execute.assert_called_with(num_retries=3)
