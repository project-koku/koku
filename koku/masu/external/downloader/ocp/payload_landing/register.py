#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Turn a pending S3 marker into an IngressStagingPayload row."""
import logging

from django.conf import settings
from django.db import IntegrityError
from kombu.exceptions import OperationalError as KombuOperationalError

from api.common import log_json
from api.iam.serializers import create_schema_name
from api.utils import DateHelper
from common.queues import get_customer_queue
from common.queues import OCPQueue
from koku import celery_app
from masu.external.downloader.ocp.exceptions import AssemblyInFlight
from masu.external.downloader.ocp.exceptions import KafkaMsgHandlerError
from masu.external.downloader.ocp.payload_landing.constants import _DB_ERRORS
from masu.external.downloader.ocp.payload_landing.constants import INGRESS_STAGING_REGISTER_LIMIT
from masu.external.downloader.ocp.payload_landing.constants import PROCESS_STAGED_INGRESS_TASK
from masu.external.downloader.ocp.payload_landing.constants import REGISTER_INGRESS_STAGING_TASK
from masu.external.downloader.ocp.payload_landing.keys import _pending_marker_key
from masu.external.downloader.ocp.payload_landing.keys import _receipt_key
from masu.external.downloader.ocp.payload_landing.objects import _list_pending_markers
from masu.external.downloader.ocp.payload_landing.objects import _read_marker_json
from masu.external.downloader.ocp.payload_landing.objects import _s3_key_exists
from masu.prometheus_stats import INGRESS_STAGING_PENDING_MARKER_OLDEST_AGE
from masu.prometheus_stats import INGRESS_STAGING_PENDING_MARKERS
from masu.util.aws.common import delete_s3_objects
from reporting_common.models import IngressStagingPayload
from reporting_common.models import IngressStagingState

LOG = logging.getLogger(__name__)


def _staging_celery_queue(context=None):
    """Route ingress staging tasks to the customer OCP worker pool."""
    if context:
        schema = context.get("schema")
        if not schema and context.get("org_id"):
            schema = create_schema_name(str(context["org_id"]))
        if schema:
            return get_customer_queue(schema, OCPQueue)
    return OCPQueue.DEFAULT


def _enqueue_task(request_id, context, task_name, failure_message):
    """Best-effort enqueue. A broker failure must not rewind the Kafka consumer."""
    try:
        celery_app.send_task(task_name, args=[request_id], queue=_staging_celery_queue(context))
        return True
    except KombuOperationalError as error:
        LOG.warning(
            log_json(
                request_id,
                msg=failure_message,
                context=context,
                error=type(error).__name__,
            )
        )
        return False


def _enqueue_staged_ingress(request_id, context):
    """Enqueue extract. Returns False when the broker rejects the task."""
    return _enqueue_task(
        request_id,
        context,
        PROCESS_STAGED_INGRESS_TASK,
        "failed to enqueue staged ingress payload; reconciler will retry",
    )


def _reset_listener_db_connection():
    """Drop a broken connection before the Kafka consumer rewinds."""
    from masu.external.kafka_msg_handler import close_and_set_db_connection

    close_and_set_db_connection()


def find_assembly_staging_row(org_id, cluster_id, assembly_id):
    """Return the newest non-failed staging row for this report, or None.

    Processed rows stay matchable until retention removes them, so a retry of
    an already-processed report can be acknowledged instead of re-staged.
    """
    if not assembly_id:
        return None
    return (
        IngressStagingPayload.objects.filter(org_id=org_id, cluster_id=cluster_id, assembly_id=str(assembly_id))
        .exclude(state=IngressStagingState.FAILED)
        .order_by("-id")
        .first()
    )


def _staging_row_defaults(value, s3_key, cluster_id, assembly_id, now):
    return {
        "payload": value,
        "s3_key": s3_key,
        "org_id": value.get("org_id"),
        "cluster_id": cluster_id,
        "assembly_id": str(assembly_id) if assembly_id is not None else None,
        "account": value.get("account"),
        "state": IngressStagingState.PENDING,
        "stored_at": now,
        "not_before": now,
        "last_error": None,
    }


def _require_durable_winner(row):
    """A copy may only be dropped for a winner that owns its staged tar.

    A keyless row is the in-flight lock an upload wrote before staging, not
    durable evidence: its request can still fail staging and delete the lock,
    leaving neither copy. Raise AssemblyInFlight so the marker stays and the
    beat retries once the lock stages its tar or stale-lock cleanup frees the
    assembly key, without halting the rest of the marker batch.
    """
    if row.s3_key is None:
        raise AssemblyInFlight("Another copy of this assembly is in flight.")


