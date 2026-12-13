#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""OCP Report Serializers."""
from django.utils.translation import gettext
from rest_framework import serializers

from api.models import Provider
from api.report.constants import AND_TAG_PREFIX
from api.report.constants import EXACT_TAG_PREFIX
from api.report.constants import OR_TAG_PREFIX
from api.report.constants import RESOLUTION_MONTHLY
from api.report.constants import TAG_PREFIX
from api.report.constants import TIME_SCOPE_UNITS_MONTHLY
from api.report.constants import TIME_SCOPE_VALUES_MONTHLY
from api.report.serializers import ExcludeSerializer as BaseExcludeSerializer
from api.report.serializers import FilterSerializer as BaseFilterSerializer
from api.report.serializers import GroupSerializer
from api.report.serializers import OrderSerializer
from api.report.serializers import ReportQueryParamSerializer
from api.report.serializers import StringOrListField

DISTRIBUTED_COST_INTERNAL = {"distributed_cost": "cost_total_distributed"}


def _strip_tag_keys_from_param_dict(value):
    """Remove tag-related keys from a filter/exclude/group_by dict (GPU/MIG profiles APIs)."""
    if not value or not isinstance(value, dict):
        return value
    tag_prefixes = (TAG_PREFIX, AND_TAG_PREFIX, OR_TAG_PREFIX, EXACT_TAG_PREFIX)
    return {k: v for k, v in value.items() if not any(k.startswith(p) for p in tag_prefixes)}


def order_by_field_requires_group_by(data, order_name, group_by_keys):
    error = {}
    if order_name in data.get("order_by", {}):
        # Ensure group_by_keys is a list of keys to check
        if not isinstance(group_by_keys, list):
            group_by_keys = [group_by_keys]

        # Check if none of the required group_by keys are present
        if not any(key in data.get("group_by", {}) for key in group_by_keys):
            error["order_by"] = gettext(
                f"Cannot order by field {order_name} without grouping by one of {', '.join(group_by_keys)}."
            )
            raise serializers.ValidationError(error)


class OCPGroupBySerializer(GroupSerializer):
    """Serializer for handling query parameter group_by."""

    _opfields = ("project", "cluster", "node", "persistentvolumeclaim", "storageclass")

    cluster = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    persistentvolumeclaim = StringOrListField(child=serializers.CharField(), required=False)
    storageclass = StringOrListField(child=serializers.CharField(), required=False)


class OCPOrderBySerializer(OrderSerializer):
    """Serializer for handling query parameter order_by."""

    _opfields = ("project", "cluster", "node", "date", "distributed_cost")
    _op_mapping = DISTRIBUTED_COST_INTERNAL

    cluster = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    project = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    node = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    date = serializers.DateField(required=False)
    cost_total_distributed = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    persistentvolumeclaim = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    storage_class = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)


class InventoryOrderBySerializer(OCPOrderBySerializer):
    """Order By Serializer for CPU and Memory endpoints."""

    _opfields = ("project", "cluster", "node", "usage", "request", "limit")

    usage = serializers.ChoiceField(choices=OCPOrderBySerializer.ORDER_CHOICES, required=False)
    request = serializers.ChoiceField(choices=OCPOrderBySerializer.ORDER_CHOICES, required=False)
    limit = serializers.ChoiceField(choices=OCPOrderBySerializer.ORDER_CHOICES, required=False)
    usage_efficiency = serializers.ChoiceField(choices=OCPOrderBySerializer.ORDER_CHOICES, required=False)
    wasted_cost = serializers.ChoiceField(choices=OCPOrderBySerializer.ORDER_CHOICES, required=False)


