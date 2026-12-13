#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""View for Events tags."""
from api.common.permissions.events_access import EventsAccessPermission
from api.common.permissions.events_access import EventsFeatureFlagMixin
from api.common.permissions.events_access import EventsProjectPermission
from api.provider.models import Provider
from api.tags.events.queries import EventsTagQueryHandler
from api.tags.events.serializers import EventsTagsQueryParamSerializer
from api.tags.view import TagView


class EventsTagView(EventsFeatureFlagMixin, TagView):
    """Get Events tags."""

    provider = "events"
    serializer = EventsTagsQueryParamSerializer
    query_handler = EventsTagQueryHandler
    tag_providers = [Provider.PROVIDER_EVENTS]
    permission_classes = [EventsAccessPermission | EventsProjectPermission]
