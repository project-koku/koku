#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""State changes of async report jobs.

All queries use the primary database. Every change that depends on a limit runs under one advisory lock, so
that limits hold across processes. These transactions are short, and jobs are few compared with other requests.
"""
import hashlib
import json
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import connections
from django.db import transaction
from django.db.models import Count
from django.db.models import Q

from api.common import log_json
from api.report.jobs import metrics
from api.report.jobs.models import ReportJob
from api.report.jobs.models import ReportJobResult
from koku.async_report_settings import parse_submit_rate

LOG = logging.getLogger(__name__)

LIMITS_LOCK_ID = 8704_0001
HARD_LIMIT_GRACE_SECONDS = 30
LOST_GRACE_SECONDS = 30
REPUBLISH_AFTER_SECONDS = 60
CLEANUP_BATCH = 100

Status = ReportJob.Status
Error = ReportJob.Error


class SubmissionRejected(Exception):
    """A limit was reached and no job was created."""

    def __init__(self, status_code, code, detail, retry_after):
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.retry_after = max(1, int(retry_after))


class ResultUnavailable(Exception):
    """The job has no result to return or delete."""

    def __init__(self, status):
        super().__init__(status)
        self.status = status


@dataclass(frozen=True)
class ReportRequest:
    """A validated report request, as stored in a job."""

    org_id: str
    username: str
    schema_name: str
    report: str
    path: str
    query: str
    is_admin: bool
    access: dict
    request_id: str | None = None


def _alias():
    return settings.REPORT_JOBS_DB_ALIAS


def _jobs():
    return ReportJob.objects.using(_alias())


def db_now():
    """Return the database time. API pods and workers can have different clocks."""
    with connections[_alias()].cursor() as cursor:
        cursor.execute("SELECT clock_timestamp()")
        return cursor.fetchone()[0]


@contextmanager
def _limits_lock():
    """Open a transaction that serializes all changes that depend on limits. Yield the time after locking."""
    with transaction.atomic(using=_alias()):
        with connections[_alias()].cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LIMITS_LOCK_ID])
        yield db_now()


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def hash_access(is_admin, access):
    """Return a hash of the user's permissions that does not depend on the order of resources."""
    normalized = {
        resource: {operation: sorted(map(str, values)) for operation, values in operations.items()}
        for resource, operations in (access or {}).items()
    }
    return _digest([bool(is_admin), normalized])


def _fingerprint(request, access_hash, now):
    # The order of parameters is significant: it decides how a report with several group_by is nested.
    # The day is part of the fingerprint because relative date ranges change at midnight UTC.
    return _digest(
        [request.org_id, request.username, request.report, request.query, access_hash, now.date().isoformat()]
    )


def _reject(status_code, code, detail, retry_after):
    metrics.SUBMISSIONS_REJECTED.labels(code=code).inc()
    raise SubmissionRejected(status_code, code, detail, retry_after)


def _check_limits(org_id, now):
    """Raise SubmissionRejected when a new job for the customer would exceed a limit."""
    is_active = Q(status__in=(Status.QUEUED, Status.RUNNING))
    is_waiting = Q(status=Status.SUCCEEDED, expires_at__gt=now, downloaded_at__isnull=True)
    customer = _jobs().filter(org_id=org_id)
    counts = customer.aggregate(active=Count("pk", filter=is_active), waiting=Count("pk", filter=is_waiting))

    if counts["active"] >= (
        settings.ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER + settings.ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER
    ):
        _reject(
            429,
            "job_limit_reached",
            "The maximum number of report jobs is already running or queued. Retry later with exponential backoff.",
            30,
        )
    if counts["active"] + counts["waiting"] >= settings.ASYNC_REPORT_MAX_RESULTS_PER_CUSTOMER:
        first_expiry = customer.filter(is_waiting).order_by("expires_at").values_list("expires_at", flat=True).first()
        retry_after = min(300, (first_expiry - now).total_seconds()) if first_expiry else 30
        _reject(
            429,
            "result_limit_reached",
            "Too many report results are stored. Download or delete finished results, or retry later with "
            "exponential backoff.",
            retry_after,
        )

    max_new, period = parse_submit_rate(settings.ASYNC_REPORT_SUBMIT_RATE)
    recent = customer.filter(created_at__gt=now - timedelta(seconds=period)).order_by("-created_at")
    recent = list(recent.values_list("created_at", flat=True)[:max_new])
    if len(recent) >= max_new:
        _reject(
            429,
            "rate_limit_reached",
            "Report jobs are submitted too quickly. Retry later with exponential backoff.",
            (recent[-1] + timedelta(seconds=period) - now).total_seconds() + 1,
        )

    # A free worker slot counts as queue space, so that a queue limit of 0 still allows jobs to start.
    active_total = _jobs().filter(is_active).count()
    if active_total >= settings.ASYNC_REPORT_MAX_RUNNING_TOTAL + settings.ASYNC_REPORT_MAX_QUEUED_TOTAL:
        _reject(
            503,
            "service_busy",
            "The service cannot accept more report jobs now. Retry later with exponential backoff.",
            60,
        )


