#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Models for async report jobs."""
from uuid import uuid4

from django.db import models


class ReportJob(models.Model):
    """A report that a worker runs for an API client.

    The tables live in the public schema. Access them only through api.report.jobs.service, which uses the
    primary database even in processes whose default database is the read replica.
    """

    class Meta:
        db_table = "api_report_job"
        indexes = [
            models.Index(fields=["fingerprint"], name="report_job_fingerprint_idx"),
            models.Index(fields=["org_id", "status"], name="report_job_org_status_idx"),
            models.Index(fields=["status", "created_at"], name="report_job_status_created_idx"),
            models.Index(fields=["purge_at"], name="report_job_purge_at_idx"),
        ]

    class Status(models.TextChoices):
        QUEUED = "queued"
        RUNNING = "running"
        SUCCEEDED = "succeeded"
        FAILED = "failed"
        EXPIRED = "expired"
        CONSUMED = "consumed"

    class Error(models.TextChoices):
        QUEUE_TIMEOUT = "queue_timeout"
        EXECUTION_TIMEOUT = "execution_timeout"
        RESULT_TOO_LARGE = "result_too_large"
        WORKER_LOST = "worker_lost"
        REPORT_ERROR = "report_error"

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)

    # The owner. User.uuid is random per process and cannot identify the owner.
    org_id = models.CharField(max_length=36)
    username = models.CharField(max_length=150)
    schema_name = models.CharField(max_length=63)

    # Everything the worker needs to run the request.
    report = models.CharField(max_length=64)
    path = models.TextField()
    query = models.TextField(blank=True)
    is_admin = models.BooleanField(default=False)
    access = models.JSONField(default=dict)
    access_hash = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)
    request_id = models.TextField(null=True)
    max_run_seconds = models.PositiveIntegerField()

    # No choices here, so that a new status or error code does not need a migration.
    status = models.CharField(max_length=16, default=Status.QUEUED)
    error_code = models.CharField(max_length=32, null=True)
    attempt = models.UUIDField(null=True)
    result_size = models.PositiveIntegerField(null=True)

    created_at = models.DateTimeField()
    published_at = models.DateTimeField(null=True)
    started_at = models.DateTimeField(null=True)
    lost_at = models.DateTimeField(null=True)  # a running job is considered lost from this time on
    completed_at = models.DateTimeField(null=True)
    downloaded_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField(null=True)
    purge_at = models.DateTimeField(null=True)

    def status_at(self, now):
        """Return the status at a given time. A result expires on time even when cleanup is late."""
        if self.status == self.Status.SUCCEEDED and self.expires_at <= now:
            return self.Status.EXPIRED
        return self.Status(self.status)


class ReportJobResult(models.Model):
    """The rendered JSON of a finished report job."""

    class Meta:
        db_table = "api_report_job_result"

    job = models.OneToOneField(ReportJob, on_delete=models.CASCADE, primary_key=True, related_name="result")
    payload = models.BinaryField()
