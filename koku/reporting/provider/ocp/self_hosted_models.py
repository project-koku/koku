#
# Copyright 2025 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Django models for OCP line item tables (on-prem PostgreSQL storage)."""
from uuid import uuid4

from django.db import models


class OCPLineItemBase(models.Model):
    """Abstract base class for OCP line item tables.

    These models replace the raw SQL table creation for on-prem PostgreSQL storage.
    They provide:
    - Django migration support for schema evolution
    - Single-column date partitioning (usage_start) for efficient data management
    - Integration with existing PartitionedTable infrastructure
    """

    class Meta:
        abstract = True

    class PartitionInfo:
        partition_type = "RANGE"
        partition_cols = ["usage_start"]

    # UUID primary key for compatibility with SQLAlchemy to_sql and partitioned tables
    id = models.UUIDField(primary_key=True, default=uuid4)

    # Common columns across all OCP report types
    report_period_start = models.DateTimeField(null=True)
    report_period_end = models.DateTimeField(null=True)
    interval_start = models.DateTimeField(null=True, db_index=True)
    interval_end = models.DateTimeField(null=True)

    # Partition column - DateField for proper range partitioning (matches existing infrastructure)
    usage_start = models.DateField(null=True, db_index=True)

    # Partition-related columns (indexed, not partitioned in PostgreSQL)
    # source is stored as varchar to match Trino/parquet storage and existing SQL joins
    source = models.CharField(max_length=64, null=True, db_index=True)
    year = models.CharField(max_length=4, null=True)
    month = models.CharField(max_length=2, null=True)

    # Manifest tracking
    manifestid = models.CharField(max_length=256, null=True)
    reportnumhours = models.IntegerField(null=True)
    # CSV stem for on-prem same-part replace (size-split siblings differ by counter)
    source_file = models.CharField(max_length=256, null=True)


class OCPPodUsageLineItem(OCPLineItemBase):
    """Model for openshift_pod_usage_line_items table."""

    class Meta:
        db_table = "openshift_pod_usage_line_items"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_pod_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_pod_src_us_sf_idx"),
        ]

    # Pod identification
    pod = models.CharField(max_length=253, null=True)
    namespace = models.CharField(max_length=253, null=True)
    node = models.CharField(max_length=253, null=True)
    resource_id = models.CharField(max_length=256, null=True)
    pod_labels = models.TextField(null=True)
    node_role = models.CharField(max_length=64, null=True)

    # CPU metrics
    pod_usage_cpu_core_seconds = models.FloatField(null=True)
    pod_request_cpu_core_seconds = models.FloatField(null=True)
    pod_effective_usage_cpu_core_seconds = models.FloatField(null=True)
    pod_limit_cpu_core_seconds = models.FloatField(null=True)

    # Memory metrics
    pod_usage_memory_byte_seconds = models.FloatField(null=True)
    pod_request_memory_byte_seconds = models.FloatField(null=True)
    pod_effective_usage_memory_byte_seconds = models.FloatField(null=True)
    pod_limit_memory_byte_seconds = models.FloatField(null=True)

    # Node capacity
    node_capacity_cpu_cores = models.FloatField(null=True)
    node_capacity_cpu_core_seconds = models.FloatField(null=True)
    node_capacity_memory_bytes = models.FloatField(null=True)
    node_capacity_memory_byte_seconds = models.FloatField(null=True)


class OCPPodUsageLineItemDaily(OCPLineItemBase):
    """Model for openshift_pod_usage_line_items_daily table (aggregated daily data)."""

    class Meta:
        db_table = "openshift_pod_usage_line_items_daily"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_pod_daily_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_pod_d_src_us_sf_idx"),
        ]

    # Pod identification
    pod = models.CharField(max_length=253, null=True)
    namespace = models.CharField(max_length=253, null=True)
    node = models.CharField(max_length=253, null=True)
    resource_id = models.CharField(max_length=256, null=True)
    pod_labels = models.TextField(null=True)
    node_role = models.CharField(max_length=64, null=True)

    # CPU metrics
    pod_usage_cpu_core_seconds = models.FloatField(null=True)
    pod_request_cpu_core_seconds = models.FloatField(null=True)
    pod_effective_usage_cpu_core_seconds = models.FloatField(null=True)
    pod_limit_cpu_core_seconds = models.FloatField(null=True)

    # Memory metrics
    pod_usage_memory_byte_seconds = models.FloatField(null=True)
    pod_request_memory_byte_seconds = models.FloatField(null=True)
    pod_effective_usage_memory_byte_seconds = models.FloatField(null=True)
    pod_limit_memory_byte_seconds = models.FloatField(null=True)

    # Node capacity
    node_capacity_cpu_cores = models.FloatField(null=True)
    node_capacity_cpu_core_seconds = models.FloatField(null=True)
    node_capacity_memory_bytes = models.FloatField(null=True)
    node_capacity_memory_byte_seconds = models.FloatField(null=True)


