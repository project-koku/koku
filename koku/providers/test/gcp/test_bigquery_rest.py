"""Tests for the BigQuery REST client."""
import datetime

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