class OCPFilterSerializer(BaseFilterSerializer):
    """Serializer for handling query parameter filter."""

    INFRASTRUCTURE_CHOICES = (("aws", "aws"), ("azure", "azure"), ("gcp", "gcp"))

    _opfields = ("project", "cluster", "node", "infrastructures", "category", "persistentvolumeclaim", "storageclass")

    project = StringOrListField(child=serializers.CharField(), required=False)
    cluster = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    infrastructures = serializers.ChoiceField(choices=INFRASTRUCTURE_CHOICES, required=False)
    category = StringOrListField(child=serializers.CharField(), required=False)
    persistentvolumeclaim = StringOrListField(child=serializers.CharField(), required=False)
    storageclass = StringOrListField(child=serializers.CharField(), required=False)

    def validate(self, data):
        """Validate incoming data.

        Args:
            data    (Dict): data to be validated
        Returns:
            (Dict): Validated data
        Raises:
            (ValidationError): if filter inputs are invalid

        """
        super().validate(data)

        if data.get("infrastructures"):
            infra_value = data["infrastructures"]
            data["infrastructures"] = [Provider.PROVIDER_CASE_MAPPING.get(infra_value.lower())]

        return data


class OCPExcludeSerializer(BaseExcludeSerializer):
    """Serializer for handling query parameter exclude."""

    INFRASTRUCTURE_CHOICES = (("aws", "aws"), ("azure", "azure"))

    _opfields = ("project", "cluster", "node", "infrastructures", "category", "persistentvolumeclaim")

    project = StringOrListField(child=serializers.CharField(), required=False)
    cluster = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    infrastructures = serializers.ChoiceField(choices=INFRASTRUCTURE_CHOICES, required=False)
    category = StringOrListField(child=serializers.CharField(), required=False)
    persistentvolumeclaim = StringOrListField(child=serializers.CharField(), required=False)

    def validate(self, data):
        """Validate incoming data.

        Args:
            data    (Dict): data to be validated
        Returns:
            (Dict): Validated data
        Raises:
            (ValidationError): if filter inputs are invalid

        """
        super().validate(data)

        if data.get("infrastructures"):
            infra_value = data["infrastructures"]
            data["infrastructures"] = [Provider.PROVIDER_CASE_MAPPING.get(infra_value.lower())]

        return data


class OCPQueryParamSerializer(ReportQueryParamSerializer):
    """Serializer for handling query parameters."""

    GROUP_BY_SERIALIZER = OCPGroupBySerializer
    ORDER_BY_SERIALIZER = OCPOrderBySerializer
    FILTER_SERIALIZER = OCPFilterSerializer
    EXCLUDE_SERIALIZER = OCPExcludeSerializer

    def to_internal_value(self, data):
        """Send to internal value."""
        if delta_value := data.get("delta"):
            if isinstance(delta_value, str):
                if internal_value := DISTRIBUTED_COST_INTERNAL.get(delta_value):
                    data["delta"] = internal_value
                if delta_value == "cost":
                    data["delta"] = "cost_total"
        return super().to_internal_value(data)

    def validate(self, data):
        """Validate incoming data.

        Args:
            data    (Dict): data to be validated
        Returns:
            (Dict): Validated data
        Raises:
            (ValidationError): if field inputs are invalid

        """
        if not isinstance(self, OCPVirtualMachinesQueryParamSerializer):
            # Don't require group by for virtualization endpoint
            order_by_field_requires_group_by(data, DISTRIBUTED_COST_INTERNAL["distributed_cost"], "project")

        super().validate(data)
        error = {}
        if "delta" in data.get("order_by", {}) and "delta" not in data:
            error["order_by"] = gettext("Cannot order by delta without a delta param")
            raise serializers.ValidationError(error)

        order_by_field_requires_group_by(data, "storage_class", ["persistentvolumeclaim", "storageclass"])
        order_by_field_requires_group_by(data, "persistentvolumeclaim", "persistentvolumeclaim")
        if data.get("delta") == DISTRIBUTED_COST_INTERNAL["distributed_cost"] and "project" not in data.get(
            "group_by", {}
        ):
            error["delta"] = gettext("Cannot use distributed_cost delta without grouping by project.")
            raise serializers.ValidationError(error)
        return data

    def validate_delta(self, value):
        """Validate incoming delta value based on path."""
        valid_deltas = ["usage"]
        request = self.context.get("request")
        if request and "costs" in request.path:
            valid_deltas = ["cost_total", DISTRIBUTED_COST_INTERNAL["distributed_cost"]]
        if value not in valid_deltas:
            error = {"delta": f'"{value}" is not a valid choice.'}
            raise serializers.ValidationError(error)
        return value