class OCPStorageUsageLineItem(OCPLineItemBase):
    """Model for openshift_storage_usage_line_items table."""

    class Meta:
        db_table = "openshift_storage_usage_line_items"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_storage_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_stor_src_us_sf_idx"),
        ]

    # Storage identification
    namespace = models.CharField(max_length=253, null=True)
    pod = models.CharField(max_length=253, null=True)
    node = models.CharField(max_length=253, null=True)
    persistentvolumeclaim = models.CharField(max_length=253, null=True)
    persistentvolume = models.CharField(max_length=253, null=True)
    storageclass = models.CharField(max_length=253, null=True)
    csi_driver = models.CharField(max_length=256, null=True)
    csi_volume_handle = models.CharField(max_length=256, null=True)

    # Storage metrics
    persistentvolumeclaim_capacity_bytes = models.FloatField(null=True)
    persistentvolumeclaim_capacity_byte_seconds = models.FloatField(null=True)
    volume_request_storage_byte_seconds = models.FloatField(null=True)
    persistentvolumeclaim_usage_byte_seconds = models.FloatField(null=True)

    # Labels
    persistentvolume_labels = models.TextField(null=True)
    persistentvolumeclaim_labels = models.TextField(null=True)


class OCPStorageUsageLineItemDaily(OCPLineItemBase):
    """Model for openshift_storage_usage_line_items_daily table."""

    class Meta:
        db_table = "openshift_storage_usage_line_items_daily"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_stor_daily_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_stor_d_src_us_sf_idx"),
        ]

    # Storage identification
    namespace = models.CharField(max_length=253, null=True)
    pod = models.CharField(max_length=253, null=True)
    node = models.CharField(max_length=253, null=True)
    persistentvolumeclaim = models.CharField(max_length=253, null=True)
    persistentvolume = models.CharField(max_length=253, null=True)
    storageclass = models.CharField(max_length=253, null=True)
    csi_driver = models.CharField(max_length=256, null=True)
    csi_volume_handle = models.CharField(max_length=256, null=True)

    # Storage metrics
    persistentvolumeclaim_capacity_bytes = models.FloatField(null=True)
    persistentvolumeclaim_capacity_byte_seconds = models.FloatField(null=True)
    volume_request_storage_byte_seconds = models.FloatField(null=True)
    persistentvolumeclaim_usage_byte_seconds = models.FloatField(null=True)

    # Labels
    persistentvolume_labels = models.TextField(null=True)
    persistentvolumeclaim_labels = models.TextField(null=True)


class OCPNodeLabelsLineItem(OCPLineItemBase):
    """Model for openshift_node_labels_line_items table."""

    class Meta:
        db_table = "openshift_node_labels_line_items"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_node_lbl_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_node_src_us_sf_idx"),
        ]

    node = models.CharField(max_length=253, null=True)
    node_labels = models.TextField(null=True)


class OCPNodeLabelsLineItemDaily(OCPLineItemBase):
    """Model for openshift_node_labels_line_items_daily table."""

    class Meta:
        db_table = "openshift_node_labels_line_items_daily"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_node_lbl_dy_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_node_d_src_us_sf_idx"),
        ]

    node = models.CharField(max_length=253, null=True)
    node_labels = models.TextField(null=True)


class OCPNamespaceLabelsLineItem(OCPLineItemBase):
    """Model for openshift_namespace_labels_line_items table."""

    class Meta:
        db_table = "openshift_namespace_labels_line_items"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_ns_lbl_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_ns_src_us_sf_idx"),
        ]

    namespace = models.CharField(max_length=253, null=True)
    namespace_labels = models.TextField(null=True)


