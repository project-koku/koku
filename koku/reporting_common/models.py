#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Models for shared reporting tables."""
import logging
from uuid import uuid4

from django.conf import settings
from django.db import connection
from django.db import models
from django.db import transaction
from django.db.models.signals import post_delete
from django.db.models.signals import post_save
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone

from api.common import log_json
from api.provider.models import Provider
from api.utils import to_date
from koku import celery_app
from koku.cache import refresh_sources_cache_on_commit
from reporting_common.states import CombinedChoices
from reporting_common.states import ReportStep
from reporting_common.states import Status

LOG = logging.getLogger(__name__)


class CostUsageReportManifest(models.Model):
    """Information gathered from a cost usage report manifest file."""

    class Meta:
        """Meta for CostUsageReportManifest."""

        unique_together = ("provider", "assembly_id")
        indexes = [
            # Newest manifest per provider (GET /sources/ status, last payload received).
            models.Index(fields=["provider", "-creation_datetime"], name="manifest_provider_created_idx"),
        ]

    assembly_id = models.TextField()
    creation_datetime = models.DateTimeField(null=True, default=timezone.now)
    # completed_datetime indicates that our reporting tables have completed updating with current data
    completed_datetime = models.DateTimeField(null=True)
    # export_datetime indicates the last time the _data-source_ modified the data
    export_datetime = models.DateTimeField(null=True)
    # always `select_for_update` when updating the state field
    state = models.JSONField(default=dict, null=True)
    billing_period_start_datetime = models.DateTimeField()
    num_total_files = models.IntegerField()
    # s3_csv_cleared used in AWS/Azure to indicate csv's have been cleared for daily archive processing
    s3_csv_cleared = models.BooleanField(default=False, null=True)
    # s3_parquet_cleared used to indicate parquet files have been cleared prior to csv to parquet conversion
    s3_parquet_cleared = models.BooleanField(default=False, null=True)
    # Indicates what initial date to start at for daily processing
    daily_archive_start_date = models.DateTimeField(null=True)
    operator_version = models.TextField(null=True)
    cluster_channel = models.TextField(null=True)
    operator_certified = models.BooleanField(null=True)
    operator_airgapped = models.BooleanField(null=True)
    operator_errors = models.JSONField(default=dict, null=True)
    operator_daily_reports = models.BooleanField(null=True, default=False)
    cluster_id = models.TextField(null=True)
    provider = models.ForeignKey("api.Provider", on_delete=models.CASCADE)
    # report_tracker is additional context for GCP/OCP for managing file counts and file names
    report_tracker = models.JSONField(default=dict, null=True)
    # s3_parquet_cleared_tracker is additional parquet context for OCP daily operator payloads
    s3_parquet_cleared_tracker = models.JSONField(default=dict, null=True)


# Manifest fields that `bulk_source_details` turns into GET /sources/ output:
# `state` becomes the per step status, `completed_datetime` and
# `billing_period_start_datetime` the data flags, `creation_datetime` the last
# payload timestamp and picks the latest manifest, and the operator fields the
# additional context of an OCP source. Processing housekeeping (file counts,
# trackers, cleared flags) changes none of them.
SOURCE_VISIBLE_MANIFEST_FIELDS = frozenset(
    {
        "state",
        "completed_datetime",
        "creation_datetime",
        "billing_period_start_datetime",
        "operator_version",
        "operator_airgapped",
        "operator_certified",
    }
)


def _manifest_schema_name(manifest):
    """Return the schema of the manifest's customer in a single query."""
    return Provider.objects.filter(pk=manifest.provider_id).values_list("customer__schema_name", flat=True).first()


@receiver(post_save, sender=CostUsageReportManifest)
def manifest_post_save_refresh_sources_cache(sender, instance, update_fields=None, raw=False, **kwargs):
    """Refresh the sources list when ingestion changes what it shows.

    A save without `update_fields` rewrites every column, so it counts as a
    visible change rather than paying a query to find out otherwise. Those
    saves are rare: the pipeline updates the manifest field by field.
    """
    if raw:
        return
    if update_fields is not None and not SOURCE_VISIBLE_MANIFEST_FIELDS.intersection(update_fields):
        return
    refresh_sources_cache_on_commit(_manifest_schema_name(instance), reason="manifest")