class OCPInventoryQueryParamSerializer(OCPQueryParamSerializer):
    """Serializer for handling inventory query parameters."""

    ORDER_BY_SERIALIZER = InventoryOrderBySerializer

    delta_choices = ("cost", "usage", "request", "cost_total", DISTRIBUTED_COST_INTERNAL["distributed_cost"])

    delta_fields = ("usage", "request", "limit", "capacity", DISTRIBUTED_COST_INTERNAL["distributed_cost"])

    delta = serializers.CharField(required=False)

    def validate_delta(self, value):
        """Validate delta is valid."""
        error = {}
        if "__" in value:
            values = value.split("__")
            if len(values) != 2:
                error[value] = gettext("Only two fields may be compared")
                raise serializers.ValidationError(error)
            for val in values:
                if val not in self.delta_fields:
                    error[value] = gettext("Unsupported parameter")
                    raise serializers.ValidationError(error)
        else:
            if value not in self.delta_choices:
                error[value] = gettext("Unsupported parameter")
                raise serializers.ValidationError(error)
        return value


class OCPCostQueryParamSerializer(OCPQueryParamSerializer):
    """Serializer for handling cost query parameters."""

    DELTA_CHOICES = (
        ("cost", "cost"),
        ("cost_total", "cost_total"),
        (DISTRIBUTED_COST_INTERNAL["distributed_cost"], DISTRIBUTED_COST_INTERNAL["distributed_cost"]),
    )

    delta = serializers.ChoiceField(choices=DELTA_CHOICES, required=False)


class OCPVirtualMachinesFilterSerializer(BaseFilterSerializer):
    """Serializer for handling OpenShift Virtual Machines specific query parameter filter."""

    RESOLUTION_CHOICES = (("monthly", "monthly"),)
    TIME_CHOICES = (("-1", "-1"), ("-2", "-2"), ("-3", "-3"))
    TIME_UNIT_CHOICES = (("month", "month"),)

    _opfields = ("project", "cluster", "node", "vm_name")

    project = StringOrListField(child=serializers.CharField(), required=False)
    cluster = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    vm_name = StringOrListField(child=serializers.CharField(), required=False)

    # override filtering with limit and offset params in the base `FilterSerializer` class.
    # Not valid for this endpoint.
    limit = None
    offset = None

    resolution = serializers.ChoiceField(
        choices=RESOLUTION_CHOICES,
        required=False,
        error_messages={"invalid_choice": f"valid choice is '{RESOLUTION_MONTHLY}'"},
    )
    time_scope_value = serializers.ChoiceField(
        choices=TIME_CHOICES,
        required=False,
        error_messages={"invalid_choice": f"valid choices are '{TIME_SCOPE_VALUES_MONTHLY}'"},
    )
    time_scope_units = serializers.ChoiceField(
        choices=TIME_UNIT_CHOICES,
        required=False,
        error_messages={"invalid_choice": f"valid choice is '{TIME_SCOPE_UNITS_MONTHLY}'"},
    )


class OCPVirtualMachinesExcludeSerializer(BaseExcludeSerializer):
    """Serializer for handling query parameter exclude."""

    _opfields = ("cluster", "node", "project")

    project = StringOrListField(child=serializers.CharField(), required=False)
    cluster = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    vm_name = StringOrListField(child=serializers.CharField(), required=False)


class OCPVirtualMachinesOrderBySerializer(OCPOrderBySerializer):
    """Serializer for handling VM specific query parameter order_by."""

    _opfields = ("cluster", "node", "project", "vm_name", "request_memory", "request_cpu", "distributed_cost")
    _op_mapping = DISTRIBUTED_COST_INTERNAL

    project = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    cluster = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    node = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    vm_name = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    request_cpu = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    request_memory = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    cost_total_distributed = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)


class OCPVirtualMachinesGroupBySerializer(GroupSerializer):
    """Serializer for handling VM query parameter group_by."""

    def validate(self, data):
        raise serializers.ValidationError("Group by queries are not allowed.")


