#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Register pending markers, then enqueue staging rows the eager handoff did not finish."""
import logging

from django.conf import settings
from django.db.models import Min
from django.db.models import Q
from django.utils import timezone

from api.common import log_json
from common.queues import OCPQueue
from koku import celery_app
from masu.external.downloader.ocp.exceptions import KafkaMsgHandlerError
from masu.external.downloader.ocp.payload_landing.claim import processing_reclaimable_q
from masu.external.downloader.ocp.payload_landing.constants import INGRESS_STAGING_BEAT_GRACE
from masu.external.downloader.ocp.payload_landing.constants import INGRESS_STAGING_LEASE
from masu.external.downloader.ocp.payload_landing.constants import INGRESS_STAGING_LOCK_GRACE
from masu.external.downloader.ocp.payload_landing.constants import INGRESS_STAGING_RECONCILE_BATCH
from masu.external.downloader.ocp.payload_landing.constants import RECONCILE_INGRESS_STAGING_TASK
from masu.external.downloader.ocp.payload_landing.keys import _pending_marker_key
from masu.external.downloader.ocp.payload_landing.keys import _receipt_key
from masu.external.downloader.ocp.payload_landing.objects import _s3_key_exists
from masu.external.downloader.ocp.payload_landing.register import _enqueue_staged_ingress
from masu.external.downloader.ocp.payload_landing.register import _register_pending_markers
from masu.prometheus_stats import INGRESS_STAGING_FAILED
from masu.prometheus_stats import INGRESS_STAGING_OLDEST_AGE
from masu.prometheus_stats import INGRESS_STAGING_PENDING
from reporting_common.models import IngressStagingPayload
from reporting_common.models import IngressStagingState

LOG = logging.getLogger(__name__)


def _recently_reconciled(now):
    """Skip rows the reconciler already handed off inside the lease window."""
    lease_cutoff = now - INGRESS_STAGING_LEASE
    return Q(reconciled_at__isnull=True) | Q(reconciled_at__lte=lease_cutoff)


def _record_reconciler_enqueue(request_id, now):
    """Remember a successful reconciler publish without blocking a live claim."""
    IngressStagingPayload.objects.filter(request_id=request_id).update(reconciled_at=now)


def _fail_exhausted_expired_leases(now):
    """Mark processing rows failed when the lease expired and retries are exhausted.

    A hard kill (OOM, eviction, Celery time limit) skips ``release_for_retry``, so
    the row would otherwise stay processing forever and never hit ``ingress_staging_failed``.
    """
    stuck = IngressStagingPayload.objects.filter(
        processing_reclaimable_q(now),
        attempts__gte=settings.MAX_UPDATE_RETRIES,
    )
    message = "LeaseExpired: worker lost lease without release after max retries"
    for row in stuck:
        LOG.error(
            log_json(
                row.request_id,
                msg="staged ingress payload failed permanently",
                org_id=row.org_id,
                cluster_id=row.cluster_id,
                s3_key=row.s3_key,
                attempts=row.attempts,
            )
        )
    stuck.update(state=IngressStagingState.FAILED, last_error=message, claim_token=None)


def _lock_has_staged_objects(request_id):
    """Return True when the lock's pending marker or receipt still exists.

    A durable object means staging completed and only the row update was lost,
    so the lock must stay: registration fills in its S3 key, and deleting it
    would reopen the assembly key while the tar is already accepted. An S3
    read failure also keeps the lock; the next beat re-checks.
    """
    keys = (_pending_marker_key(request_id), _receipt_key(request_id))
    try:
        return any(_s3_key_exists(request_id, key, {}) for key in keys)
    except KafkaMsgHandlerError as error:
        LOG.warning(
            log_json(
                request_id,
                msg="stale ingress staging lock check failed; keeping the lock",
                error=type(error).__name__,
            )
        )
        return True


