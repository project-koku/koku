#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Events Report views."""
from api.common.permissions.events_access import EventsAccessPermission
from api.common.permissions.events_access import EventsFeatureFlagMixin
from api.common.permissions.events_access import EventsProjectPermission
from api.models import Provider
from api.report.events.query_handler import EventsReportQueryHandler
from api.report.events.serializers import EventsQueryParamSerializer
from api.report.view import ReportView


class EventsView(EventsFeatureFlagMixin, ReportView):
    """Events Base View."""

    permission_classes = [EventsAccessPermission | EventsProjectPermission]
    provider = Provider.PROVIDER_EVENTS
    serializer = EventsQueryParamSerializer
    query_handler = EventsReportQueryHandler
    tag_providers = [Provider.PROVIDER_EVENTS]


class EventsCostView(EventsView):
    """Get Events cost report data."""

    report = "costs"


class EventsUsageView(EventsView):
    """Get Events metered usage and cost report data."""

    report = "usage"
