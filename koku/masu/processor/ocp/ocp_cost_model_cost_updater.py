#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Updates report summary tables in the database with charge information."""
import logging
import time
from decimal import Decimal

from django.utils import timezone
from django_tenants.utils import schema_context

from api.common import log_json
from api.metrics import constants as metric_constants
from api.utils import DateHelper
from koku.pg_partition import PartitionHandlerMixin
from masu.database.cost_model_db_accessor import CostModelDBAccessor
from masu.database.ocp_report_db_accessor import OCPReportDBAccessor
from masu.processor import COST_BREAKDOWN_RTU_UNLEASH_FLAG
from masu.processor import is_feature_flag_enabled_by_schema
from masu.processor.ocp.ocp_cloud_updater_base import OCPCloudUpdaterBase
from masu.prometheus_stats import RTU_AGGREGATE_DURATION
from masu.prometheus_stats import RTU_MARKUP_DURATION
from masu.prometheus_stats import RTU_POPULATE_DURATION
from masu.util.common import filter_dictionary
from masu.util.common import SummaryRangeConfig
from masu.util.ocp.common import get_amortized_monthly_cost_model_rate
from masu.util.ocp.common import get_cluster_alias_from_cluster_id
from masu.util.ocp.common import get_cluster_id_from_provider
from reporting.provider.ocp.models import OCPUsageLineItemDailySummary
from reporting.provider.ocp.models import UI_SUMMARY_TABLES
from reporting.provider.ocp.models import UI_SUMMARY_TABLES_WITHOUT_COST_BREAKDOWN

LOG = logging.getLogger(__name__)