@receiver(post_delete, sender=CostUsageReportManifest)
def manifest_post_delete_refresh_sources_cache(sender, instance, **kwargs):
    """A removed manifest can change which one is the latest for a source."""
    refresh_sources_cache_on_commit(_manifest_schema_name(instance), reason="manifest-delete")


class CostUsageReportStatus(models.Model):
    """Information on the state of the cost usage report."""

    class Meta:
        """Meta for CostUsageReportStatus."""

        unique_together = ("manifest", "report_name")

    manifest = models.ForeignKey("CostUsageReportManifest", null=True, on_delete=models.CASCADE)
    report_name = models.CharField(max_length=128, null=False)
    completed_datetime = models.DateTimeField(null=True)
    started_datetime = models.DateTimeField(null=True)
    etag = models.CharField(max_length=64, null=True)
    # id of the task processing this report
    celery_task_id = models.UUIDField(null=True)
    # Current status of processing report
    status = models.IntegerField(choices=CombinedChoices.choices, default=ReportStep.DOWNLOADING)
    failed_status = models.IntegerField(choices=ReportStep.choices, null=True)

    def set_started_datetime(self):
        """
        Set the started_datetime field to the current date and time.
        """
        self.started_datetime = timezone.now()
        self.save(update_fields=["started_datetime"])

    def clear_started_datetime(self):
        """
        Clear the started_datetime field to the current date and time.
        """
        self.started_datetime = None
        self.save(update_fields=["started_datetime"])

    def set_completed_datetime(self):
        """
        Set the completed_datetime field to the current date and time.
        """
        self.completed_datetime = timezone.now()
        self.save(update_fields=["completed_datetime"])

    def set_celery_task_id(self, task_id):
        """
        Set celery_task_id field to match the report task id.
        """
        self.celery_task_id = task_id
        self.save(update_fields=["celery_task_id"])

    def update_status(self, status_id):
        """
        Update the status of the current report.
        """
        if status_id == Status.DONE:
            self.set_completed_datetime()
        elif status_id == Status.FAILED:
            self.set_failed_status(self.status)
        self.status = status_id
        self.save(update_fields=["status"])

    def set_failed_status(self, failed_status_id):
        """
        Set the failed state of a processing report.
        """
        self.failed_status = failed_status_id
        self.save(update_fields=["failed_status"])


class RegionMapping(models.Model):
    """Mapping table of AWS region names.

    example:
      "Region Name": "EU (London)"
      "Region": "eu-west-2"

    """

    class Meta:
        """Meta for RegionMapping."""

        db_table = "region_mapping"

    region = models.CharField(max_length=32, null=False, unique=True)
    region_name = models.CharField(max_length=64, null=False, unique=True)


# DelayedCeleryTasks.metadata key: the row's deadline may only move earlier (see create_or_reset_timeout).
KEEP_EARLIER_DEADLINE = "keep_earlier_deadline"
# DelayedCeleryTasks.metadata key: discriminates rows of one provider_uuid that are separate work.
WORK_KEY = "work_key"
# Two-integer advisory lock namespace serializing the first creation of a delayed-task row:
# SELECT ... FOR UPDATE locks nothing when the lookup is empty, so without it two concurrent
# first-time calls with the same key would both insert a row for the same work.
DELAYED_TASK_CREATION_LOCK_NAMESPACE = "delayed_celery_tasks_creation"


