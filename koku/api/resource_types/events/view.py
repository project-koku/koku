#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Resource-type typeahead views for Events dimensions."""
from django.db.models import F
from django.utils.decorators import method_decorator
from django.views.decorators.vary import vary_on_headers
from rest_framework import status
from rest_framework.response import Response

from api.common import CACHE_RH_IDENTITY_HEADER
from api.common.permissions.events_access import EventsAccessPermission
from api.common.permissions.events_access import EventsFeatureFlagMixin
from api.common.permissions.events_access import EventsProjectPermission
from api.resource_types.view import ResourceTypesGenericListView
from reporting.provider.events.models import EventsCostEntryLineItemDailySummary
from reporting.provider.events.models import EventsCostSummaryByProjectP
from reporting.provider.events.models import EventsCostSummaryByServiceP
from reporting.provider.events.models import EventsCostSummaryByTenantP
from reporting.provider.events.models import EventsUsageSummaryByMeterP


class _EventsResourceTypeBaseView(EventsFeatureFlagMixin, ResourceTypesGenericListView):
    """Shared base view for Events resource-type typeahead endpoints."""

    permission_classes = [EventsAccessPermission | EventsProjectPermission]
    access_map = {
        "events.tenant": "tenant_id__in",
        "events.project": "project_id__in",
    }
    model = None
    value_field = None

    def _build_queryset(self, request):
        qs = (
            self.model.objects.exclude(**{f"{self.value_field}__isnull": True})
            .exclude(**{self.value_field: ""})
            .annotate(value=F(self.value_field))
            .values("value")
            .distinct()
        )
        if not self.has_admin_access(request):
            qs = self.filter_by_access(self.access_map, request, qs)
        return qs

    def get_queryset(self):
        return self._build_queryset(self.request)

    @method_decorator(vary_on_headers(CACHE_RH_IDENTITY_HEADER))
    def list(self, request):
        error_message = {}
        for key in request.query_params:
            if key not in self.supported_query_params:
                error_message[key] = [{"Unsupported parameter"}]
                return Response(error_message, status=status.HTTP_400_BAD_REQUEST)
        return super().list(request)


class EventsTenantsView(_EventsResourceTypeBaseView):
    """API GET list view for Events tenants."""

    model = EventsCostSummaryByTenantP
    value_field = "tenant_id"

    def _build_queryset(self, request):
        # EventsCostSummaryByTenantP has no project_id column; switch to the
        # project summary table when scoping a non-admin user by events.project.
        model = self.model
        if not self.has_admin_access(request) and request.user.access:
            proj_access = request.user.access.get("events.project", {}).get("read", [])
            if proj_access and proj_access[0] != "*":
                model = EventsCostSummaryByProjectP
        qs = (
            model.objects.exclude(tenant_id__isnull=True)
            .exclude(tenant_id="")
            .annotate(value=F("tenant_id"))
            .values("value")
            .distinct()
        )
        if not self.has_admin_access(request):
            active_map = {"events.tenant": "tenant_id__in"}
            if model is EventsCostSummaryByProjectP:
                active_map["events.project"] = "project_id__in"
            qs = self.filter_by_access(active_map, request, qs)
        return qs


class EventsProjectsView(_EventsResourceTypeBaseView):
    """API GET list view for Events projects."""

    model = EventsCostSummaryByProjectP
    value_field = "project_id"


class EventsServicesView(_EventsResourceTypeBaseView):
    """API GET list view for Events services."""

    model = EventsCostSummaryByServiceP
    value_field = "service"


class EventsMetersView(_EventsResourceTypeBaseView):
    """API GET list view for Events meters."""

    model = EventsUsageSummaryByMeterP
    value_field = "meter"


class EventsCatalogItemsView(_EventsResourceTypeBaseView):
    """API GET list view for Events catalog items (SKUs)."""

    model = EventsCostEntryLineItemDailySummary
    value_field = "catalog_item"


class EventsInstanceTypesView(_EventsResourceTypeBaseView):
    """API GET list view for Events instance types."""

    model = EventsUsageSummaryByMeterP
    value_field = "instance_type"


class EventsUsersView(_EventsResourceTypeBaseView):
    """API GET list view for Events users (IQ-5 / D15)."""

    model = EventsCostEntryLineItemDailySummary
    value_field = "user_id"
