#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Events Tag Query Param Serializers."""
from rest_framework import serializers

from api.report.serializers import add_operator_specified_fields
from api.report.serializers import StringOrListField
from api.tags.serializers import ExcludeSerializer
from api.tags.serializers import FilterSerializer
from api.tags.serializers import TagsQueryParamSerializer

EVENTS_FILTER_OP_FIELDS = ["tenant", "project"]


class EventsTagFilterSerializer(FilterSerializer):
    """Serializer for handling Events tag query parameter filter."""

    tenant = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    enabled = serializers.BooleanField(default=True, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_operator_specified_fields(self.fields, EVENTS_FILTER_OP_FIELDS)


class EventsTagExcludeSerializer(ExcludeSerializer):
    """Serializer for handling Events tag query parameter exclude."""

    tenant = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    enabled = serializers.BooleanField(default=True, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        add_operator_specified_fields(self.fields, EVENTS_FILTER_OP_FIELDS)


class EventsTagsQueryParamSerializer(TagsQueryParamSerializer):
    """Serializer for handling Events tag query parameters."""

    EXCLUDE_SERIALIZER = EventsTagExcludeSerializer
    FILTER_SERIALIZER = EventsTagFilterSerializer

    exclude = EventsTagExcludeSerializer(required=False)
    filter = EventsTagFilterSerializer(required=False)