def _resolve_insert_integrity_error(request_id, defaults, cluster_id, assembly_id):
    """Return (row, duplicate) for an insert that hit a uniqueness constraint.

    A row for this request ID means another registration of the same request
    won the race and must not be reset. Otherwise the assembly uniqueness
    constraint rejected this copy: return the conflicting row when it still
    exists, else raise KafkaMsgHandlerError so the marker stays and the beat
    retries without aborting stale-lock cleanup.
    """
    try:
        return IngressStagingPayload.objects.get(request_id=request_id), False
    except IngressStagingPayload.DoesNotExist as error:
        existing = find_assembly_staging_row(defaults["org_id"], cluster_id, assembly_id)
        if existing is None:
            raise KafkaMsgHandlerError("Unable to store ingress staging row.") from error
        _require_durable_winner(existing)
        return existing, True


def _fill_staging_row(request_id, defaults):
    """Fill in a placeholder row that has no S3 key yet.

    The update matches only rows that still lack an S3 key, so it can never
    overwrite a row another registrar already filled or a worker already
    claimed: a stale pending instance never resets a live claim.
    """
    try:
        IngressStagingPayload.objects.filter(request_id=request_id, s3_key__isnull=True).update(**defaults)
        return IngressStagingPayload.objects.get(request_id=request_id)
    except IngressStagingPayload.DoesNotExist as error:
        raise KafkaMsgHandlerError("Unable to store ingress staging row.") from error
    except _DB_ERRORS as error:
        _reset_listener_db_connection()
        raise KafkaMsgHandlerError("Unable to store ingress staging row.") from error


def _save_staging_row(request_id, value, s3_key, cluster_id, assembly_id, now):
    """Insert or fill in the staging row. Do not reset a row that already has an S3 key.

    Returns ``(row, duplicate)``. ``duplicate`` means a different request ID
    already staged this assembly; that row is returned unchanged and the
    caller must not overwrite it.
    """
    defaults = _staging_row_defaults(value, s3_key, cluster_id, assembly_id, now)
    duplicate = False
    try:
        existing = find_assembly_staging_row(defaults["org_id"], cluster_id, assembly_id)
        if existing is not None and existing.request_id != request_id:
            # A different request ID already staged this assembly. Its tar
            # must be durable before this copy is dropped for it.
            _require_durable_winner(existing)
            return existing, True
        try:
            row, created = IngressStagingPayload.objects.get_or_create(request_id=request_id, defaults=defaults)
        except IntegrityError:
            row, duplicate = _resolve_insert_integrity_error(request_id, defaults, cluster_id, assembly_id)
            created = False
    except _DB_ERRORS as error:
        _reset_listener_db_connection()
        raise KafkaMsgHandlerError("Unable to store ingress staging row.") from error
    if duplicate or created or row.s3_key:
        return row, duplicate
    return _fill_staging_row(request_id, defaults), False


def _payload_for_marker(document):
    """Copy marker fields onto the Kafka value without logging the payload."""
    value = dict(document.get("payload") or {})
    if document.get("org_id") and not value.get("org_id"):
        value["org_id"] = document["org_id"]
    if document.get("account") and not value.get("account"):
        value["account"] = document["account"]
    return value


def _delete_duplicate_objects(request_id, s3_key):
    """Drop the tar and receipt of a copy another request ID already covers.

    Returns True only once the receipt is confirmed gone. A surviving tar is
    merely an unreferenced object, but a surviving receipt would let a
    redelivery confirm an upload whose tar no longer exists. False leaves the
    pending marker so the beat retries the deletion.
    """
    keys = [key for key in (s3_key, _receipt_key(request_id)) if key]
    if not keys:
        return True
    deleted = delete_s3_objects(request_id, keys, {})
    if not deleted:
        LOG.warning(log_json(request_id, msg="ingress staging duplicate objects left in place", count=len(keys)))
        return False
    try:
        receipt_remains = _s3_key_exists(request_id, _receipt_key(request_id), {})
    except KafkaMsgHandlerError as error:
        LOG.warning(
            log_json(
                request_id,
                msg="ingress staging duplicate receipt check failed; marker left for retry",
                error=type(error).__name__,
            )
        )
        return False
    if receipt_remains:
        LOG.warning(log_json(request_id, msg="ingress staging duplicate receipt survived deletion"))
        return False
    return True