class DelayedCeleryTasks(models.Model):
    """This table tracks summary tasks that are delaying execution."""

    class Meta:
        db_table = "delayed_celery_tasks"

    task_name = models.CharField(max_length=255)
    task_args = models.JSONField()
    task_kwargs = models.JSONField()
    timeout_timestamp = models.DateTimeField()
    provider_uuid = models.UUIDField()
    queue_name = models.CharField(max_length=255)
    metadata = models.JSONField(default=dict, null=True)

    def set_timeout(self, timeout_seconds):
        now = timezone.now()
        self.timeout_timestamp = now + timezone.timedelta(seconds=timeout_seconds)

    @classmethod
    def trigger_delayed_tasks(cls):
        """Removes expired records triggering the celery task
        through the pre_delete signal trigger_celery_task.

        The expired rows are locked and deleted in one transaction, so
        pre_delete sends each row's current payload: a concurrent
        create_or_reset_timeout (which also locks the row) either finishes
        first, and its merged date range is what fires, or waits and then
        finds the row gone and creates a new one. Without the lock, a merge
        into an expired row (kept expired by keep_earlier_deadline) between
        the read and the delete was lost: the old range fired and the merged
        row was deleted.
        """
        now = timezone.now()
        with transaction.atomic():
            expired_records = list(cls.objects.select_for_update().filter(timeout_timestamp__lt=now).order_by("pk"))
            for record in expired_records:
                record.delete()

    @staticmethod
    def _merge_task_kwargs_date_range(existing_kwargs, new_kwargs):
        """Widen start/end in new_kwargs against an existing delayed payload."""
        merged = {**new_kwargs}
        existing_start = to_date(existing_kwargs.get("start_date"))
        existing_end = to_date(existing_kwargs.get("end_date"))
        new_start = to_date(new_kwargs.get("start_date"))
        new_end = to_date(new_kwargs.get("end_date"))

        if existing_start and new_start:
            merged["start_date"] = str(min(existing_start, new_start))
        elif existing_start:
            merged["start_date"] = str(existing_start)

        if existing_end and new_end:
            merged["end_date"] = str(max(existing_end, new_end))
        elif existing_end:
            merged["end_date"] = str(existing_end)

        return merged

    @staticmethod
    def _highest_manifest_id(existing_manifest_id, new_manifest_id):
        """Return the higher of two manifest ids; an id that is not numeric lets the new one win."""
        if existing_manifest_id is None:
            return new_manifest_id
        if new_manifest_id is None:
            return existing_manifest_id
        try:
            return existing_manifest_id if int(existing_manifest_id) >= int(new_manifest_id) else new_manifest_id
        except (TypeError, ValueError):
            return new_manifest_id

    @staticmethod
    def _keyed_filters_and_metadata(billing_month, work_key):
        """Row lookup filters and new-row metadata for the billing_month/work_key keying."""
        filters = {}
        metadata = {}
        if billing_month is not None:
            billing_month_str = (
                billing_month.isoformat() if hasattr(billing_month, "isoformat") else str(billing_month)
            )
            filters["metadata__billing_month"] = billing_month_str
            metadata["billing_month"] = billing_month_str
        if work_key is not None:
            filters["metadata__work_key"] = str(work_key)
            metadata[WORK_KEY] = str(work_key)
        return filters, metadata

    @classmethod
    def create_or_reset_timeout(
        cls,
        task_name,
        task_args,
        task_kwargs,
        provider_uuid,
        queue_name,
        timeout_seconds=settings.DELAYED_TASK_TIME,
        billing_month=None,
        merge_date_range=False,
        keep_earlier_deadline=False,
        work_key=None,
        keep_highest_manifest_id=False,
    ):
        """
        Saves data regarding to the celery task being delayed.

        When billing_month is provided, rows are keyed by
        (task_name, provider_uuid, metadata.billing_month) so callers can
        keep one pending task per calendar month. Omitting billing_month
        preserves the legacy (task_name, provider_uuid) lookup. When
        work_key is provided, rows are additionally keyed by
        metadata.work_key, for callers whose provider_uuid spans several
        separate work identities (e.g. one OpenShift source summarized
        against each of several cloud sources).

        Lookup/update runs under ``select_for_update`` so concurrent resets
        for the same key serialize. When ``merge_date_range`` is True, the
        stored ``start_date`` / ``end_date`` are widened (min/max) against the
        locked row before save. When ``keep_earlier_deadline`` is True, the
        row is marked (``metadata.keep_earlier_deadline``) and from then on
        its deadline can only move earlier, whichever caller resets it, so
        no stream of calls can postpone the task indefinitely. The mark
        goes with the row when the task fires; unmarked rows keep the
        ordinary debounce. Apart from the merged date range, the latest call
        replaces the payload; when ``keep_highest_manifest_id`` is True the
        stored ``manifest_id`` is the highest one seen instead, so a delayed or
        retried call that lands after a newer one cannot move it back.
        """
        filters = {"task_name": task_name, "provider_uuid": provider_uuid}
        key_filters, key_metadata = cls._keyed_filters_and_metadata(billing_month, work_key)
        filters.update(key_filters)

        with transaction.atomic():
            # select_for_update cannot serialize the first creation (an empty lookup locks
            # nothing), so serialize on the key itself before looking for a row.
            _lock_delayed_task_creation(filters)
            existing_task = cls.objects.select_for_update().filter(**filters).first()

            if existing_task:
                if merge_date_range:
                    task_kwargs = cls._merge_task_kwargs_date_range(existing_task.task_kwargs, task_kwargs)
                if keep_highest_manifest_id:
                    manifest_id = cls._highest_manifest_id(
                        existing_task.task_kwargs.get("manifest_id"), task_kwargs.get("manifest_id")
                    )
                    if manifest_id is not None:
                        task_kwargs = {**task_kwargs, "manifest_id": manifest_id}
                # Refresh payload so the latest args/kwargs/queue win on fire.
                if not task_kwargs.get("tracing_id") and existing_task.task_kwargs.get("tracing_id"):
                    task_kwargs = {**task_kwargs, "tracing_id": existing_task.task_kwargs["tracing_id"]}
                existing_task.task_args = task_args
                existing_task.task_kwargs = task_kwargs
                existing_task.queue_name = queue_name
                previous_deadline = existing_task.timeout_timestamp
                existing_task.set_timeout(timeout_seconds)
                metadata = existing_task.metadata or {}
                if keep_earlier_deadline:
                    metadata = {**metadata, KEEP_EARLIER_DEADLINE: True}
                    existing_task.metadata = metadata
                if metadata.get(KEEP_EARLIER_DEADLINE) and previous_deadline < existing_task.timeout_timestamp:
                    existing_task.timeout_timestamp = previous_deadline
                existing_task.save()
                return existing_task

            if not task_kwargs.get("tracing_id"):
                task_kwargs["tracing_id"] = str(uuid4())

            metadata = {**key_metadata}
            if keep_earlier_deadline:
                metadata[KEEP_EARLIER_DEADLINE] = True
            new_task = cls(
                task_name=task_name,
                task_args=task_args,
                task_kwargs=task_kwargs,
                provider_uuid=provider_uuid,
                queue_name=queue_name,
                metadata=metadata,
            )
            new_task.set_timeout(timeout_seconds)
            new_task.save()
            return new_task


