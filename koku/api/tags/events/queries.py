#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Events Tag Query Handling."""
from copy import deepcopy

from django.db.models import Exists
from django.db.models import OuterRef

from api.models import Provider
from api.report.events.provider_map import EventsProviderMap
from api.tags.queries import TagQueryHandler
from reporting.provider.all.models import EnabledTagKeys
from reporting.provider.events.models import EventsTagsSummary
from reporting.provider.events.models import EventsTagsValues


class EventsTagQueryHandler(TagQueryHandler):
    """Handles tag queries and responses for Events."""

    provider = Provider.PROVIDER_EVENTS
    enabled = (
        EnabledTagKeys.objects.filter(provider_type=Provider.PROVIDER_EVENTS)
        .filter(key=OuterRef("key"))
        .filter(enabled=True)
    )
    data_sources = [
        {
            "db_table": EventsTagsSummary,
            "db_column_period": "cost_entry_bill__billing_period",
            "annotations": {"enabled": Exists(enabled)},
        }
    ]
    TAGS_VALUES_SOURCE = [{"db_table": EventsTagsValues, "fields": ["key"]}]
    SUPPORTED_FILTERS = TagQueryHandler.SUPPORTED_FILTERS + ["tenant", "project", "enabled"]

    def __init__(self, parameters):
        """Establish Events tag query handler."""
        self._parameters = parameters
        if not hasattr(self, "_mapper"):
            self._mapper = EventsProviderMap(
                provider=self.provider,
                report_type=parameters.report_type,
                schema_name=parameters.tenant.schema_name,
            )
        if parameters.get_filter("enabled") is None:
            parameters.set_filter(**{"enabled": True})
        super().__init__(parameters)

    @property
    def filter_map(self):
        """Establish which filter map to use based on tag API."""
        enabled_parameter = self._parameters.get_filter("enabled") in (None, True)
        filter_map = deepcopy(TagQueryHandler.FILTER_MAP)
        if self._parameters.get_filter("value"):
            filter_map.update(
                {
                    "tenant": [{"field": "tenant_ids", "operation": "icontains", "composition_key": "tenant_filter"}],
                    "project": [
                        {"field": "project_ids", "operation": "icontains", "composition_key": "project_filter"},
                        {"field": "project_names", "operation": "icontains", "composition_key": "project_filter"},
                    ],
                    "enabled": {"field": "enabled", "operation": "exact", "parameter": enabled_parameter},
                }
            )
        else:
            filter_map.update(
                {
                    "tenant": [{"field": "tenant_id", "operation": "icontains", "composition_key": "tenant_filter"}],
                    "project": [
                        {"field": "project_id", "operation": "icontains", "composition_key": "project_filter"},
                        {"field": "project_name", "operation": "icontains", "composition_key": "project_filter"},
                    ],
                    "enabled": {"field": "enabled", "operation": "exact", "parameter": enabled_parameter},
                }
            )
        return filter_map