class OCPVirtualMachinesQueryParamSerializer(OCPQueryParamSerializer):
    """Serializer for handling VM query parameters."""

    order_by_allowlist = (
        "cluster",
        "node",
        "project",
        "vm_name",
        "cost",
        "request_cpu",
        "request_memory",
        DISTRIBUTED_COST_INTERNAL["distributed_cost"],
    )

    DELTA_CHOICES = ()
    FILTER_SERIALIZER = OCPVirtualMachinesFilterSerializer
    ORDER_BY_SERIALIZER = OCPVirtualMachinesOrderBySerializer
    EXCLUDE_SERIALIZER = OCPVirtualMachinesExcludeSerializer
    GROUP_BY_SERIALIZER = OCPVirtualMachinesGroupBySerializer

    # override start_date and end_date params in the base `ParamSerializer` class.
    # Not valid for this endpoint.
    start_date = None
    end_date = None


class OCPGpuGroupBySerializer(GroupSerializer):
    """Serializer for handling GPU query parameter group_by."""

    _opfields = ("cluster", "node", "project", "gpu_vendor", "gpu_model", "gpu_mode", "mig_profile")

    cluster = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    gpu_vendor = StringOrListField(child=serializers.CharField(), required=False)
    gpu_model = StringOrListField(child=serializers.CharField(), required=False)
    gpu_name = StringOrListField(child=serializers.CharField(), required=False)
    gpu_mode = StringOrListField(child=serializers.CharField(), required=False)
    mig_profile = StringOrListField(child=serializers.CharField(), required=False)


class OCPGpuFilterSerializer(BaseFilterSerializer):
    """Serializer for handling GPU query parameter filter."""

    _opfields = ("cluster", "node", "project", "gpu_vendor", "gpu_model", "gpu_mode", "mig_profile", "category")

    cluster = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    gpu_vendor = StringOrListField(child=serializers.CharField(), required=False)
    gpu_model = StringOrListField(child=serializers.CharField(), required=False)
    gpu_mode = StringOrListField(child=serializers.CharField(), required=False)
    mig_profile = StringOrListField(child=serializers.CharField(), required=False)
    category = StringOrListField(child=serializers.CharField(), required=False)


class OCPGpuOrderBySerializer(OrderSerializer):
    """Serializer for handling GPU query parameter order_by."""

    _opfields = (
        "cluster",
        "node",
        "project",
        "gpu_vendor",
        "gpu_model",
        "gpu_mode",
        "mig_profile",
        "date",
        "cost",
        "cost_model_gpu_cost",
        "gpu_memory",
        "gpu_count",
    )
    _op_mapping = {
        "cost": "cost_total",
        "infrastructure": "infra_total",
        "supplementary": "sup_total",
        "cost_model_gpu_cost": "cost_total",
    }

    cluster = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    node = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    project = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    gpu_vendor = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    gpu_model = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    gpu_name = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    gpu_mode = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    mig_profile = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    date = serializers.DateField(required=False)
    cost_model_gpu_cost = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    gpu_memory = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    gpu_count = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    cost_total = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    infra_total = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    sup_total = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)


class OCPGpuExcludeSerializer(BaseExcludeSerializer):
    """Serializer for handling GPU query parameter exclude."""

    _opfields = ("cluster", "node", "project", "gpu_vendor", "gpu_model", "gpu_mode", "mig_profile")

    cluster = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    gpu_vendor = StringOrListField(child=serializers.CharField(), required=False)
    gpu_model = StringOrListField(child=serializers.CharField(), required=False)
    gpu_mode = StringOrListField(child=serializers.CharField(), required=False)
    mig_profile = StringOrListField(child=serializers.CharField(), required=False)