def _lock_delayed_task_creation(filters):
    """Serialize the creation of the delayed-task row matching these filters.

    The lock is transaction-scoped, so PostgreSQL releases it when the surrounding
    ``create_or_reset_timeout`` transaction commits or rolls back.
    """
    key = ":".join(f"{field}={value}" for field, value in sorted(filters.items()))
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
            [DELAYED_TASK_CREATION_LOCK_NAMESPACE, key],
        )


@receiver(pre_delete, sender=DelayedCeleryTasks)
def trigger_celery_task(sender, instance, **kwargs):
    """Triggers celery task prior to removing the rows from the table."""
    tracing_id = instance.task_kwargs.get("tracing_id")
    result = celery_app.send_task(
        instance.task_name, args=instance.task_args, kwargs=instance.task_kwargs, queue=instance.queue_name
    )
    log_msg = "delay period ended starting task"
    log_context = {
        "task_name": instance.task_name,
        "task_args": instance.task_args,
        "task_kwargs": instance.task_kwargs,
        "queue_name": instance.queue_name,
        "result_id": result.id,
    }
    LOG.info(log_json(tracing_id=tracing_id, msg=log_msg, context=log_context))


class DiskCapacity(models.Model):
    """Mapping of product substrings to capacity in GiB.

    Azure bills do not report capacity so we build this information externally.
    """

    class Meta:
        """Meta for CostUsageReportStatus."""

        # table: reporting_common_diskcapacity

        unique_together = ("product_substring", "capacity", "provider_type")

    product_substring = models.CharField(max_length=20, primary_key=True)
    capacity = models.IntegerField()  # GiB
    provider_type = models.CharField(max_length=50, null=False, choices=Provider.CLOUD_PROVIDER_CHOICES)


