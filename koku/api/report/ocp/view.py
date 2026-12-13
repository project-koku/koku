#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""View for OpenShift Usage Reports."""
import logging

from rest_framework import status
from rest_framework.response import Response

from api.common import log_json
from api.common.permissions.openshift_access import OpenShiftAccessPermission
from api.common.throttling import OcpReportQueryThrottle
from api.common.throttling import OcpReportQueryTightenThrottle
from api.common.throttling import OcpTagQueryThrottle
from api.metrics.constants import COST_MODEL_METRIC_MAP
from api.metrics.constants import UNLEASH_METRICS_GPU
from api.models import Provider
from api.report.ocp.query_handler import OCPReportQueryHandler
from api.report.ocp.serializers import OCPCostBreakdownQueryParamSerializer
from api.report.ocp.serializers import OCPCostQueryParamSerializer
from api.report.ocp.serializers import OCPGpuQueryParamSerializer
from api.report.ocp.serializers import OCPInventoryQueryParamSerializer
from api.report.ocp.serializers import OCPMigProfilesQueryParamSerializer
from api.report.ocp.serializers import OCPVirtualMachinesQueryParamSerializer
from api.report.view import ReportView
from masu.processor import is_feature_flag_enabled_by_schema
from masu.processor import OCP_GPU_COST_MODEL_UNLEASH_FLAG

LOG = logging.getLogger(__name__)


class OCPView(ReportView):
    """OCP Base View."""

    permission_classes = [OpenShiftAccessPermission]
    throttle_classes = [OcpTagQueryThrottle, OcpReportQueryThrottle, OcpReportQueryTightenThrottle]
    provider = Provider.PROVIDER_OCP
    serializer = OCPInventoryQueryParamSerializer
    query_handler = OCPReportQueryHandler
    tag_providers = [Provider.PROVIDER_OCP]


class OCPMemoryView(OCPView):
    """Get OpenShift memory usage data."""

    report = "memory"


class OCPCpuView(OCPView):
    """Get OpenShift compute usage data."""

    report = "cpu"


class OCPCostView(OCPView):
    """Get OpenShift cost data."""

    report = "costs"
    serializer = OCPCostQueryParamSerializer


class OCPVolumeView(OCPView):
    """Get OpenShift volume usage data."""

    report = "volume"


class OCPNetworkView(OCPView):
    """OpenShift node network usage"""

    report = "network"


class OCPReportVirtualMachinesView(OCPView):
    """Get OpenShift Virtual Machines data."""

    report = "virtual_machines"
    serializer = OCPVirtualMachinesQueryParamSerializer
    only_monthly_resolution = True
    monthly_pagination_key = "vm_names"


class OCPGpuView(OCPView):
    """Get OpenShift GPU usage data."""

    report = "gpu"
    serializer = OCPGpuQueryParamSerializer

    def get(self, request, **kwargs):
        """Get GPU report data with Unleash flag protection."""
        schema = request.user.customer.schema_name

        if not is_feature_flag_enabled_by_schema(schema, OCP_GPU_COST_MODEL_UNLEASH_FLAG, dev_fallback=True):
            return Response(status=status.HTTP_403_FORBIDDEN)

        return super().get(request, **kwargs)


class OCPMigProfilesView(OCPView):
    """Get OpenShift MIG (Multi-Instance GPU) profile data.

    This endpoint returns MIG profile information without costs.
    Requires filter by vendor, model, and node.
    """

    report = "mig_profiles"
    serializer = OCPMigProfilesQueryParamSerializer

    def get(self, request, **kwargs):
        """Get MIG profiles data with Unleash flag protection."""
        schema = request.user.customer.schema_name

        if not is_feature_flag_enabled_by_schema(schema, OCP_GPU_COST_MODEL_UNLEASH_FLAG, dev_fallback=True):
            return Response(status=status.HTTP_403_FORBIDDEN)

        return super().get(request, **kwargs)


