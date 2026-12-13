# Metering on the cost breakdown (COST-7529, docs/architecture/cost-breakdown/metering.md).
#
# The breakdown leaf's rate, when all its rows share one. Nullable with no default, so the previous
# release's inserts keep working; reporting_ocp_cost_breakdown_p is partitioned and the column
# propagates to its partitions. The table is empty in production while the RTU flag is off.
# On the branch this follows 0358; fold the two into one migration when the metering migration PR
# is cut.
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):

    dependencies = [
        ("reporting", "0358_rtu_metering_columns"),
    ]

    operations = [
        migrations.AddField(
            model_name="ocpcostuibreakdownp",
            name="rate_value",
            field=models.DecimalField(decimal_places=15, max_digits=33, null=True),
        ),
    ]
