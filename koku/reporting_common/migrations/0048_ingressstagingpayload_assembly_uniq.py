"""One in-flight staging row per (org, cluster, assembly).

Deduplicate pre-existing in-flight rows before adding the constraint; keep the
row that owns an S3 object, else the newest. Losers are marked failed instead
of deleted: failed rows fall outside the constraint, a live worker holding a
claim on a loser follows the lost-claim path instead of resurrecting it as
pending (which would violate the constraint), and the rows survive for audit
and rollback. Their S3 objects are left unreferenced, like any other partially
completed staging write.
"""
from django.db import migrations
from django.db import models


def dedupe_inflight_assemblies(apps, schema_editor):
    IngressStagingPayload = apps.get_model("reporting_common", "IngressStagingPayload")
    inflight = IngressStagingPayload.objects.filter(state__in=("pending", "processing")).exclude(assembly_id=None)
    keys = set(inflight.values_list("org_id", "cluster_id", "assembly_id").distinct())
    for org_id, cluster_id, assembly_id in keys:
        rows = list(inflight.filter(org_id=org_id, cluster_id=cluster_id, assembly_id=assembly_id).order_by("id"))
        # Keep the row that owns an S3 object, else the newest; the rest are
        # superseded. Clear the claim token so a worker still holding a loser
        # cannot write its state back and re-violate the constraint.
        rows.sort(key=lambda row: (row.s3_key is None, -(row.stored_at.timestamp() if row.stored_at else 0)))
        IngressStagingPayload.objects.filter(id__in=[row.id for row in rows[1:]]).update(
            state="failed",
            last_error="Assembly superseded by another in-flight copy during dedupe",
            claim_token=None,
        )


class Migration(migrations.Migration):

    dependencies = [
        ("reporting_common", "0047_ingressstagingpayload"),
    ]

    operations = [
        migrations.RunPython(code=dedupe_inflight_assemblies, reverse_code=migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="ingressstagingpayload",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("state__in", ("pending", "processing")),
                ),
                fields=["org_id", "cluster_id", "assembly_id"],
                name="ingress_staging_assembly_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="ingressstagingpayload",
            index=models.Index(fields=["org_id", "cluster_id", "assembly_id"], name="ingress_staging_assembly_idx"),
        ),
    ]
