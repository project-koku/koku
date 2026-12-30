#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""View for OpenShift on All infrastructure Usage Reports."""
from api.common.permissions.openshift_all_access import OpenshiftAllAccessPermission
from api.common.throttling import OcpReportQueryThrottle
from api.common.throttling import OcpReportQueryTightenThrottle
from api.common.throttling import OcpTagQueryThrottle
from api.models import Provider
from api.report.all.openshift.query_handler import OCPAllReportQueryHandler
from api.report.all.openshift.serializers import OCPAllQueryParamSerializer
from api.report.jobs.views import AsyncReportMixin
from api.report.view import ReportView


class OCPAllView(ReportView):
    """OCP on All Infrastructure Base View."""

    permission_classes = [OpenshiftAllAccessPermission]
    throttle_classes = [OcpTagQueryThrottle, OcpReportQueryThrottle, OcpReportQueryTightenThrottle]
    provider = Provider.OCP_ALL
    serializer = OCPAllQueryParamSerializer
    query_handler = OCPAllReportQueryHandler
    tag_providers = [Provider.PROVIDER_AWS, Provider.PROVIDER_AZURE, Provider.PROVIDER_GCP, Provider.PROVIDER_OCP]


class OCPAllCostView(AsyncReportMixin, OCPAllView):
    """Get OpenShift on All Infrastructure cost usage data."""

    async_report = "openshift-all-costs"
    report = "costs"


class OCPAllStorageView(OCPAllView):
    """Get OpenShift on All Infrastructure storage usage data."""

    report = "storage"


class OCPAllInstanceTypeView(AsyncReportMixin, OCPAllView):
    """Get OpenShift on All Infrastructure instance usage data."""

    async_report = "openshift-all-instance-types"
    report = "instance_type"
