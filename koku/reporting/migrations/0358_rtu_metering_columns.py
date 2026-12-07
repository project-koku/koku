# Metering on rates_to_usage (COST-7529, docs/architecture/cost-breakdown/metering.md).
#
# All columns are nullable with no default, so the previous release's inserts keep working.
# rates_to_usage and reporting_ocp_cost_breakdown_p are partitioned; the columns propagate
# to their partitions. Both tables are empty in production while the RTU flag is off.
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):

    dependencies = [
        ("reporting", "0357_widen_cost_breakdown_path_fields"),
    ]

    operations = [
        migrations.AddField(
            model_name="ratestousage",
            name="metric",
            field=models.TextField(null=True),
        ),
        migrations.AddField(
            model_name="ratestousage",
            name="metered_quantity",
            field=models.DecimalField(decimal_places=15, max_digits=33, null=True),
        ),
        migrations.AddField(
            model_name="ratestousage",
            name="rate_value",
            field=models.DecimalField(decimal_places=15, max_digits=33, null=True),
        ),
        migrations.AddField(
            model_name="ocpcostuibreakdownp",
            name="metric",
            field=models.TextField(null=True),
        ),
        migrations.AddField(
            model_name="ocpcostuibreakdownp",
            name="metered_quantity",
            field=models.DecimalField(decimal_places=15, max_digits=33, null=True),
        ),
    ]