class OCPGpuQueryParamSerializer(OCPQueryParamSerializer):
    """Serializer for handling GPU query parameters."""

    order_by_allowlist = (
        "cost_total",
        "infra_total",
        "sup_total",
        "gpu_memory",
        "gpu_count",
        "gpu_vendor",
        "gpu_model",
        "gpu_mode",
        "node",
    )

    GROUP_BY_SERIALIZER = OCPGpuGroupBySerializer
    FILTER_SERIALIZER = OCPGpuFilterSerializer
    ORDER_BY_SERIALIZER = OCPGpuOrderBySerializer
    EXCLUDE_SERIALIZER = OCPGpuExcludeSerializer

    def __init__(self, *args, **kwargs):
        """Strip tag keys from filter/exclude/group_by so nested serializers are created with cleaned data."""
        if "data" in kwargs and kwargs["data"]:
            data = dict(kwargs["data"])
            for key in ("filter", "exclude", "group_by"):
                if key in data and data[key]:
                    data[key] = _strip_tag_keys_from_param_dict(data[key])
            kwargs = {**kwargs, "data": data}
        super().__init__(*args, **kwargs)


class OCPMigProfilesFilterSerializer(BaseFilterSerializer):
    """Serializer for handling MIG profiles filter parameters.

    Requires vendor, model, and node filters.
    """

    _opfields = ("cluster", "node", "project", "gpu_vendor", "gpu_model")

    cluster = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=True)
    project = StringOrListField(child=serializers.CharField(), required=False)
    gpu_vendor = StringOrListField(child=serializers.CharField(), required=True)
    gpu_model = StringOrListField(child=serializers.CharField(), required=True)


class OCPMigProfilesQueryParamSerializer(OCPQueryParamSerializer):
    """Serializer for handling MIG profiles query parameters."""

    FILTER_SERIALIZER = OCPMigProfilesFilterSerializer

    def __init__(self, *args, **kwargs):
        """Strip tag keys from filter/exclude/group_by (same as GPU endpoint; MIG summary has no tag columns)."""
        if "data" in kwargs and kwargs["data"]:
            data = dict(kwargs["data"])
            for key in ("filter", "exclude", "group_by"):
                if key in data and data[key]:
                    data[key] = _strip_tag_keys_from_param_dict(data[key])
            kwargs = {**kwargs, "data": data}
        super().__init__(*args, **kwargs)

    def validate(self, data):
        """Validate that required filters are present."""
        data = super().validate(data)
        filter_data = data.get("filter", {})

        required_filters = ["gpu_vendor", "gpu_model", "node"]
        missing = [f for f in required_filters if f not in filter_data or not filter_data[f]]

        if missing:
            raise serializers.ValidationError(
                f"MIG profiles endpoint requires filters: {', '.join(required_filters)}. "
                f"Missing: {', '.join(missing)}"
            )

        return data


class CostBreakdownFlatItemSerializer(serializers.Serializer):
    """Response serializer for flat breakdown items.

    Field set mirrors the "cost_breakdown" annotations in
    api/report/ocp/provider_map.py and the columns written by
    masu/database/sql/openshift/ui_summary/reporting_ocp_cost_breakdown_p.sql.
    Used as a contract-conformance check (see test_views.py) rather than for
    runtime (de)serialization, since OCPCostBreakdownView builds the response
    from raw query rows like every other OCP report view.
    """

    depth = serializers.IntegerField()
    custom_name = serializers.CharField()
    path = serializers.CharField()
    # Blank for the depth-1 root node, which has no parent (see step 6 of
    # reporting_ocp_cost_breakdown_p.sql: parent_path = '').
    parent_path = serializers.CharField(allow_blank=True)
    top_category = serializers.CharField()
    breakdown_category = serializers.CharField()
    metric_type = serializers.CharField()
    # NULL for the depth 1-3 aggregate rows and the depth-4 overhead aggregate row
    # (see reporting_ocp_cost_breakdown_p.sql steps 3-6); only populated on the
    # depth-4 project and depth-5 overhead leaves sourced directly from RTU.
    cost_model_rate_type = serializers.CharField(allow_null=True)
    cost_value = serializers.DecimalField(max_digits=33, decimal_places=15, allow_null=True)
    distributed_cost = serializers.DecimalField(max_digits=33, decimal_places=15, allow_null=True)
    # Metering (COST-7529): set on per-rate leaves (depth-4 project leaves); NULL on inner nodes, which
    # mix units, and on distributed and markup leaves. rate_value is in the requested currency, and NULL
    # when the leaf's rows had different rates (tag values, a rate changed within the period).
    metric = serializers.CharField(allow_null=True)
    unit = serializers.CharField(allow_null=True)
    metered_quantity = serializers.DecimalField(max_digits=33, decimal_places=15, allow_null=True)
    rate_value = serializers.DecimalField(max_digits=33, decimal_places=15, allow_null=True)


