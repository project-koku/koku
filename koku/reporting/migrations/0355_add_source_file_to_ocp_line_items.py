# Generated manually for on-prem same-part CSV replace (COST-8641 follow-up)
from django.db import migrations
from django.db import models

# Short stable names for (source, usage_start, source_file) delete hot path.
SOURCE_FILE_INDEXES = (
    ("openshift_pod_usage_line_items", "ocp_pod_src_us_sf_idx"),
    ("openshift_pod_usage_line_items_daily", "ocp_pod_d_src_us_sf_idx"),
    ("openshift_storage_usage_line_items", "ocp_stor_src_us_sf_idx"),
    ("openshift_storage_usage_line_items_daily", "ocp_stor_d_src_us_sf_idx"),
    ("openshift_node_labels_line_items", "ocp_node_src_us_sf_idx"),
    ("openshift_node_labels_line_items_daily", "ocp_node_d_src_us_sf_idx"),
    ("openshift_namespace_labels_line_items", "ocp_ns_src_us_sf_idx"),
    ("openshift_namespace_labels_line_items_daily", "ocp_ns_d_src_us_sf_idx"),
    ("openshift_vm_usage_line_items", "ocp_vm_src_us_sf_idx"),
    ("openshift_vm_usage_line_items_daily", "ocp_vm_d_src_us_sf_idx"),
    ("openshift_gpu_usage_line_items", "ocp_gpu_src_us_sf_idx"),
    ("openshift_gpu_usage_line_items_daily", "ocp_gpu_d_src_us_sf_idx"),
)

# Django model_name = Meta.model_name (lowercase class name).
# OCPGPUUsageLineItem -> ocpgpuusagelineitem (note the extra "u" from Usage).
MODEL_TABLES = (
    ("ocppodusagelineitem", "openshift_pod_usage_line_items"),
    ("ocppodusagelineitemdaily", "openshift_pod_usage_line_items_daily"),
    ("ocpstorageusagelineitem", "openshift_storage_usage_line_items"),
    ("ocpstorageusagelineitemdaily", "openshift_storage_usage_line_items_daily"),
    ("ocpnodelabelslineitem", "openshift_node_labels_line_items"),
    ("ocpnodelabelslineitemdaily", "openshift_node_labels_line_items_daily"),
    ("ocpnamespacelabelslineitem", "openshift_namespace_labels_line_items"),
    ("ocpnamespacelabelslineitemdaily", "openshift_namespace_labels_line_items_daily"),
    ("ocpvmusagelineitem", "openshift_vm_usage_line_items"),
    ("ocpvmusagelineitemdaily", "openshift_vm_usage_line_items_daily"),
    ("ocpgpuusagelineitem", "openshift_gpu_usage_line_items"),
    ("ocpgpuusagelineitemdaily", "openshift_gpu_usage_line_items_daily"),
)


def add_source_file_columns(apps, schema_editor):
    """Add nullable source_file columns; idempotent for a partial prior run."""
    with schema_editor.connection.cursor() as cursor:
        for _, table_name in MODEL_TABLES:
            cursor.execute(
                f'ALTER TABLE IF EXISTS "{table_name}" '
                "ADD COLUMN IF NOT EXISTS source_file varchar(256) NULL;"
            )


def drop_source_file_columns(apps, schema_editor):
    """Drop source_file columns."""
    with schema_editor.connection.cursor() as cursor:
        for _, table_name in MODEL_TABLES:
            cursor.execute(
                f'ALTER TABLE IF EXISTS "{table_name}" DROP COLUMN IF EXISTS source_file;'
            )


def create_source_file_indexes(apps, schema_editor):
    """Create (source, usage_start, source_file) indexes.

    Do not use CONCURRENTLY: django-tenants create_schema() runs migrations
    inside a transaction, and CONCURRENTLY is rejected there.
    """
    with schema_editor.connection.cursor() as cursor:
        for table_name, index_name in SOURCE_FILE_INDEXES:
            cursor.execute(
                """
                SELECT 1
                  FROM information_schema.tables
                 WHERE table_schema = current_schema()
                   AND table_name = %s
                """,
                [table_name],
            )
            if not cursor.fetchone():
                continue
            cursor.execute(
                f"CREATE INDEX IF NOT EXISTS {index_name} "
                f"ON {table_name} (source, usage_start, source_file);"
            )


def drop_source_file_indexes(apps, schema_editor):
    """Drop source_file indexes."""
    with schema_editor.connection.cursor() as cursor:
        for _, index_name in SOURCE_FILE_INDEXES:
            cursor.execute(f"DROP INDEX IF EXISTS {index_name};")


class Migration(migrations.Migration):

    dependencies = [
        ("reporting", "0354_rtu_capacity_columns_and_distribution_indexes"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddField(
                    model_name=model_name,
                    name="source_file",
                    field=models.CharField(max_length=256, null=True),
                )
                for model_name, _ in MODEL_TABLES
            ],
            database_operations=[
                migrations.RunPython(add_source_file_columns, drop_source_file_columns),
            ],
        ),
        migrations.RunPython(create_source_file_indexes, drop_source_file_indexes),
    ]