def submit(request):
    """Return a job for the request and the current time. Reuse a live job of the same user for the same query."""
    access_hash = hash_access(request.is_admin, request.access)
    with _limits_lock() as now:
        fingerprint = _fingerprint(request, access_hash, now)
        reusable = Q(status__in=(Status.QUEUED, Status.RUNNING)) | Q(status=Status.SUCCEEDED, expires_at__gt=now)
        if job := _jobs().filter(reusable, fingerprint=fingerprint).order_by("-created_at").first():
            return job, now

        _check_limits(request.org_id, now)
        job = _jobs().create(
            org_id=request.org_id,
            username=request.username,
            schema_name=request.schema_name,
            report=request.report,
            path=request.path,
            query=request.query,
            is_admin=request.is_admin,
            access=request.access or {},
            access_hash=access_hash,
            fingerprint=fingerprint,
            request_id=request.request_id,
            max_run_seconds=settings.ASYNC_REPORT_MAX_RUN_SECONDS,
            created_at=now,
            published_at=now,
        )
        transaction.on_commit(lambda: _publish(job), using=_alias())
    LOG.info(log_json(job.request_id, msg="report job created", job_id=str(job.id), report=job.report))
    return job, now


def _publish(job):
    """Send the job to the worker. The reconciler sends it again if this fails."""
    from api.tasks import run_report_job

    try:
        run_report_job.apply_async(
            args=[str(job.id)],
            soft_time_limit=job.max_run_seconds,
            time_limit=job.max_run_seconds + HARD_LIMIT_GRACE_SECONDS,
        )
    except Exception as error:
        LOG.warning(log_json(job.request_id, msg="report job not published", job_id=str(job.id)), exc_info=error)


def publish_ready(min_age_seconds=0):
    """Publish queued jobs that may start now, oldest first.

    A job can be published more than once. That is harmless because only one worker can claim it.
    """
    with _limits_lock() as now:
        running = dict(
            _jobs().filter(status=Status.RUNNING).values_list("org_id").annotate(count=Count("pk")).order_by()
        )
        free = settings.ASYNC_REPORT_MAX_RUNNING_TOTAL - sum(running.values())
        ready = []
        for job in _jobs().filter(status=Status.QUEUED).order_by("created_at"):
            if free <= 0:
                break
            if running.get(job.org_id, 0) >= settings.ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER:
                continue
            running[job.org_id] = running.get(job.org_id, 0) + 1
            free -= 1
            if job.published_at is None or job.published_at <= now - timedelta(seconds=min_age_seconds):
                ready.append(job)
        _jobs().filter(pk__in=[job.pk for job in ready]).update(published_at=now)
        for job in ready:
            transaction.on_commit(lambda job=job: _publish(job), using=_alias())
    return ready


def _finish(jobs, now, status, error_code=None, **changes):
    """Set a final status that has no result and schedule removal of the record."""
    purge_at = now + timedelta(seconds=settings.ASYNC_REPORT_RECORD_TTL_SECONDS)
    return jobs.update(status=status, error_code=error_code, purge_at=purge_at, **changes)


def _count_finished(job, status, error_code=""):
    metrics.JOBS_FINISHED.labels(report=job.report, status=status, error_code=error_code).inc()


def claim(job_id):
    """Start a queued job and return it. Return None when it may not start now or another worker has it."""
    with _limits_lock() as now:
        job = _jobs().filter(pk=job_id, status=Status.QUEUED).first()
        if job is None:
            return None
        if job.created_at + timedelta(seconds=settings.ASYNC_REPORT_MAX_QUEUE_SECONDS) <= now:
            _finish(_jobs().filter(pk=job.pk), now, Status.FAILED, Error.QUEUE_TIMEOUT, completed_at=now)
            _count_finished(job, Status.FAILED, Error.QUEUE_TIMEOUT)
            return None
        running = _jobs().filter(status=Status.RUNNING)
        if (
            running.count() >= settings.ASYNC_REPORT_MAX_RUNNING_TOTAL
            or running.filter(org_id=job.org_id).count() >= settings.ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER
        ):
            return None
        job.status = Status.RUNNING
        job.attempt = uuid4()
        job.started_at = now
        # The database stops the queries of the job at max_run_seconds, even when the worker is gone.
        job.lost_at = now + timedelta(seconds=job.max_run_seconds + HARD_LIMIT_GRACE_SECONDS + LOST_GRACE_SECONDS)
        job.save(update_fields=["status", "attempt", "started_at", "lost_at"])
    metrics.QUEUE_SECONDS.observe((job.started_at - job.created_at).total_seconds())
    return job


