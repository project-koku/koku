#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Direct upload wire and tenant boundaries, using the real Django request stack."""
import base64
import gzip
import io
import json
import os
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.db import IntegrityError
from django.db import OperationalError as DbOperationalError
from django.test import override_settings
from django.test import TestCase
from django.urls import clear_url_caches
from django.utils import timezone
from kombu.exceptions import OperationalError
from model_bakery import baker

from api.provider.models import Provider
from api.provider.models import ProviderAuthentication
from api.provider.models import Sources
from masu.processor.ocp.staged_payloads import processing
from masu.util.aws.common import UploadError
from reporting_common.models import IngressStagingPayload
from reporting_common.models import IngressStagingState

UPLOAD_URL = "/api/ingress/v1/upload"
REPORT_TYPE = "application/vnd.redhat.hccm.tar+tgz"
ORG = "1234567"
ACCOUNT = "10001"
CLUSTER = "reporting-cluster"
# Archives from the producers that upload to this endpoint. See data/onprem_upload/README.md.
PRODUCER_ARCHIVES = {
    "cmmo-packager.tar.gz": "cmmo-fixture-cluster",
    "nise-5.4.6.tar.gz": "nise-fixture-cluster",
}
FIXTURES = Path(__file__).parent / "data" / "onprem_upload"


def make_identity(org=ORG, account=ACCOUNT):
    identity = {"org_id": org, "account_number": account}
    return base64.b64encode(json.dumps({"identity": identity}).encode()).decode()


def make_report(cluster=CLUSTER, *, manifest=True, file_count=1, duplicate=False, dates=None, report_uuid=None):
    stream = io.BytesIO()
    manifest_bytes = json.dumps(
        {
            "uuid": report_uuid or str(uuid4()),
            "cluster_id": cluster,
            "date": "2026-12-01T00:00:00Z",
            "files": ["usage0.csv"],
            **(dates or {}),
        }
    ).encode()
    files = [(f"usage{index}.csv", b"namespace,usage\nexample,1\n") for index in range(file_count)]
    if manifest:
        files.append(("manifest.json", manifest_bytes))
    if duplicate:
        files.append(("manifest.json", manifest_bytes))
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for name, data in files:
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return stream.getvalue()


def manifest_entry(cluster=CLUSTER):
    data = json.dumps({"uuid": str(uuid4()), "cluster_id": cluster, "date": "2026-12-01T00:00:00Z"}).encode()
    return tar_entry("manifest.json", data)


def tar_entry(name, data=b"", member_type=tarfile.REGTYPE, pax=None):
    """Return one raw tar entry, preceded by a PAX header when pax metadata is given."""
    member = tarfile.TarInfo(name)
    member.type = member_type
    member.size = len(data)
    member.pax_headers = pax or {}
    padding = bytes(-len(data) % tarfile.BLOCKSIZE)
    return member.tobuf(tarfile.PAX_FORMAT if pax else tarfile.USTAR_FORMAT) + data + padding


def pax_entry(body, member_type=tarfile.XHDTYPE):
    """Return a raw PAX header entry with an arbitrary record body."""
    return tar_entry("././@PaxHeader", body, member_type)


def finish_archive(*entries):
    return gzip.compress(b"".join(entries) + bytes(2 * tarfile.BLOCKSIZE))


