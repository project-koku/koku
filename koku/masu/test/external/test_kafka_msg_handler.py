#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test the Kafka msg handler."""
import copy
import gzip
import io
import itertools
import json
import logging
import os
import shutil
import tarfile
import tempfile
import uuid
from datetime import date
from datetime import datetime
from pathlib import Path
from unittest.mock import call
from unittest.mock import Mock
from unittest.mock import patch

import pandas as pd
import requests_mock
from confluent_kafka import KafkaError
from django.db import InterfaceError
from django.db import OperationalError
from django.test import override_settings
from kombu.exceptions import OperationalError as KombuOperationalError
from model_bakery import baker
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError
from requests.exceptions import Timeout as RequestsTimeout

import masu.external.kafka_msg_handler as msg_handler
from common.queues import get_customer_queue
from common.queues import OCPQueue
from kafka_utils.utils import UPLOAD_TOPIC
from masu.config import Config
from masu.external.downloader.ocp import download
from masu.external.downloader.ocp.payload_landing import REGISTER_INGRESS_STAGING_TASK
from masu.external.kafka_msg_handler import KafkaMsgHandlerError
from masu.processor import CROSS_ORG_CLUSTER_LOOKUP_FLAG
from masu.processor import INGRESS_DEAD_LETTER_QUEUE_FLAG
from masu.processor import INGRESS_STAGING_LISTENER_FLAG
from masu.processor import OCP_PAYLOAD_PROCESSING_LOCK_FLAG
from masu.processor.ocp.staged_payloads import processing
from masu.processor.ocp.staged_payloads.payload_lock import PayloadInProgressError
from masu.processor.ocp.staged_payloads.processing import EmptyPayloadFileError
from masu.processor.parquet.parquet_report_processor import ParquetReportProcessorError
from masu.processor.report_processor import ReportProcessorError
from masu.prometheus_stats import WORKER_REGISTRY
from masu.test import MasuTestCase
from masu.util.aws.common import UploadError
from masu.util.common import get_path_prefix
from masu.util.ocp import common as utils
from reporting_common.models import CostUsageReportManifest
from reporting_common.models import IngressDeadLetterQueue
from reporting_common.models import IngressStagingPayload

FILE_PATH_ONE = Path("path/to/file_one")
FILE_PATH_TWO = Path("path/to/file_two")


def raise_exception():
    """Raise a kafka error."""
    raise KafkaMsgHandlerError()


def raise_OSError(*_args, **_kwargs):
    """Raise an OSError (accepts any call signature for use as a mock side_effect)."""
    raise OSError()


def _only_dlq_flag(schema, flag, dev_fallback=False):
    """Enable the DLQ flag and leave the staging flag off."""
    return flag == INGRESS_DEAD_LETTER_QUEUE_FLAG


def _only_staging_flag(schema, flag, dev_fallback=False):
    """Enable the staging flag and leave the DLQ flag off."""
    return flag == INGRESS_STAGING_LISTENER_FLAG


def _kafka_error_from_http_status(status_code):
    """Return a side_effect that raises KafkaMsgHandlerError caused by an HTTPError."""
    response = Mock()
    response.status_code = status_code
    http_err = HTTPError(response=response)

    def _raise(*_args, **_kwargs):
        raise KafkaMsgHandlerError("Unable to download file") from http_err

    return _raise


class FakeManifest:
    def __init__(self, num_processed_files=1, num_total_files=1):
        self.num_processed_files = num_processed_files
        self.num_total_files = num_total_files

    def get_manifest_by_id(self, manifest_id):
        return self

    def manifest_ready_for_summary(self, manifest_id):
        return self.num_processed_files == self.num_total_files


class MockError(KafkaError):
    """Test error class."""


class MockMessage:
    """Test class for kafka msg."""

    def __init__(
        self,
        topic=UPLOAD_TOPIC,
        url="http://unreal",
        value_dict={},
        offset=50,
        partition=0,
        error=None,
        service=None,
    ):
        """Initialize Msg."""
        if error:
            assert isinstance(error, MockError)
        self._error = error
        self._topic = topic
        self._offset = offset
        self._partition = partition
        value_dict.update({"url": url, "b64_identity": "fake_identity"})
        value_str = json.dumps(value_dict)
        self._value = value_str.encode("utf-8")
        if service:
            self._headers = (("service", bytes(service, encoding="utf-8")),)
        else:
            self._headers = (("service", bytes("hccm", encoding="utf-8")),)

    def error(self):
        return self._error

    def offset(self):
        return self._offset

    def partition(self):
        return self._partition

    def topic(self):
        return self._topic

    def value(self):
        return self._value

    def headers(self):
        return self._headers


class MockKafkaConsumer:
    def __init__(self, preloaded_messages=None):
        if not preloaded_messages:
            preloaded_messages = MockMessage()
        self.preloaded_messages = preloaded_messages

    def store_offsets(self, msg):
        pass

    def poll(self, *args, **kwargs):
        return self.preloaded_messages.pop(0)

    def seek(self, *args, **kwargs):
        pass

    def commit(self):
        self.preloaded_messages.pop()

    def subscribe(self, *args, **kwargs):
        pass


def fake_payload(payload_dir):
    tar_bytes_io = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes_io, mode="w") as tar:
        for file_path in payload_dir.iterdir():
            if file_path.is_file():
                tar.add(file_path, arcname=file_path.name)
    tar_bytes_io.seek(0)
    gz_bytes_io = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_bytes_io, mode="wb") as gz:
        gz.write(tar_bytes_io.read())
    return gz_bytes_io.getvalue()


def write_tarball_to_tmpdir(content, test_case=None):
    """Write tarball bytes to a new temp directory and return the tarball Path.

    Pass ``test_case=self`` to register an addCleanup callback that removes the
    directory after the test completes.  ignore_errors=True makes the cleanup a
    no-op when extract_payload already called shutil.rmtree on success/early-return.
    """
    payload_dir = Path(tempfile.mkdtemp())
    tarball_path = payload_dir / "payload.tar.gz"
    tarball_path.write_bytes(content)
    if test_case is not None:
        test_case.addCleanup(shutil.rmtree, payload_dir, True)
    return tarball_path


def build_test_tarball_bytes(manifest_dict, extra_members=None):
    """Build a gzipped tarball containing manifest.json and optional extra members."""
    tar_bytes_io = io.BytesIO()
    with tarfile.open(fileobj=tar_bytes_io, mode="w") as tar:
        manifest_bytes = json.dumps(manifest_dict).encode("utf-8")
        manifest_info = tarfile.TarInfo(name="manifest.json")
        manifest_info.size = len(manifest_bytes)
        tar.addfile(manifest_info, io.BytesIO(manifest_bytes))
        for member_name, member_content in (extra_members or {}).items():
            content_bytes = member_content if isinstance(member_content, bytes) else member_content.encode("utf-8")
            member_info = tarfile.TarInfo(name=member_name)
            member_info.size = len(content_bytes)
            tar.addfile(member_info, io.BytesIO(content_bytes))
    tar_bytes_io.seek(0)
    gz_bytes_io = io.BytesIO()
    with gzip.GzipFile(fileobj=gz_bytes_io, mode="wb") as gz:
        gz.write(tar_bytes_io.read())
    return gz_bytes_io.getvalue()