class OCPNamespaceLabelsLineItemDaily(OCPLineItemBase):
    """Model for openshift_namespace_labels_line_items_daily table."""

    class Meta:
        db_table = "openshift_namespace_labels_line_items_daily"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_ns_lbl_dy_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_ns_d_src_us_sf_idx"),
        ]

    namespace = models.CharField(max_length=253, null=True)
    namespace_labels = models.TextField(null=True)


class OCPVMUsageLineItem(OCPLineItemBase):
    """Model for openshift_vm_usage_line_items table."""

    class Meta:
        db_table = "openshift_vm_usage_line_items"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_vm_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_vm_src_us_sf_idx"),
        ]

    # VM identification
    node = models.CharField(max_length=253, null=True)
    namespace = models.CharField(max_length=253, null=True)
    vm_name = models.CharField(max_length=253, null=True)
    resource_id = models.CharField(max_length=256, null=True)
    vm_instance_type = models.CharField(max_length=256, null=True)
    vm_os = models.CharField(max_length=256, null=True)
    vm_guest_os_arch = models.CharField(max_length=64, null=True)
    vm_guest_os_name = models.CharField(max_length=256, null=True)
    vm_guest_os_version = models.CharField(max_length=256, null=True)
    vm_labels = models.TextField(null=True)

    # VM CPU metrics
    vm_uptime_total_seconds = models.FloatField(null=True)
    vm_cpu_limit_cores = models.FloatField(null=True)
    vm_cpu_limit_core_seconds = models.FloatField(null=True)
    vm_cpu_request_cores = models.FloatField(null=True)
    vm_cpu_request_core_seconds = models.FloatField(null=True)
    vm_cpu_request_sockets = models.FloatField(null=True)
    vm_cpu_request_socket_seconds = models.FloatField(null=True)
    vm_cpu_request_threads = models.FloatField(null=True)
    vm_cpu_request_thread_seconds = models.FloatField(null=True)
    vm_cpu_usage_total_seconds = models.FloatField(null=True)

    # VM memory metrics
    vm_memory_limit_bytes = models.FloatField(null=True)
    vm_memory_limit_byte_seconds = models.FloatField(null=True)
    vm_memory_request_bytes = models.FloatField(null=True)
    vm_memory_request_byte_seconds = models.FloatField(null=True)
    vm_memory_usage_byte_seconds = models.FloatField(null=True)

    # VM disk metrics
    vm_device = models.CharField(max_length=256, null=True)
    vm_volume_mode = models.CharField(max_length=64, null=True)
    vm_persistentvolumeclaim_name = models.CharField(max_length=253, null=True)
    vm_disk_allocated_size_byte_seconds = models.FloatField(null=True)


class OCPVMUsageLineItemDaily(OCPLineItemBase):
    """Model for openshift_vm_usage_line_items_daily table."""

    class Meta:
        db_table = "openshift_vm_usage_line_items_daily"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_vm_daily_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_vm_d_src_us_sf_idx"),
        ]

    # VM identification
    node = models.CharField(max_length=253, null=True)
    namespace = models.CharField(max_length=253, null=True)
    vm_name = models.CharField(max_length=253, null=True)
    resource_id = models.CharField(max_length=256, null=True)
    vm_instance_type = models.CharField(max_length=256, null=True)
    vm_os = models.CharField(max_length=256, null=True)
    vm_guest_os_arch = models.CharField(max_length=64, null=True)
    vm_guest_os_name = models.CharField(max_length=256, null=True)
    vm_guest_os_version = models.CharField(max_length=256, null=True)
    vm_labels = models.TextField(null=True)

    # VM CPU metrics
    vm_uptime_total_seconds = models.FloatField(null=True)
    vm_cpu_limit_cores = models.FloatField(null=True)
    vm_cpu_limit_core_seconds = models.FloatField(null=True)
    vm_cpu_request_cores = models.FloatField(null=True)
    vm_cpu_request_core_seconds = models.FloatField(null=True)
    vm_cpu_request_sockets = models.FloatField(null=True)
    vm_cpu_request_socket_seconds = models.FloatField(null=True)
    vm_cpu_request_threads = models.FloatField(null=True)
    vm_cpu_request_thread_seconds = models.FloatField(null=True)
    vm_cpu_usage_total_seconds = models.FloatField(null=True)

    # VM memory metrics
    vm_memory_limit_bytes = models.FloatField(null=True)
    vm_memory_limit_byte_seconds = models.FloatField(null=True)
    vm_memory_request_bytes = models.FloatField(null=True)
    vm_memory_request_byte_seconds = models.FloatField(null=True)
    vm_memory_usage_byte_seconds = models.FloatField(null=True)

    # VM disk metrics
    vm_device = models.CharField(max_length=256, null=True)
    vm_volume_mode = models.CharField(max_length=64, null=True)
    vm_persistentvolumeclaim_name = models.CharField(max_length=253, null=True)
    vm_disk_allocated_size_byte_seconds = models.FloatField(null=True)


