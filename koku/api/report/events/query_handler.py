#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Events Query Handling for Reports."""
import copy

from django.db.models import CharField
from django.db.models import Max
from django.db.models import Value
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce
from django.db.models.functions import Concat
from django_tenants.utils import tenant_context

from api.models import Provider
from api.report.events.provider_map import EventsProviderMap
from api.report.queries import ReportQueryHandler


class EventsReportQueryHandler(ReportQueryHandler):
    """Handles report queries and responses for Events."""

    provider = Provider.PROVIDER_EVENTS
    network_services = set()
    database_services = set()

    def __init__(self, parameters):
        """Establish Events report query handler."""
        try:
            getattr(self, "_mapper")
        except AttributeError:
            self._mapper = EventsProviderMap(
                provider=self.provider,
                report_type=parameters.report_type,
                schema_name=parameters.tenant.schema_name,
            )

        self.group_by_options = self._mapper.provider_map.get("group_by_options")
        self._limit = parameters.get_filter("limit")
        self.group_by_alias = {
            "tenant": ("tenant_name", "tenant_id"),
            "project": ("project_name", "project_id"),
        }
        super().__init__(parameters)

    @property
    def annotations(self):
        """Create dictionary for query annotations."""
        annotations = {
            "date": self.date_trunc("usage_start"),
            "currency_annotation": Value(self.currency, output_field=CharField()),
            **self.exchange_rate_annotation_dict,
        }
        if self._mapper.usage_units_key:
            units_fallback = self._mapper.report_type_map.get("usage_units_fallback")
            annotations["usage_units"] = Coalesce(self._mapper.usage_units_key, Value(units_fallback))
        fields = self._mapper.provider_map.get("annotations")
        for q_param, db_field in fields.items():
            annotations[q_param] = Concat(db_field, Value(""))
        group_by_fields = self._mapper.provider_map.get("group_by_annotations")
        for group_key in self._get_group_by():
            if group_by_fields.get(group_key):
                for q_param, db_field in group_by_fields[group_key].items():
                    annotations[q_param] = Concat(db_field, Value(""))

        for tag_db_name, _, original_tag in self._tag_group_by:
            annotations[tag_db_name] = KT(f"{self._mapper.tag_column}__{original_tag}")

        return annotations

    def _format_query_response(self):
        """Format the query response with data, totals, and optional delta."""
        output = self._initialize_response_output(self.parameters)
        output["data"] = self.query_data
        output["total"] = self.query_sum

        if self._delta:
            output["delta"] = self.query_delta

        return output

    def _build_sum(self, query):
        """Build the sum results for the query."""
        sum_units = {}
        query_sum = self.initialize_totals()
        usage_units_fallback = self._mapper.report_type_map.get("usage_units_fallback")

        if query.exists():
            sum_annotations = {
                "cost_units": Coalesce(self._mapper.cost_units_key, Value(self._mapper.cost_units_fallback))
            }
            if self._mapper.usage_units_key:
                sum_annotations["usage_units"] = Coalesce(self._mapper.usage_units_key, Value(usage_units_fallback))
            sum_query = query.annotate(**sum_annotations).order_by()

            sum_units = {"cost_units": self.currency}
            if self._mapper.usage_units_key:
                first_row = sum_query.values("usage_units").first()
                sum_units["usage_units"] = first_row.get("usage_units", usage_units_fallback) if first_row else None

            query_sum = self.calculate_total(**sum_units)
        else:
            sum_units["cost_units"] = self.currency
            if self._mapper.report_type_map.get("annotations", {}).get("usage_units"):
                sum_units["usage_units"] = usage_units_fallback
            query_sum.update(sum_units)
            self._pack_data_object(query_sum, **self._mapper.PACK_DEFINITIONS)
        return query_sum

    def _model_field_names(self):
        return {field.name for field in self.query_table._meta.get_fields()}

    def execute_query(self):
        """Execute query and return formatted report data."""
        data = []

        with tenant_context(self.tenant):
            query = self.query_table.objects.filter(self.query_filter)
            if self.query_exclusions:
                query = query.exclude(self.query_exclusions)
            query = query.annotate(**self.annotations)

            query_group_by = ["date"] + self._get_group_by()
            query_order_by = ["-date", self.order]

            annotations = copy.copy(self.report_annotations)
            model_fields = self._model_field_names()
            for alias_key, (name_field, id_field) in self.group_by_alias.items():
                if alias_key in query_group_by:
                    if name_field in model_fields:
                        annotations[f"{alias_key}_alias"] = Coalesce(Max(name_field), Max(id_field))
                    elif id_field in model_fields:
                        annotations[f"{alias_key}_alias"] = Max(id_field)

            query_data = query.values(*query_group_by).annotate(**annotations)
            query_sum = self._build_sum(query)

            if self._limit:
                query_data = self._group_by_ranks(query, query_data)
                if not self.parameters.get("order_by"):
                    query_order_by[-1] = "rank"

            if self._delta:
                query_data = self.add_deltas(query_data, query_sum)

            query_data = self.order_by(query_data, query_order_by)

            if self.is_csv_output:
                data = list(query_data)
            else:
                groups = copy.deepcopy(query_group_by)
                groups.remove("date")
                data = self._apply_group_by(list(query_data), groups)
                data = self._transform_data(query_group_by, 0, data)

        key_order = ["units", *annotations.keys()]
        ordered_total = {total_key: query_sum[total_key] for total_key in key_order if total_key in query_sum}
        ordered_total.update(query_sum)

        self.query_sum = ordered_total
        self.query_data = data
        return self._format_query_response()

    def calculate_total(self, **units):
        """Calculate aggregated totals for the query."""
        query = self.query_table.objects.filter(self.query_filter)
        if self.query_exclusions:
            query = query.exclude(self.query_exclusions)
        query = query.annotate(**self.annotations)
        aggregates = self._mapper.report_type_map.get("aggregates")

        total_query = query.aggregate(**aggregates)
        for unit_key, unit_value in units.items():
            total_query[unit_key] = unit_value

        self._pack_data_object(total_query, **self._mapper.PACK_DEFINITIONS)
        return total_query