def _register_staging_document(document, pending_key):
    """Upsert the staging row, enqueue extract, then delete the pending marker.

    Returns False when Postgres rejects the upsert, Celery enqueue fails, or a
    dropped duplicate's objects could not be confirmed removed. The marker
    stays so the next beat can retry. A row that already has an ``s3_key`` is
    not reset. Extract is not enqueued when the row is already processed. When
    a different request ID already staged the same assembly, that row wins
    once its tar is durable: the winner is published before this copy's
    objects are removed, so a broker failure never deletes the only remaining
    durable copy, and the marker is removed only after the receipt is
    confirmed gone. A keyless winner leaves the marker for the beat to retry
    without halting the rest of the marker batch.
    """
    request_id = document.get("request_id")
    s3_key = document.get("s3_key")
    if not request_id or not s3_key:
        LOG.warning(log_json(msg="ingress staging marker is missing request fields", s3_key=pending_key))
        return True
    value = _payload_for_marker(document)
    now = DateHelper().now_utc
    try:
        row, duplicate = _save_staging_row(
            request_id,
            value,
            s3_key,
            document.get("cluster_id"),
            document.get("assembly_id"),
            now,
        )
    except AssemblyInFlight:
        LOG.info(
            log_json(
                request_id,
                msg="ingress staging assembly already in flight; marker left for retry",
                s3_key=pending_key,
            )
        )
        return True
    except (KafkaMsgHandlerError, *_DB_ERRORS) as error:
        cause = error.__cause__ if isinstance(error, KafkaMsgHandlerError) else error
        LOG.warning(
            log_json(
                request_id,
                msg="ingress staging marker left for retry",
                s3_key=pending_key,
                error=type(cause).__name__ if cause else "database",
            )
        )
        return False
    context = {"org_id": document.get("org_id"), "account": document.get("account")}
    if duplicate:
        LOG.info(
            log_json(
                request_id,
                msg="ingress staging duplicate dropped",
                existing_request_id=row.request_id,
                state=row.state,
                s3_key=s3_key,
            )
        )
    if row.state != IngressStagingState.PROCESSED and not _enqueue_staged_ingress(row.request_id, context):
        return False
    if duplicate and not _delete_duplicate_objects(request_id, s3_key):
        return False
    if pending_key:
        deleted = delete_s3_objects(request_id, [pending_key], {})
        if not deleted:
            LOG.warning(log_json(request_id, msg="ingress staging marker remains after upsert", s3_key=pending_key))
    return True


def _marker_document_or_none(key):
    document = _read_marker_json(key)
    if document is None:
        return None
    if not document.get("request_id") or not document.get("s3_key"):
        LOG.warning(log_json(msg="ingress staging marker is missing request fields", s3_key=key))
        return None
    return document


@celery_app.task(name=REGISTER_INGRESS_STAGING_TASK, queue=OCPQueue.DEFAULT)
def register_ingress_staging_marker(request_id):
    """Insert the staging row for one S3 marker and enqueue extract.

    The pending marker is deleted only after the upsert and enqueue succeed. A
    missing marker falls back to the receipt so a redelivery can still create
    the row.
    """
    pending_key = _pending_marker_key(request_id)
    document = _marker_document_or_none(pending_key)
    if document is None:
        document = _marker_document_or_none(_receipt_key(request_id))
        pending_key = None
    if document is None:
        LOG.info(log_json(request_id, msg="ingress staging marker is gone"))
        return
    _register_staging_document(document, pending_key)


def _marker_age_seconds(now, oldest):
    if oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=settings.UTC)
    return max((now - oldest).total_seconds(), 0)


def _publish_pending_marker_gauges(now, listed):
    """Record how many pending markers are waiting and how old the oldest is."""
    if listed is None:
        return
    keys, oldest = listed
    INGRESS_STAGING_PENDING_MARKERS.set(len(keys))
    if oldest is None:
        INGRESS_STAGING_PENDING_MARKER_OLDEST_AGE.set(0)
        return
    INGRESS_STAGING_PENDING_MARKER_OLDEST_AGE.set(_marker_age_seconds(now, oldest))


def _register_pending_markers(now):
    """Turn pending S3 markers into staging rows. Stop the batch if Postgres is down."""
    listed = _list_pending_markers(INGRESS_STAGING_REGISTER_LIMIT)
    _publish_pending_marker_gauges(now, listed)
    if listed is None:
        return
    keys, _oldest = listed
    if keys:
        LOG.info(log_json(msg="registering ingress staging markers", count=len(keys)))
    for key in keys:
        document = _marker_document_or_none(key)
        if document is None:
            continue
        if _register_staging_document(document, key) is False:
            return