class OCPGPUUsageLineItem(OCPLineItemBase):
    """Model for openshift_gpu_usage_line_items table."""

    class Meta:
        db_table = "openshift_gpu_usage_line_items"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_gpu_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_gpu_src_us_sf_idx"),
        ]

    # GPU identification
    node = models.CharField(max_length=253, null=True)
    namespace = models.CharField(max_length=253, null=True)
    pod = models.CharField(max_length=253, null=True)
    gpu_uuid = models.CharField(max_length=256, null=True)
    gpu_model_name = models.CharField(max_length=256, null=True)
    gpu_vendor_name = models.CharField(max_length=256, null=True)

    # GPU metrics
    gpu_memory_capacity_mib = models.FloatField(null=True)
    gpu_pod_uptime = models.FloatField(null=True)

    # MIG (Multi-Instance GPU) fields
    mig_instance_id = models.CharField(max_length=256, null=True)
    mig_profile = models.CharField(max_length=64, null=True)
    mig_slice_count = models.IntegerField(null=True)
    mig_memory_capacity_mib = models.FloatField(null=True)
    mig_strategy = models.CharField(max_length=10, null=True)
    gpu_max_slices = models.IntegerField(null=True)


class OCPGPUUsageLineItemDaily(OCPLineItemBase):
    """Model for openshift_gpu_usage_line_items_daily table."""

    class Meta:
        db_table = "openshift_gpu_usage_line_items_daily"
        indexes = [
            models.Index(fields=["source", "year", "month"], name="ocp_gpu_daily_src_yr_mo_idx"),
            models.Index(fields=["source", "usage_start", "source_file"], name="ocp_gpu_d_src_us_sf_idx"),
        ]

    # GPU identification
    node = models.CharField(max_length=253, null=True)
    namespace = models.CharField(max_length=253, null=True)
    pod = models.CharField(max_length=253, null=True)
    gpu_uuid = models.CharField(max_length=256, null=True)
    gpu_model_name = models.CharField(max_length=256, null=True)
    gpu_vendor_name = models.CharField(max_length=256, null=True)

    # GPU metrics
    gpu_memory_capacity_mib = models.FloatField(null=True)
    gpu_pod_uptime = models.FloatField(null=True)

    # MIG (Multi-Instance GPU) fields
    mig_instance_id = models.CharField(max_length=256, null=True)
    mig_profile = models.CharField(max_length=64, null=True)
    mig_slice_count = models.IntegerField(null=True)
    mig_strategy = models.CharField(max_length=10, null=True)
    mig_memory_capacity_mib = models.FloatField(null=True)
    gpu_max_slices = models.IntegerField(null=True)


