#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Receive a CMMO upload from the on-prem gateway and stage it for the OCP worker."""
import gzip
import json
import logging
import re
import tarfile
from base64 import b64decode
from datetime import date
from http import HTTPStatus
from uuid import uuid4
from zlib import error as ZlibError

from botocore.exceptions import BotoCoreError
from botocore.exceptions import ClientError
from django.conf import settings
from django.core.exceptions import SuspiciousOperation
from django.core.files.uploadhandler import TemporaryFileUploadHandler
from django.http import JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.views.decorators.http import require_POST

from api.common import log_json
from api.common import RH_IDENTITY_HEADER
from masu.config import Config
from masu.external.downloader.ocp.download import MAX_MANIFEST_BYTES
from masu.external.downloader.ocp.payload_landing.listener import enqueue_register_ingress
from masu.external.downloader.ocp.payload_landing.listener import store_ingress_payload
from masu.util.aws.common import UploadError
from masu.util.ocp.common import get_source_and_provider_from_cluster_id
from masu.util.ocp.common import Manifest
from masu.util.ocp.common import MANIFEST_JSON
from masu.util.ocp.common import validate_safe_path_component

LOG = logging.getLogger(__name__)
REPORT_MEDIA_TYPE = "application/vnd.redhat.hccm.tar+tgz"
IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,128}")
MULTIPART_OVERHEAD = 1024 * 1024
PROBE_MAX_BYTES = 16 * 1024
TAR_BLOCK = bytes(tarfile.BLOCKSIZE)
# Each counted tar member may add its header, body padding, and one PAX header and body block.
TAR_MEMBER_OVERHEAD = 4 * tarfile.BLOCKSIZE
# Python's tarfile writes these PAX records for flat report archives. It writes uid and gid
# when an owner ID does not fit the USTAR field, as with OpenShift's assigned pod UIDs. The
# worker extracts with the "data" filter, which drops ownership, so numeric owner IDs are
# inert. Other records can change a member's size, type, link target, owner name, or header
# decoding, so they are rejected.
PAX_TIME_KEYS = frozenset(("atime", "ctime", "mtime"))
PAX_ID_KEYS = frozenset(("uid", "gid"))
PAX_KEYS = PAX_TIME_KEYS | PAX_ID_KEYS | {"path"}
PAX_RECORD = re.compile(rb"([1-9][0-9]{0,2}) ")
PAX_TIME = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,20})?")
PAX_ID = re.compile(r"[0-9]{1,20}")


class UploadRequestError(Exception):
    """An HTTP error with a response safe to return to the reporting cluster."""

    def __init__(self, status, detail):
        self.status = status
        self.detail = detail