class CostBreakdownTreeNodeSerializer(CostBreakdownFlatItemSerializer):
    """Response serializer for tree breakdown nodes.

    OCPCostBreakdownView._build_tree() nests flat rows via `**item`, so every
    field on CostBreakdownFlatItemSerializer is still present on each tree
    node in addition to `children`.
    """

    children = serializers.ListField(child=serializers.DictField(), required=False, default=list)


class OCPCostBreakdownGroupBySerializer(GroupSerializer):
    """Serializer for cost breakdown group_by parameters."""

    _opfields = ("cluster", "project", "node")
    cluster = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)


class OCPCostBreakdownOrderBySerializer(OrderSerializer):
    """Serializer for cost breakdown order_by parameters."""

    _opfields = ("path", "depth", "cost_value", "distributed_cost")
    path = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    depth = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    cost_value = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    distributed_cost = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)


class OCPCostBreakdownFilterSerializer(BaseFilterSerializer):
    """Serializer for cost breakdown filter parameters."""

    _opfields = ("cluster", "project", "node", "path", "depth", "max_depth", "top_category")

    cluster = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)
    # Path leaf segments can be a rate display name (e.g. "project.usage_cost.ns-a.CPU usage"),
    # which may contain spaces, so a client can round-trip a `path` value from a response
    # into this filter. Injection characters remain blocked.
    path = StringOrListField(child=serializers.RegexField(r"^[a-zA-Z0-9_.\- ]+$", max_length=200), required=False)
    # Exact depth of the stored rows (flat view only: the tree is built from the leaves, which this
    # filter would drop).
    depth = StringOrListField(child=serializers.IntegerField(min_value=1, max_value=5), required=False)
    # Levels of the tree to return, counted from the root (1): the tree is built from all the leaves
    # and cut below this level, so the costs still add up. Applies to both views.
    max_depth = serializers.IntegerField(min_value=1, max_value=5, required=False)
    top_category = StringOrListField(
        child=serializers.ChoiceField(choices=(("project", "project"), ("overhead", "overhead"), ("total", "total"))),
        required=False,
    )


class OCPCostBreakdownExcludeSerializer(BaseExcludeSerializer):
    """Serializer for cost breakdown exclude parameters."""

    _opfields = ("cluster", "project", "node")
    cluster = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    node = StringOrListField(child=serializers.CharField(), required=False)


class OCPCostBreakdownQueryParamSerializer(ReportQueryParamSerializer):
    """Serializer for cost breakdown query parameters."""

    GROUP_BY_SERIALIZER = OCPCostBreakdownGroupBySerializer
    ORDER_BY_SERIALIZER = OCPCostBreakdownOrderBySerializer
    FILTER_SERIALIZER = OCPCostBreakdownFilterSerializer
    EXCLUDE_SERIALIZER = OCPCostBreakdownExcludeSerializer

    order_by_allowlist = ("cost_value", "distributed_cost", "depth", "path")

    view = serializers.ChoiceField(choices=(("flat", "flat"), ("tree", "tree")), required=False, default="flat")

    def __init__(self, *args, **kwargs):
        """Strip tag keys from filter/exclude/group_by (breakdown has no tag columns)."""
        if "data" in kwargs and kwargs["data"]:
            data = dict(kwargs["data"])
            for key in ("filter", "exclude", "group_by"):
                if key in data and data[key]:
                    data[key] = _strip_tag_keys_from_param_dict(data[key])
            kwargs = {**kwargs, "data": data}
        super().__init__(*args, **kwargs)

    def validate(self, data):
        """Reject filter[depth] with the tree view: it drops the leaves the tree is built from."""
        data = super().validate(data)
        if data.get("view") == "tree" and data.get("filter", {}).get("depth"):
            raise serializers.ValidationError(
                {"filter": "filter[depth] applies to the flat view only; use filter[max_depth] with view=tree."}
            )
        return data