class OCPUsageLineItemDailySummaryStaging(models.Model):
    """Staging table for OCP daily summary aggregation (self-hosted/on-prem only).

    This table is used during summarization to aggregate line item data before
    inserting into the final reporting_ocpusagelineitem_daily_summary table.
    """

    class Meta:
        db_table = "reporting_ocpusagelineitem_daily_summary_staging"

    class PartitionInfo:
        partition_type = "RANGE"
        partition_cols = ["usage_start"]

    # uuid is a placeholder column - always NULL in staging, real UUID generated on copy to final table
    uuid = models.CharField(max_length=64, null=True)
    usage_start = models.DateField(null=True, db_index=True)

    # Report metadata
    report_period_id = models.IntegerField(null=True)
    cluster_id = models.CharField(max_length=256, null=True)
    cluster_alias = models.CharField(max_length=256, null=True)
    data_source = models.CharField(max_length=64, null=True)
    usage_end = models.DateField(null=True)
    namespace = models.CharField(max_length=253, null=True)
    node = models.CharField(max_length=253, null=True)
    resource_id = models.CharField(max_length=256, null=True)

    # Pod metrics
    pod_labels = models.TextField(null=True)
    pod_usage_cpu_core_hours = models.FloatField(null=True)
    pod_request_cpu_core_hours = models.FloatField(null=True)
    pod_effective_usage_cpu_core_hours = models.FloatField(null=True)
    pod_limit_cpu_core_hours = models.FloatField(null=True)
    pod_usage_memory_gigabyte_hours = models.FloatField(null=True)
    pod_request_memory_gigabyte_hours = models.FloatField(null=True)
    pod_effective_usage_memory_gigabyte_hours = models.FloatField(null=True)
    pod_limit_memory_gigabyte_hours = models.FloatField(null=True)

    # Node capacity
    node_capacity_cpu_cores = models.FloatField(null=True)
    node_capacity_cpu_core_hours = models.FloatField(null=True)
    node_capacity_memory_gigabytes = models.FloatField(null=True)
    node_capacity_memory_gigabyte_hours = models.FloatField(null=True)

    # Cluster capacity
    cluster_capacity_cpu_core_hours = models.FloatField(null=True)
    cluster_capacity_memory_gigabyte_hours = models.FloatField(null=True)

    # Storage metrics
    persistentvolumeclaim = models.CharField(max_length=253, null=True)
    persistentvolume = models.CharField(max_length=253, null=True)
    storageclass = models.CharField(max_length=256, null=True)
    volume_labels = models.TextField(null=True)
    persistentvolumeclaim_capacity_gigabyte = models.FloatField(null=True)
    persistentvolumeclaim_capacity_gigabyte_months = models.FloatField(null=True)
    volume_request_storage_gigabyte_months = models.FloatField(null=True)
    persistentvolumeclaim_usage_gigabyte_months = models.FloatField(null=True)

    # Source tracking
    source_uuid = models.CharField(max_length=64, null=True)
    source = models.CharField(max_length=64, null=True, db_index=True)
    infrastructure_usage_cost = models.TextField(null=True)
    csi_volume_handle = models.CharField(max_length=256, null=True)
    cost_category_id = models.IntegerField(null=True)

    # Partition columns (for compatibility with existing SQL)
    year = models.CharField(max_length=4, null=True)
    month = models.CharField(max_length=2, null=True)
    day = models.CharField(max_length=2, null=True)


# Mapping from report type to Django model (for self-hosted/on-prem PostgreSQL)
SELF_HOSTED_MODEL_MAP = {
    "pod_usage": OCPPodUsageLineItem,
    "storage_usage": OCPStorageUsageLineItem,
    "node_labels": OCPNodeLabelsLineItem,
    "namespace_labels": OCPNamespaceLabelsLineItem,
    "vm_usage": OCPVMUsageLineItem,
    "gpu_usage": OCPGPUUsageLineItem,
}

SELF_HOSTED_DAILY_MODEL_MAP = {
    "pod_usage": OCPPodUsageLineItemDaily,
    "storage_usage": OCPStorageUsageLineItemDaily,
    "node_labels": OCPNodeLabelsLineItemDaily,
    "namespace_labels": OCPNamespaceLabelsLineItemDaily,
    "vm_usage": OCPVMUsageLineItemDaily,
    "gpu_usage": OCPGPUUsageLineItemDaily,
}


def get_self_hosted_models():
    """Get all self-hosted models (raw, daily, and staging).

    Returns a list of all Django models used for self-hosted/on-prem data storage.
    Used for cleanup operations like source deletion and expired data removal.
    """
    models = list(SELF_HOSTED_MODEL_MAP.values())
    models.extend(SELF_HOSTED_DAILY_MODEL_MAP.values())
    models.append(OCPUsageLineItemDailySummaryStaging)
    return models


def get_self_hosted_table_names():
    """Get table names for all self-hosted models.

    Returns a list of database table names for partition cleanup operations.
    """
    return [model._meta.db_table for model in get_self_hosted_models()]