def _delete_stale_locks(now):
    """Remove lock rows from upload requests that died before staging finished.

    A pending row without an S3 key only exists between the upload view's lock
    insert and the row update that records the staged tar. Past the lock
    grace the request is gone, and keeping the row would block uploads of the
    same assembly with a conflict forever. Locks whose pending marker or
    receipt still exists are kept for marker registration instead, so an
    accepted upload is never orphaned while its objects are durable.
    """
    cutoff = now - INGRESS_STAGING_LOCK_GRACE
    locks = IngressStagingPayload.objects.filter(
        state=IngressStagingState.PENDING, s3_key__isnull=True, stored_at__lte=cutoff
    ).values_list("request_id", flat=True)
    dead = [request_id for request_id in locks if not _lock_has_staged_objects(request_id)]
    if not dead:
        return
    deleted, _ = IngressStagingPayload.objects.filter(
        request_id__in=dead, state=IngressStagingState.PENDING, s3_key__isnull=True
    ).delete()
    if deleted:
        LOG.info(log_json(msg="removed stale ingress staging locks", count=deleted))


def _claimable_rows(now):
    """Return staging rows the eager enqueue did not finish.

    Pending rows younger than the beat grace are left for the in-flight task.
    Rows already published by this reconciler stay ineligible for one lease.
    """
    grace_cutoff = now - INGRESS_STAGING_BEAT_GRACE
    pending = Q(state=IngressStagingState.PENDING, stored_at__lte=grace_cutoff) & (
        Q(not_before__isnull=True) | Q(not_before__lte=now)
    )
    expired_lease = processing_reclaimable_q(now)
    attempts_remaining = Q(attempts__lt=settings.MAX_UPDATE_RETRIES) | Q(attempts__isnull=True)
    has_tar = Q(s3_key__isnull=False)
    return list(
        IngressStagingPayload.objects.filter(has_tar)
        .filter(pending | expired_lease)
        .filter(attempts_remaining)
        .filter(_recently_reconciled(now))
        .order_by("stored_at")
        .values("request_id", "org_id", "account")[:INGRESS_STAGING_RECONCILE_BATCH]
    )


def _publish_ingress_staging_gauges(now):
    """Record how many staging rows are waiting and how old the oldest one is."""
    INGRESS_STAGING_PENDING.set(IngressStagingPayload.objects.filter(state=IngressStagingState.PENDING).count())
    INGRESS_STAGING_FAILED.set(IngressStagingPayload.objects.filter(state=IngressStagingState.FAILED).count())
    oldest = IngressStagingPayload.objects.filter(
        state__in=(
            IngressStagingState.PENDING,
            IngressStagingState.PROCESSING,
            IngressStagingState.FAILED,
        ),
        stored_at__isnull=False,
    ).aggregate(oldest=Min("stored_at"))["oldest"]
    if oldest is None:
        INGRESS_STAGING_OLDEST_AGE.set(0)
        return
    INGRESS_STAGING_OLDEST_AGE.set(max((now - oldest).total_seconds(), 0))


@celery_app.task(name=RECONCILE_INGRESS_STAGING_TASK, queue=OCPQueue.DEFAULT)
def reconcile_ingress_staging():
    """Register pending S3 markers, then enqueue rows the eager handoff did not finish.

    Marker registration upserts a staging row and deletes the marker only after
    that upsert succeeds. A successful row publish sets ``reconciled_at``. That
    row is not published again until the lease passes, which is the same window
    used for a dropped worker. ``enqueued_at`` is reserved for OCP line-item handoff.

    ``claim_ingress_staging_row`` still enforces ``not_before``, attempt limits,
    and claim tokens when the published task runs.
    """
    now = timezone.now()
    _publish_ingress_staging_gauges(now)
    _register_pending_markers(now)
    _fail_exhausted_expired_leases(now)
    # Stale-lock cleanup runs after registration so a lock whose marker was
    # just registered has its S3 key filled before the grace check.
    _delete_stale_locks(now)
    rows = _claimable_rows(now)
    LOG.info(log_json(msg="reconciling staged ingress payloads", count=len(rows)))
    for row in rows:
        request_id = row["request_id"]
        context = {"org_id": row["org_id"], "account": row["account"]}
        if not _enqueue_staged_ingress(request_id, context):
            continue
        _record_reconciler_enqueue(request_id, now)