class KafkaMsgHandlerTest(MasuTestCase):
    """Test Cases for the Kafka msg handler."""

    def setUp(self):
        """Set up each test case."""
        super().setUp()
        logging.disable(logging.NOTSET)
        # Keep the legacy listener path unless a test patches the flag itself.
        real_flag = msg_handler.is_feature_flag_enabled_by_schema

        def _staging_flag_off(schema, flag, dev_fallback=False):
            if flag == INGRESS_STAGING_LISTENER_FLAG:
                return False
            return real_flag(schema, flag, dev_fallback=dev_fallback)

        staging_flag = patch(
            "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema",
            side_effect=_staging_flag_off,
        )
        staging_flag.start()
        self.addCleanup(staging_flag.stop)

        self.test_payload_file = Path("./koku/masu/test/data/ocp/payload2.tar.gz")

        empty_file_payload_dir = Path("./koku/masu/test/data/ocp/empty-file-payload")
        self.empty_file_payload = fake_payload(empty_file_payload_dir)

        with open("./koku/masu/test/data/ocp/payload.tar.gz", "rb") as payload_file:
            self.tarball_file = payload_file.read()
        with open(self.test_payload_file, "rb") as payload_file_dates:
            self.dates_tarball = payload_file_dates.read()
        with open("./koku/masu/test/data/ocp/bad_payload.tar.gz", "rb") as bad_payload_file:
            self.bad_tarball_file = bad_payload_file.read()
        with open("./koku/masu/test/data/ocp/no_manifest.tar.gz", "rb") as no_manifest_file:
            self.no_manifest_file = no_manifest_file.read()
        with open("./koku/masu/test/data/ocp/ros_payload.tar.gz", "rb") as ros_payload_file:
            self.ros_tarball_file = ros_payload_file.read()
        with open("./koku/masu/test/data/ocp/outside_retention_payload.tar.gz", "rb") as retention_payload_file:
            self.retention_tarball_file = retention_payload_file.read()

        self.cluster_id = "my-ocp-cluster-1"
        self.date_range = "21190201-21190301"
        self.manifest_id = "1234"

        self.ocp_manifest = CostUsageReportManifest.objects.filter(cluster_id__isnull=True).first()
        self.ocp_manifest_id = self.ocp_manifest.id
        self.ocp_source = baker.make("Sources", provider=self.ocp_provider, org_id=self.org_id)

        manifest = utils.parse_manifest("koku/masu/test/data/ocp/payload2")
        manifest.manifest_id = self.ocp_manifest_id

        self.fake_payload_info = utils.PayloadInfo(
            request_id="random request id",
            manifest=manifest,
            source_id=1,
            provider_uuid=self.ocp_provider_uuid,
            provider_type="OCP",
            cluster_alias=self.cluster_id,
            account_id="10001",
            org_id="10001",
            schema_name=self.schema_name,
            trino_schema=self.schema_name,
        )

    @patch("masu.external.kafka_msg_handler.listen_for_messages")
    @patch("masu.external.kafka_msg_handler.get_consumer")
    def test_listen_for_msg_loop(self, mock_consumer, mock_listen):
        """Test that the message loop only calls listen for messages on valid messages."""
        msg_list = [
            None,
            MockMessage(offset=2, error=MockError(KafkaError._PARTITION_EOF)),
            MockMessage(offset=3, error=MockError(KafkaError._MSG_TIMED_OUT)),
            MockMessage(offset=1),  # this is the only message that will cause the `mock_listen` to assert called once
        ]
        mock_consumer.return_value = MockKafkaConsumer(msg_list)
        with patch("itertools.count", side_effect=[range(len(msg_list))]):  # mocking the infinite loop
            with self.assertLogs(logger="masu.external.kafka_msg_handler", level=logging.WARNING):
                msg_handler.listen_for_messages_loop()
        mock_listen.assert_called_once()

    @patch("masu.external.kafka_msg_handler.process_messages")
    def test_listen_for_messages(self, mock_process_message):
        """Test to listen for kafka messages."""
        mock_process_message.return_value = True

        test_matrix = [
            {
                "test_value": {
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "service": "hccm",
                "expected_process": True,
            },
            {
                "test_value": {},
                "service": "not-hccm",
                "expected_process": False,
            },
        ]
        for test in test_matrix:
            msg = MockMessage(
                topic="platform.upload.announce",
                offset=5,
                url="https://insights-quarantine.s3.amazonaws.com/myfile",
                value_dict=test.get("test_value"),
                service=test.get("service"),
            )

            mock_consumer = MockKafkaConsumer([msg])

            msg_handler.listen_for_messages(msg, mock_consumer)
            if test.get("expected_process"):
                mock_process_message.assert_called()
            else:
                mock_process_message.assert_not_called()
            mock_process_message.reset_mock()

    @patch("masu.external.kafka_msg_handler.process_messages")
    def test_listen_for_messages_db_error(self, mock_process_message):
        """Test to listen for kafka messages with database errors."""
        mock_process_message.return_value = True

        test_matrix = [
            {
                "test_value": {
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "side_effect": InterfaceError,
            },
            {
                "test_value": {
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "side_effect": OperationalError,
            },
        ]
        for test in test_matrix:
            msg = MockMessage(
                topic="platform.upload.announce",
                offset=5,
                url="https://insights-quarantine.s3.amazonaws.com/myfile",
                value_dict=test.get("test_value"),
            )

            mock_consumer = MockKafkaConsumer([msg])

            mock_process_message.side_effect = test.get("side_effect")
            with patch("masu.external.kafka_msg_handler.close_and_set_db_connection") as close_mock:
                with patch.object(Config, "RETRY_SECONDS", 0):
                    msg_handler.listen_for_messages(msg, mock_consumer)
                    close_mock.assert_called()

    @patch("masu.external.kafka_msg_handler.process_messages")
    def test_listen_for_messages_error(self, mock_process_message):
        """Test to listen for kafka messages with errors."""
        mock_process_message.return_value = False

        test_matrix = [
            {
                "test_value": {
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "side_effect": KafkaMsgHandlerError,
            },
            {
                "test_value": {
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "side_effect": ReportProcessorError,
            },
            {
                "test_value": {
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "side_effect": ParquetReportProcessorError,
            },
        ]
        for test in test_matrix:
            msg = MockMessage(
                topic="platform.upload.announce",
                offset=5,
                url="https://insights-quarantine.s3.amazonaws.com/myfile",
                value_dict=test.get("test_value"),
            )

            mock_consumer = MockKafkaConsumer([msg])

            mock_process_message.side_effect = test.get("side_effect")
            with patch("masu.external.kafka_msg_handler.close_and_set_db_connection") as close_mock:
                with patch.object(Config, "RETRY_SECONDS", 0):
                    msg_handler.listen_for_messages(msg, mock_consumer)
                    close_mock.assert_not_called()

    def test_process_messages(self):
        """Test the process_message function."""

        def _expected_success_path(msg, test, confirmation_mock):
            confirmation_mock.assert_called()

        def _expected_fail_path(msg, test, confirmation_mock):
            confirmation_mock.assert_not_called()

        def _expect_report_mock_called(msg, test, process_report_mock):
            process_report_mock.assert_called()

        def _expect_report_mock_not_called(msg, test, process_report_mock):
            process_report_mock.assert_not_called()

        report_meta_1 = {
            "schema_name": "test_schema",
            "manifest_id": "1",
            "provider_uuid": uuid.uuid4(),
            "provider_type": "OCP",
            "compression": "UNCOMPRESSED",
            "files": ["/path/to/file.csv"],
            "date": datetime.today(),
        }
        report_meta_2 = copy.copy(report_meta_1) | {"daily_reports": True}
        report_meta_3 = copy.copy(report_meta_1) | {"daily_reports": True, "manifest_id": "10000"}
        summarize_manifest_uuid = uuid.uuid4()
        test_matrix = [
            {
                "test_value": {
                    "request_id": "1",
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "handle_message_returns": (
                    msg_handler.SUCCESS_CONFIRM_STATUS,
                    [copy.copy(report_meta_1)],
                    self.manifest_id,
                ),
                "summarize_manifest_returns": summarize_manifest_uuid,
                "expected_fn": _expected_success_path,
                "processing_fn": _expect_report_mock_called,
            },
            {
                "test_value": {
                    "request_id": "1",
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "handle_message_returns": (
                    msg_handler.SUCCESS_CONFIRM_STATUS,
                    [copy.copy(report_meta_2)],
                    self.manifest_id,
                ),
                "summarize_manifest_returns": summarize_manifest_uuid,
                "expected_fn": _expected_success_path,
                "processing_fn": _expect_report_mock_called,
            },
            {
                "test_value": {
                    "request_id": "1",
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "handle_message_returns": (
                    msg_handler.SUCCESS_CONFIRM_STATUS,
                    [copy.copy(report_meta_3)],
                    self.manifest_id,
                ),
                "summarize_manifest_returns": summarize_manifest_uuid,
                "expected_fn": _expected_success_path,
                "processing_fn": _expect_report_mock_not_called,
            },
            {
                "test_value": {
                    "request_id": "1",
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "handle_message_returns": (msg_handler.FAILURE_CONFIRM_STATUS, None, None),
                "summarize_manifest_returns": summarize_manifest_uuid,
                "expected_fn": _expected_success_path,
                "processing_fn": _expect_report_mock_not_called,
            },
            {
                "test_value": {
                    "request_id": "1",
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "handle_message_returns": (None, None, None),
                "summarize_manifest_returns": summarize_manifest_uuid,
                "expected_fn": _expected_fail_path,
                "processing_fn": _expect_report_mock_not_called,
            },
            {
                "test_value": {
                    "request_id": "1",
                    "account": "10001",
                    "category": "tar",
                    "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                },
                "handle_message_returns": (None, [copy.copy(report_meta_1)], None),
                "summarize_manifest_returns": summarize_manifest_uuid,
                "expected_fn": _expected_fail_path,
                "processing_fn": _expect_report_mock_called,
            },
        ]
        for test in test_matrix:
            with self.subTest(test=test):
                msg = MockMessage(
                    topic="platform.upload.announce",
                    offset=5,
                    url="https://insights-quarantine.s3.amazonaws.com/myfile",
                    value_dict=test.get("test_value"),
                )
                with patch(
                    "masu.external.kafka_msg_handler.handle_message", return_value=test.get("handle_message_returns")
                ):
                    with patch(
                        "masu.processor.ocp.staged_payloads.processing.summarize_manifest",
                        return_value=test.get("summarize_manifest_returns"),
                    ):
                        with patch(
                            "masu.processor.ocp.staged_payloads.processing.process_report"
                        ) as process_report_mock:
                            with patch("masu.external.kafka_msg_handler.send_confirmation") as confirmation_mock:
                                msg_handler.process_messages(msg)
                                test.get("expected_fn")(msg, test, confirmation_mock)
                                test.get("processing_fn")(msg, test, process_report_mock)

    def test_process_messages_empty_file_handling(self):
        """Test process_message handles empty files correctly when selecting report_meta for summarization."""
        base_report_meta = {
            "schema_name": "test_schema",
            "manifest_id": "1",
            "provider_uuid": uuid.uuid4(),
            "provider_type": "OCP",
            "compression": "UNCOMPRESSED",
            "files": ["/path/to/file.csv"],
            "date": datetime.today(),
            "current_file": "test_file.csv",
        }

        test_matrix = [
            {
                "name": "last_report_meta_is_empty_file",
                "description": "Last report_meta is empty, should use earlier valid one for summarization",
                "report_metas": [
                    base_report_meta.copy(),  # Valid file
                    {**base_report_meta.copy(), "process_complete": True},  # Empty file
                ],
                "expected_summarize_meta_index": 0,  # Should use first (valid) report_meta
                "expected_process_calls": 1,  # Only the first file should be processed
            },
            {
                "name": "multiple_empty_files_at_end",
                "description": "Multiple empty files at end, should use valid one from middle",
                "report_metas": [
                    base_report_meta.copy(),  # Valid file
                    {**base_report_meta.copy(), "current_file": "valid2.csv"},  # Valid file
                    {**base_report_meta.copy(), "process_complete": True, "current_file": "empty1.csv"},  # Empty
                    {**base_report_meta.copy(), "process_complete": True, "current_file": "empty2.csv"},  # Empty
                ],
                "expected_summarize_meta_index": 0,  # Should use first valid report_meta
                "expected_process_calls": 2,  # Both valid files should be processed
            },
            {
                "name": "all_files_are_empty",
                "description": "All files are empty, should fallback to last report_meta",
                "report_metas": [
                    {**base_report_meta.copy(), "process_complete": True, "current_file": "empty1.csv"},
                    {**base_report_meta.copy(), "process_complete": True, "current_file": "empty2.csv"},
                ],
                "expected_summarize_meta_index": 1,  # Should fallback to last report_meta
                "expected_process_calls": 0,  # No files should be processed (all are empty)
            },
            {
                "name": "no_empty_files",
                "description": "No empty files, existing behavior should work",
                "report_metas": [
                    base_report_meta.copy(),
                    {**base_report_meta.copy(), "current_file": "valid2.csv"},
                ],
                "expected_summarize_meta_index": 0,  # Should use first valid report_meta
                "expected_process_calls": 2,  # Both files should be processed (no empty files)
            },
            {
                "name": "empty_file_in_middle",
                "description": "Empty file in middle, should use first valid one",
                "report_metas": [
                    base_report_meta.copy(),  # Valid
                    {**base_report_meta.copy(), "process_complete": True, "current_file": "empty.csv"},  # Empty
                    {**base_report_meta.copy(), "current_file": "valid2.csv"},  # Valid
                ],
                "expected_summarize_meta_index": 0,  # Should use first valid report_meta
                "expected_process_calls": 2,  # Both valid files should be processed (empty file skipped)
            },
        ]

        for test in test_matrix:
            with self.subTest(test=test["name"]):
                msg = MockMessage(
                    topic="platform.upload.announce",
                    offset=5,
                    url="https://insights-upload.com/myfile",
                    value_dict={
                        "request_id": "1",
                        "account": "10001",
                        "category": "tar",
                        "metadata": {"reporter": "", "stale_timestamp": "0001-01-01T00:00:00Z"},
                    },
                )

                # Expected report_meta that should be passed to summarize_manifest
                expected_report_meta = test["report_metas"][test["expected_summarize_meta_index"]]

                with (
                    patch(
                        "masu.external.kafka_msg_handler.handle_message",
                        return_value=(msg_handler.SUCCESS_CONFIRM_STATUS, test["report_metas"], self.manifest_id),
                    ),
                    patch(
                        "masu.processor.ocp.staged_payloads.processing.process_report", return_value=True
                    ) as mock_process,
                    patch("masu.processor.ocp.staged_payloads.processing.report_metas_complete", return_value=True),
                    patch(
                        "masu.processor.ocp.staged_payloads.processing.summarize_manifest", return_value=uuid.uuid4()
                    ) as mock_summarize,
                    patch("masu.external.kafka_msg_handler.send_confirmation"),
                ):
                    msg_handler.process_messages(msg)

                    # Verify summarize_manifest was called with the expected report_meta
                    mock_summarize.assert_called_once()
                    actual_report_meta = mock_summarize.call_args[0][0]

                    # Compare the report_meta that was passed to summarize_manifest
                    self.assertEqual(
                        actual_report_meta.get("current_file"),
                        expected_report_meta.get("current_file"),
                        f"Test '{test['name']}': Expected summarize_manifest to be called with "
                        f"report_meta for file '{expected_report_meta.get('current_file')}' "
                        f"but got '{actual_report_meta.get('current_file')}'",
                    )

                    # Verify process_report was called for non-empty files only
                    expected_process_calls = test["expected_process_calls"]
                    self.assertEqual(
                        mock_process.call_count,
                        expected_process_calls,
                        f"Test '{test['name']}': Expected process_report to be called "
                        f"{expected_process_calls} times but was called "
                        f"{mock_process.call_count} times",
                    )

    @patch("masu.external.kafka_msg_handler.close_and_set_db_connection")
    def test_handle_messages(self, _):
        """Test to ensure that kafka messages are handled."""
        hccm_msg = MockMessage(
            UPLOAD_TOPIC, "http://insights-upload.com/quarnantine/file_to_validate", {"org_id": self.org_id}
        )
        fake_payload_path = Path(tempfile.mkdtemp()) / "payload.tar.gz"

        # Verify that when extract_payload is successful with 'hccm' message that SUCCESS_CONFIRM_STATUS is returned
        with (
            patch("masu.external.kafka_msg_handler.download_payload", return_value=fake_payload_path),
            patch("masu.external.kafka_msg_handler.extract_payload", return_value=(None, None)),
        ):
            self.assertEqual(msg_handler.handle_message(hccm_msg), (msg_handler.SUCCESS_CONFIRM_STATUS, None, None))

        # Verify that when extract_payload is not successful with 'hccm' message
        # that FAILURE_CONFIRM_STATUS is returned
        with (
            patch("masu.external.kafka_msg_handler.download_payload", return_value=fake_payload_path),
            patch("masu.external.kafka_msg_handler.extract_payload", side_effect=msg_handler.KafkaMsgHandlerError),
        ):
            self.assertEqual(msg_handler.handle_message(hccm_msg), (msg_handler.FAILURE_CONFIRM_STATUS, None, None))

        # Verify that when extract_payload has a OperationalError that KafkaMessageError is raised
        with (
            patch("masu.external.kafka_msg_handler.download_payload", return_value=fake_payload_path),
            patch("masu.external.kafka_msg_handler.extract_payload", side_effect=OperationalError),
            patch("django.db.connection.close") as mock_close,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)
                mock_close.assert_called()

        # Verify that when extract_payload has a InterfaceError that KafkaMessageError is raised
        with (
            patch("masu.external.kafka_msg_handler.download_payload", return_value=fake_payload_path),
            patch("masu.external.kafka_msg_handler.extract_payload", side_effect=InterfaceError),
            patch("django.db.connection.close") as mock_close,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)
                mock_close.assert_called()

    def test_handle_message_missing_org_id(self):
        """Test that handle_message returns FAILURE_CONFIRM_STATUS when org_id is missing."""
        value_dict = {
            "request_id": "test-request-id",
            "account": "12345",
        }
        msg = MockMessage(UPLOAD_TOPIC, "http://test-url.com/file", value_dict=value_dict)

        status, report_metas, manifest_uuid = msg_handler.handle_message(msg)

        self.assertEqual(status, msg_handler.FAILURE_CONFIRM_STATUS)
        self.assertIsNone(report_metas)
        self.assertIsNone(manifest_uuid)

    def test_handle_message_dlq_flag_off_processes_normally(self):
        """Test that the legacy extract path is used when the DLQ flag is off."""
        request_id = "test-dlq-off-request-id"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        fake_payload_path = Path("fake") / "payload.tar.gz"
        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", return_value=False
            ) as mock_flag,
            patch("masu.external.kafka_msg_handler.download_payload", return_value=fake_payload_path),
            patch("masu.external.kafka_msg_handler.extract_payload", return_value=(None, None)) as mock_extract,
            patch("masu.external.kafka_msg_handler.copy_data_to_s3_bucket") as mock_copy,
        ):
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)

        self.assertEqual(status, msg_handler.SUCCESS_CONFIRM_STATUS)
        self.assertIsNone(report_metas)
        self.assertIsNone(manifest_uuid)
        self.assertEqual(
            mock_flag.call_args_list,
            [
                call(self.schema, INGRESS_STAGING_LISTENER_FLAG),
                call(self.schema, INGRESS_DEAD_LETTER_QUEUE_FLAG),
            ],
        )
        mock_extract.assert_called_once()
        mock_copy.assert_not_called()
        self.assertFalse(IngressDeadLetterQueue.objects.filter(request_id=request_id).exists())

    def test_handle_message_dlq_flag_on_skips_extract(self):
        """Test that a flagged customer parks the payload in the DLQ instead of extracting."""
        request_id = "test-dlq-request-id"
        payload_url = "http://insights-upload.com/quarantine/file_to_validate"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            payload_url,
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        payload_dir = Path(tempfile.mkdtemp())
        payload_file = payload_dir / "testdlqrequestid.tar.gz"
        payload_file.write_bytes(b"fake-tarball")
        frozen_now = datetime(2026, 6, 15, 12, 0, 0)
        expected_s3_path = (
            f"{Config.WAREHOUSE_PATH}/dead_letter_queue/{self.schema}"
            f"/{frozen_now.strftime('%Y')}/{frozen_now.strftime('%m')}/{frozen_now.strftime('%d')}"
        )
        expected_filename = "testdlqrequestid.tar.gz"
        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", side_effect=_only_dlq_flag
            ) as mock_flag,
            patch("masu.external.kafka_msg_handler.download_payload", return_value=payload_file),
            patch("masu.external.kafka_msg_handler.copy_data_to_s3_bucket") as mock_copy,
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
            patch("masu.external.kafka_msg_handler.DateHelper") as mock_dh,
        ):
            mock_dh.return_value.now_utc = frozen_now
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)

        self.assertEqual(status, msg_handler.SUCCESS_CONFIRM_STATUS)
        self.assertIsNone(report_metas)
        self.assertIsNone(manifest_uuid)
        self.assertEqual(
            mock_flag.call_args_list,
            [
                call(self.schema, INGRESS_STAGING_LISTENER_FLAG),
                call(self.schema, INGRESS_DEAD_LETTER_QUEUE_FLAG),
            ],
        )
        mock_extract.assert_not_called()
        mock_copy.assert_called_once()
        self.assertEqual(mock_copy.call_args.args[1], expected_s3_path)
        self.assertEqual(mock_copy.call_args.args[2], expected_filename)

        dlq = IngressDeadLetterQueue.objects.get(request_id=request_id)
        self.assertEqual(dlq.org_id, self.org_id)
        self.assertEqual(dlq.account, self.acct)
        self.assertEqual(dlq.schema_name, self.schema)
        self.assertEqual(dlq.s3_key, f"{expected_s3_path}/{expected_filename}")
        self.assertEqual(
            dlq.payload,
            {
                "request_id": request_id,
                "url": payload_url,
                "account": self.acct,
                "org_id": self.org_id,
            },
        )
        self.assertNotIn("b64_identity", dlq.payload)
        self.assertFalse(payload_dir.exists())

    def test_handle_message_dlq_s3_failure_raises(self):
        """Test that a DLQ S3 upload failure raises KafkaMsgHandlerError so the consumer rewinds."""
        request_id = "test-dlq-s3-failure"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        payload_dir = Path(tempfile.mkdtemp())
        payload_file = payload_dir / "payload.tar.gz"
        payload_file.write_bytes(b"fake-tarball")
        with (
            patch("masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", side_effect=_only_dlq_flag),
            patch("masu.external.kafka_msg_handler.download_payload", return_value=payload_file),
            patch(
                "masu.external.kafka_msg_handler.copy_data_to_s3_bucket",
                side_effect=UploadError("s3 upload failed"),
            ),
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)

        mock_extract.assert_not_called()
        self.assertFalse(payload_dir.exists())
        self.assertEqual(IngressDeadLetterQueue.objects.filter(request_id=request_id).count(), 1)
        dlq = IngressDeadLetterQueue.objects.get(request_id=request_id)
        self.assertIsNone(dlq.s3_key)

    def test_handle_message_dlq_download_4xx_returns_failure(self):
        """Test that a DLQ HTTP 4xx download commits failure instead of rewinding."""
        request_id = "test-dlq-download-4xx"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        with (
            patch("masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", side_effect=_only_dlq_flag),
            patch(
                "masu.external.kafka_msg_handler.download_payload",
                side_effect=_kafka_error_from_http_status(404),
            ),
            patch("masu.external.kafka_msg_handler.copy_data_to_s3_bucket") as mock_copy,
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)

        self.assertEqual(status, msg_handler.FAILURE_CONFIRM_STATUS)
        self.assertIsNone(report_metas)
        self.assertIsNone(manifest_uuid)
        mock_extract.assert_not_called()
        mock_copy.assert_not_called()
        self.assertEqual(IngressDeadLetterQueue.objects.filter(request_id=request_id).count(), 1)
        dlq = IngressDeadLetterQueue.objects.get(request_id=request_id)
        self.assertIsNone(dlq.s3_key)

    def test_handle_message_dlq_download_5xx_raises(self):
        """Test that a DLQ HTTP 5xx download raises KafkaMsgHandlerError so the consumer rewinds."""
        request_id = "test-dlq-download-5xx"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        with (
            patch("masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", side_effect=_only_dlq_flag),
            patch(
                "masu.external.kafka_msg_handler.download_payload",
                side_effect=_kafka_error_from_http_status(503),
            ),
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)

        mock_extract.assert_not_called()
        self.assertEqual(IngressDeadLetterQueue.objects.filter(request_id=request_id).count(), 1)
        dlq = IngressDeadLetterQueue.objects.get(request_id=request_id)
        self.assertIsNone(dlq.s3_key)

    def test_handle_message_dlq_already_parked_skips_download(self):
        """Test that a second message for a parked request_id does not insert or re-download."""
        request_id = "test-dlq-idempotent"
        existing_key = "data/dead_letter_queue/org1234567/2026/06/15/testdlqidempotent.tar.gz"
        IngressDeadLetterQueue.objects.create(
            request_id=request_id,
            account=self.acct,
            org_id=self.org_id,
            schema_name=self.schema,
            payload={"request_id": request_id, "url": "http://insights-upload.com/quarantine/file_to_validate"},
            s3_key=existing_key,
        )
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        with (
            patch("masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", side_effect=_only_dlq_flag),
            patch("masu.external.kafka_msg_handler.download_payload") as mock_download,
            patch("masu.external.kafka_msg_handler.copy_data_to_s3_bucket") as mock_copy,
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)

        self.assertEqual(status, msg_handler.SUCCESS_CONFIRM_STATUS)
        self.assertIsNone(report_metas)
        self.assertIsNone(manifest_uuid)
        mock_download.assert_not_called()
        mock_copy.assert_not_called()
        mock_extract.assert_not_called()
        self.assertEqual(IngressDeadLetterQueue.objects.filter(request_id=request_id).count(), 1)
        self.assertEqual(IngressDeadLetterQueue.objects.get(request_id=request_id).s3_key, existing_key)

    def test_handle_message_dlq_unknown_org_uses_legacy_path(self):
        """Test that an unknown org_id skips the DLQ gate and uses the extract path."""
        request_id = "test-dlq-unknown-org"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": "9999999", "account": "unknown", "request_id": request_id},
        )
        fake_payload_path = Path("fake") / "payload.tar.gz"
        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", return_value=False
            ) as mock_flag,
            patch("masu.external.kafka_msg_handler.download_payload", return_value=fake_payload_path),
            patch("masu.external.kafka_msg_handler.extract_payload", return_value=(None, None)) as mock_extract,
            patch("masu.external.kafka_msg_handler.copy_data_to_s3_bucket") as mock_copy,
        ):
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)

        self.assertEqual(status, msg_handler.SUCCESS_CONFIRM_STATUS)
        self.assertIsNone(report_metas)
        self.assertIsNone(manifest_uuid)
        mock_flag.assert_called_once_with(msg_handler.schema_name_for_org("9999999"), INGRESS_STAGING_LISTENER_FLAG)
        mock_extract.assert_called_once()
        mock_copy.assert_not_called()
        self.assertFalse(IngressDeadLetterQueue.objects.filter(request_id=request_id).exists())

    def test_handle_message_dlq_download_connection_error_raises(self):
        """Test that a DLQ connection error raises KafkaMsgHandlerError so the consumer rewinds."""
        request_id = "test-dlq-download-connection"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        with (
            patch("masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", side_effect=_only_dlq_flag),
            patch(
                "masu.external.kafka_msg_handler.download_payload",
                side_effect=RequestsConnectionError("connection failed"),
            ),
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)

        mock_extract.assert_not_called()
        self.assertEqual(IngressDeadLetterQueue.objects.filter(request_id=request_id).count(), 1)
        dlq = IngressDeadLetterQueue.objects.get(request_id=request_id)
        self.assertIsNone(dlq.s3_key)

    def _stage_ingress_patches(self, payload_file, manifest, receipt_exists=False):
        """Patches for the listener staging path. S3 and the manifest peek are faked."""
        exists_kwargs = (
            {"side_effect": receipt_exists} if isinstance(receipt_exists, list) else {"return_value": receipt_exists}
        )
        return (
            patch("masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema", side_effect=_only_staging_flag),
            patch("masu.external.downloader.ocp.download.download_payload", return_value=payload_file),
            patch("masu.external.downloader.ocp.download.read_manifest_from_tarball", return_value=manifest),
            patch("masu.processor.ocp.staged_payloads.processing.extract_payload"),
            patch("masu.processor.ocp.staged_payloads.processing.process_report"),
            patch("masu.external.downloader.ocp.payload_landing.objects.copy_data_to_s3_bucket"),
            patch("masu.external.downloader.ocp.payload_landing.listener._s3_key_exists", **exists_kwargs),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task"),
            patch("masu.external.kafka_msg_handler.send_confirmation"),
            patch("masu.processor.parquet.parquet_report_processor.ParquetReportProcessor"),
        )

    def test_handle_message_staging_flag_confirms_without_extract(self):
        """Test that the staging flag confirms the message without listener-side processing."""
        request_id = "test-staging-request-id"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        payload_dir = Path(tempfile.mkdtemp())
        payload_file = payload_dir / "payload.tar.gz"
        payload_file.write_bytes(b"fake-tarball")
        manifest = Mock(cluster_id="cluster-1", uuid="assembly-1")
        (
            flag_patch,
            download_patch,
            manifest_patch,
            extract_patch,
            process_patch,
            copy_patch,
            exists_patch,
            enqueue_patch,
            confirm_patch,
            parquet_patch,
        ) = self._stage_ingress_patches(payload_file, manifest)
        with (
            flag_patch,
            download_patch,
            manifest_patch,
            extract_patch as mock_extract,
            process_patch as mock_process,
            copy_patch as mock_copy,
            exists_patch,
            enqueue_patch as mock_enqueue,
            confirm_patch as mock_confirm,
            parquet_patch as mock_parquet,
            patch("masu.external.kafka_msg_handler.settings.DEBUG", False),
        ):
            msg_handler.process_messages(hccm_msg)

        mock_extract.assert_not_called()
        mock_process.assert_not_called()
        mock_parquet.assert_not_called()
        mock_confirm.assert_called_once_with(request_id, msg_handler.SUCCESS_CONFIRM_STATUS)
        mock_enqueue.assert_called_once_with(
            REGISTER_INGRESS_STAGING_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )
        uploaded = [f"{call_args.args[1]}/{call_args.args[2]}" for call_args in mock_copy.call_args_list]
        self.assertEqual(
            uploaded,
            [
                f"{Config.WAREHOUSE_PATH}/ingress_staging/{self.org_id}/cluster-1/teststagingrequestid.tar.gz",
                f"{Config.WAREHOUSE_PATH}/ingress_staging/by_request/teststagingrequestid.json",
                f"{Config.WAREHOUSE_PATH}/ingress_staging/pending/teststagingrequestid.json",
            ],
        )
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_staging_duplicate_request_id_does_not_rewrite(self):
        """Test that a redelivered request id confirms from the receipt and does not upload again."""
        request_id = "test-staging-duplicate"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        payload_dir = Path(tempfile.mkdtemp())
        payload_file = payload_dir / "payload.tar.gz"
        payload_file.write_bytes(b"fake-tarball")
        manifest = Mock(cluster_id="cluster-1", uuid="assembly-1")
        (
            flag_patch,
            download_patch,
            manifest_patch,
            extract_patch,
            process_patch,
            copy_patch,
            exists_patch,
            enqueue_patch,
            confirm_patch,
            parquet_patch,
        ) = self._stage_ingress_patches(payload_file, manifest, receipt_exists=[False, True])
        with (
            flag_patch,
            download_patch as mock_download,
            manifest_patch,
            extract_patch,
            process_patch,
            copy_patch as mock_copy,
            exists_patch,
            enqueue_patch,
            confirm_patch,
            parquet_patch,
            patch("masu.external.downloader.ocp.payload_landing.listener._copy_s3_key") as mock_copy_key,
        ):
            msg_handler.handle_message(hccm_msg)
            msg_handler.handle_message(hccm_msg)

        self.assertEqual(mock_copy.call_count, 3)
        self.assertEqual(mock_download.call_count, 1)
        mock_copy_key.assert_called_once()
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_staging_s3_failure_rewinds(self):
        """Test that an S3 failure rewinds the consumer instead of committing the offset."""
        request_id = "test-staging-s3-failure"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        payload_dir = Path(tempfile.mkdtemp())
        payload_file = payload_dir / "payload.tar.gz"
        payload_file.write_bytes(b"fake-tarball")
        manifest = Mock(cluster_id="cluster-1", uuid="assembly-1")
        (
            flag_patch,
            download_patch,
            manifest_patch,
            extract_patch,
            process_patch,
            copy_patch,
            exists_patch,
            enqueue_patch,
            confirm_patch,
            parquet_patch,
        ) = self._stage_ingress_patches(payload_file, manifest)
        consumer = Mock()
        with (
            flag_patch,
            download_patch,
            manifest_patch,
            extract_patch,
            process_patch,
            copy_patch,
            exists_patch,
            enqueue_patch as mock_enqueue,
            confirm_patch,
            parquet_patch,
            patch(
                "masu.external.downloader.ocp.payload_landing.objects.copy_data_to_s3_bucket",
                side_effect=UploadError("s3 upload failed"),
            ),
            patch.object(Config, "RETRY_SECONDS", 0),
        ):
            msg_handler.listen_for_messages(hccm_msg, consumer)

        consumer.seek.assert_called_once()
        consumer.commit.assert_not_called()
        mock_enqueue.assert_not_called()

    def test_staging_enqueue_failure_still_confirms(self):
        """Test that a broker error after the objects are stored still confirms the Kafka message."""
        request_id = "test-staging-enqueue-failure"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        payload_dir = Path(tempfile.mkdtemp())
        payload_file = payload_dir / "payload.tar.gz"
        payload_file.write_bytes(b"fake-tarball")
        manifest = Mock(cluster_id="cluster-1", uuid="assembly-1")
        (
            flag_patch,
            download_patch,
            manifest_patch,
            extract_patch,
            process_patch,
            copy_patch,
            exists_patch,
            enqueue_patch,
            confirm_patch,
            parquet_patch,
        ) = self._stage_ingress_patches(payload_file, manifest)
        with (
            flag_patch,
            download_patch,
            manifest_patch,
            extract_patch,
            process_patch,
            copy_patch,
            exists_patch,
            enqueue_patch as mock_enqueue,
            confirm_patch as mock_confirm,
            parquet_patch,
            patch("masu.external.kafka_msg_handler.settings.DEBUG", False),
        ):
            mock_enqueue.side_effect = KombuOperationalError("broker down")
            msg_handler.process_messages(hccm_msg)

        mock_confirm.assert_called_once_with(request_id, msg_handler.SUCCESS_CONFIRM_STATUS)
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_staging_confirms_when_postgres_is_down(self):
        """Test that the staging flag confirms when Postgres raises on the listener path."""
        request_id = "test-s3-inbox"
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id, "account": self.acct, "request_id": request_id},
        )
        payload_dir = Path(tempfile.mkdtemp())
        payload_file = payload_dir / "payload.tar.gz"
        payload_file.write_bytes(b"fake-tarball")
        manifest = Mock(cluster_id="cluster-1", uuid="assembly-1")
        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema",
                side_effect=_only_staging_flag,
            ),
            patch("masu.external.downloader.ocp.download.download_payload", return_value=payload_file),
            patch("masu.external.downloader.ocp.download.read_manifest_from_tarball", return_value=manifest),
            patch("masu.external.downloader.ocp.payload_landing.objects.copy_data_to_s3_bucket") as mock_copy,
            patch("masu.external.downloader.ocp.payload_landing.listener._s3_key_exists", return_value=False),
            patch("masu.external.downloader.ocp.payload_landing.register.celery_app.send_task") as mock_enqueue,
            patch("masu.external.kafka_msg_handler.send_confirmation") as mock_confirm,
            patch("masu.external.kafka_msg_handler.settings.DEBUG", False),
            patch("masu.external.kafka_msg_handler.Customer.objects.filter", side_effect=OperationalError("db down")),
            patch.object(IngressStagingPayload.objects, "get_or_create", side_effect=OperationalError("db down")),
        ):
            msg_handler.process_messages(hccm_msg)

        mock_confirm.assert_called_once_with(request_id, msg_handler.SUCCESS_CONFIRM_STATUS)
        mock_enqueue.assert_called_once_with(
            REGISTER_INGRESS_STAGING_TASK,
            args=[request_id],
            queue=get_customer_queue(self.schema, OCPQueue),
        )
        uploaded = [f"{call_args.args[1]}/{call_args.args[2]}" for call_args in mock_copy.call_args_list]
        self.assertEqual(
            uploaded,
            [
                f"{Config.WAREHOUSE_PATH}/ingress_staging/{self.org_id}/cluster-1/tests3inbox.tar.gz",
                f"{Config.WAREHOUSE_PATH}/ingress_staging/by_request/tests3inbox.json",
                f"{Config.WAREHOUSE_PATH}/ingress_staging/pending/tests3inbox.json",
            ],
        )
        self.assertFalse(IngressStagingPayload.objects.filter(request_id=request_id).exists())

    def test_process_report(self):
        """Test report processing."""
        report_meta = {
            "schema_name": "test_schema",
            "manifest_id": "1",
            "provider_uuid": uuid.uuid4(),
            "provider_type": "OCP",
            "compression": "UNCOMPRESSED",
            "file": "/path/to/file.csv",
            "start": datetime.now(),
            "end": datetime.now(),
        }
        with patch("masu.processor.ocp.staged_payloads.processing._process_report_file") as mock_process:
            processing.process_report("request_id", report_meta)
            mock_process.assert_called()

    @patch("masu.processor.ocp.staged_payloads.processing._process_report_file", side_effect=NotImplementedError)
    def test_process_report_not_implemented_error(self, _):
        """Test report processing."""
        report_meta = {
            "schema_name": "test_schema",
            "manifest_id": "1",
            "provider_uuid": uuid.uuid4(),
            "provider_type": "OCP",
            "compression": "UNCOMPRESSED",
            "file": "/path/to/file.csv",
            "start": datetime.now(),
            "end": datetime.now(),
        }
        self.assertTrue(processing.process_report("request_id", report_meta))

    def test_summarize_manifest(self):
        """Test report summarization."""
        report_meta = {
            "schema_name": "test_schema",
            "manifest_id": "1",
            "provider_uuid": uuid.uuid4(),
            "provider_type": "OCP",
            "compression": "UNCOMPRESSED",
            "file": "/path/to/file.csv",
            "start": str(datetime.now()),
            "end": str(datetime.now()),
            "ocp_files_to_process": {"filename": {"meta_reportdatestart": str(datetime.now().date())}},
        }

        with patch(
            "masu.processor.ocp.staged_payloads.processing.MANIFEST_ACCESSOR.manifest_ready_for_summary",
            return_value=True,
        ):
            with patch("masu.processor.ocp.staged_payloads.processing.summarize_reports.s") as mock_summarize_reports:
                processing.summarize_manifest(report_meta, self.manifest_id)
                mock_summarize_reports.assert_called()

        with patch(
            "masu.processor.ocp.staged_payloads.processing.MANIFEST_ACCESSOR.manifest_ready_for_summary",
            return_value=False,
        ):
            with patch("masu.processor.ocp.staged_payloads.processing.summarize_reports.s") as mock_summarize_reports:
                processing.summarize_manifest(report_meta, self.manifest_id)
                mock_summarize_reports.assert_not_called()

    def test_summarize_manifest_dates(self):
        """Test report summarization."""
        start_date = date(year=2024, month=6, day=17)
        end_date = date(year=2024, month=7, day=17)
        report_meta = {
            "schema_name": "test_schema",
            "manifest_id": "1",
            "provider_uuid": uuid.uuid4(),
            "provider_type": "OCP",
            "compression": "UNCOMPRESSED",
            "file": "/path/to/file.csv",
            "start": "2024-07-17 17:00:00.000000",
            "end": "2024-07-17 17:00:00.000000",
            "ocp_files_to_process": {
                "filename1": {"meta_reportdatestart": str(start_date)},
                "filename2": {"meta_reportdatestart": str(end_date)},
            },
        }
        expected_meta = [
            {
                "schema": report_meta.get("schema_name"),
                "schema_name": report_meta.get("schema_name"),
                "provider_type": report_meta.get("provider_type"),
                "provider_uuid": report_meta.get("provider_uuid"),
                "manifest_id": report_meta.get("manifest_id"),
                "start": date(year=2024, month=6, day=17),
                "end": date(year=2024, month=6, day=30),
                "manifest_uuid": "1234",
            },
            {
                "schema": report_meta.get("schema_name"),
                "schema_name": report_meta.get("schema_name"),
                "provider_type": report_meta.get("provider_type"),
                "provider_uuid": report_meta.get("provider_uuid"),
                "manifest_id": report_meta.get("manifest_id"),
                "start": date(year=2024, month=7, day=1),
                "end": date(year=2024, month=7, day=17),
                "manifest_uuid": "1234",
            },
        ]

        with patch(
            "masu.processor.ocp.staged_payloads.processing.MANIFEST_ACCESSOR.manifest_ready_for_summary",
            return_value=True,
        ):
            with patch("masu.processor.ocp.staged_payloads.processing.summarize_reports.s") as mock_summarize_reports:
                processing.summarize_manifest(report_meta, self.manifest_id)
                mock_summarize_reports.assert_called_with(expected_meta, OCPQueue.DEFAULT)

        with patch(
            "masu.processor.ocp.staged_payloads.processing.MANIFEST_ACCESSOR.manifest_ready_for_summary",
            return_value=False,
        ):
            with patch("masu.processor.ocp.staged_payloads.processing.summarize_reports.s") as mock_summarize_reports:
                processing.summarize_manifest(report_meta, self.manifest_id)
                mock_summarize_reports.assert_not_called()

    def test_summarize_manifest_invalid_dates(self):
        """Test report summarization."""
        table = [
            {
                "name": "missing start and end",
                "start": None,
                "end": None,
                "cr_status": {},
            },
            {
                "name": "invalid start date",
                "start": "0001-01-01 00:00:00+00:00",
                "end": str(datetime.now()),
                "cr_status": {"reports": {"data_collection_message": "it's a bad payload"}},
            },
            {
                "name": "invalid start and end dates",
                "start": "0001-01-01 00:00:00+00:00",
                "end": "0001-01-01 00:00:00+00:00",
                "cr_status": {"reports": {"data_collection_message": "it's a bad payload"}},
            },
        ]

        report_meta = {
            "schema_name": "test_schema",
            "manifest_id": "1",
            "provider_uuid": uuid.uuid4(),
            "provider_type": "OCP",
            "compression": "UNCOMPRESSED",
            "file": "/path/to/file.csv",
        }
        for t in table:
            with self.subTest(test=t.get("name")):
                report_meta["start"] = t.get("start")
                report_meta["end"] = t.get("end")
                report_meta["cr_status"] = t.get("cr_status")

                with patch(
                    "masu.processor.ocp.staged_payloads.processing.summarize_reports.s"
                ) as mock_summarize_reports:
                    mock_summarize_reports.assert_not_called()
                    async_id = processing.summarize_manifest(report_meta, self.manifest_id)
                    self.assertIsNone(async_id)

    def test_extract_payload(self):
        """Test to verify extracting payload is successful."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir):
            with patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ):
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                    return_value=1,
                ):
                    with patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None):
                        processing.extract_payload(
                            tarball_path,
                            "test_request_id",
                            "fake_identity",
                            {"account": "1234", "org_id": "5678"},
                        )
                        expected_path = f"{Config.INSIGHTS_LOCAL_REPORT_DIR}/{self.cluster_id}/{self.date_range}/"
                        self.assertTrue(os.path.isdir(expected_path))
                        shutil.rmtree(fake_dir, ignore_errors=True)

    def _extract_with_payload_lock(self, acquired):
        """Run extract_payload with the payload lock flag on and the lock result forced."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, fake_dir, True)
        with (
            patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir),
            patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ),
            patch(
                "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                return_value=1,
            ),
            patch("masu.processor.ocp.staged_payloads.processing.record_report_status", return_value=True),
            patch(
                "masu.processor.ocp.staged_payloads.processing.is_feature_flag_enabled_by_schema",
                side_effect=lambda schema, flag, **kwargs: flag == OCP_PAYLOAD_PROCESSING_LOCK_FLAG,
            ),
            patch(
                "masu.processor.ocp.staged_payloads.processing.try_lock_payload", return_value=acquired
            ) as mock_try_lock,
            patch("masu.processor.ocp.staged_payloads.processing.record_all_manifest_files") as mock_record_files,
            patch("masu.processor.ocp.staged_payloads.processing.OCP_PAYLOAD_LOCK_CONTENDED_COUNTER") as mock_counter,
        ):
            result = processing.extract_payload(
                tarball_path, "test_request_id", "fake_identity", {"account": "1234", "org_id": "5678"}
            )
        return result, mock_try_lock, mock_record_files, mock_counter

    def test_extract_payload_defers_payload_held_by_another_worker(self):
        """With the payload lock flag on, a payload another worker is processing is deferred (COST-8751)."""
        with self.assertRaises(PayloadInProgressError):
            self._extract_with_payload_lock(acquired=False)

    def test_extract_payload_contention_is_counted_and_records_nothing(self):
        """A deferred delivery does no work: no manifest files recorded, contention counted."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        with (
            patch(
                "masu.processor.ocp.staged_payloads.processing.try_lock_payload", return_value=False
            ) as mock_try_lock,
            patch("masu.processor.ocp.staged_payloads.processing.record_all_manifest_files") as mock_record_files,
            patch("masu.processor.ocp.staged_payloads.processing.OCP_PAYLOAD_LOCK_CONTENDED_COUNTER") as mock_counter,
            patch(
                "masu.processor.ocp.staged_payloads.processing.is_feature_flag_enabled_by_schema",
                side_effect=lambda schema, flag, **kwargs: flag == OCP_PAYLOAD_PROCESSING_LOCK_FLAG,
            ),
            patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ),
            patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", tempfile.mkdtemp()),
        ):
            with self.assertRaises(PayloadInProgressError):
                processing.extract_payload(
                    tarball_path, "test_request_id", "fake_identity", {"account": "1234", "org_id": "5678"}
                )
        self.assertEqual(mock_try_lock.call_args.args[0], self.ocp_source.koku_uuid)
        mock_record_files.assert_not_called()
        mock_counter.inc.assert_called_once()

    def test_legacy_processing_retries_payload_held_by_another_worker(self):
        """The listener path raises a retryable error, so the offset is rewound, not committed."""
        value = {"request_id": "1", "url": "http://unreal", "b64_identity": ""}
        payload_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, payload_dir, True)
        with (
            patch("masu.external.kafka_msg_handler.download_payload", return_value=payload_dir / "payload.tar.gz"),
            patch(
                "masu.external.kafka_msg_handler.extract_payload",
                side_effect=PayloadInProgressError("held"),
            ),
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.legacy_message_processing("1", value, {"org_id": "1234567"})

    def test_extract_payload_takes_payload_lock_for_the_files_in_the_payload(self):
        """The lock covers the report files present in this payload and processing continues."""
        _, mock_try_lock, mock_record_files, mock_counter = self._extract_with_payload_lock(acquired=True)
        mock_try_lock.assert_called_once()
        locked_provider, locked_uuid, locked_files = mock_try_lock.call_args.args[:3]
        self.assertEqual(locked_provider, self.ocp_source.koku_uuid)
        self.assertTrue(locked_files)
        self.assertTrue(all(name.endswith(".csv") for name in locked_files))
        mock_record_files.assert_called_once()
        mock_counter.inc.assert_not_called()

    def test_process_messages_holds_payload_lock_scope_through_processing(self):
        """Extraction and line item processing both run inside the payload lock scope."""
        events = []

        class RecordingScope:
            def __enter__(self):
                events.append("enter")

            def __exit__(self, *exc):
                events.append("exit")
                return False

        msg = MockMessage(value_dict={"request_id": "1", "url": "http://unreal", "b64_identity": ""})
        with (
            patch("masu.external.kafka_msg_handler.payload_lock_scope", return_value=RecordingScope()),
            patch(
                "masu.external.kafka_msg_handler.handle_message",
                side_effect=lambda m: events.append("extract") or (msg_handler.SUCCESS_CONFIRM_STATUS, [{}], "uuid"),
            ),
            patch(
                "masu.external.kafka_msg_handler.process_extracted_reports",
                side_effect=lambda *args: events.append("process"),
            ),
            patch("masu.external.kafka_msg_handler.send_confirmation"),
        ):
            msg_handler.process_messages(msg)
        self.assertEqual(events, ["enter", "extract", "process", "exit"])

    def test_extract_payload_local_report_dir(self):
        """Test that staged ingress can extract into a request-specific directory."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        work_dir = Path(tempfile.mkdtemp())
        shared_dir = tempfile.mkdtemp()
        try:
            with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", shared_dir):
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                    return_value=self.ocp_source,
                ):
                    with patch(
                        "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                        return_value=1,
                    ):
                        with patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None):
                            processing.extract_payload(
                                tarball_path,
                                "test_request_id",
                                "fake_identity",
                                {"account": "1234", "org_id": "5678"},
                                local_report_dir=work_dir,
                            )
            self.assertTrue(any(work_dir.iterdir()))
            self.assertFalse(
                os.path.isdir(f"{shared_dir}/{self.cluster_id}/{self.date_range}/"),
                "shared INSIGHTS_LOCAL_REPORT_DIR must not be used when local_report_dir is set",
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            shutil.rmtree(shared_dir, ignore_errors=True)

    def test_extract_payload_cross_org_flag_not_checked_on_successful_lookup(self):
        """Cross-org lookup flag is not consulted when the standard org_id lookup succeeds."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir):
            with (
                patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                    return_value=self.ocp_source,
                ),
                patch(
                    "masu.processor.ocp.staged_payloads.processing.is_feature_flag_enabled_by_schema",
                ) as mock_flag,
                patch(
                    "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                    return_value=1,
                ),
                patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None),
            ):
                processing.extract_payload(
                    tarball_path,
                    "test_request_id",
                    "fake_identity",
                    {"account": "1234", "org_id": "5678"},
                )
                cross_org_flag_calls = [
                    c for c in mock_flag.call_args_list if c.args[1] == CROSS_ORG_CLUSTER_LOOKUP_FLAG
                ]
                self.assertEqual(cross_org_flag_calls, [])
                shutil.rmtree(fake_dir, ignore_errors=True)

    def test_extract_payload_cross_org_flag_enabled_retries_without_org_filter(self):
        """Test that when standard lookup fails and flag is on, a cross-org lookup is attempted."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir):
            with (
                patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                    side_effect=[None, self.ocp_source],
                ) as mock_lookup,
                patch(
                    "masu.processor.ocp.staged_payloads.processing.is_feature_flag_enabled_by_schema",
                    return_value=True,
                ),
                patch("masu.processor.ocp.staged_payloads.processing.Customer"),
                patch(
                    "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                    return_value=1,
                ),
                patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None),
            ):
                processing.extract_payload(
                    tarball_path,
                    "test_request_id",
                    "fake_identity",
                    {"account": "1234", "org_id": self.org_id},
                )
                self.assertEqual(mock_lookup.call_count, 2)
                _, second_call_kwargs = mock_lookup.call_args
                self.assertTrue(second_call_kwargs.get("skip_org_id_filter"))
                shutil.rmtree(fake_dir, ignore_errors=True)

    def test_extract_payload_cross_org_flag_disabled_does_not_retry(self):
        """Test that when standard lookup fails and flag is off, no cross-org retry is attempted."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        with (
            patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=None,
            ) as mock_lookup,
            patch(
                "masu.processor.ocp.staged_payloads.processing.is_feature_flag_enabled_by_schema",
                return_value=False,
            ),
            patch("masu.processor.ocp.staged_payloads.processing.Customer"),
        ):
            processing.extract_payload(
                tarball_path,
                "test_request_id",
                "fake_identity",
                {"account": "1234", "org_id": "5678"},
            )
            self.assertEqual(mock_lookup.call_count, 1)

    @override_settings(ONPREM=False)
    @patch("masu.processor.ocp.staged_payloads.processing.ROSReportShipper")
    def test_extract_payload_ROS_report(self, mock_ros_shipper):
        """Test to verify extracting a ROS payload is successful."""
        ros_file_name = "e6b3701e-1e91-433b-b238-a31e49937558_ROS.csv"
        tarball_path = write_tarball_to_tmpdir(self.ros_tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir):
            with patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ):
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                    return_value=1,
                ):
                    with patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None):
                        processing.extract_payload(
                            tarball_path,
                            "test_request_id",
                            "fake_identity",
                            {"account": "1234", "org_id": "5678"},
                        )
                        mock_ros_shipper.return_value.process_manifest_reports.assert_called_once()
                        # call_args is a tuple of arguments
                        # process_manifest_reports takes a list of tuples and the 1st value is the filename
                        call_args, _ = mock_ros_shipper.return_value.process_manifest_reports.call_args
                        self.assertTrue(call_args[0][0][0], ros_file_name)
                        shutil.rmtree(fake_dir, ignore_errors=True)

    @override_settings(ONPREM=True)
    @patch("masu.processor.ocp.staged_payloads.processing.ROSReportShipper")
    def test_extract_payload_skips_ROS_reports_onprem(self, mock_ros_shipper):
        """Test that on-prem extraction never builds the ROS shipper, so nothing is sent to Kafka or the ROS bucket."""
        tarball_path = write_tarball_to_tmpdir(self.ros_tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, fake_dir, ignore_errors=True)
        with (
            patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir),
            patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ),
            patch(
                "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                return_value=1,
            ),
            patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None),
        ):
            _, manifest_uuid = processing.extract_payload(
                tarball_path,
                "test_request_id",
                "fake_identity",
                {"account": "1234", "org_id": "5678"},
            )
        mock_ros_shipper.assert_not_called()
        self.assertIsNotNone(manifest_uuid)

    @override_settings(ONPREM=False)
    @patch("masu.processor.ocp.staged_payloads.processing.ROSReportShipper")
    def test_extract_payload_ROS_report_exception(self, mock_ros_shipper):
        """Test to verify an exception during ROS processing results in a warning log."""
        tarball_path = write_tarball_to_tmpdir(self.ros_tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir):
            with patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ):
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                    return_value=1,
                ):
                    with patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None):
                        mock_ros_shipper.return_value.process_manifest_reports.side_effect = Exception
                        with self.assertLogs(
                            logger="masu.processor.ocp.staged_payloads.processing", level=logging.WARNING
                        ):
                            processing.extract_payload(
                                tarball_path,
                                "test_request_id",
                                "fake_identity",
                                {"account": "1234", "org_id": "5678"},
                            )
                        shutil.rmtree(fake_dir, ignore_errors=True)

    @patch("masu.processor.ocp.staged_payloads.processing.ROSReportShipper")
    def test_extract_payload_dates(self, _):
        """Test to verify extracting payload is successful."""
        tarball_path = write_tarball_to_tmpdir(self.dates_tarball, self)
        fake_dir = tempfile.mkdtemp()
        with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir):
            with patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ):
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                    return_value=1,
                ):
                    with patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None):
                        processing.extract_payload(
                            tarball_path,
                            "test_request_id",
                            "fake_identity",
                            {"account": "1234", "org_id": "5678"},
                        )
                        expected_path = (
                            f"{Config.INSIGHTS_LOCAL_REPORT_DIR}/"
                            "16b9a60d-0774-4102-9028-bd28d6c38ac2/21230801-21230901"
                        )
                        self.assertTrue(os.path.isdir(expected_path))
                        shutil.rmtree(fake_dir, ignore_errors=True)

    def test_extract_payload_no_account(self):
        """Test to verify extracting payload when no provider exists."""
        tarball_path = write_tarball_to_tmpdir(self.tarball_file, self)
        with patch(
            "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
            return_value=None,
        ):
            self.assertFalse(
                processing.extract_payload(tarball_path, "test_request_id", "fake_identity", {"org_id": self.org_id})[
                    0
                ]
            )

    def test_extract_incomplete_file_payload(self):
        """Test to verify extracting payload missing report files is successful."""
        tarball_path = write_tarball_to_tmpdir(self.bad_tarball_file, self)
        fake_dir = tempfile.mkdtemp()
        with patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir):
            with patch(
                "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                return_value=self.ocp_source,
            ):
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest",
                    return_value=1,
                ):
                    with patch("masu.processor.ocp.staged_payloads.processing.record_report_status"):
                        processing.extract_payload(
                            tarball_path,
                            "test_request_id",
                            "fake_identity",
                            {"account": "1234", "org_id": "5678"},
                        )
                        expected_path = f"{Config.INSIGHTS_LOCAL_REPORT_DIR}/{self.cluster_id}/{self.date_range}/"
                        self.assertFalse(os.path.isdir(expected_path))
                        shutil.rmtree(fake_dir, ignore_errors=True)

    def test_extract_payload_outside_retention(self):
        """Test to verify extracting payload is skipped if data is old."""
        tarball_path = write_tarball_to_tmpdir(self.retention_tarball_file, self)
        with patch(
            "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
            return_value=self.ocp_source,
        ):
            with patch(
                "masu.processor.ocp.staged_payloads.processing.create_cost_and_usage_report_manifest", return_value=1
            ):
                with patch("masu.processor.ocp.staged_payloads.processing.record_report_status", returns=None):
                    result, _ = processing.extract_payload(
                        tarball_path,
                        "test_request_id",
                        "fake_identity",
                        {"account": "1234", "org_id": "5678"},
                    )
                    self.assertIsNone(result)

    def test_extract_no_manifest(self):
        """Test to verify extracting payload missing a manifest is not successful."""
        tarball_path = write_tarball_to_tmpdir(self.no_manifest_file, self)
        with self.assertRaises(msg_handler.KafkaMsgHandlerError):
            processing.extract_payload(tarball_path, "test_request_id", "fake_identity", {})

    def test_extract_payload_empty_file_error(self):
        """Test to verify extracting payload with empty file logs warning and continues processing."""
        tarball_path = write_tarball_to_tmpdir(self.empty_file_payload, self)
        with tempfile.TemporaryDirectory() as fake_dir:
            with (
                patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir),
                patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                    return_value=self.ocp_source,
                ),
                patch("masu.processor.ocp.staged_payloads.processing.copy_local_report_file_to_s3_bucket"),
            ):
                with self.assertLogs(logger="masu.processor.ocp.staged_payloads.processing", level=logging.WARNING):
                    report_metas, manifest_uuid = processing.extract_payload(
                        tarball_path,
                        "test_request_id",
                        "fake_identity",
                        {"account": "1234", "org_id": "5678"},
                    )
                    # Verify that processing continues despite empty file
                    self.assertIsNotNone(manifest_uuid)
                    self.assertTrue(report_metas)

    @patch(
        "masu.processor.ocp.staged_payloads.processing.extract_tarball_to_directory",
        side_effect=msg_handler.KafkaMsgHandlerError("Extraction failure."),
    )
    def test_extract_bad_payload_not_tar(self, mock_extract_tarball):
        """Test to verify extracting payload missing report files is not successful."""
        tarball_path = write_tarball_to_tmpdir(self.bad_tarball_file, self)
        with patch(
            "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
            return_value=self.ocp_source,
        ):
            with self.assertRaises(msg_handler.KafkaMsgHandlerError):
                processing.extract_payload(
                    tarball_path,
                    "test_request_id",
                    "fake_identity",
                    {"account": "1234", "org_id": self.org_id},
                )

    def test_download_payload_bad_url(self):
        """Test that download_payload raises KafkaMsgHandlerError on HTTP error."""
        payload_url = "http://insights-upload.com/quarnantine/file_to_validate"
        with requests_mock.mock() as m:
            m.get(payload_url, exc=HTTPError)
            with tempfile.TemporaryDirectory() as fake_data_dir:
                with patch.object(Config, "DATA_DIR", fake_data_dir):
                    with self.assertRaises(msg_handler.KafkaMsgHandlerError):
                        download.download_payload("test_request_id", payload_url, {})
                    self.assertEqual(os.listdir(fake_data_dir), [])

    def test_download_payload_unable_to_write(self):
        """Test that download_payload raises KafkaMsgHandlerError when the file cannot be written."""
        payload_url = "http://insights-upload.com/quarnantine/file_to_validate"
        with requests_mock.mock() as m:
            m.get(payload_url, content=self.tarball_file)
            with tempfile.TemporaryDirectory() as fake_data_dir:
                with patch.object(Config, "DATA_DIR", fake_data_dir):
                    with patch("masu.external.downloader.ocp.download.Path.open", side_effect=PermissionError):
                        with self.assertRaises(msg_handler.KafkaMsgHandlerError):
                            download.download_payload("test_request_id", payload_url, {})

    def test_download_payload_connection_error_cleans_temp_dir(self):
        """Test that a non-HTTP download error still raises and removes the DATA_DIR temp dir."""
        payload_url = "http://insights-upload.com/quarnantine/file_to_validate"
        with requests_mock.mock() as m:
            m.get(payload_url, exc=RequestsConnectionError)
            with tempfile.TemporaryDirectory() as fake_data_dir:
                with patch.object(Config, "DATA_DIR", fake_data_dir):
                    with self.assertRaises(RequestsConnectionError):
                        download.download_payload("test_request_id", payload_url, {})
                    self.assertEqual(os.listdir(fake_data_dir), [])

    def test_download_payload_exceeds_total_time_limit(self):
        """A trickle download must fail once the total wall-clock budget is exhausted."""
        payload_url = "http://insights-upload.com/quarnantine/file_to_validate"
        chunk_one = b"a" * download._DOWNLOAD_CHUNK_BYTES
        chunk_two = b"b" * download._DOWNLOAD_CHUNK_BYTES
        monotonic_values = itertools.chain(
            [0.0, 0.0],
            [download._TOTAL_DOWNLOAD_TIMEOUT_SECONDS + 1],
        )
        with requests_mock.mock() as m:
            m.get(payload_url, content=chunk_one + chunk_two)
            with tempfile.TemporaryDirectory() as fake_data_dir:
                with patch.object(Config, "DATA_DIR", fake_data_dir):
                    with patch(
                        "masu.external.downloader.ocp.download.time.monotonic",
                        side_effect=lambda: next(monotonic_values),
                    ):
                        with self.assertRaises(msg_handler.KafkaMsgHandlerError):
                            download.download_payload("test_request_id", payload_url, {})
                    self.assertEqual(os.listdir(fake_data_dir), [])

    def test_download_payload_exceeds_max_size(self):
        """Downloads larger than the ingress payload cap must fail and clean up."""
        payload_url = "http://insights-upload.com/quarnantine/file_to_validate"
        max_bytes = 16
        with requests_mock.mock() as m:
            m.get(payload_url, content=b"x" * (max_bytes + 1))
            with tempfile.TemporaryDirectory() as fake_data_dir:
                with patch.object(Config, "DATA_DIR", fake_data_dir):
                    with patch.object(download, "_MAX_PAYLOAD_BYTES", max_bytes):
                        with self.assertRaises(msg_handler.KafkaMsgHandlerError):
                            download.download_payload("test_request_id", payload_url, {})
                    self.assertEqual(os.listdir(fake_data_dir), [])

    def test_extract_payload_wrong_file_type(self):
        """Test that extract_payload raises KafkaMsgHandlerError when the file is not a valid tar.gz."""
        with open("./koku/masu/test/data/test_cur.csv", "rb") as f:
            csv_bytes = f.read()
        tarball_path = write_tarball_to_tmpdir(csv_bytes, self)
        tarball_path.write_bytes(csv_bytes)  # overwrite with raw CSV (not a valid tar.gz)
        with self.assertRaises(msg_handler.KafkaMsgHandlerError):
            processing.extract_payload(tarball_path, "test_request_id", "fake_identity", {})

    def test_send_confirmation_error(self):
        """Set up the test for raising a kafka error during sending confirmation."""
        # grab the connection error count before
        connection_errors_before = WORKER_REGISTRY.get_sample_value("kafka_connection_errors_total")
        with patch("masu.external.kafka_msg_handler.get_producer", side_effect=KafkaMsgHandlerError):
            with self.assertRaises(msg_handler.KafkaMsgHandlerError):
                msg_handler.send_confirmation(request_id="foo", status=msg_handler.SUCCESS_CONFIRM_STATUS)
            # assert that the error caused the kafka error metric to be incremented
            connection_errors_after = WORKER_REGISTRY.get_sample_value("kafka_connection_errors_total")
            self.assertEqual(connection_errors_after - connection_errors_before, 1)

    def test_delivery_callback(self):
        """Test that delivery callback raises KafkaMsgHandlerError."""
        msg = "a mock message"
        err = MockError(KafkaError._MSG_TIMED_OUT)
        with self.assertLogs(logger="masu.external.kafka_msg_handler", level=logging.INFO):
            msg_handler.delivery_callback(None, msg)

        with self.assertLogs(logger="masu.external.kafka_msg_handler", level=logging.ERROR):
            msg_handler.delivery_callback(err, msg)

    def test_summarize_manifest_called_with_XL_queue(self):
        """Test report summarization."""
        report_meta = {
            "schema": "test_schema",
            "schema_name": "test_schema",
            "provider_type": "OCP",
            "provider_uuid": uuid.uuid4(),
            "manifest_id": "1",
            "start": str(datetime.now()),
            "end": str(datetime.now()),
            "ocp_files_to_process": {"filename": {"meta_reportdatestart": str(date.today())}},
        }

        # Check when manifest is done
        mock_manifest_accessor = FakeManifest(num_processed_files=2, num_total_files=2)

        with patch("masu.processor.ocp.staged_payloads.processing.ReportManifestDBAccessor") as mock_accessor:
            mock_accessor.return_value.__enter__.return_value = mock_manifest_accessor
            with patch("masu.processor.ocp.staged_payloads.processing.summarize_reports.s") as mock_summarize_reports:
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.get_customer_queue", return_value=OCPQueue.XL
                ):
                    processing.summarize_manifest(report_meta, self.manifest_id)
                    self.assertIn(OCPQueue.XL, mock_summarize_reports.call_args.args)

    def test_extract_payload_content_and_process_cr(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp = tempfile.NamedTemporaryFile(dir=tmp_dir, delete=False)
            with open(tmp.name, "wb") as f:
                f.write(self.dates_tarball)

            filename = Path(tmp.name)
            manifest, _ = processing.extract_payload_contents(uuid.uuid4().hex, filename, {})
            manifest_path = filename.parent.joinpath(manifest)
            self.assertTrue(os.path.isfile(manifest_path))

            report_meta = utils.parse_manifest(manifest_path.parent)
            self.assertEqual(report_meta.version, "e03142a32dce56bced9dde7963859832129f1a3a")
            self.assertEqual(report_meta.operator_version, "e03142a32dce56bced9dde7963859832129f1a3a")
            cr_data = processing.process_cr(report_meta, {})
            self.assertEqual(cr_data["operator_version"], "e03142a32dce56bced9dde7963859832129f1a3a")

            report_meta.version = "b5a2c05255069215eb564dcc5c4ec6ca4b33325d"
            report_meta = utils.Manifest.model_validate(report_meta.model_dump())
            self.assertEqual(report_meta.operator_version, "costmanagement-metrics-operator:3.0.1")
            cr_data = processing.process_cr(report_meta, {})
            self.assertEqual(cr_data["operator_version"], "costmanagement-metrics-operator:3.0.1")

            # test that we warn when basic auth is being used:
            report_meta.cr_status["authentication"]["type"] = "basic"
            with self.assertLogs(logger="masu.processor.ocp.staged_payloads.processing", level=logging.INFO) as log:
                processing.process_cr(report_meta, {})
                self.assertEqual(len(log.output), 2)
                self.assertIn("cluster is using basic auth", log.output[1])

    def test_extract_payload_contents_no_manifest_raises(self):
        """Test that extract_payload_contents raises KafkaMsgHandlerError when no manifest.json is in the tarball.

        Covers the ValueError branch in extract_payload_contents (lines 361-365) where
        get_manifest_member_name raises because no manifest.json member was extracted.
        """
        tar_bytes_io = io.BytesIO()
        with tarfile.open(fileobj=tar_bytes_io, mode="w") as tar:
            content = b"usage,data\n"
            info = tarfile.TarInfo(name="report.csv")
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        tar_bytes_io.seek(0)
        gz_bytes_io = io.BytesIO()
        with gzip.GzipFile(fileobj=gz_bytes_io, mode="wb") as gz:
            gz.write(tar_bytes_io.read())
        tarball_path = write_tarball_to_tmpdir(gz_bytes_io.getvalue(), self)
        with self.assertRaises(KafkaMsgHandlerError):
            processing.extract_payload_contents("test_request_id", tarball_path, {})

    def test_create_cost_and_usage_report_manifest(self):
        manifest = Path("koku/masu/test/data/ocp/payload2/manifest.json")
        report_meta = utils.parse_manifest(manifest.parent)
        manifest_id = processing.create_cost_and_usage_report_manifest(self.ocp_provider_uuid, report_meta, {})
        manifest = CostUsageReportManifest.objects.get(id=manifest_id)
        self.assertEqual(manifest.assembly_id, str(report_meta.uuid))
        self.assertEqual(manifest.export_datetime, report_meta.date)
        self.assertEqual(manifest.operator_version, "e03142a32dce56bced9dde7963859832129f1a3a")

    def test_divide_csv_daily(self):
        """Test the divide_csv_daily method."""
        with tempfile.TemporaryDirectory() as td:
            filename = "storage_data.csv"
            file_path = Path(td, filename)
            with patch("masu.processor.ocp.staged_payloads.processing.pd") as mock_pd:
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.detect_type",
                    return_value=("storage_usage", None),
                ):
                    dates = ["2020-01-01 00:00:00 +UTC", "2020-01-02 00:00:00 +UTC"]
                    hour_dict = {"2020-01-01": 1, "2020-01-02": 1}
                    mock_report = {
                        "interval_start": dates,
                        "persistentvolumeclaim_labels": ["label1", "label2"],
                    }
                    df = pd.DataFrame(data=mock_report)
                    mock_pd.read_csv.return_value = df
                    daily_files = processing.divide_csv_daily(file_path, self.ocp_manifest_id, hour_dict)
                    daily_files_again = processing.divide_csv_daily(file_path, self.ocp_manifest_id, hour_dict)
                    self.assertNotEqual([], daily_files)
                    self.assertEqual(len(daily_files), 2)
                    expected_dates = [datetime.strptime(date[:10], "%Y-%m-%d") for date in dates]
                    gen_files = [
                        f"storage_usage.2020-01-01.{self.ocp_manifest_id}.0.csv",
                        f"storage_usage.2020-01-02.{self.ocp_manifest_id}.0.csv",
                    ]
                    expected = [
                        {"filepath": Path(td, gen_file), "date": expected_dates[i], "num_hours": 1}
                        for i, gen_file in enumerate(gen_files)
                    ]
                    for expected_item in expected:
                        self.assertIn(expected_item, daily_files)
                    gen_files_again = [
                        f"storage_usage.2020-01-01.{self.ocp_manifest_id}.1.csv",
                        f"storage_usage.2020-01-02.{self.ocp_manifest_id}.1.csv",
                    ]
                    expected_again = [
                        {"filepath": Path(td, gen_file), "date": expected_dates[i], "num_hours": 1}
                        for i, gen_file in enumerate(gen_files_again)
                    ]
                    for expected_item in expected_again:
                        self.assertIn(expected_item, daily_files_again)
                    manifest = CostUsageReportManifest.objects.get(id=self.ocp_manifest_id)
                    self.assertEqual(manifest.report_tracker[f"storage_usage.2020-01-01.{self.ocp_manifest_id}"], 2)
                    self.assertEqual(manifest.report_tracker[f"storage_usage.2020-01-02.{self.ocp_manifest_id}"], 2)

    def test_get_data_frame_no_tokenizing_error(self):
        """Test get_data_frame does not raise Tokenizing error when reading files."""

        file_paths = [
            Path("./koku/masu/test/data/ocp/valid-csv.csv"),
            Path("./koku/masu/test/data/ocp/tokenizing-error.csv"),
        ]
        for file_path in file_paths:
            try:
                processing.get_data_frame(file_path)
            except Exception:
                self.fail(f"failed to read: {file_path}")

    def test_get_data_frame_empty_file_error(self):
        """Test get_data_frame raises EmptyPayloadFileError when file is empty."""
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Create an empty CSV file
            empty_file_path = Path(tmp_dir, "empty_file.csv")
            empty_file_path.touch()  # Creates empty file

            # Test that EmptyPayloadFileError is raised
            with self.assertRaises(EmptyPayloadFileError) as context:
                processing.get_data_frame(empty_file_path)

            # Verify the error message
            self.assertEqual(str(context.exception), "File is empty.")

    @patch("masu.processor.ocp.staged_payloads.processing.os")
    @patch("masu.processor.ocp.staged_payloads.processing.copy_local_report_file_to_s3_bucket")
    @patch("masu.processor.ocp.staged_payloads.processing.divide_csv_daily")
    @patch("masu.processor.ocp.staged_payloads.processing.get_data_frame")
    def test_create_daily_archives_very_old_operator(self, mock_get_data_frame, mock_divide, *args):
        """Test that this method returns a file list."""
        # modify the manifest to remove the operator version to test really old operators:
        self.ocp_manifest.operator_version = None
        self.ocp_manifest.save()

        daily_files = [
            {"filepath": FILE_PATH_ONE, "date": datetime.fromisoformat("2020-01-01"), "num_hours": 1},
            {"filepath": FILE_PATH_TWO, "date": datetime.fromisoformat("2020-01-01"), "num_hours": 1},
        ]
        expected_filenames = [FILE_PATH_ONE, FILE_PATH_TWO]

        mock_get_data_frame.return_value = pd.DataFrame()
        mock_divide.return_value = daily_files

        file_path = Path("path")
        result = processing.create_daily_archives(self.fake_payload_info, file_path, {})

        self.assertCountEqual(result.keys(), expected_filenames)

    @patch("masu.processor.ocp.staged_payloads.processing.os")
    @patch("masu.processor.ocp.staged_payloads.processing.copy_local_report_file_to_s3_bucket")
    @patch("masu.processor.ocp.staged_payloads.processing.get_data_frame")
    def test_create_daily_archives_non_daily_operator_files(self, mock_get_data_frame, *args):
        """Test that this method returns a file list."""
        mock_get_data_frame.return_value = pd.DataFrame()

        file_path = Path("path")

        context = {"version": "1"}
        expected = [file_path]
        result = processing.create_daily_archives(self.fake_payload_info, file_path, context)
        self.assertCountEqual(result.keys(), expected)

    @patch("masu.processor.ocp.staged_payloads.processing.os")
    @patch("masu.processor.ocp.staged_payloads.processing.copy_local_report_file_to_s3_bucket")
    @patch("masu.processor.ocp.staged_payloads.processing.divide_csv_daily")
    @patch("masu.processor.ocp.staged_payloads.processing.get_data_frame")
    def test_create_daily_archives_daily_operator_files(self, mock_get_data_frame, mock_divide, *args):
        """Test that this method returns a file list."""
        self.ocp_manifest.operator_daily_reports = True
        self.ocp_manifest.save()

        daily_files = [
            {"filepath": FILE_PATH_ONE, "date": datetime.fromisoformat("2020-01-01"), "num_hours": 23},
            {"filepath": FILE_PATH_TWO, "date": datetime.fromisoformat("2020-01-02"), "num_hours": 24},
        ]
        expected_filenames = [FILE_PATH_ONE, FILE_PATH_TWO]
        january_first_prefix = get_path_prefix(
            self.schema_name,
            "OCP",
            self.ocp_provider_uuid,
            datetime.fromisoformat("2020-01-01"),
            Config.CSV_DATA_TYPE,
        )
        january_second_prefix = get_path_prefix(
            self.schema_name,
            "OCP",
            self.ocp_provider_uuid,
            datetime.fromisoformat("2020-01-02"),
            Config.CSV_DATA_TYPE,
        )
        expected_result = {
            FILE_PATH_ONE: {
                "meta_reportdatestart": "2020-01-01",
                "meta_reportnumhours": "23",
                "s3_key": f"{january_first_prefix}/{FILE_PATH_ONE.name}",
            },
            FILE_PATH_TWO: {
                "meta_reportdatestart": "2020-01-02",
                "meta_reportnumhours": "24",
                "s3_key": f"{january_second_prefix}/{FILE_PATH_TWO.name}",
            },
        }

        mock_get_data_frame.return_value = pd.DataFrame()
        mock_divide.return_value = daily_files

        file_path = Path("path")
        result = processing.create_daily_archives(self.fake_payload_info, file_path, {})

        self.assertCountEqual(result.keys(), expected_filenames)
        self.assertDictEqual(result, expected_result)

    @patch("masu.processor.ocp.staged_payloads.processing.os")
    @patch("masu.processor.ocp.staged_payloads.processing.copy_local_report_file_to_s3_bucket")
    @patch("masu.processor.ocp.staged_payloads.processing.divide_csv_daily")
    @patch("masu.processor.ocp.staged_payloads.processing.get_data_frame")
    def test_create_daily_archives_daily_operator_files_empty_file(self, mock_get_data_frame, mock_divide, *args):
        """Test that this method returns a file list."""
        self.ocp_manifest.operator_daily_reports = True
        self.ocp_manifest.save()

        start_date = self.dh.this_month_start
        self.fake_payload_info.manifest.date = start_date

        # simulate empty report file
        mock_get_data_frame.return_value = pd.DataFrame()
        mock_divide.return_value = None

        file_path = Path("path")
        s3_prefix = get_path_prefix(self.schema_name, "OCP", self.ocp_provider_uuid, start_date, Config.CSV_DATA_TYPE)
        expected_result = {
            file_path: {
                "meta_reportdatestart": str(start_date.date()),
                "meta_reportnumhours": "0",
                "s3_key": f"{s3_prefix}/{file_path.name}",
            },
        }

        result = processing.create_daily_archives(self.fake_payload_info, file_path, {})

        self.assertCountEqual(result.keys(), [file_path])
        self.assertDictEqual(result, expected_result)

    def test_divide_csv_daily_leading_zeros(self):
        """Test if the divide_csv_daily method will keep the leading zeros."""

        with tempfile.TemporaryDirectory() as td:
            filename = "storage_data.csv"
            file_path = Path(td, filename)
            with patch("masu.processor.ocp.staged_payloads.processing.pd") as mock_pd:
                with patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.detect_type",
                    return_value=("storage_usage", None),
                ):
                    dates = ["2020-01-01 00:00:00 +UTC", "2020-01-02 00:00:00 +UTC"]
                    mock_report = {
                        "interval_start": dates,
                        "persistentvolumeclaim_labels": ["0099999999999", "0099999999999"],
                    }
                    df = pd.DataFrame(data=mock_report)
                    mock_pd.read_csv.return_value = df
                    daily_files = processing.divide_csv_daily(file_path, self.ocp_manifest_id, {})

                    for daily_file in daily_files:
                        with open(str(daily_file["filepath"])) as file:
                            csv = file.readlines()

                        self.assertIn("0099999999999", csv[1])

    def test_read_manifest_from_tarball_rejects_unsafe_manifest_paths(self):
        """Test manifest fields with path separators are rejected before extraction."""
        manifest_dict = json.loads(Path("koku/masu/test/data/ocp/payload2/manifest.json").read_text())
        manifest_dict["cluster_id"] = "../../evil-cluster"
        with tempfile.TemporaryDirectory() as tmp_dir:
            tarball_path = Path(tmp_dir, "payload.tar.gz")
            tarball_path.write_bytes(build_test_tarball_bytes(manifest_dict))
            with self.assertRaises(KafkaMsgHandlerError):
                download.read_manifest_from_tarball("test_request_id", tarball_path, {})

    def test_read_manifest_from_tarball_rejects_oversized_manifest(self):
        """Test that a manifest.json exceeding MAX_MANIFEST_BYTES raises KafkaMsgHandlerError."""
        oversized_content = b"x" * (download.MAX_MANIFEST_BYTES + 1)
        tar_bytes_io = io.BytesIO()
        with tarfile.open(fileobj=tar_bytes_io, mode="w") as tar:
            member_info = tarfile.TarInfo(name="manifest.json")
            member_info.size = len(oversized_content)
            tar.addfile(member_info, io.BytesIO(oversized_content))
        tar_bytes_io.seek(0)
        gz_bytes_io = io.BytesIO()
        with gzip.GzipFile(fileobj=gz_bytes_io, mode="wb") as gz:
            gz.write(tar_bytes_io.read())
        with tempfile.TemporaryDirectory() as tmp_dir:
            tarball_path = Path(tmp_dir, "payload.tar.gz")
            tarball_path.write_bytes(gz_bytes_io.getvalue())
            with self.assertRaises(KafkaMsgHandlerError):
                download.read_manifest_from_tarball("test_request_id", tarball_path, {})

    def test_read_manifest_from_tarball_file_not_found(self):
        """Test that a non-existent tarball path raises KafkaMsgHandlerError."""
        with self.assertRaises(KafkaMsgHandlerError):
            download.read_manifest_from_tarball(
                "test_request_id",
                Path("/nonexistent/path/payload.tar.gz"),
                {},
            )

    def test_read_manifest_from_tarball_invalid_manifest_schema(self):
        """Test that valid JSON that fails the Manifest Pydantic schema raises KafkaMsgHandlerError.

        In Pydantic v2, ValidationError is not a subclass of ValueError, so it is caught by
        the dedicated ``except ValidationError`` block (lines 337-340) rather than the
        (ReadError, EOFError, OSError, ValueError) block above it.
        """
        # Missing required 'uuid' field → Pydantic raises ValidationError, not ValueError
        invalid_manifest = {"cluster_id": "my-cluster", "date": "2024-01-01T00:00:00+00:00"}
        with tempfile.TemporaryDirectory() as tmp_dir:
            tarball_path = Path(tmp_dir, "payload.tar.gz")
            tarball_path.write_bytes(build_test_tarball_bytes(invalid_manifest))
            with self.assertRaises(KafkaMsgHandlerError):
                download.read_manifest_from_tarball("test_request_id", tarball_path, {})

    def test_handle_message_download_failure_returns_failure_status(self):
        """Test unexpected download errors confirm failure; permanent HTTP 4xx does the same."""
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id},
        )
        with patch(
            "masu.external.kafka_msg_handler.download_payload",
            side_effect=Exception("unexpected error"),
        ):
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)
            self.assertEqual(status, msg_handler.FAILURE_CONFIRM_STATUS)
            self.assertIsNone(report_metas)
            self.assertIsNone(manifest_uuid)

        with patch(
            "masu.external.kafka_msg_handler.download_payload",
            side_effect=_kafka_error_from_http_status(404),
        ):
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)
            self.assertEqual(status, msg_handler.FAILURE_CONFIRM_STATUS)
            self.assertIsNone(report_metas)
            self.assertIsNone(manifest_uuid)

    def test_handle_message_download_size_limit_returns_failure_status(self):
        """Test that size limit violations return FAILURE_CONFIRM_STATUS (permanent failure)."""
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id},
        )
        # Simulate size limit violation
        size_limit_error = msg_handler.KafkaMsgHandlerError(
            "Unable to download file. Download exceeded maximum allowed size of 5368709120 bytes."
        )
        with patch(
            "masu.external.kafka_msg_handler.download_payload",
            side_effect=size_limit_error,
        ):
            status, report_metas, manifest_uuid = msg_handler.handle_message(hccm_msg)
            self.assertEqual(status, msg_handler.FAILURE_CONFIRM_STATUS)
            self.assertIsNone(report_metas)
            self.assertIsNone(manifest_uuid)

    def test_handle_message_download_time_limit_rewinds(self):
        """Test that time limit violations rewind for retry (transient ingress slowness)."""
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id},
        )
        time_limit_error = msg_handler.KafkaMsgHandlerError(
            "Unable to download file. Download exceeded total time limit of 900 seconds."
        )
        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema",
                return_value=False,
            ),
            patch(
                "masu.external.kafka_msg_handler.download_payload",
                side_effect=time_limit_error,
            ),
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)
        mock_extract.assert_not_called()

    def test_handle_message_legacy_download_transient_errors_raise(self):
        """Test legacy path rewinds on timeout, connection, and 5xx download errors."""
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id},
        )
        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema",
                return_value=False,
            ),
            patch(
                "masu.external.kafka_msg_handler.download_payload",
                side_effect=RequestsConnectionError("connection failed"),
            ),
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)
        mock_extract.assert_not_called()

        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema",
                return_value=False,
            ),
            patch(
                "masu.external.kafka_msg_handler.download_payload",
                side_effect=RequestsTimeout("read timed out"),
            ),
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)
        mock_extract.assert_not_called()

        with (
            patch(
                "masu.external.kafka_msg_handler.is_feature_flag_enabled_by_schema",
                return_value=False,
            ),
            patch(
                "masu.external.kafka_msg_handler.download_payload",
                side_effect=_kafka_error_from_http_status(503),
            ),
            patch("masu.external.kafka_msg_handler.extract_payload") as mock_extract,
        ):
            with self.assertRaises(KafkaMsgHandlerError):
                msg_handler.handle_message(hccm_msg)
        mock_extract.assert_not_called()

    def test_handle_message_cleans_up_temp_dir_on_unexpected_exception(self):
        """Test that handle_message removes the temp directory when extract_payload raises unexpectedly."""
        hccm_msg = MockMessage(
            UPLOAD_TOPIC,
            "http://insights-upload.com/quarantine/file_to_validate",
            {"org_id": self.org_id},
        )
        with tempfile.TemporaryDirectory() as fake_data_dir:
            payload_dir = Path(tempfile.mkdtemp(dir=fake_data_dir))
            tarball_path = payload_dir / "payload.tar.gz"
            tarball_path.write_bytes(
                build_test_tarball_bytes(
                    {
                        **json.loads(Path("koku/masu/test/data/ocp/payload2/manifest.json").read_text()),
                        "cluster_id": self.ocp_cluster_id,
                    }
                )
            )
            with (
                patch("masu.external.kafka_msg_handler.download_payload", return_value=tarball_path),
                patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                    side_effect=RuntimeError("unexpected DB failure"),
                ),
            ):
                status, _, _ = msg_handler.handle_message(hccm_msg)
                self.assertEqual(status, msg_handler.FAILURE_CONFIRM_STATUS)
                self.assertFalse(
                    payload_dir.exists(),
                    "Temp directory was not cleaned up after unexpected exception",
                )

    def test_extract_payload_unknown_cluster_does_not_extract_archive_members(self):
        """Test unrecognized cluster payloads do not extract tarball members to disk."""
        manifest_dict = json.loads(Path("koku/masu/test/data/ocp/payload2/manifest.json").read_text())
        manifest_dict["cluster_id"] = "unknown-cluster-id"
        payload_bytes = build_test_tarball_bytes(
            manifest_dict,
            extra_members={"report.csv": "usage,data"},
        )
        tarball_path = write_tarball_to_tmpdir(payload_bytes, self)
        with tempfile.TemporaryDirectory() as fake_dir:
            with (
                patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir),
                patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                    return_value=None,
                ),
                patch("masu.processor.ocp.staged_payloads.processing.Customer"),
            ):
                result = processing.extract_payload(
                    tarball_path,
                    "test_request_id",
                    "fake_identity",
                    {"org_id": self.org_id},
                )
                self.assertIsNone(result[0])
                self.assertFalse(any(Path(fake_dir).rglob("report.csv")))

    def test_extract_payload_rejects_tar_path_traversal_members(self):
        """Test tarball members with path traversal are rejected during extraction."""
        manifest_dict = json.loads(Path("koku/masu/test/data/ocp/payload2/manifest.json").read_text())
        manifest_dict["cluster_id"] = self.ocp_cluster_id
        payload_bytes = build_test_tarball_bytes(manifest_dict, extra_members={"../escape.txt": "evil"})
        tarball_path = write_tarball_to_tmpdir(payload_bytes, self)
        with tempfile.TemporaryDirectory() as fake_dir:
            with (
                patch.object(Config, "INSIGHTS_LOCAL_REPORT_DIR", fake_dir),
                patch(
                    "masu.processor.ocp.staged_payloads.processing.utils.get_source_and_provider_from_cluster_id",
                    return_value=self.ocp_source,
                ),
            ):
                with self.assertRaises(KafkaMsgHandlerError):
                    processing.extract_payload(
                        tarball_path,
                        "test_request_id",
                        "fake_identity",
                        {"account": "1234", "org_id": self.org_id},
                    )
                self.assertFalse(Path(fake_dir).joinpath("escape.txt").exists())