class IngressDeadLetterQueue(models.Model):
    """Kafka ingress messages parked instead of processed."""

    class Meta:
        db_table = "reporting_common_ingress_dead_letter_queue"
        indexes = [
            models.Index(fields=["org_id"], name="ingress_dlq_org_id_idx"),
            models.Index(fields=["schema_name"], name="ingress_dlq_schema_name_idx"),
        ]

    request_id = models.CharField(max_length=255, unique=True)
    account = models.CharField(max_length=150, null=True)
    org_id = models.CharField(max_length=36, null=True)
    schema_name = models.TextField(null=True)
    payload = models.JSONField()
    s3_key = models.TextField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)


class IngressStagingState(models.TextChoices):
    """Lifecycle of a staged ingress tarball."""

    PENDING = "pending"
    PROCESSING = "processing"
    PROCESSED = "processed"
    FAILED = "failed"


class IngressStagingPayload(models.Model):
    """Raw ingress tarball waiting for worker-side extract and line-item processing.

    ``payload`` is the Kafka message value, including ``b64_identity`` for ROS.
    It is cleared when the row is marked processed. Do not log ``payload``.
    """

    class Meta:
        db_table = "reporting_common_ingress_staging_payload"
        indexes = [
            models.Index(fields=["state", "not_before"], name="ingress_staging_claim_idx"),
            models.Index(fields=["state", "claimed_at"], name="ingress_staging_lease_idx"),
            models.Index(fields=["state", "stored_at"], name="ingress_staging_stored_at_idx"),
            models.Index(fields=["org_id", "cluster_id", "assembly_id"], name="ingress_staging_assembly_idx"),
        ]
        constraints = [
            # One in-flight copy per report. Processed rows are excluded so a
            # retry after the worker failed can always stage a new copy; they
            # are matched by lookup instead until retention removes them.
            models.UniqueConstraint(
                fields=["org_id", "cluster_id", "assembly_id"],
                condition=models.Q(state__in=(IngressStagingState.PENDING, IngressStagingState.PROCESSING)),
                name="ingress_staging_assembly_uniq",
            ),
        ]

    request_id = models.CharField(max_length=255, unique=True)
    payload = models.JSONField(null=True)
    claim_token = models.UUIDField(null=True)
    enqueued_at = models.DateTimeField(null=True)
    reconciled_at = models.DateTimeField(null=True)
    s3_key = models.TextField(null=True)
    org_id = models.CharField(max_length=36, null=True)
    cluster_id = models.TextField(null=True)
    assembly_id = models.TextField(null=True)
    account = models.CharField(max_length=150, null=True)
    state = models.CharField(
        max_length=16,
        null=True,
        choices=IngressStagingState.choices,
        default=IngressStagingState.PENDING,
    )
    attempts = models.IntegerField(null=True, default=0)
    last_error = models.TextField(null=True)
    stored_at = models.DateTimeField(null=True)
    claimed_at = models.DateTimeField(null=True)
    not_before = models.DateTimeField(null=True)