def complete(job, payload):
    """Store the result of a running job. Return False when this attempt no longer owns the job."""
    with transaction.atomic(using=_alias()):
        now = db_now()
        updated = (
            _jobs()
            .filter(pk=job.pk, status=Status.RUNNING, attempt=job.attempt)
            .update(
                status=Status.SUCCEEDED,
                completed_at=now,
                result_size=len(payload),
                expires_at=now + timedelta(seconds=settings.ASYNC_REPORT_RESULT_TTL_SECONDS),
            )
        )
        if not updated:
            return False
        ReportJobResult.objects.using(_alias()).create(job_id=job.pk, payload=payload)
    _count_finished(job, Status.SUCCEEDED)
    metrics.RUN_SECONDS.labels(report=job.report).observe((now - job.started_at).total_seconds())
    metrics.RESULT_BYTES.labels(report=job.report).observe(len(payload))
    return True


def fail(job, error_code):
    """Mark a running job as failed. Return False when this attempt no longer owns the job."""
    now = db_now()
    running = _jobs().filter(pk=job.pk, status=Status.RUNNING, attempt=job.attempt)
    if not _finish(running, now, Status.FAILED, error_code, completed_at=now):
        return False
    _count_finished(job, Status.FAILED, error_code)
    metrics.RUN_SECONDS.labels(report=job.report).observe((now - job.started_at).total_seconds())
    return True


def get_owned_job(job_id, org_id, username):
    """Return the job of this user, or None."""
    return _jobs().filter(pk=job_id, org_id=org_id, username=username).first()


def read_result(job_id, extend_retry_window=True):
    """Return the job and its payload. The first download limits how long the result stays available."""
    with transaction.atomic(using=_alias()):
        job = _jobs().select_for_update().get(pk=job_id)
        now = db_now()
        if (status := job.status_at(now)) != Status.SUCCEEDED:
            raise ResultUnavailable(status)
        if extend_retry_window and job.downloaded_at is None:
            job.downloaded_at = now
            retry_until = now + timedelta(seconds=settings.ASYNC_REPORT_DOWNLOADED_TTL_SECONDS)
            job.expires_at = min(job.expires_at, retry_until)
            job.save(update_fields=["downloaded_at", "expires_at"])
        return job, bytes(job.result.payload)


def delete_result(job_id):
    """Delete the result on request of the owner. Deleting it again is not an error."""
    with transaction.atomic(using=_alias()):
        job = _jobs().select_for_update().get(pk=job_id)
        now = db_now()
        status = job.status_at(now)
        if status in (Status.EXPIRED, Status.CONSUMED):
            return
        if status != Status.SUCCEEDED:
            raise ResultUnavailable(status)
        ReportJobResult.objects.using(_alias()).filter(job_id=job.pk).delete()
        _finish(_jobs().filter(pk=job.pk), now, Status.CONSUMED)


def _fail_overdue(now):
    queue_deadline = now - timedelta(seconds=settings.ASYNC_REPORT_MAX_QUEUE_SECONDS)
    overdue = (
        (_jobs().filter(status=Status.QUEUED, created_at__lte=queue_deadline), Error.QUEUE_TIMEOUT),
        (_jobs().filter(status=Status.RUNNING, lost_at__lte=now), Error.WORKER_LOST),
    )
    for jobs, error_code in overdue:
        for job in list(jobs):
            _finish(_jobs().filter(pk=job.pk), now, Status.FAILED, error_code, completed_at=now)
            _count_finished(job, Status.FAILED, error_code)
            LOG.warning(log_json(job.request_id, msg="report job failed", job_id=str(job.id), error=error_code.value))


def reconcile():
    """Fail overdue jobs, remove expired results and old records, and publish jobs that were not picked up."""
    with _limits_lock() as now:
        _fail_overdue(now)

    with transaction.atomic(using=_alias()):
        expired = _jobs().select_for_update(skip_locked=True).filter(status=Status.SUCCEEDED, expires_at__lte=now)
        expired_ids = list(expired.values_list("pk", flat=True)[:CLEANUP_BATCH])
        ReportJobResult.objects.using(_alias()).filter(job_id__in=expired_ids).delete()
        _finish(_jobs().filter(pk__in=expired_ids), now, Status.EXPIRED)
    _jobs().filter(purge_at__lte=now).delete()

    published = publish_ready(min_age_seconds=REPUBLISH_AFTER_SECONDS)
    oldest = _jobs().filter(status=Status.QUEUED).order_by("created_at").values_list("created_at", flat=True).first()
    metrics.OLDEST_QUEUED_SECONDS.set((now - oldest).total_seconds() if oldest else 0)
    return {"expired": len(expired_ids), "published": len(published)}