class OCPCostBreakdownView(OCPView):
    """Get OpenShift per-rate cost breakdown data."""

    report = "cost_breakdown"
    serializer = OCPCostBreakdownQueryParamSerializer

    ROOT_PATH = "total_cost"

    @classmethod
    def _parent_of(cls, path):
        """Parent of an inner node's path: drop the last segment; the top level hangs under the root."""
        if path == cls.ROOT_PATH:
            return ""
        return path.rsplit(".", 1)[0] if "." in path else cls.ROOT_PATH

    COST_FIELDS = ("cost_value", "distributed_cost")
    # Metering (COST-7529): leaves only. Inner nodes mix units, so they have none.
    METERING_FIELDS = ("metric", "unit", "metered_quantity", "rate_value")

    # Every metric's unit, flag-gated ones included: a stored row means its rate existed.
    METRIC_UNITS = {
        metric: definition["label_measurement_unit"]
        for metric, definition in {**COST_MODEL_METRIC_MAP, **UNLEASH_METRICS_GPU}.items()
    }

    @classmethod
    def _unit(cls, metric):
        return cls.METRIC_UNITS.get(metric) if metric else None

    @classmethod
    def _add_units(cls, data_item):
        """Give every row with a metric its unit, in flat and tree responses alike."""
        if isinstance(data_item, dict):
            if "metric" in data_item:
                data_item["unit"] = cls._unit(data_item["metric"])
            for value in data_item.values():
                cls._add_units(value)
        elif isinstance(data_item, list):
            for item in data_item:
                cls._add_units(item)

    @classmethod
    def _add_costs(cls, node, source):
        for field in cls.COST_FIELDS:
            if (amount := source.get(field)) is not None:
                node[field] = (node[field] or 0) + amount

    @classmethod
    def _merge_rows(cls, values):
        """One row per path: the query sums a path per date bucket; any rows left sharing one are summed."""
        rows = {}
        for item in values:
            path = item.get("path", "")
            if path in rows:
                row = rows[path]
                cls._add_costs(row, item)
                # The same leaf from several clusters: one meter, quantities add up; one rate if equal.
                if row.get("metered_quantity") is not None or item.get("metered_quantity") is not None:
                    row["metered_quantity"] = (row.get("metered_quantity") or 0) + (item.get("metered_quantity") or 0)
                if row.get("rate_value") != item.get("rate_value"):
                    row["rate_value"] = None
            else:
                rows[path] = dict(item)
        return rows

    @classmethod
    def _inner_node(cls, path, rows):
        """An inner node with no cost yet: its row's fields if present, else derived from the path."""
        template = rows.get(path) or {
            "path": path,
            "parent_path": cls._parent_of(path),
            "depth": 1 if path == cls.ROOT_PATH else path.count(".") + 2,
            "top_category": "total" if path == cls.ROOT_PATH else path.split(".")[0],
            "breakdown_category": path.split(".")[-1],
            "custom_name": path.split(".")[-1],
            "metric_type": "aggregate",
            "cost_model_rate_type": None,
        }
        return {
            **template,
            **dict.fromkeys(cls.METERING_FIELDS),
            "cost_value": None,
            "distributed_cost": None,
            "children": [],
        }

    @classmethod
    def _attach(cls, leaf, rows, nodes):
        """Hang a leaf under its ancestors up to the root, adding its cost to each of them."""
        child = nodes[leaf["path"]] = {**leaf, "children": []}
        parent_path = leaf.get("parent_path") or cls.ROOT_PATH
        while True:
            parent = nodes.get(parent_path)
            if parent is None:
                parent = nodes[parent_path] = cls._inner_node(parent_path, rows)
            if not any(existing is child for existing in parent["children"]):
                parent["children"].append(child)
            cls._add_costs(parent, leaf)
            if parent_path == cls.ROOT_PATH:
                return
            child, parent_path = parent, parent.get("parent_path") or cls._parent_of(parent_path)

    @classmethod
    def _build_tree(cls, values):
        """Build the date bucket's tree by rolling the per-rate leaves up to the root.

        The leaves are the rows no other row names as parent. Every inner node, the root included,
        holds the sum of its leaves: the costs then add up for any filter. A project filter
        returns only leaves (the inner rows belong to the cluster), and several clusters' or days'
        inner rows would otherwise compete for one node. Inner rows present in `values` give their
        fields; missing ones are derived from the path.
        """
        rows = cls._merge_rows(values)
        parents = {item.get("parent_path") for item in values}
        leaves = [item for path, item in rows.items() if path not in parents and path != cls.ROOT_PATH]
        if not leaves:
            return {**rows[cls.ROOT_PATH], "children": []} if cls.ROOT_PATH in rows else {}
        nodes = {}
        for leaf in leaves:
            cls._attach(leaf, rows, nodes)
        for node in nodes.values():
            node["children"].sort(key=lambda item: item.get("path", ""))
        return nodes[cls.ROOT_PATH]

    @classmethod
    def _prune(cls, node, max_depth, level=1):
        """Cut the tree below `max_depth` levels (the root is level 1); the kept nodes keep their sums."""
        if level >= max_depth:
            node["children"] = []
        else:
            for child in node.get("children", []):
                cls._prune(child, max_depth, level + 1)
        return node

    @classmethod
    def _flatten(cls, node):
        """The tree's nodes in tree order, without their children."""
        yield {key: value for key, value in node.items() if key != "children"}
        for child in node.get("children", []):
            yield from cls._flatten(child)

    @classmethod
    def _transform_to_tree(cls, data_item, tree=True, max_depth=None):
        """Recursively replace each 'values' list with its tree, cut to `max_depth` levels if given.

        With tree=False (the flat view with filter[max_depth]) the cut tree is flattened back into
        'values': the rows are then the tree's nodes, rolled up from the leaves, not the stored rows.
        """
        if isinstance(data_item, dict):
            if "values" in data_item:
                built = cls._build_tree(data_item.pop("values"))
                if built and max_depth:
                    cls._prune(built, max_depth)
                if tree:
                    data_item["tree"] = built
                else:
                    data_item["values"] = list(cls._flatten(built)) if built else []
            else:
                for value in data_item.values():
                    cls._transform_to_tree(value, tree, max_depth)
        elif isinstance(data_item, list):
            for item in data_item:
                cls._transform_to_tree(item, tree, max_depth)

    def get(self, request, **kwargs):
        """Get cost breakdown with audit logging and optional tree view."""
        schema = getattr(getattr(request.user, "customer", None), "schema_name", None)
        LOG.info(
            log_json(
                msg="cost_breakdown API request",
                schema=schema,
                query_params=dict(request.query_params),
            )
        )
        response = super().get(request, **kwargs)

        tree = request.query_params.get("view") == "tree"
        max_depth = request.query_params.get("filter[max_depth]")
        if (tree or max_depth) and response.status_code == status.HTTP_200_OK and hasattr(response, "data"):
            for date_group in response.data.get("data", []):
                self._transform_to_tree(date_group, tree=tree, max_depth=int(max_depth) if max_depth else None)
        if response.status_code == status.HTTP_200_OK and hasattr(response, "data"):
            self._add_units(response.data.get("data", []))

        return response
