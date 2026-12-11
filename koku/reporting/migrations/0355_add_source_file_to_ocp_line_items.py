# Generated manually for on-prem same-part CSV replace (COST-8641 follow-up)
from django.db import migrations
from django.db import models

# Concrete children of abstract OCPLineItemBase (raw + daily).
SOURCE_FILE_MODELS = (
    ("ocppodusagelineitem", "ocp_pod_src_us_sf_idx"),
    ("ocppodusagelineitemdaily", "ocp_pod_d_src_us_sf_idx"),
    ("ocpstorageusagelineitem", "ocp_stor_src_us_sf_idx"),
    ("ocpstorageusagelineitemdaily", "ocp_stor_d_src_us_sf_idx"),
    ("ocpnodelabelslineitem", "ocp_node_src_us_sf_idx"),
    ("ocpnodelabelslineitemdaily", "ocp_node_d_src_us_sf_idx"),
    ("ocpnamespacelabelslineitem", "ocp_ns_src_us_sf_idx"),
    ("ocpnamespacelabelslineitemdaily", "ocp_ns_d_src_us_sf_idx"),
    ("ocpvmusagelineitem", "ocp_vm_src_us_sf_idx"),
    ("ocpvmusagelineitemdaily", "ocp_vm_d_src_us_sf_idx"),
    ("ocpgpuusagelineitem", "ocp_gpu_src_us_sf_idx"),
    ("ocpgpuusagelineitemdaily", "ocp_gpu_d_src_us_sf_idx"),
)


class Migration(migrations.Migration):

    dependencies = [
        ("reporting", "0354_rtu_capacity_columns_and_distribution_indexes"),
    ]

    operations = [
        *(
            migrations.AddField(
                model_name=model_name,
                name="source_file",
                field=models.CharField(max_length=256, null=True),
            )
            for model_name, _ in SOURCE_FILE_MODELS
        ),
        *(
            migrations.AddIndex(
                model_name=model_name,
                index=models.Index(
                    fields=["source", "usage_start", "source_file"],
                    name=index_name,
                ),
            )
            for model_name, index_name in SOURCE_FILE_MODELS
        ),
    ]
