#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Update Cost Model Cost info for report summary tables."""
import logging

from api.models import Provider
from api.utils import DateHelper
from koku.cache import invalidate_cache_for_tenant_and_cache_key
from koku.cache import invalidate_view_cache_for_tenant_and_source_type
from koku.cache import TAG_MAPPING_PREFIX
from masu.processor.aws.aws_cost_model_cost_updater import AWSCostModelCostUpdater
from masu.processor.azure.azure_cost_model_cost_updater import AzureCostModelCostUpdater
from masu.processor.gcp.gcp_cost_model_cost_updater import GCPCostModelCostUpdater
from masu.processor.ocp.ocp_cost_model_cost_updater import OCPCostModelCostUpdater
from masu.util.common import SummaryRangeConfig

LOG = logging.getLogger(__name__)


class CostModelCostUpdaterError(Exception):
    """Expired Data Removalerror."""


class CostModelCostUpdater:
    """Update reporting summary tables."""

    def __init__(self, customer_schema, provider_uuid, tracing_id=None):
        """
        Initializer.

        Args:
            customer_schema (str): Schema name for given customer.
            provider_uuid (str): The provider uuid.

        """
        self._schema = customer_schema
        self.tracing_id = tracing_id

        self._provider = Provider.objects.filter(uuid=provider_uuid).first()
        try:
            self._updater = self._set_updater()
        except Exception as err:
            raise CostModelCostUpdaterError(err)

    def _set_updater(self):
        """
        Create the report charge updater object.

        Object is specific to the report provider.

        Args:
            None

        Returns:
            (Object) : Provider-specific report summary updater

        """
        if not self._provider:
            return None

        if not self._provider.setup_complete:
            LOG.debug("Provider setup is not complete, skipping cost model cost updater")
            return None

        if self._provider.type in (Provider.PROVIDER_AWS, Provider.PROVIDER_AWS_LOCAL):
            return AWSCostModelCostUpdater(self._schema, self._provider)
        if self._provider.type in (Provider.PROVIDER_AZURE, Provider.PROVIDER_AZURE_LOCAL):
            return AzureCostModelCostUpdater(self._schema, self._provider)
        if self._provider.type in (Provider.PROVIDER_OCP,):
            return OCPCostModelCostUpdater(self._schema, self._provider)
        if self._provider.type in (Provider.PROVIDER_GCP, Provider.PROVIDER_GCP_LOCAL):
            return GCPCostModelCostUpdater(self._schema, self._provider)

    def update_cost_model_costs(self, start_date=None, end_date=None, previous_month_distribution=None):
        """
        Update usage charge information.

        Args:
            start_date (String) - Start date of range to update derived cost.
            end_date (String) - End date of range to update derived cost.
            previous_month_distribution (bool) - Whether a current-month range also runs the previous
                month's full-month distributions (OCP); None decides by the day of the month.

        Returns:
            None

        """
        dh = DateHelper()
        if start_date is None:
            start_date = dh.this_month_start.date()
        if end_date is None:
            end_date = dh.today.date()
        summary_range = SummaryRangeConfig(
            start_date=start_date, end_date=end_date, previous_month_distribution=previous_month_distribution
        )
        if self._updater:
            self._updater.update_summary_cost_model_costs(summary_range)
            invalidate_view_cache_for_tenant_and_source_type(self._schema, self._provider.type)
            # Invalidate the tag_rate_map for tag mapping
            invalidate_cache_for_tenant_and_cache_key(self._schema, TAG_MAPPING_PREFIX)