class UploadTooLarge(UploadRequestError):
    def __init__(self):
        super().__init__(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Report exceeds the upload limits.")


def _gateway_identity(request):
    try:
        encoded = request.META[RH_IDENTITY_HEADER]
        claims = json.loads(b64decode(encoded, validate=True))["identity"]
        org_id, account = claims["org_id"], claims["account_number"]
        for identifier in (org_id, account):
            if not isinstance(identifier, str) or not IDENTIFIER.fullmatch(identifier):
                raise ValueError("Invalid gateway identity claim")
        validate_safe_path_component(org_id, "org_id")
    except (KeyError, TypeError, ValueError) as error:
        raise UploadRequestError(HTTPStatus.UNAUTHORIZED, "Valid gateway identity required.") from error
    return encoded, org_id, account


def _check_content_length(request, max_bytes):
    content_length = request.META.get("CONTENT_LENGTH")
    if not content_length:
        raise UploadRequestError(HTTPStatus.LENGTH_REQUIRED, "Content-Length is required.")
    if not re.fullmatch(r"[0-9]{1,19}", content_length):
        raise UploadRequestError(HTTPStatus.BAD_REQUEST, "Invalid Content-Length.")
    if int(content_length) > max_bytes:
        raise UploadTooLarge()


def _read_request(request):
    """Return a disk-backed report file or None for a connectivity probe."""
    content_type = request.content_type
    max_bytes = settings.ONPREM_UPLOAD_MAX_BYTES
    if content_type in ("application/json", "application/x-www-form-urlencoded"):
        _check_content_length(request, PROBE_MAX_BYTES)
        probe = json.loads(request.body) if content_type == "application/json" else request.POST
        if isinstance(probe, dict) and probe.get("test") == "test":
            return None
        raise UploadRequestError(HTTPStatus.BAD_REQUEST, "Invalid upload probe.")
    if content_type != "multipart/form-data":
        raise UploadRequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Unsupported upload media type.")

    _check_content_length(request, max_bytes + MULTIPART_OVERHEAD)
    request.upload_handlers = [TemporaryFileUploadHandler(request)]
    if request.POST.get("test") == "test":
        return None
    report = next(iter(request.FILES.getlist("file") or request.FILES.getlist("upload")), None)
    if report is None:
        raise UploadRequestError(HTTPStatus.BAD_REQUEST, "Missing report file.")
    if report.content_type != REPORT_MEDIA_TYPE:
        raise UploadRequestError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Unsupported report media type.")
    if report.size > max_bytes:
        raise UploadTooLarge()
    return report


class _BoundedReader:
    """Limit decompression work, including bytes outside the tar member bodies."""

    def __init__(self, stream, limit):
        self.stream = stream
        self.remaining = limit

    def read(self, size):
        data = self.stream.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise UploadTooLarge()
        return data


def _skip_tar_data(stream, size):
    while size:
        chunk = stream.read(min(size, 64 * 1024))
        if not chunk:
            raise ValueError("Truncated tar member")
        size -= len(chunk)


def _check_tar_end(stream):
    if stream.read(tarfile.BLOCKSIZE) != TAR_BLOCK:
        raise ValueError("Missing tar end marker")
    # Read through the gzip trailer before accepting the upload.
    while chunk := stream.read(64 * 1024):
        if chunk.strip(b"\0"):
            raise ValueError("Unexpected data after the tar end marker")


class _ReportManifest(Manifest):
    def model_post_init(self, context):
        # The worker calculates per-day metadata. Reject implausibly long
        # intervals here before the report reaches that loop.
        if self.end and self.end.date() == date.max:
            raise ValueError("Report end exceeds the supported date range")
        if self.start and self.end and (self.end.date() - self.start.date()).days > 366:
            raise ValueError("Report spans more than 366 days")


def _padded_size(size):
    return -(-size // tarfile.BLOCKSIZE) * tarfile.BLOCKSIZE


def _read_pax_records(data):
    """Return allowed PAX records, rejecting anything Python's tarfile would read differently."""
    records = {}
    while data:
        if not (match := PAX_RECORD.match(data)):
            raise ValueError("Invalid PAX record length")
        length = int(match[1])
        record, data = data[:length], data[length:]
        key, separator, value = record[match.end() : -1].partition(b"=")
        if len(record) != length or not record.endswith(b"\n") or not separator:
            raise ValueError("Invalid PAX record")
        key, value = key.decode("ascii"), value.decode("utf-8")
        if key not in PAX_KEYS or key in records:
            raise ValueError("Unsupported PAX record")
        if key in PAX_TIME_KEYS and not PAX_TIME.fullmatch(value):
            raise ValueError("Invalid PAX timestamp")
        if key in PAX_ID_KEYS and not PAX_ID.fullmatch(value):
            raise ValueError("Invalid PAX owner ID")
        records[key] = value
    return records


def _read_pax_header(stream, member):
    if not 0 < member.size <= tarfile.BLOCKSIZE:
        raise ValueError("Invalid PAX header")
    data = stream.read(member.size)
    if len(data) != member.size:
        raise ValueError("Truncated PAX header")
    records = _read_pax_records(data)
    _skip_tar_data(stream, _padded_size(member.size) - member.size)
    return records


def _is_root_directory(member, name, position):
    if member.type != tarfile.DIRTYPE:
        return False
    if position != 1 or name != "" or member.size != 0:
        raise ValueError("Report may contain only a leading root directory")
    return True


def _iter_tar_members(stream):
    """Yield each member header and its effective name; the caller consumes the member body."""
    # Read raw headers and apply the allowed PAX path here, as the worker's tarfile will.
    pax = None
    while header := stream.read(tarfile.BLOCKSIZE):
        if header == TAR_BLOCK:
            if pax is not None:
                raise ValueError("PAX header without a member")
            _check_tar_end(stream)
            return
        member = tarfile.TarInfo.frombuf(header, tarfile.ENCODING, "surrogateescape")
        if member.type == tarfile.XHDTYPE:
            if pax is not None:
                raise ValueError("Invalid PAX header")
            pax = _read_pax_header(stream, member)
            continue
        yield member, pax.get("path", member.name) if pax else member.name
        pax = None
    raise ValueError("Missing tar end marker")


def _read_tar_manifest(stream):
    member_names = set()
    total_bytes = 0
    manifest_data = None
    # CMMO writes flat USTAR regular files. Nise archives a temporary directory as "/",
    # so Python's tarfile adds an unnamed root directory entry first and PAX records for
    # fractional mtimes and long names. Accept only those additions to flat archives.
    for position, (member, name) in enumerate(_iter_tar_members(stream), start=1):
        if position > Config.OCP_INGRESS_MAX_TAR_MEMBERS:
            raise UploadTooLarge()
        if _is_root_directory(member, name, position):
            continue
        if member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or member.size < 0:
            raise ValueError("Report must contain regular files")
        if name in member_names:
            raise ValueError("Duplicate report file")
        member_names.add(validate_safe_path_component(name, "report file"))
        total_bytes += member.size
        if total_bytes > Config.OCP_INGRESS_MAX_UNCOMPRESSED_BYTES:
            raise UploadTooLarge()

        remaining = _padded_size(member.size)
        if name == MANIFEST_JSON:
            if member.size > MAX_MANIFEST_BYTES:
                raise UploadTooLarge()
            manifest_data = stream.read(member.size)
            remaining -= len(manifest_data)
        _skip_tar_data(stream, remaining)
    if manifest_data is None:
        raise ValueError("Missing report manifest")
    return _ReportManifest.model_validate_json(manifest_data)


def _read_report_manifest(report):
    max_overhead = TAR_MEMBER_OVERHEAD * Config.OCP_INGRESS_MAX_TAR_MEMBERS
    limit = Config.OCP_INGRESS_MAX_UNCOMPRESSED_BYTES + max_overhead + tarfile.RECORDSIZE
    try:
        with gzip.GzipFile(fileobj=report) as stream:
            manifest = _read_tar_manifest(_BoundedReader(stream, limit))
    except (EOFError, OSError, OverflowError, ValueError, tarfile.TarError, ZlibError) as error:
        raise UploadRequestError(HTTPStatus.BAD_REQUEST, "Invalid report archive or manifest.") from error
    report.seek(0)
    return manifest


def _stage_report(request_id, encoded, org_id, account, report, manifest):
    suffix = settings.SCHEMA_SUFFIX
    scoped_org = org_id if org_id.endswith(suffix) else org_id + suffix
    source = get_source_and_provider_from_cluster_id(manifest.cluster_id, org_id=scoped_org)
    if not source or not source.koku_uuid or source.pending_delete:
        raise UploadRequestError(HTTPStatus.CONFLICT, "No ready source for this reporting cluster.")

    context = {"org_id": scoped_org, "account": account, "cluster_id": manifest.cluster_id}
    value = {**context, "b64_identity": encoded, "service": "hccm", "onprem_direct_upload": True}
    try:
        store_ingress_payload(request_id, value, report, manifest, context)
    except (BotoCoreError, ClientError, OSError, UploadError) as error:
        raise UploadRequestError(HTTPStatus.SERVICE_UNAVAILABLE, "Unable to stage report.") from error
    enqueue_register_ingress(request_id, context)


@require_POST
def onprem_upload(request):
    """Stage a report or acknowledge a probe from the authenticated gateway."""
    request_id = uuid4().hex
    org_id = cluster_id = detail = error_type = None
    try:
        encoded, org_id, account = _gateway_identity(request)
        try:
            report = _read_request(request)
        except (MultiPartParserError, SuspiciousOperation, ValueError) as error:
            raise UploadRequestError(HTTPStatus.BAD_REQUEST, "Malformed upload request.") from error
        status = HTTPStatus.OK
        if report is not None:
            manifest = _read_report_manifest(report)
            cluster_id = manifest.cluster_id
            _stage_report(request_id, encoded, org_id, account, report, manifest)
            status = HTTPStatus.ACCEPTED
    except UploadRequestError as error:
        detail = error.detail
        if error.__cause__ is not None:
            error_type = type(error.__cause__).__name__
        response = JsonResponse({"detail": detail}, status=error.status)
    else:
        response = JsonResponse(
            {"request_id": request_id, "upload": {"account_number": account, "org_id": org_id}},
            status=status,
            headers={"x-rh-insights-request-id": request_id},
        )
    log = LOG.warning if response.status_code >= 500 else LOG.info
    log(
        log_json(
            request_id,
            msg="On-prem upload outcome",
            org_id=org_id,
            cluster_id=cluster_id,
            status=response.status_code,
            detail=detail,
            error=error_type,
        )
    )
    return response
