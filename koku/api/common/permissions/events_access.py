#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Defines the Events Access Permissions and feature-flag gating mixin."""
from django.conf import settings
from django.http import Http404
from rest_framework import permissions

from api.query_params import get_tenant
from masu.processor import is_events_source_enabled


class EventsAccessPermission(permissions.BasePermission):
    """Determines if a user can view Events tenant data."""

    resource_type = "events.tenant"

    def has_permission(self, request, view):
        """Check permission to view Events data."""
        if settings.ENHANCED_ORG_ADMIN and request.user.admin:
            return True

        resource_access = request.user.access
        if resource_access is None or not isinstance(resource_access, dict):
            return False

        res_type_access = resource_access.get(self.resource_type, {})
        if request.method in permissions.SAFE_METHODS:
            read_access = res_type_access.get("read", [])
            return len(read_access) > 0

        return False


class EventsProjectPermission(EventsAccessPermission):
    """Determines if a user can view Events project data."""

    resource_type = "events.project"


class EventsFeatureFlagMixin:
    """Return 404 when the Events source feature is disabled for the tenant."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        schema_name = None
        if getattr(request, "user", None) is not None:
            tenant = get_tenant(request.user)
            schema_name = getattr(tenant, "schema_name", None)
        if not is_events_source_enabled(schema_name):
            raise Http404("Events reporting is not enabled.")