@override_settings(ONPREM=True, ONPREM_DIRECT_UPLOAD=True, SCHEMA_SUFFIX="", DEVELOPMENT_IDENTITY=None)
class OnPremUploadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for source_id, (org, cluster) in enumerate(((ORG, CLUSTER), ("9999999", "foreign-cluster")), start=101):
            authentication = baker.make(ProviderAuthentication, credentials={"cluster_id": cluster})
            provider = baker.make(Provider, type=Provider.PROVIDER_OCP, authentication=authentication)
            baker.make(
                Sources,
                source_id=source_id,
                source_type=Provider.PROVIDER_OCP,
                org_id=org,
                koku_uuid=str(provider.uuid),
                provider=provider,
            )
        for source_id, cluster in enumerate(PRODUCER_ARCHIVES.values(), start=104):
            authentication = baker.make(ProviderAuthentication, credentials={"cluster_id": cluster})
            provider = baker.make(Provider, type=Provider.PROVIDER_OCP, authentication=authentication)
            baker.make(
                Sources,
                source_id=source_id,
                source_type=Provider.PROVIDER_OCP,
                org_id=ORG,
                koku_uuid=str(provider.uuid),
                provider=provider,
            )
        baker.make(
            Sources,
            source_id=103,
            source_type=Provider.PROVIDER_OCP,
            org_id=ORG,
            authentication={"cluster_id": "pending-cluster"},
        )

    def setUp(self):
        self.writes = []
        self.storage = self.enterContext(
            patch(
                "masu.external.downloader.ocp.payload_landing.objects.copy_data_to_s3_bucket",
                side_effect=self.write_object,
            )
        )
        self.broker = self.enterContext(
            patch(
                "masu.external.downloader.ocp.payload_landing.register.celery_app.send_task",
            )
        )
        self.rbac = self.enterContext(
            patch(
                "koku.middleware.IdentityHeaderMiddleware._get_access",
                side_effect=AssertionError("upload should not call RBAC"),
            )
        )
        # URL registration is normally evaluated once per deployment.
        from koku import urls

        self.upload_urlconf = ModuleType("test_onprem_upload_urlconf")
        self.upload_urlconf.urlpatterns = urls.get_onprem_upload_urlpatterns()
        self.enterContext(self.settings(ROOT_URLCONF=self.upload_urlconf))
        self.addCleanup(clear_url_caches)

    def write_object(self, request_id, path, name, data, context):
        self.writes.append((f"{path}/{name}", data.read()))

    def post_archive(self, archive, *, field="file", media_type=REPORT_TYPE, identity=None):
        return self.client.post(
            UPLOAD_URL,
            {field: SimpleUploadedFile("report.tar.gz", archive, media_type)},
            HTTP_X_RH_IDENTITY=make_identity() if identity is None else identity,
        )

    def assert_no_staging(self):
        self.storage.assert_not_called()
        self.broker.assert_not_called()

    def assert_wire_response(self, response, status_code):
        self.assertEqual(response.status_code, status_code, response.content)
        request_id = response.headers["x-rh-insights-request-id"]
        self.assertRegex(request_id, r"^[0-9a-f]{32}$")
        self.assertEqual(
            response.json(),
            {"request_id": request_id, "upload": {"account_number": ACCOUNT, "org_id": ORG}},
        )
        return request_id

    def test_stages_cmmo_archive_before_enqueue(self):
        for field in ("file", "upload"):
            with self.subTest(field=field):
                self.writes.clear()
                self.broker.reset_mock()
                archive = make_report()
                response = self.post_archive(archive, field=field)
                request_id = self.assert_wire_response(response, 202)
                self.assertEqual(len(self.writes), 3)
                (report_key, report), (receipt_key, receipt), (marker_key, marker) = self.writes
                self.assertTrue(report_key.endswith(f"/{ORG}/{CLUSTER}/{request_id}.tar.gz"))
                self.assertEqual(report, archive)
                self.assertTrue(receipt_key.endswith(f"/by_request/{request_id}.json"))
                self.assertTrue(marker_key.endswith(f"/pending/{request_id}.json"))
                self.assertEqual(marker, receipt)
                document = json.loads(marker)
                self.assertEqual(document["request_id"], request_id)
                self.assertEqual(document["s3_key"], report_key)
                self.assertEqual(document["org_id"], ORG)
                self.assertEqual(document["cluster_id"], CLUSTER)
                self.assertIs(document["payload"]["onprem_direct_upload"], True)
                self.assertEqual(document["payload"]["b64_identity"], make_identity())
                self.broker.assert_called_once()
                self.assertEqual(self.broker.call_args.kwargs["args"], [request_id])
                self.rbac.assert_not_called()
                # The lock row owns the staged tar, so stale-lock cleanup
                # cannot delete it while the marker waits for registration.
                row = IngressStagingPayload.objects.get(request_id=request_id)
                self.assertEqual(row.s3_key, report_key)
                self.assertEqual(row.state, IngressStagingState.PENDING)

    def test_retry_while_in_flight_conflicts_without_restaging(self):
        archive = make_report()
        self.assert_wire_response(self.post_archive(archive), 202)
        self.writes.clear()
        self.storage.reset_mock()
        self.broker.reset_mock()

        response = self.post_archive(archive)

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "A report with this assembly ID is already being processed."})
        self.assert_no_staging()
        self.assertEqual(IngressStagingPayload.objects.count(), 1)

    def test_retry_after_processing_is_accepted_without_restaging(self):
        request_id = "processed-request"
        report_uuid = str(uuid4())
        IngressStagingPayload.objects.create(
            request_id=request_id,
            payload=None,
            org_id=ORG,
            cluster_id=CLUSTER,
            assembly_id=report_uuid,
            account=ACCOUNT,
            state=IngressStagingState.PROCESSED,
            stored_at=timezone.now(),
            not_before=timezone.now(),
        )

        response = self.post_archive(make_report(report_uuid=report_uuid))

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.headers["x-rh-insights-request-id"], request_id)
        self.assertEqual(response.json()["request_id"], request_id)
        self.assert_no_staging()
        self.assertEqual(IngressStagingPayload.objects.count(), 1)

    def test_failed_row_does_not_block_a_new_upload(self):
        report_uuid = str(uuid4())
        IngressStagingPayload.objects.create(
            request_id="failed-request",
            payload=None,
            org_id=ORG,
            cluster_id=CLUSTER,
            assembly_id=report_uuid,
            account=ACCOUNT,
            state=IngressStagingState.FAILED,
            stored_at=timezone.now(),
            not_before=timezone.now(),
        )

        self.assert_wire_response(self.post_archive(make_report(report_uuid=report_uuid)), 202)
        self.assertEqual(IngressStagingPayload.objects.count(), 2)

    def test_staging_failure_releases_the_assembly_lock(self):
        archive = make_report()
        self.storage.side_effect = UploadError("storage unavailable")
        self.assertEqual(self.post_archive(archive).status_code, 503)
        self.assertEqual(IngressStagingPayload.objects.count(), 0)

        self.storage.side_effect = self.write_object
        self.assert_wire_response(self.post_archive(archive), 202)

    def test_assembly_lookup_failure_maps_to_503(self):
        """A database fault answering the assembly lookup is a 503, not a 500."""
        archive = make_report()
        with patch("api.onprem_upload.find_assembly_staging_row", side_effect=DbOperationalError("db down")):
            response = self.post_archive(archive)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "Unable to stage report."})
        self.assert_no_staging()
        self.assertEqual(IngressStagingPayload.objects.count(), 0)

    def test_durable_stage_keeps_lock_when_s3_key_update_fails(self):
        """A failed row update after the marker is written still accepts the upload.

        Deleting the lock would reopen the assembly key so a retry could stage
        a second copy that registration would drop the accepted objects for.
        """
        archive = make_report()
        with patch("api.onprem_upload._record_lock_s3_key", side_effect=DatabaseError("unavailable")):
            response = self.post_archive(archive)

        request_id = self.assert_wire_response(response, 202)
        self.assertEqual(len(self.writes), 3)
        self.broker.assert_called_once()
        row = IngressStagingPayload.objects.get(request_id=request_id)
        self.assertIsNone(row.s3_key)
        self.assertEqual(row.state, IngressStagingState.PENDING)

        self.writes.clear()
        self.storage.reset_mock()
        self.broker.reset_mock()
        retry = self.post_archive(archive)
        self.assertEqual(retry.status_code, 409)
        self.assert_no_staging()
        self.assertEqual(IngressStagingPayload.objects.count(), 1)

    def test_racing_upload_gets_the_conflict_response(self):
        """A request that loses the lock-insert race still answers consistently."""
        report_uuid = str(uuid4())
        racing_row = IngressStagingPayload.objects.create(
            request_id="racing-request",
            payload=None,
            org_id=ORG,
            cluster_id=CLUSTER,
            assembly_id=report_uuid,
            account=ACCOUNT,
            state=IngressStagingState.PENDING,
            stored_at=timezone.now(),
            not_before=timezone.now(),
        )
        with (
            patch("api.onprem_upload.find_assembly_staging_row", side_effect=[None, racing_row]),
            patch("api.onprem_upload.IngressStagingPayload.objects.create", side_effect=IntegrityError("dup")),
        ):
            response = self.post_archive(make_report(report_uuid=report_uuid))

        self.assertEqual(response.status_code, 409)
        self.assert_no_staging()
        self.assertEqual(IngressStagingPayload.objects.count(), 1)

    def test_racing_upload_retries_when_winner_vanishes(self):
        """A lock-insert conflict whose winner disappeared frees the key.

        The conflicting row was released after a staging failure or moved to
        failed, so the insert is retried instead of answering a false 409.
        """
        report_uuid = str(uuid4())
        with (
            patch("api.onprem_upload.find_assembly_staging_row", return_value=None),
            patch(
                "api.onprem_upload.IngressStagingPayload.objects.create",
                side_effect=[IntegrityError("transient conflict"), MagicMock()],
            ),
        ):
            response = self.post_archive(make_report(report_uuid=report_uuid))

        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(self.writes), 3)
        self.broker.assert_called_once()

    def test_racing_upload_503_when_conflict_persists_without_a_row(self):
        """A conflict nobody can see means the request did not stage, not a 409."""
        report_uuid = str(uuid4())
        with (
            patch("api.onprem_upload.find_assembly_staging_row", return_value=None),
            patch("api.onprem_upload.IngressStagingPayload.objects.create", side_effect=IntegrityError("phantom")),
        ):
            response = self.post_archive(make_report(report_uuid=report_uuid))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"detail": "Unable to stage report."})
        self.assert_no_staging()

    def test_gateway_identity_is_required(self):
        archive = make_report()
        for identity in ("", "???", "W10=", make_identity(org=None), make_identity(account=None)):
            with self.subTest(identity=identity):
                self.assertEqual(self.post_archive(archive, identity=identity).status_code, 401)
        self.assert_no_staging()

    def test_logs_one_outcome_with_only_validated_identifiers(self):
        def lengthless_probe():
            return self.client.post(
                UPLOAD_URL, {"test": "test"}, CONTENT_LENGTH="", HTTP_X_RH_IDENTITY=make_identity()
            )

        outcomes = (
            (202, ORG, CLUSTER, lambda: self.post_archive(make_report())),
            (409, ORG, "unknown-cluster", lambda: self.post_archive(make_report("unknown-cluster"))),
            (400, ORG, None, lambda: self.post_archive(b"not a gzip archive")),
            (413, ORG, None, lambda: self.post_archive(make_report())),
            (411, ORG, None, lengthless_probe),
            (415, ORG, None, lambda: self.post_archive(make_report(), media_type="application/gzip")),
            (401, None, None, lambda: self.post_archive(make_report(), identity="invalid-identity-marker")),
            (503, ORG, CLUSTER, lambda: self.post_archive(make_report())),
        )
        for status, org, cluster, post in outcomes:
            with self.subTest(status=status), patch(
                "masu.config.Config.OCP_INGRESS_MAX_TAR_MEMBERS", 1 if status == 413 else 1000
            ):
                self.storage.side_effect = (
                    UploadError("private storage diagnostics") if status == 503 else self.write_object
                )
                with self.assertLogs("api.onprem_upload", level="INFO") as logs:
                    response = post()
                self.assertEqual(response.status_code, status)
                self.assertEqual(len(logs.records), 1)
                record = logs.records[0].msg
                self.assertRegex(record["tracing_id"], r"^[0-9a-f]{32}$")
                self.assertNotIn("request_id", record)
                self.assertEqual(record["org_id"], org)
                self.assertEqual(record["cluster_id"], cluster)
                self.assertEqual(record["status"], status)
                self.assertNotIn("b64_identity", record)
                for private_value in (make_identity(), "invalid-identity-marker", "private storage diagnostics"):
                    self.assertNotIn(private_value, logs.output[0])
                if status == 202:
                    self.assertEqual(record["tracing_id"], response.headers["x-rh-insights-request-id"])
                if status == 503:
                    self.assertEqual(logs.records[0].levelname, "WARNING")
                    self.assertEqual(record["error"], "UploadError")

    def test_source_lookup_is_scoped_and_source_must_be_ready(self):
        for cluster in ("unknown-cluster", "foreign-cluster", "pending-cluster"):
            with self.subTest(cluster=cluster):
                response = self.post_archive(make_report(cluster))
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {"detail": "No ready source for this reporting cluster."})
        self.assert_no_staging()

    def test_staged_job_never_uses_legacy_cross_org_fallback_for_direct_upload(self):
        with TemporaryDirectory() as tmp, patch.object(
            processing,
            "is_feature_flag_enabled_by_schema",
            side_effect=AssertionError("A direct upload must never consult the cross-org flag."),
        ) as feature_flag:
            report = Path(tmp, "report.tar.gz")
            report.write_bytes(make_report("foreign-cluster"))
            context = {"org_id": ORG, "account": ACCOUNT, "onprem_direct_upload": True}
            result, _ = processing.extract_payload(report, uuid4().hex, make_identity(), context)
            self.assertIsNone(result)
            feature_flag.assert_not_called()

    def test_bad_archives_and_multipart_are_rejected(self):
        valid = make_report()
        for archive in (
            b"not an archive",
            valid[:-9],
            make_report(manifest=False),
            make_report(cluster="../foreign"),
            make_report(duplicate=True),
        ):
            with self.subTest(archive_length=len(archive)):
                self.assertEqual(self.post_archive(archive).status_code, 400)
        response = self.client.post(
            UPLOAD_URL,
            b"bad multipart",
            content_type="multipart/form-data",
            HTTP_X_RH_IDENTITY=make_identity(),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.post_archive(valid, field="unrecognized").status_code, 400)
        self.assert_no_staging()

    def test_tar_structure_must_be_complete_and_safe(self):
        block = tarfile.BLOCKSIZE
        raw = gzip.decompress(make_report())
        link = tarfile.TarInfo("link")
        link.type = tarfile.SYMTYPE
        link.linkname = "usage0.csv"
        archives = {
            "second member checksum": raw[: 2 * block] + b"x" + raw[2 * block + 1 :],
            "non-regular member": link.tobuf() + raw,
            "truncated member body": raw[: block + 1],
            "truncated PAX header": pax_entry(b"11 mtime=1\n")[: block + 5],
            "missing both end blocks": raw[: 4 * block],
            "missing second end block": raw[: 5 * block],
            "trailing nonzero bytes": raw + b"x",
        }
        for name, archive in archives.items():
            with self.subTest(name=name):
                self.assertEqual(self.post_archive(gzip.compress(archive)).status_code, 400)
        self.assert_no_staging()

    def test_producer_archives_are_staged_and_extract_in_the_worker(self):
        for fixture, cluster in PRODUCER_ARCHIVES.items():
            with self.subTest(fixture=fixture), TemporaryDirectory() as tmp:
                self.writes.clear()
                archive = (FIXTURES / fixture).read_bytes()
                request_id = self.assert_wire_response(self.post_archive(archive), 202)
                report_key, staged = self.writes[0]
                self.assertTrue(report_key.endswith(f"/{ORG}/{cluster}/{request_id}.tar.gz"))
                self.assertEqual(staged, archive)
                report = Path(tmp, "report.tar.gz")
                report.write_bytes(staged)
                with patch.object(processing, "is_feature_flag_enabled_by_schema", return_value=True):
                    members = processing.extract_tarball_to_directory(request_id, report, {"schema": "org1234567"})
                self.assertIn("manifest.json", members)
                self.assertTrue(Path(tmp, "manifest.json").is_file())

    def test_nise_tar_layout_with_long_names_is_accepted(self):
        # Nise archives a temporary directory with tar.add(directory, arcname=os.sep). Python's
        # default PAX format then adds a root directory entry, PAX mtime records for fractional
        # timestamps, and PAX path records for names longer than the USTAR name field.
        with TemporaryDirectory() as tmp:
            names = ["manifest.json", f"{uuid4()}_openshift_report_{'x' * 80}.0.csv"]
            Path(tmp, names[0]).write_text(
                json.dumps({"uuid": str(uuid4()), "cluster_id": CLUSTER, "date": "2026-12-01"})
            )
            Path(tmp, names[1]).write_bytes(b"namespace,usage\nexample,1\n")
            for name in names:
                os.utime(Path(tmp, name), (1796927004.5884538, 1796927004.5884538))
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w:gz") as archive:
                archive.add(tmp, arcname=os.sep)
        with tarfile.open(fileobj=io.BytesIO(stream.getvalue())) as archive:
            members = archive.getmembers()
        self.assertEqual(members[0].name, "")
        self.assertTrue(all("mtime" in member.pax_headers for member in members))
        self.assertTrue(any("path" in member.pax_headers for member in members))
        self.assert_wire_response(self.post_archive(stream.getvalue()), 202)

    def test_unsafe_tar_metadata_is_rejected(self):
        manifest = manifest_entry()
        root = tar_entry("", member_type=tarfile.DIRTYPE)
        usage = b"namespace,usage\n"
        archives = {
            "PAX path traversal": [tar_entry("usage.csv", usage, pax={"path": "../usage.csv"}), manifest],
            "PAX nested path": [tar_entry("usage.csv", usage, pax={"path": "reports/usage.csv"}), manifest],
            "PAX path to duplicate manifest": [manifest, tar_entry("usage.csv", usage, pax={"path": "manifest.json"})],
            "PAX size override": [tar_entry("usage.csv", usage, pax={"size": "1"}), manifest],
            "PAX link path": [tar_entry("usage.csv", usage, pax={"linkpath": "/etc/passwd"}), manifest],
            "PAX owner metadata": [tar_entry("usage.csv", usage, pax={"uname": "root"}), manifest],
            "PAX charset switch": [tar_entry("usage.csv", usage, pax={"hdrcharset": "BINARY"}), manifest],
            "PAX malformed mtime": [tar_entry("usage.csv", usage, pax={"mtime": "soon"}), manifest],
            "PAX record without length": [pax_entry(b"mtime=1\n"), tar_entry("usage.csv", usage), manifest],
            "PAX record length": [pax_entry(b"99 mtime=1\n"), tar_entry("usage.csv", usage), manifest],
            "PAX record terminator": [pax_entry(b"11 mtime=1x"), tar_entry("usage.csv", usage), manifest],
            "PAX record without value": [pax_entry(b"9 mtime1\n"), tar_entry("usage.csv", usage), manifest],
            "PAX duplicate key": [pax_entry(b"11 mtime=1\n11 mtime=2\n"), tar_entry("usage.csv", usage), manifest],
            "PAX oversized header": [pax_entry(b"%d path=" % 520 + b"a" * 511 + b"\n"), manifest],
            "PAX header before end": [manifest, pax_entry(b"11 mtime=1\n")],
            "PAX header chain": [pax_entry(b"11 mtime=1\n"), pax_entry(b"11 mtime=1\n"), manifest],
            "PAX header before link": [
                pax_entry(b"11 mtime=1\n"),
                tar_entry("link", member_type=tarfile.SYMTYPE),
                manifest,
            ],
            "global PAX header": [pax_entry(b"11 mtime=1\n", tarfile.XGLTYPE), manifest],
            "GNU long name": [tar_entry("././@LongLink", b"manifest.json\0", tarfile.GNUTYPE_LONGNAME), manifest],
            "nested directory": [tar_entry("reports", member_type=tarfile.DIRTYPE), manifest],
            "dot directory with nested names": [
                tar_entry("./", member_type=tarfile.DIRTYPE),
                tar_entry("./manifest.json", manifest[512:].rstrip(b"\0")),
            ],
            "root directory after a file": [manifest, root],
            "second root directory": [root, root, manifest],
            "root directory with data": [tar_entry("", b"x", tarfile.DIRTYPE), manifest],
        }
        for name, entries in archives.items():
            with self.subTest(name=name):
                self.assertEqual(self.post_archive(finish_archive(*entries)).status_code, 400)
        self.assert_no_staging()

    def test_tar_padding_counts_toward_expanded_budget(self):
        archive = gzip.compress(gzip.decompress(make_report()) + bytes(tarfile.RECORDSIZE))
        with patch("masu.config.Config.OCP_INGRESS_MAX_UNCOMPRESSED_BYTES", 400), patch(
            "masu.config.Config.OCP_INGRESS_MAX_TAR_MEMBERS", 2
        ):
            self.assertEqual(self.post_archive(archive).status_code, 413)
        self.assert_no_staging()

    def test_invalid_probe_and_length_are_rejected(self):
        for probe in ([], {"test": "no"}):
            response = self.client.post(
                UPLOAD_URL,
                json.dumps(probe),
                content_type="application/json",
                HTTP_X_RH_IDENTITY=make_identity(),
            )
            self.assertEqual(response.status_code, 400)
        response = self.client.post(
            UPLOAD_URL,
            b"test=test",
            content_type="application/x-www-form-urlencoded",
            CONTENT_LENGTH="-1",
            HTTP_X_RH_IDENTITY=make_identity(),
        )
        self.assertEqual(response.status_code, 400)
        self.assert_no_staging()

    def test_media_type_is_required(self):
        response = self.client.post(UPLOAD_URL, b"data", content_type="text/plain", HTTP_X_RH_IDENTITY=make_identity())
        self.assertEqual(response.status_code, 415)
        self.assertEqual(self.post_archive(make_report(), media_type="application/gzip").status_code, 415)
        self.assert_no_staging()

    def test_content_length_is_required(self):
        response = self.client.post(
            UPLOAD_URL, {"test": "test"}, CONTENT_LENGTH="", HTTP_X_RH_IDENTITY=make_identity()
        )
        self.assertEqual(response.status_code, 411)
        self.assert_no_staging()

    def test_compressed_and_expanded_limits_are_enforced(self):
        target = "masu.config.Config.OCP_INGRESS_MAX_"
        archive = make_report()
        with self.settings(ONPREM_UPLOAD_MAX_BYTES=len(archive) - 1):
            self.assertEqual(self.post_archive(archive).status_code, 413)
        with patch(target + "TAR_MEMBERS", 1):
            self.assertEqual(self.post_archive(archive).status_code, 413)
        with patch(target + "UNCOMPRESSED_BYTES", 16):
            self.assertEqual(self.post_archive(archive).status_code, 413)
        with patch("api.onprem_upload.MAX_MANIFEST_BYTES", 16):
            self.assertEqual(self.post_archive(archive).status_code, 413)
        response = self.client.post(
            UPLOAD_URL,
            b"body",
            content_type="multipart/form-data; boundary=upload",
            CONTENT_LENGTH=str(1024 * 1024 * 1024),
            HTTP_X_RH_IDENTITY=make_identity(),
        )
        self.assertEqual(response.status_code, 413)
        self.assert_no_staging()

    def test_declared_date_range_is_bounded(self):
        dates = (
            {"start": "2020-01-01T00:00:00Z", "end": "2026-12-03T00:00:00Z"},
            {"start": "9999-12-30T00:00:00Z", "end": "9999-12-31T00:00:00Z"},
        )
        for interval in dates:
            with self.subTest(interval=interval):
                response = self.post_archive(make_report(dates=interval))
                self.assertEqual(response.status_code, 400)
        self.assert_no_staging()

    def test_storage_failure_cannot_acknowledge_a_report(self):
        archive = make_report()
        for writes_allowed in range(3):
            with self.subTest(writes_allowed=writes_allowed):
                self.writes.clear()
                self.storage.side_effect = [None] * writes_allowed + [UploadError("storage unavailable")]
                self.storage.reset_mock()
                response = self.post_archive(archive)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(self.storage.call_count, writes_allowed + 1)
                self.broker.assert_not_called()

    def test_broker_failure_is_recoverable_after_durable_acceptance(self):
        def broker_fails(*args, **kwargs):
            self.assertEqual(len(self.writes), 3)
            raise OperationalError("broker unavailable")

        self.broker.side_effect = broker_fails
        self.assert_wire_response(self.post_archive(make_report()), 202)

    def test_probes_preserve_200_without_staging(self):
        for content_type in ("application/json", "application/x-www-form-urlencoded", None):
            with self.subTest(content_type=content_type):
                if content_type is None:
                    response = self.client.post(UPLOAD_URL, {"test": "test"}, HTTP_X_RH_IDENTITY=make_identity())
                else:
                    body = b'{"test":"test"}' if content_type == "application/json" else b"test=test"
                    response = self.client.post(
                        UPLOAD_URL,
                        body,
                        content_type=content_type,
                        HTTP_X_RH_IDENTITY=make_identity(),
                    )
                self.assert_wire_response(response, 200)
        self.assert_no_staging()

    def test_url_requirements_are_both_onprem_and_opt_in(self):
        from koku.urls import get_onprem_upload_urlpatterns

        for onprem, upload in ((False, True), (True, False), (False, False)):
            with self.subTest(onprem=onprem, upload=upload), self.settings(ONPREM=onprem, ONPREM_DIRECT_UPLOAD=upload):
                self.assertEqual(get_onprem_upload_urlpatterns(), [])