class OCPCostModelCostUpdater(OCPCloudUpdaterBase, PartitionHandlerMixin):
    """Class to update OCP report summary data with charge information."""

    def __init__(self, schema, provider):
        """Establish the database connection.

        Args:
            schema (str): The customer schema to associate with

        """
        super().__init__(schema, provider, None)
        self._cluster_id = get_cluster_id_from_provider(self._provider_uuid)
        self._cluster_alias = get_cluster_alias_from_cluster_id(self._cluster_id)
        with CostModelDBAccessor(
            self._schema, self._provider_uuid, price_list_effective_on=None
        ) as cost_model_accessor:
            self._cost_model = cost_model_accessor.cost_model
            self._cost_model_id = self._cost_model.uuid if self._cost_model else None
            self._distribution = cost_model_accessor.distribution_info.get(
                metric_constants.DISTRIBUTION_TYPE,
                metric_constants.DEFAULT_DISTRIBUTION_TYPE,
            )
            self._distribution_info = cost_model_accessor.distribution_info
        self._infra_rates = {}
        self._tag_infra_rates = {}
        self._tag_default_infra_rates = {}
        self._supplementary_rates = {}
        self._tag_supplementary_rates = {}
        self._tag_default_supplementary_rates = {}
        self.metric_to_tag_params_map = {}
        self._price_list_effective_on = None
        self._rate_info_map = {}

    def _load_rates(self, price_list_effective_on):
        """Load rates from the effective price list for the given billing date."""
        with CostModelDBAccessor(
            self._schema,
            self._provider_uuid,
            price_list_effective_on=price_list_effective_on,
        ) as cost_model_accessor:
            self._infra_rates = cost_model_accessor.infrastructure_rates
            self._tag_infra_rates = cost_model_accessor.tag_infrastructure_rates
            self._tag_default_infra_rates = cost_model_accessor.tag_default_infrastructure_rates
            self._supplementary_rates = cost_model_accessor.supplementary_rates
            self._tag_supplementary_rates = cost_model_accessor.tag_supplementary_rates
            self._tag_default_supplementary_rates = cost_model_accessor.tag_default_supplementary_rates
            self.metric_to_tag_params_map = cost_model_accessor.metric_to_tag_params_map
            self._price_list_effective_on = cost_model_accessor.price_list_effective_on
            self._rate_info_map = cost_model_accessor.rate_info_map

    def _ensure_rates_to_usage_partitions(self, start_date, end_date):
        """Create monthly partitions for rates_to_usage on demand."""
        with schema_context(self._schema):
            self._handle_partitions(self._schema, ["rates_to_usage"], start_date, end_date)

    @staticmethod
    def _node_tag_distribution_terms(unallocated=False, node_core=""):
        """Return the (cpu, memory) SQL terms a tag-based node rate is multiplied by.

        For monthly rates this is the share of the node (times its cores for core-months); for the
        node core hourly rate it is core-hours.
        """
        cpu_distribution_term = """
            sum(pod_effective_usage_cpu_core_hours)
                / max(node_capacity_cpu_core_hours)
        """
        memory_distribution_term = """
            sum(pod_effective_usage_memory_gigabyte_hours)
                / max(node_capacity_memory_gigabyte_hours)
        """

        if unallocated is True:
            cpu_distribution_term = """
                (max(node_capacity_cpu_core_hours) - sum(pod_effective_usage_cpu_core_hours))
            """
            memory_distribution_term = """
                (max(node_capacity_memory_gigabyte_hours) - sum(pod_effective_usage_memory_gigabyte_hours))
            """
            if node_core != metric_constants.OCP_NODE_CORE_HOUR:
                cpu_distribution_term += "/ max(node_capacity_cpu_core_hours)"
                memory_distribution_term += "/ max(node_capacity_memory_gigabyte_hours)"

        if node_core == metric_constants.OCP_NODE_CORE_MONTH:
            cpu_distribution_term += "* max(lids.node_capacity_cpu_cores)"
            memory_distribution_term += "* max(lids.node_capacity_cpu_cores)"
        elif node_core == metric_constants.OCP_NODE_CORE_HOUR and not unallocated:
            cpu_distribution_term = "sum(pod_effective_usage_cpu_core_hours)"
            memory_distribution_term = "sum(pod_effective_usage_cpu_core_hours)"
        return cpu_distribution_term, memory_distribution_term

    def _build_node_tag_metering_case_statements(
        self, rate_dict, start_date, default_rate_dict={}, unallocated=False, node_core="", amortized=True
    ):
        """Return {tag_key: (quantity CASE, rate CASE)} matching _build_node_tag_cost_case_statements.

        Metering (COST-7529): the quantity is the distribution term in the rate's unit (divided by the
        days in the month for monthly rates) and the rate is the price list's rate as entered, so the
        cost CASE equals quantity times rate for every row.
        """
        cpu_term, memory_term = self._node_tag_distribution_terms(unallocated, node_core)
        term = cpu_term if self._distribution == metric_constants.CPU else memory_term
        quantity = f"({term}) / {DateHelper().days_in_month(start_date)}::decimal" if amortized else f"({term})"
        metering = {}
        for tag_key, tag_value_rates in rate_dict.items():
            quantity_list, rate_list = ["CASE"], ["CASE"]
            for tag_value, rate_value in tag_value_rates.items():
                label_condition = f"pod_labels->>'{tag_key}'='{tag_value}'"
                if unallocated is True:
                    label_condition = f'pod_labels = \'{{"{tag_key}": "{tag_value}"}}\''
                quantity_list.append(f"WHEN {label_condition} THEN {quantity}")
                rate_list.append(f"WHEN {label_condition} THEN {rate_value}::decimal")
            if default_rate_dict:
                rate_value = default_rate_dict.get(tag_key, {}).get("default_value", 0)
                quantity_list.append(f"ELSE {quantity}")
                rate_list.append(f"ELSE {rate_value}::decimal")
            quantity_list.append("END as cost_model_quantity")
            rate_list.append("END as cost_model_rate")
            metering[tag_key] = ("\n".join(quantity_list), "\n".join(rate_list))
        return metering

    def _build_volume_tag_metering_case_statements(self, rate_dict, start_date, default_rate_dict={}):
        """Return {tag_key: (quantity CASE, rate CASE)} matching _build_volume_tag_cost_case_statements.

        Each PVC meters 1 / PVCs in the namespace / days in month pvc-months (COST-7529).
        """
        quantity = f"1::decimal / vc.pvc_count / {DateHelper().days_in_month(start_date)}::decimal"
        metering = {}
        for tag_key, tag_value_rates in rate_dict.items():
            quantity_list, rate_list = ["CASE"], ["CASE"]
            for tag_value, rate_value in tag_value_rates.items():
                label_condition = f"volume_labels->>'{tag_key}'='{tag_value}'"
                quantity_list.append(f"WHEN {label_condition} THEN {quantity}")
                rate_list.append(f"WHEN {label_condition} THEN {rate_value}::decimal")
            if default_rate_dict:
                rate_value = default_rate_dict.get(tag_key, {}).get("default_value", 0)
                quantity_list.append(f"ELSE {quantity}")
                rate_list.append(f"ELSE {rate_value}::decimal")
            quantity_list.append("END as cost_model_quantity")
            rate_list.append("END as cost_model_rate")
            metering[tag_key] = ("\n".join(quantity_list), "\n".join(rate_list))
        return metering

    def _build_node_tag_cost_case_statements(  # noqa: C901
        self,
        rate_dict,
        start_date,
        default_rate_dict={},
        unallocated=False,
        node_core="",
        amortized=True,
    ):
        """Given a tag key, value, and rate return a CASE SQL statement for tag based monthly SQL."""
        case_dict = {}
        cpu_distribution_term, memory_distribution_term = self._node_tag_distribution_terms(unallocated, node_core)

        for tag_key, tag_value_rates in rate_dict.items():
            cpu_statement_list = ["CASE"]
            memory_statement_list = ["CASE"]
            for tag_value, rate_value in tag_value_rates.items():
                label_condition = f"pod_labels->>'{tag_key}'='{tag_value}'"
                if unallocated is True:
                    label_condition = f'pod_labels = \'{{"{tag_key}": "{tag_value}"}}\''
                rate = rate_value
                if amortized:
                    rate = get_amortized_monthly_cost_model_rate(rate_value, start_date)
                cpu_statement_list.append(
                    f"""
                        WHEN {label_condition}
                            THEN {cpu_distribution_term}
                                * {rate}::decimal
                    """
                )
                memory_statement_list.append(
                    f"""
                        WHEN {label_condition}
                            THEN {memory_distribution_term}
                                * {rate}::decimal
                    """
                )
            if default_rate_dict:
                rate_value = default_rate_dict.get(tag_key, {}).get("default_value", 0)
                rate = rate_value
                if amortized:
                    rate = get_amortized_monthly_cost_model_rate(rate_value, start_date)
                # The SQL file already filters results that have the tag key
                cpu_statement_list.append(
                    f"""
                        ELSE {cpu_distribution_term}
                            * {rate}::decimal
                    """
                )
                memory_statement_list.append(
                    f"""
                        ELSE {memory_distribution_term}
                            * {rate}::decimal
                    """
                )
            cpu_statement_list.append("END as cost_model_cpu_cost")
            memory_statement_list.append("END as cost_model_memory_cost")
            if self._distribution == metric_constants.CPU:
                case_dict[tag_key] = (
                    "\n".join(cpu_statement_list),
                    "0::decimal as cost_model_memory_cost",
                    "0::decimal as cost_model_volume_cost",
                )
            elif self._distribution == metric_constants.MEM:
                case_dict[tag_key] = (
                    "0::decimal as cost_model_cpu_cost",
                    "\n".join(memory_statement_list),
                    "0::decimal as cost_model_volume_cost",
                )
        return case_dict

    def _build_labels_case_statement(self, rate_dict, label_type, default_rate=None):
        """Build a CASE statement to set pod or volume labels for tag base monthly SQL."""
        case_dict = {}
        for tag_key, tag_value_rates in rate_dict.items():
            statement_list = ["CASE"]
            for tag_value in tag_value_rates:
                statement_list.append(
                    f"""
                        WHEN {label_type}->>'{tag_key}'='{tag_value}'
                            THEN '{{"{tag_key}": "{tag_value}"}}'
                    """
                )
            if default_rate:
                statement_list.append(
                    f"""
                    ELSE '{{"{tag_key}": "' || cast({label_type}->>'{tag_key}' as text) || '"}}'
                    """
                )
            statement_list.append(f"END as {label_type}")
            case_dict[tag_key] = "\n".join(statement_list)
        return case_dict

    def _build_volume_tag_cost_case_statements(self, rate_dict, start_date, default_rate_dict={}):
        """Given a tag key, value, and rate return a CASE SQL statement."""
        case_dict = {}
        for tag_key, tag_value_rates in rate_dict.items():
            volume_statement_list = ["CASE"]
            for tag_value, rate_value in tag_value_rates.items():
                rate = get_amortized_monthly_cost_model_rate(rate_value, start_date)
                volume_statement_list.append(
                    f"""
                        WHEN volume_labels->>'{tag_key}'='{tag_value}'
                            THEN {rate}::decimal / vc.pvc_count
                    """
                )
            if default_rate_dict:
                rate_value = default_rate_dict.get(tag_key, {}).get("default_value", 0)
                rate = get_amortized_monthly_cost_model_rate(rate_value, start_date)
                volume_statement_list.append(f"ELSE {rate}::decimal / vc.pvc_count")
            volume_statement_list.append("END as cost_model_volume_cost")
            case_dict[tag_key] = (
                "0::decimal as cost_model_cpu_cost",
                "0::decimal as cost_model_memory_cost",
                "\n".join(volume_statement_list),
            )
        return case_dict

    def _node_statements(self, rates, start_date, default_rates, *, node_core, amortized):
        cost_case_statements = self._build_node_tag_cost_case_statements(
            rates, start_date, default_rates, node_core=node_core, amortized=amortized
        )
        unallocated_cost_case_statements = self._build_node_tag_cost_case_statements(
            rates,
            start_date,
            default_rates,
            unallocated=True,
            node_core=node_core,
            amortized=amortized,
        )
        labels_case_statement = self._build_labels_case_statement(rates, "pod_labels", default_rate=default_rates)
        return (
            cost_case_statements,
            unallocated_cost_case_statements,
            labels_case_statement,
        )

    def _get_all_monthly_tag_based_case_statements(self, openshift_resource_type, rates, default_rates, start_date):
        """Call and organize cost, unallocated, and label case statements."""
        cost_case_statements = {}
        combined_case_statements = {}
        if openshift_resource_type in ["Node", "Node_Core_Month"]:
            node_core = metric_constants.OCP_NODE_CORE_MONTH if openshift_resource_type == "Node_Core_Month" else ""
            (cost_case_statements, unallocated_cost_case_statements, labels_case_statement,) = self._node_statements(
                rates,
                start_date,
                default_rates,
                node_core=node_core,
                amortized=True,
            )
            metering = self._build_node_tag_metering_case_statements(
                rates, start_date, default_rates, node_core=node_core, amortized=True
            )
            unallocated_metering = self._build_node_tag_metering_case_statements(
                rates, start_date, default_rates, unallocated=True, node_core=node_core, amortized=True
            )
        elif openshift_resource_type == "PVC":
            cost_case_statements = self._build_volume_tag_cost_case_statements(rates, start_date, default_rates)
            # No unallocated cost for volumes
            unallocated_cost_case_statements = {}
            metering = self._build_volume_tag_metering_case_statements(rates, start_date, default_rates)
            unallocated_metering = {}
            labels_case_statement = self._build_labels_case_statement(
                rates, "volume_labels", default_rate=default_rates
            )

        for tag_key in cost_case_statements:
            combined_case_statements[tag_key] = {
                "cost": cost_case_statements.get(tag_key, {}),
                "unallocated": unallocated_cost_case_statements.get(tag_key, {}),
                "labels": labels_case_statement.get(tag_key, {}),
                "metering": metering.get(tag_key),
                "unallocated_metering": unallocated_metering.get(tag_key),
            }
        return combined_case_statements

    def _get_all_node_hour_tag_based_case_statements(self, rates, default_rates, start_date):
        """Call and organize cost, unallocated, and label case statements."""
        (cost_case_statements, unallocated_cost_case_statements, labels_case_statement,) = self._node_statements(
            rates,
            start_date,
            default_rates,
            node_core=metric_constants.OCP_NODE_CORE_HOUR,
            amortized=False,
        )
        metering = self._build_node_tag_metering_case_statements(
            rates, start_date, default_rates, node_core=metric_constants.OCP_NODE_CORE_HOUR, amortized=False
        )
        unallocated_metering = self._build_node_tag_metering_case_statements(
            rates,
            start_date,
            default_rates,
            unallocated=True,
            node_core=metric_constants.OCP_NODE_CORE_HOUR,
            amortized=False,
        )
        return {
            tag_key: {
                "cost": cost_case_statements.get(tag_key, {}),
                "unallocated": unallocated_cost_case_statements.get(tag_key, {}),
                "labels": labels_case_statement.get(tag_key, {}),
                "metering": metering.get(tag_key),
                "unallocated_metering": unallocated_metering.get(tag_key),
            }
            for tag_key in cost_case_statements
        }

    def _update_monthly_cost(self, start_date, end_date, use_rtu: bool = False):
        """Update the monthly cost for a period of time."""
        with OCPReportDBAccessor(self._schema) as report_accessor:
            # Ex. cost_type == "Node", rate_term == "node_cost_per_month", rate == 1000
            for (
                cost_type,
                rate_term,
            ) in OCPUsageLineItemDailySummary.MONTHLY_COST_RATE_MAP.items():
                rate_type = None
                rate = None
                candidates = (
                    (metric_constants.INFRASTRUCTURE_COST_TYPE, self._infra_rates.get(rate_term)),
                    (metric_constants.SUPPLEMENTARY_COST_TYPE, self._supplementary_rates.get(rate_term)),
                )
                # A nonzero rate wins, Infrastructure first, as before. On the RTU path a rate of 0 is
                # still applied when no nonzero one exists: its rows carry the quantity (COST-7529).
                chosen = next((c for c in candidates if c[1]), None)
                if chosen is None and use_rtu:
                    chosen = next((c for c in candidates if c[1] is not None), None)
                if chosen:
                    rate_type, rate = chosen

                log_msg = "updating"
                if rate is None:
                    log_msg = "removing"

                LOG.info(
                    log_json(
                        msg=f"{log_msg} monthly cost",
                        cost_type=cost_type,
                        schema=self._schema,
                        provider_type=self._provider.type,
                        provider_uuid=self._provider_uuid,
                        provider_name=self._provider.name,
                        start_date=start_date,
                        end_date=end_date,
                    )
                )

                amortized_rate = get_amortized_monthly_cost_model_rate(rate, start_date)
                rate_info = self._rate_info_map.get((rate_term, rate_type, ""), {}) if rate_type else {}
                report_accessor.populate_monthly_cost_sql(
                    cost_type,
                    rate_type,
                    amortized_rate,
                    start_date,
                    end_date,
                    self._distribution,
                    self._provider_uuid,
                    cost_model_id=self._cost_model_id,
                    rate_uuid=rate_info.get("rate_uuid"),
                    custom_name=rate_info.get("custom_name"),
                    use_rtu=use_rtu,
                    metric=rate_term,
                    monthly_rate=rate,
                )

    def _update_monthly_tag_based_cost(self, start_date, end_date, use_rtu: bool = False):  # noqa: C901
        """Update the monthly cost for a period of time based on tag rates."""
        with OCPReportDBAccessor(self._schema) as report_accessor:
            for (
                openshift_resource_type,
                monthly_cost_metric,
            ) in OCPUsageLineItemDailySummary.MONTHLY_COST_RATE_MAP.items():
                # openshift_resource_type i.e. Cluster, Node, PVC
                # monthly_cost_metric i.e. node_cost_per_month, cluster_cost_per_month, pvc_cost_per_month
                if monthly_cost_metric in [
                    metric_constants.OCP_VM_MONTH,
                    metric_constants.OCP_CLUSTER_MONTH,  # Cluster monthly rates do not support tag based rating
                ]:
                    continue

                for cost_model_cost_type in (
                    metric_constants.INFRASTRUCTURE_COST_TYPE,
                    metric_constants.SUPPLEMENTARY_COST_TYPE,
                ):
                    if cost_model_cost_type == metric_constants.INFRASTRUCTURE_COST_TYPE:
                        rates = self._tag_infra_rates.get(monthly_cost_metric, {})
                        default_rates = self._tag_default_infra_rates.get(monthly_cost_metric, {})
                    elif cost_model_cost_type == metric_constants.SUPPLEMENTARY_COST_TYPE:
                        rates = self._tag_supplementary_rates.get(monthly_cost_metric, {})
                        default_rates = self._tag_default_supplementary_rates.get(monthly_cost_metric, {})

                    if not rates:
                        # The cost model has no rates for this metric
                        continue

                    LOG.info(
                        log_json(
                            msg="updating tag based monthly cost",
                            schema=self._schema,
                            provider_type=self._provider.type,
                            provider_name=self._provider.name,
                            provider_uuid=self._provider_uuid,
                            start_date=start_date,
                            end_date=end_date,
                        )
                    )

                    per_tag_key_case_statements = self._get_all_monthly_tag_based_case_statements(
                        openshift_resource_type, rates, default_rates, start_date
                    )

                    for tag_key, case_statements in per_tag_key_case_statements.items():
                        rate_info = self._rate_info_map.get((monthly_cost_metric, cost_model_cost_type, tag_key), {})
                        report_accessor.populate_tag_cost_sql(
                            openshift_resource_type,
                            cost_model_cost_type,
                            tag_key,
                            case_statements,
                            start_date,
                            end_date,
                            self._distribution,
                            self._provider_uuid,
                            cost_model_id=self._cost_model_id,
                            rate_uuid=rate_info.get("rate_uuid"),
                            custom_name=rate_info.get("custom_name"),
                            use_rtu=use_rtu,
                            metric=monthly_cost_metric,
                        )

    def _update_node_hour_tag_based_cost(self, start_date, end_date, use_rtu: bool = False):
        """Update the node hour cost for a period of time based on tag rates."""
        with OCPReportDBAccessor(self._schema) as report_accessor:
            cost_metric = metric_constants.OCP_NODE_CORE_HOUR
            for cost_model_cost_type in (
                metric_constants.INFRASTRUCTURE_COST_TYPE,
                metric_constants.SUPPLEMENTARY_COST_TYPE,
            ):
                if cost_model_cost_type == metric_constants.INFRASTRUCTURE_COST_TYPE:
                    rates = self._tag_infra_rates.get(cost_metric, {})
                    default_rates = self._tag_default_infra_rates.get(cost_metric, {})
                elif cost_model_cost_type == metric_constants.SUPPLEMENTARY_COST_TYPE:
                    rates = self._tag_supplementary_rates.get(cost_metric, {})
                    default_rates = self._tag_default_supplementary_rates.get(cost_metric, {})
                if not rates:
                    # The cost model has no rates for this metric
                    continue
                LOG.info(
                    log_json(
                        msg="updating tag based node hour cost",
                        schema=self._schema,
                        provider_type=self._provider.type,
                        provider_name=self._provider.name,
                        provider_uuid=self._provider_uuid,
                        start_date=start_date,
                        end_date=end_date,
                    )
                )
                per_tag_key_case_statements = self._get_all_node_hour_tag_based_case_statements(
                    rates, default_rates, start_date
                )
                for tag_key, case_statements in per_tag_key_case_statements.items():
                    rate_info = self._rate_info_map.get(
                        (
                            metric_constants.OCP_NODE_CORE_HOUR,
                            cost_model_cost_type,
                            tag_key,
                        ),
                        {},
                    )
                    report_accessor.populate_tag_cost_sql(
                        "Node_Core_Hour",
                        cost_model_cost_type,
                        tag_key,
                        case_statements,
                        start_date,
                        end_date,
                        self._distribution,
                        self._provider_uuid,
                        cost_model_id=self._cost_model_id,
                        rate_uuid=rate_info.get("rate_uuid"),
                        custom_name=rate_info.get("custom_name"),
                        use_rtu=use_rtu,
                        metric=metric_constants.OCP_NODE_CORE_HOUR,
                    )

    def _update_usage_costs(self, start_date, end_date):
        """Update infrastructure and supplementary usage costs."""

        report_type_map = {
            metric_constants.INFRASTRUCTURE_COST_TYPE: self._infra_rates,
            metric_constants.SUPPLEMENTARY_COST_TYPE: self._supplementary_rates,
        }
        with OCPReportDBAccessor(self._schema) as report_accessor:
            report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
            if not report_period:
                LOG.info(
                    log_json(
                        msg="no report period for OCP provider, skipping populate_usage_costs update",
                        context={
                            "schema": self._schema,
                            "provider_uuid": self._provider_uuid,
                            "start_date": start_date,
                            "end_date": end_date,
                        },
                    )
                )
                return
            report_period_id = report_period.id
            for report_type, report_type_dict in report_type_map.items():
                report_accessor.populate_usage_costs(
                    report_type,
                    filter_dictionary(report_type_dict, metric_constants.COST_MODEL_USAGE_RATES),
                    self._distribution,
                    start_date,
                    end_date,
                    self._provider_uuid,
                    report_period_id,
                )

    def _update_usage_rates_to_usage(self, start_date, end_date):
        """Delete stale rows and insert per-rate usage costs into RatesToUsage (single-pass)."""
        if not self._cost_model_id:
            LOG.debug(
                log_json(
                    msg="no cost model, skipping rates_to_usage insert",
                    provider_uuid=self._provider_uuid,
                )
            )
            return

        with OCPReportDBAccessor(self._schema) as report_accessor:
            report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
            if not report_period:
                LOG.info(
                    log_json(
                        msg="no report period for OCP provider, skipping rates_to_usage insert",
                        context={
                            "schema": self._schema,
                            "provider_uuid": self._provider_uuid,
                            "start_date": start_date,
                            "end_date": end_date,
                        },
                    )
                )
                return
            report_period_id = report_period.id

            self._ensure_rates_to_usage_partitions(start_date, end_date)

            t0 = time.monotonic()
            report_accessor.populate_usage_rates_to_usage(
                start_date,
                end_date,
                self._provider.uuid,
                report_period_id,
                self._cost_model_id,
            )
            RTU_POPULATE_DURATION.labels(provider_type=self._provider.type).observe(time.monotonic() - t0)

    def _aggregate_rates_to_daily_summary(self, start_date, end_date, cost_model_currency="USD"):
        """Aggregate RatesToUsage rows into daily summary cost columns."""
        if not self._cost_model_id:
            LOG.debug(
                log_json(
                    msg="no cost model, skipping rates_to_usage aggregation",
                    provider_uuid=self._provider_uuid,
                )
            )
            return
        with OCPReportDBAccessor(self._schema) as report_accessor:
            report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
            if not report_period:
                LOG.info(
                    log_json(
                        msg="no report period for OCP provider, skipping rates_to_usage aggregation",
                        context={
                            "schema": self._schema,
                            "provider_uuid": self._provider_uuid,
                            "start_date": start_date,
                            "end_date": end_date,
                        },
                    )
                )
                return
            t0 = time.monotonic()
            report_accessor.aggregate_rates_to_daily_summary(
                start_date,
                end_date,
                self._provider_uuid,
                report_period.id,
                cost_model_currency,
            )
            RTU_AGGREGATE_DURATION.labels(provider_type=self._provider.type).observe(time.monotonic() - t0)

    def _cleanup_stale_rtu_costs(self, start_date, end_date):
        """Remove stale cost-model rows when the cost model has been deleted.

        Mirrors the legacy cleanup in populate_usage_costs(rates={}).
        Cleans both rates_to_usage and the daily summary cost-model rows.
        """
        with OCPReportDBAccessor(self._schema) as report_accessor:
            report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
            if not report_period:
                return
            report_period_id = report_period.id
            LOG.info(
                log_json(
                    msg="cleaning stale RTU cost rows (cost model removed)",
                    schema=self._schema,
                    provider_uuid=self._provider_uuid,
                    start_date=start_date,
                    end_date=end_date,
                )
            )
            for rate_type in (
                metric_constants.INFRASTRUCTURE_COST_TYPE,
                metric_constants.SUPPLEMENTARY_COST_TYPE,
            ):
                report_accessor.delete_line_item_daily_summary_entries_for_date_range_raw(
                    self._provider_uuid,
                    start_date,
                    end_date,
                    table=OCPUsageLineItemDailySummary,
                    filters={
                        "cost_model_rate_type": rate_type,
                        "report_period_id": report_period_id,
                    },
                    null_filters={"monthly_cost_type": "IS NULL"},
                )
            with schema_context(self._schema):
                from reporting.provider.ocp.models import RatesToUsage

                RatesToUsage.objects.filter(
                    usage_start__gte=start_date,
                    usage_start__lte=end_date,
                    source_uuid=self._provider_uuid,
                    report_period_id=report_period_id,
                ).delete()

    def _update_vm_usage_costs(self, start_date, end_date, use_rtu: bool = False):
        """Apply VM hourly costs (vm_cost_per_hour, vm_core_cost_per_hour)."""
        report_type_map = {
            metric_constants.INFRASTRUCTURE_COST_TYPE: self._infra_rates,
            metric_constants.SUPPLEMENTARY_COST_TYPE: self._supplementary_rates,
        }
        with OCPReportDBAccessor(self._schema) as report_accessor:
            report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
            if not report_period:
                return
            report_period_id = report_period.id
            for report_type, report_type_dict in report_type_map.items():
                report_accessor.populate_vm_usage_costs(
                    report_type,
                    filter_dictionary(report_type_dict, metric_constants.COST_MODEL_VM_USAGE_RATES),
                    start_date,
                    end_date,
                    self._provider_uuid,
                    report_period_id,
                    cost_model_id=self._cost_model_id,
                    rate_info_map=self._rate_info_map,
                    use_rtu=use_rtu,
                )

    def _update_markup_cost(self, start_date, end_date, use_rtu: bool = False):
        """Populate markup costs for OpenShift.

        Always updates infrastructure_markup_cost on the daily summary.
        When use_rtu is True (Unleash RTU flag), also writes markup rows
        into rates_to_usage for the cost breakdown tree.

        Args:
            start_date (str) The date to start populating the table.
            end_date   (str) The date to end on.
            use_rtu (bool): When True, also insert markup into rates_to_usage.

        Returns
            None

        """
        with CostModelDBAccessor(
            self._schema, self._provider_uuid, price_list_effective_on=None
        ) as cost_model_accessor:
            markup = cost_model_accessor.markup
            if not markup:
                LOG.info(
                    log_json(
                        msg="no markup to calculate",
                        provider_uuid=self._provider_uuid,
                        schema=self._schema,
                    )
                )
                return
            markup = Decimal(markup.get("value", 0)) / 100
        with OCPReportDBAccessor(self._schema) as accessor:
            LOG.info(
                log_json(
                    msg="updating markup for costs",
                    schema=self._schema,
                    provider_name=self._provider.name,
                    provider_type=self._provider.type,
                    provider_uuid=self._provider_uuid,
                    start_date=start_date,
                    end_date=end_date,
                )
            )
            accessor.populate_markup_cost(markup, start_date, end_date, self._cluster_id)
            if use_rtu and self._cost_model_id:
                t0 = time.monotonic()
                accessor.populate_markup_rates_to_usage(
                    start_date,
                    end_date,
                    self._provider.uuid,
                    self._cluster_id,
                    self._cost_model_id,
                )
                RTU_MARKUP_DURATION.labels(provider_type=self._provider.type).observe(time.monotonic() - t0)
        LOG.info(
            log_json(
                msg="finished updating markup costs",
                schema=self._schema,
                provider_name=self._provider.name,
                provider_type=self._provider.type,
                provider_uuid=self._provider_uuid,
                start_date=start_date,
                end_date=end_date,
            )
        )

    def _update_tag_usage_costs(self, start_date, end_date, use_rtu: bool = False):
        """Update infrastructure and supplementary tag based usage costs."""
        with OCPReportDBAccessor(self._schema) as report_accessor:
            report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
            report_period_id = report_period.id if report_period else None
            report_accessor.populate_tag_usage_costs(
                self._tag_infra_rates,
                self._tag_supplementary_rates,
                start_date,
                end_date,
                self._cluster_id,
                cost_model_id=self._cost_model_id,
                rate_info_map=self._rate_info_map,
                source_uuid=self._provider_uuid,
                report_period_id=report_period_id,
                use_rtu=use_rtu,
            )

    def _update_tag_usage_default_costs(self, start_date, end_date, use_rtu: bool = False):
        """Update infrastructure and supplementary tag based usage costs based on default values."""
        with OCPReportDBAccessor(self._schema) as report_accessor:
            report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
            report_period_id = report_period.id if report_period else None
            report_accessor.populate_tag_usage_default_costs(
                self._tag_default_infra_rates,
                self._tag_default_supplementary_rates,
                start_date,
                end_date,
                self._cluster_id,
                cost_model_id=self._cost_model_id,
                rate_info_map=self._rate_info_map,
                source_uuid=self._provider_uuid,
                report_period_id=report_period_id,
                use_rtu=use_rtu,
            )

    def _delete_tag_usage_costs(self, start_date, end_date, source_uuid):
        """Delete existing tag based rated entries"""
        # Delete existing records
        with OCPReportDBAccessor(self._schema) as report_accessor:
            with schema_context(self._schema):
                report_period = report_accessor.report_periods_for_provider_uuid(self._provider_uuid, start_date)
                if not report_period:
                    LOG.info(
                        log_json(
                            msg="no report period for provider",
                            provider_uuid=self._provider_uuid,
                            start_date=start_date,
                            end_date=end_date,
                            schema=self._schema,
                        )
                    )
                    return
                report_period_id = report_period.id
            report_accessor.delete_line_item_daily_summary_entries_for_date_range_raw(
                source_uuid,
                start_date,
                end_date,
                table=OCPUsageLineItemDailySummary,
                filters={
                    "monthly_cost_type": "Tag",
                    "report_period_id": report_period_id,
                },
            )
            report_accessor.delete_line_item_daily_summary_entries_for_date_range_raw(
                source_uuid,
                start_date,
                end_date,
                table=OCPUsageLineItemDailySummary,
                filters={
                    "monthly_cost_type": "Node_Core_Hour",
                    "report_period_id": report_period_id,
                },
            )

    def _get_infra_to_cm_rate(self, cost_model_currency, start_date, end_date):
        """Return (exchange_rate, has_infra_currency) for infra → cost_model_currency conversion.

        Queries distinct raw_currency from unattributed namespace rows in daily_summary.
        If infra currency matches cost model currency (or no infra exists), returns (1, flag).

        The second element indicates whether source rows have a non-NULL raw_currency.
        The caller uses this to decide the raw_currency on aggregated distribution rows:
        when False, raw_currency should be NULL so the API applies the same default
        exchange rate (1) as the original infrastructure rows.
        """
        if not cost_model_currency:
            return Decimal(1), False

        with schema_context(self._schema):
            infra_currencies = (
                OCPUsageLineItemDailySummary.objects.filter(
                    source_uuid=self._provider_uuid,
                    usage_start__gte=start_date,
                    usage_start__lte=end_date,
                    namespace__in=["Network unattributed", "Storage unattributed"],
                    cost_model_rate_type__isnull=True,
                    raw_currency__isnull=False,
                )
                .values_list("raw_currency", flat=True)
                .distinct()
            )
            infra_currencies = list(infra_currencies)

        if not infra_currencies:
            return Decimal(1), False

        if all(c == cost_model_currency for c in infra_currencies):
            return Decimal(1), True

        infra_currency = infra_currencies[0]
        if infra_currency == cost_model_currency:
            return Decimal(1), True

        from api.currency.models import ExchangeRateDictionary

        exchange_dict = ExchangeRateDictionary.objects.first()
        if not exchange_dict or not exchange_dict.currency_exchange_dictionary:
            LOG.warning(
                log_json(
                    msg="no exchange rate dictionary found, defaulting infra_to_cm_rate to 1",
                    infra_currency=infra_currency,
                    cost_model_currency=cost_model_currency,
                )
            )
            return Decimal(1), True

        rates = exchange_dict.currency_exchange_dictionary
        rate = rates.get(infra_currency, {}).get(cost_model_currency)
        if rate is None:
            LOG.warning(
                log_json(
                    msg="exchange rate not found, defaulting to 1",
                    infra_currency=infra_currency,
                    cost_model_currency=cost_model_currency,
                )
            )
            return Decimal(1), True

        return Decimal(str(rate)), True

    def distribute_costs_and_update_ui_summary(self, summary_range: SummaryRangeConfig, use_rtu: bool = False):
        """Distribute costs, optionally aggregate RTU, apply markup, and update UI summaries.

        When use_rtu is True, Phase 4 order per month is:
        markup(daily_summary) -> per-rate distribute -> aggregate -> markup(full) -> UI summary.

        When use_rtu is False (safe default), uses legacy distribution SQL that
        writes directly to daily summary; skips RTU partition ensure, aggregate,
        and markup RTU inserts.

        Markup must run on daily_summary BEFORE distribution because the
        distribution SQL reads infrastructure_markup_cost from daily_summary.
        Without pre-applying markup, infrastructure_markup_cost is 0 and
        OCP-on-cloud infrastructure costs are under-distributed (only raw cost
        is distributed, not raw + markup).  The ORM UPDATE is idempotent so
        running it again after aggregation is safe.

        RTU markup rows (populate_markup_rates_to_usage) are created only in
        the post-aggregation markup call (use_rtu=True) to avoid double-counting
        in the distribution source CTEs.

        Distribution runs per-month so report_period_id resolves correctly for
        each month in a multi-month range.

        All accessor calls within a single month iteration share one
        OCPReportDBAccessor to avoid redundant database connections.

        Args:
            summary_range: Date range configuration for distribution and UI summary.
            use_rtu: When True, run the RTU distribute/aggregate/markup path.
                Caller should pass the result of a single Unleash flag check.
        """
        markup_pct = self._get_markup_percentage()
        cost_model_currency = self._cost_model.currency if self._cost_model else "USD"
        if use_rtu:
            self._ensure_rates_to_usage_partitions(summary_range.start_date, summary_range.end_date)
        for month_range in summary_range.iter_summary_range_by_month():
            infra_to_cm_rate, has_infra_currency = self._get_infra_to_cm_rate(
                cost_model_currency, month_range.start_date, month_range.end_date
            )
            distribution_raw_currency = cost_model_currency if has_infra_currency else None
            with OCPReportDBAccessor(self._schema) as accessor:
                if markup_pct:
                    accessor.populate_markup_cost(
                        markup_pct,
                        month_range.start_date,
                        month_range.end_date,
                        self._cluster_id,
                    )
                month_range = accessor.populate_distributed_cost_sql(
                    month_range,
                    self._provider_uuid,
                    self._distribution_info,
                    infra_to_cm_rate=infra_to_cm_rate,
                    cost_model_currency=cost_model_currency,
                    cost_model_id=self._cost_model_id,
                    use_rtu=use_rtu,
                )
                report_period = accessor.report_periods_for_provider_uuid(self._provider_uuid, month_range.start_date)
                if use_rtu and self._cost_model_id and report_period:
                    t0 = time.monotonic()
                    accessor.aggregate_rates_to_daily_summary(
                        month_range.start_date,
                        month_range.end_date,
                        self._provider_uuid,
                        report_period.id,
                        distribution_raw_currency,
                    )
                    RTU_AGGREGATE_DURATION.labels(provider_type=self._provider.type).observe(time.monotonic() - t0)
                if use_rtu:
                    self._aggregate_full_month_distributions(accessor, month_range, distribution_raw_currency)
                if markup_pct:
                    accessor.populate_markup_cost(
                        markup_pct,
                        month_range.start_date,
                        month_range.end_date,
                        self._cluster_id,
                    )
                if use_rtu and self._cost_model_id:
                    t0 = time.monotonic()
                    accessor.populate_markup_rates_to_usage(
                        month_range.start_date,
                        month_range.end_date,
                        self._provider.uuid,
                        self._cluster_id,
                        self._cost_model_id,
                    )
                    RTU_MARKUP_DURATION.labels(provider_type=self._provider.type).observe(time.monotonic() - t0)
                if use_rtu:
                    # Cost breakdown included: this run wrote the rates_to_usage rows it is built from.
                    accessor.populate_ui_summary_tables(month_range, self._provider_uuid, tables=UI_SUMMARY_TABLES)
                    self._refresh_full_month_windows(accessor, month_range)
                else:
                    # Cost breakdown is built exclusively from rates_to_usage, which this
                    # (legacy) run does not write to. Skip rebuilding it from whatever is
                    # currently there -- if the flag was previously ON for this period, that
                    # would silently rebuild from stale RTU rows -- and clear it instead. See
                    # OCPReportDBAccessor.clear_cost_breakdown_ui_summary_table docstring.
                    accessor.populate_ui_summary_tables(
                        month_range,
                        self._provider_uuid,
                        tables=UI_SUMMARY_TABLES_WITHOUT_COST_BREAKDOWN,
                    )
                    accessor.clear_cost_breakdown_ui_summary_table(
                        self._provider_uuid, month_range.start_date, month_range.end_date
                    )
                if report_period := accessor.report_periods_for_provider_uuid(
                    self._provider_uuid, month_range.summary_start
                ):
                    report_period.derived_cost_datetime = timezone.now()
                    report_period.save()

    def _aggregate_full_month_distributions(self, accessor, month_range: SummaryRangeConfig, raw_currency):
        """Copy full-month distributions' RTU rows into the daily summary for their whole window.

        A full-month distribution (GPU) can cover more than the run's dates: the whole month,
        or the previous month on the 2nd. aggregate_rates_to_daily_summary covers only the
        run's dates (COST-8586).
        """
        for distribution in month_range.full_month_distributions:
            accessor.aggregate_distributed_rates_to_daily_summary(
                distribution["start_date"],
                distribution["end_date"],
                self._provider_uuid,
                distribution["report_period_id"],
                distribution["cost_model_rate_type"],
                raw_currency,
            )

    def _refresh_full_month_windows(self, accessor, month_range: SummaryRangeConfig):
        """Refresh the UI summaries of full-month distribution windows beyond the run's dates (COST-8586)."""
        for window in self._full_month_windows_beyond_run(month_range):
            accessor.populate_ui_summary_tables(window, self._provider_uuid, tables=UI_SUMMARY_TABLES)

    @staticmethod
    def _full_month_windows_beyond_run(month_range: SummaryRangeConfig) -> list[SummaryRangeConfig]:
        """Windows of full-month distributions that reach beyond the run's dates, once each.

        Their daily summary rows changed outside the window populate_ui_summary_tables was
        just called with, so their UI summaries (cost breakdown included) need a refresh.
        """
        windows = []
        seen = set()
        for distribution in month_range.full_month_distributions:
            start, end = distribution["start_date"], distribution["end_date"]
            if start >= month_range.start_date and end <= month_range.end_date:
                continue
            if (start, end) in seen:
                continue
            seen.add((start, end))
            windows.append(
                SummaryRangeConfig(
                    start_date=start, end_date=end, summarize_previous_month=month_range.summarize_previous_month
                )
            )
        return windows

    def _get_markup_percentage(self):
        """Return the markup percentage as a Decimal, or None if no markup configured."""
        with CostModelDBAccessor(
            self._schema, self._provider_uuid, price_list_effective_on=None
        ) as cost_model_accessor:
            markup = cost_model_accessor.markup
            if not markup:
                return None
            raw_value = markup.get("value")
            if not raw_value:
                return None
            value = Decimal(str(raw_value))
            if not value:
                return None
            return value / 100

    def update_summary_cost_model_costs(self, summary_range: SummaryRangeConfig) -> None:
        """Update the OCP summary table with the charge information.

        The ``cost-management.backend.cost_breakdown_rates_to_usage`` Unleash flag
        selects between two pipelines:

        * **Flag ON (RTU path):** usage, monthly, VM, and tag costs write into
          ``rates_to_usage`` (via ``*_rtu.sql`` templates where applicable), then
          ``aggregate_rates_to_daily_summary`` rebuilds daily summary from RTU.
        * **Flag OFF (legacy path):** all cost types write directly to daily
          summary (legacy SQL templates); no RTU insert or aggregate step.

        Args:
            summary_range: Date range configuration for the cost update.

        Returns:
            None

        """
        LOG.info(
            log_json(
                msg="updating cost model costs for provider",
                provider_type=self._provider.type,
                provider_name=self._provider.name,
                provider_uuid=self._provider_uuid,
                cluster_id=self._cluster_id,
            )
        )

        rtu_enabled = is_feature_flag_enabled_by_schema(
            self._schema, COST_BREAKDOWN_RTU_UNLEASH_FLAG, dev_fallback=False
        )

        for month_range in summary_range.iter_summary_range_by_month():
            start_date = month_range.start_date
            end_date = month_range.end_date

            self._load_rates(start_date)

            no_effective_pl = self._price_list_effective_on is not None and not (
                self._infra_rates
                or self._supplementary_rates
                or self._tag_infra_rates
                or self._tag_supplementary_rates
            )

            if rtu_enabled:
                LOG.info(
                    log_json(
                        msg="RTU pipeline path selected",
                        cost_model_id=str(self._cost_model_id) if self._cost_model_id else None,
                        provider_uuid=self._provider_uuid,
                    )
                )
                # RTU path (Phase 3): usage costs write through rates_to_usage,
                # then aggregate_rates_to_daily_summary rebuilds daily summary from RTU.
                if self._cost_model_id and not no_effective_pl:
                    self._update_usage_rates_to_usage(start_date, end_date)
                elif self._cost_model_id:
                    LOG.info(
                        log_json(
                            msg="no effective price list for billing month, cleaning stale RTU rows",
                            provider_uuid=self._provider_uuid,
                            start_date=start_date,
                        )
                    )
                    self._cleanup_stale_rtu_costs(start_date, end_date)
                else:
                    self._cleanup_stale_rtu_costs(start_date, end_date)
            else:
                LOG.info(
                    log_json(
                        msg="Legacy pipeline path selected",
                        cost_model_id=str(self._cost_model_id) if self._cost_model_id else None,
                        provider_uuid=self._provider_uuid,
                    )
                )
                # Legacy path (pre-Phase 3): usage costs write directly to daily summary.
                self._update_usage_costs(start_date, end_date)

            self._update_monthly_cost(start_date, end_date, use_rtu=rtu_enabled)

            if self._tag_infra_rates != {} or self._tag_supplementary_rates != {}:
                self._delete_tag_usage_costs(start_date, end_date, self._provider.uuid)
                self._update_tag_usage_costs(start_date, end_date, use_rtu=rtu_enabled)
                self._update_tag_usage_default_costs(start_date, end_date, use_rtu=rtu_enabled)
                self._update_monthly_tag_based_cost(start_date, end_date, use_rtu=rtu_enabled)
                self._update_node_hour_tag_based_cost(start_date, end_date, use_rtu=rtu_enabled)
                with OCPReportDBAccessor(self._schema) as report_accessor:
                    cluster_params = {
                        "cluster_id": self._cluster_id,
                        "cluster_alias": self._cluster_alias,
                    }
                    report_accessor.populate_tag_based_costs(
                        start_date,
                        end_date,
                        self._provider_uuid,
                        self.metric_to_tag_params_map,
                        cluster_params,
                        cost_model_id=self._cost_model_id,
                        rate_info_map=self._rate_info_map,
                        use_rtu=rtu_enabled,
                    )
            if not (self._tag_infra_rates or self._tag_supplementary_rates):
                self._delete_tag_usage_costs(start_date, end_date, self._provider_uuid)

            self._update_vm_usage_costs(start_date, end_date, use_rtu=rtu_enabled)

            if rtu_enabled:
                # Monthly/tag/VM costs above wrote to rates_to_usage; rebuild the
                # daily summary cost-model rows from those RTU rows.
                self._aggregate_rates_to_daily_summary(start_date, end_date)

            self._update_markup_cost(start_date, end_date, use_rtu=rtu_enabled)

        self.distribute_costs_and_update_ui_summary(summary_range, use_rtu=rtu_enabled)
