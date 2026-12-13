#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Events Report Serializers."""
from rest_framework import serializers

from api.report.serializers import ExcludeSerializer as BaseExcludeSerializer
from api.report.serializers import FilterSerializer as BaseFilterSerializer
from api.report.serializers import GroupSerializer
from api.report.serializers import OrderSerializer
from api.report.serializers import ReportQueryParamSerializer
from api.report.serializers import StringOrListField

_GROUP_FIELDS = (
    "tenant",
    "project",
    "service",
    "meter",
    "catalog_item",
    "instance_type",
    "deployment",
    "user",
)

_FILTER_FIELDS = (
    *_GROUP_FIELDS,
    "cost_type",
    "resource_id",
    "cluster_id",
)


class EventsGroupBySerializer(GroupSerializer):
    """Serializer for handling Events query parameter group_by."""

    _opfields = _GROUP_FIELDS

    tenant = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    service = StringOrListField(child=serializers.CharField(), required=False)
    meter = StringOrListField(child=serializers.CharField(), required=False)
    catalog_item = StringOrListField(child=serializers.CharField(), required=False)
    instance_type = StringOrListField(child=serializers.CharField(), required=False)
    deployment = StringOrListField(child=serializers.CharField(), required=False)
    user = StringOrListField(child=serializers.CharField(), required=False)


class EventsOrderBySerializer(OrderSerializer):
    """Serializer for handling Events query parameter order_by."""

    _opfields = (*_GROUP_FIELDS, "date")

    tenant = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    project = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    service = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    meter = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    catalog_item = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    instance_type = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    deployment = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    user = serializers.ChoiceField(choices=OrderSerializer.ORDER_CHOICES, required=False)
    date = serializers.DateField(required=False)


class EventsFilterSerializer(BaseFilterSerializer):
    """Serializer for handling Events query parameter filter."""

    _opfields = _FILTER_FIELDS

    tenant = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    service = StringOrListField(child=serializers.CharField(), required=False)
    meter = StringOrListField(child=serializers.CharField(), required=False)
    catalog_item = StringOrListField(child=serializers.CharField(), required=False)
    instance_type = StringOrListField(child=serializers.CharField(), required=False)
    deployment = StringOrListField(child=serializers.CharField(), required=False)
    user = StringOrListField(child=serializers.CharField(), required=False)
    cost_type = StringOrListField(child=serializers.CharField(), required=False)
    resource_id = StringOrListField(child=serializers.CharField(), required=False)
    cluster_id = StringOrListField(child=serializers.CharField(), required=False)


class EventsExcludeSerializer(BaseExcludeSerializer):
    """Serializer for handling Events query parameter exclude."""

    _opfields = _FILTER_FIELDS

    tenant = StringOrListField(child=serializers.CharField(), required=False)
    project = StringOrListField(child=serializers.CharField(), required=False)
    service = StringOrListField(child=serializers.CharField(), required=False)
    meter = StringOrListField(child=serializers.CharField(), required=False)
    catalog_item = StringOrListField(child=serializers.CharField(), required=False)
    instance_type = StringOrListField(child=serializers.CharField(), required=False)
    deployment = StringOrListField(child=serializers.CharField(), required=False)
    user = StringOrListField(child=serializers.CharField(), required=False)
    cost_type = StringOrListField(child=serializers.CharField(), required=False)
    resource_id = StringOrListField(child=serializers.CharField(), required=False)
    cluster_id = StringOrListField(child=serializers.CharField(), required=False)


class EventsQueryParamSerializer(ReportQueryParamSerializer):
    """Serializer for handling Events report query parameters."""

    GROUP_BY_SERIALIZER = EventsGroupBySerializer
    ORDER_BY_SERIALIZER = EventsOrderBySerializer
    FILTER_SERIALIZER = EventsFilterSerializer
    EXCLUDE_SERIALIZER = EventsExcludeSerializer

    DELTA_CHOICES = (("usage", "usage"), ("cost", "cost"), ("cost_total", "cost_total"))

    delta = serializers.ChoiceField(choices=DELTA_CHOICES, required=False)
