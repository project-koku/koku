#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Tests for Events REST API endpoints (reports, tags, forecasts, resource-types, RBAC, flag gating)."""
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.test.utils import override_settings
from django.urls import reverse
from django_tenants.utils import schema_context
from rest_framework import status
from rest_framework.test import APIClient

from api.iam.test.iam_test_case import IamTestCase
from api.iam.test.iam_test_case import RbacPermissions
from api.provider.models import Provider
from api.report.events.query_handler import EventsReportQueryHandler
from api.utils import DateHelper
from cost_models.models import CostModel
from cost_models.models import CostModelMap
from masu.database.events_report_db_accessor import EventsReportDBAccessor
from masu.processor.events.events_report_summary_updater import EventsReportSummaryUpdater
from reporting.models import TenantAPIProvider
from reporting.provider.all.models import EnabledTagKeys
from reporting.provider.events.models import EventsCostEntryBill
from reporting.provider.events.models import EventsCostEntryLineItemDailySummary
from reporting.provider.events.models import EventsCostSummaryByProjectP
from reporting.provider.events.models import EventsCostSummaryByServiceP
from reporting.provider.events.models import EventsCostSummaryByTenantP
from reporting.provider.events.models import EventsCostSummaryP
from reporting.provider.events.models import EventsUsageSummaryByMeterP


def _events_rbac(overrides=None):
    base = {
        "aws.account": {"read": []},
        "aws.organizational_unit": {"read": []},
        "gcp.account": {"read": []},
        "gcp.project": {"read": []},
        "events.tenant": {"read": []},
        "events.project": {"read": []},
        "azure.subscription_guid": {"read": []},
        "openshift.cluster": {"read": []},
        "openshift.node": {"read": []},
        "openshift.project": {"read": []},
        "cost_model": {"read": [], "write": []},
        "settings": {"read": [], "write": []},
        "sources": {"read": [], "write": []},
    }
    if overrides:
        base.update(overrides)
    return base


class EventsAPITest(IamTestCase):
    """End-to-end tests for /reports/events/*, /tags/events/*, /forecasts/events/*, /resource-types/events-*."""

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.dh = DateHelper()
        self.today = self.dh.today.date()
        self.yesterday = self.today - timedelta(days=1)
        if self.yesterday.month != self.today.month:
            self.yesterday = self.today
        month_start = datetime(self.today.year, self.today.month, 1, tzinfo=timezone.utc)
        next_month = self.dh.next_month_start.replace(tzinfo=timezone.utc)

        self.provider_uuid = uuid4()
        self.events_provider = Provider.objects.create(
            uuid=self.provider_uuid,
            name="Cost Events Test",
            type=Provider.PROVIDER_EVENTS,
            customer=self.customer,
            active=True,
            data_updated_timestamp=self.dh.now_utc,
        )

        with schema_context(self.schema_name):
            self.tenant_provider, _ = TenantAPIProvider.objects.get_or_create(
                uuid=self.provider_uuid,
                defaults={
                    "name": self.events_provider.name,
                    "type": Provider.PROVIDER_EVENTS,
                },
            )
            self.accessor = EventsReportDBAccessor(self.schema_name)
            self.accessor._handle_partitions(
                self.schema_name,
                [
                    EventsCostEntryLineItemDailySummary._meta.db_table,
                    EventsCostSummaryP._meta.db_table,
                    EventsCostSummaryByTenantP._meta.db_table,
                    EventsCostSummaryByProjectP._meta.db_table,
                    EventsCostSummaryByServiceP._meta.db_table,
                    EventsUsageSummaryByMeterP._meta.db_table,
                ],
                month_start.date(),
                self.today,
            )
            self.cost_model = CostModel.objects.create(
                name="Events 10% Markup Test",
                description="Test markup cost model",
                source_type=Provider.PROVIDER_EVENTS,
                markup={"value": "10", "unit": "percent"},
                currency="USD",
            )
            self.cost_model_map = CostModelMap.objects.create(
                provider_uuid=self.provider_uuid,
                cost_model=self.cost_model,
            )
            self.bill = EventsCostEntryBill.objects.create(
                billing_period_start=month_start,
                billing_period_end=next_month,
                provider=self.tenant_provider,
            )
            EnabledTagKeys.objects.get_or_create(
                key="env",
                provider_type=Provider.PROVIDER_EVENTS,
                defaults={"enabled": True},
            )
            EnabledTagKeys.objects.get_or_create(
                key="team",
                provider_type=Provider.PROVIDER_EVENTS,
                defaults={"enabled": True},
            )
            EnabledTagKeys.objects.get_or_create(
                key="hidden_key",
                provider_type=Provider.PROVIDER_EVENTS,
                defaults={"enabled": False},
            )

            rows = [
                EventsCostEntryLineItemDailySummary(
                    cost_entry_bill=self.bill,
                    source_uuid=self.provider_uuid,
                    usage_start=self.today,
                    usage_end=self.today,
                    tenant_id="tenant-alpha",
                    tenant_name="Alpha Org",
                    project_id="proj-ai",
                    project_name="AI Platform",
                    user_id="alice@example.com",
                    service="compute_instance",
                    meter="compute",
                    catalog_item="cat-rhel-9",
                    instance_type="standard-4-8",
                    resource_id="vm-001",
                    resource_name="vm-alpha-1",
                    cluster_id="cluster-01",
                    deployment="eu-west-1",
                    cost_type="Infrastructure",
                    usage_amount=Decimal("3600.000000000"),
                    unit="seconds",
                    raw_cost=Decimal("10.000000000000000"),
                    markup_cost=Decimal("1.000000000000000"),
                    currency="USD",
                    tags={"env": "prod", "team": "ml"},
                    entry_count=60,
                ),
                # Signed negative backdated adjustment in Infrastructure
                EventsCostEntryLineItemDailySummary(
                    cost_entry_bill=self.bill,
                    source_uuid=self.provider_uuid,
                    usage_start=self.today,
                    usage_end=self.today,
                    tenant_id="tenant-alpha",
                    tenant_name="Alpha Org",
                    project_id="proj-ai",
                    project_name="AI Platform",
                    user_id="alice@example.com",
                    service="compute_instance",
                    meter="compute",
                    catalog_item="cat-rhel-9",
                    instance_type="standard-4-8",
                    resource_id="vm-001",
                    resource_name="vm-alpha-1",
                    cluster_id="cluster-01",
                    deployment="eu-west-1",
                    cost_type="Infrastructure",
                    usage_amount=Decimal("-600.000000000"),
                    unit="seconds",
                    raw_cost=Decimal("-2.000000000000000"),
                    markup_cost=Decimal("-0.200000000000000"),
                    currency="USD",
                    tags={"env": "prod", "team": "ml"},
                    entry_count=1,
                ),
                # Supplementary MaaS row for second tenant/project
                EventsCostEntryLineItemDailySummary(
                    cost_entry_bill=self.bill,
                    source_uuid=self.provider_uuid,
                    usage_start=self.yesterday,
                    usage_end=self.yesterday,
                    tenant_id="tenant-beta",
                    tenant_name="Beta Corp",
                    project_id="proj-llm",
                    project_name="LLM Inference",
                    user_id="bob@example.com",
                    service="maas_inference",
                    meter="maas_tokens_in",
                    catalog_item="cat-granite-8b",
                    instance_type="gpu-a100",
                    resource_id="model-001",
                    resource_name="granite-8b",
                    cluster_id=None,
                    deployment="us-east-1",
                    cost_type="Supplementary",
                    usage_amount=Decimal("5000.000000000"),
                    unit="tokens",
                    raw_cost=Decimal("5.000000000000000"),
                    markup_cost=Decimal("0.500000000000000"),
                    currency="USD",
                    tags={"env": "staging"},
                    entry_count=10,
                ),
            ]
            EventsCostEntryLineItemDailySummary.objects.bulk_create(rows)

        updater = EventsReportSummaryUpdater(self.schema_name, self.events_provider, None)
        updater.update_summary_tables(self.yesterday, self.today)

    def tearDown(self):
        with schema_context(self.schema_name):
            CostModelMap.objects.filter(provider_uuid=self.provider_uuid).delete()
            CostModel.objects.filter(uuid=self.cost_model.uuid).delete()
        self.events_provider.delete()
        super().tearDown()

    def _get(self, url_name, query="", kwargs=None, headers=None):
        url = reverse(url_name, kwargs=kwargs) + query
        return self.client.get(url, **(headers or self.headers))

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_costs_total_infra_supplementary_and_negative_adjustment(self):
        """Costs endpoint splits infrastructure vs supplementary and preserves negative adjustments."""
        resp = self._get("reports-events-costs", "?filter[time_scope_units]=month&filter[time_scope_value]=-1")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        total = resp.json()["meta"]["total"]
        # Infra: (10 - 2) raw = 8, (1 - 0.2) markup = 0.8, total = 8.8
        self.assertAlmostEqual(total["infrastructure"]["raw"]["value"], 8.0, places=4)
        self.assertAlmostEqual(total["infrastructure"]["markup"]["value"], 0.8, places=4)
        self.assertAlmostEqual(total["infrastructure"]["total"]["value"], 8.8, places=4)
        # Supplementary: 5 raw, 0.5 markup, 5.5 total
        self.assertAlmostEqual(total["supplementary"]["raw"]["value"], 5.0, places=4)
        self.assertAlmostEqual(total["supplementary"]["markup"]["value"], 0.5, places=4)
        self.assertAlmostEqual(total["supplementary"]["total"]["value"], 5.5, places=4)
        # Combined total: 13 raw, 1.3 markup, 14.3 total
        self.assertAlmostEqual(total["cost"]["raw"]["value"], 13.0, places=4)
        self.assertAlmostEqual(total["cost"]["markup"]["value"], 1.3, places=4)
        self.assertAlmostEqual(total["cost"]["total"]["value"], 14.3, places=4)

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_costs_group_by_all_dimensions(self):
        """Every supported group_by dimension returns 200 with grouped items."""
        dimensions = [
            "tenant",
            "project",
            "service",
            "meter",
            "catalog_item",
            "instance_type",
            "deployment",
            "user",
            "tag:env",
        ]
        for dim in dimensions:
            with self.subTest(group_by=dim):
                resp = self._get(
                    "reports-events-costs",
                    f"?group_by[{dim}]=*&filter[resolution]=monthly&filter[time_scope_value]=-1",
                )
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                data = resp.json()["data"]
                self.assertTrue(len(data) >= 1)

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_costs_filter_and_exclude_and_delta_and_csv(self):
        """Filter, exclude, delta=cost, and text/csv export all succeed."""
        resp = self._get(
            "reports-events-costs",
            "?filter[catalog_item]=cat-rhel-9&delta=cost&filter[resolution]=monthly&filter[time_scope_value]=-1",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertAlmostEqual(resp.json()["meta"]["total"]["cost"]["raw"]["value"], 8.0, places=4)
        self.assertIn("delta", resp.json()["meta"])

        excl = self._get(
            "reports-events-costs",
            "?exclude[tenant]=Alpha&filter[resolution]=monthly&filter[time_scope_value]=-1",
        )
        self.assertEqual(excl.status_code, status.HTTP_200_OK)
        self.assertAlmostEqual(excl.json()["meta"]["total"]["cost"]["raw"]["value"], 5.0, places=4)

        csv_headers = {**self.headers, "HTTP_ACCEPT": "text/csv"}
        csv_resp = self._get(
            "reports-events-costs",
            "?group_by[service]=*&filter[resolution]=monthly&filter[time_scope_value]=-1",
            headers=csv_headers,
        )
        self.assertEqual(csv_resp.status_code, status.HTTP_200_OK)
        self.assertIn("text/csv", csv_resp["Content-Type"])
        self.assertIn("compute_instance", csv_resp.content.decode("utf-8"))

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_usage_endpoint_returns_signed_usage_and_units(self):
        """Usage endpoint aggregates net signed usage per meter."""
        resp = self._get(
            "reports-events-usage",
            "?group_by[meter]=*&filter[service]=compute_instance"
            "&filter[resolution]=monthly&filter[time_scope_value]=-1",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        total = resp.json()["meta"]["total"]
        # 3600 - 600 = 3000 seconds
        self.assertAlmostEqual(total["usage"]["value"], 3000.0, places=4)
        self.assertEqual(total["usage"]["units"], "seconds")

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_tags_and_tag_key_endpoints(self):
        """Tags endpoints expose enabled tag keys and values."""
        resp = self._get("events-tags", "?filter[time_scope_value]=-1&key_only=true")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn("env", resp.json()["data"])
        self.assertNotIn("hidden_key", resp.json()["data"])

        key_resp = self._get("events-tags-key", "?filter[time_scope_value]=-1", kwargs={"key": "env"})
        self.assertEqual(key_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(sorted(key_resp.json()["data"]), ["prod", "staging"])

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_forecast_endpoint(self):
        """Forecast endpoint returns HTTP 200 with standard envelope."""
        resp = self._get("events-cost-forecasts")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertIn("data", resp.json())

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_resource_types_endpoints_and_discovery(self):
        """All 7 resource-type endpoints and /resource-types/ discovery return expected values."""
        expected = {
            "events-tenants": ["tenant-alpha", "tenant-beta"],
            "events-projects": ["proj-ai", "proj-llm"],
            "events-services": ["compute_instance", "maas_inference"],
            "events-meters": ["compute", "maas_tokens_in"],
            "events-catalog-items": ["cat-granite-8b", "cat-rhel-9"],
            "events-instance-types": ["gpu-a100", "standard-4-8"],
            "events-users": ["alice@example.com", "bob@example.com"],
        }
        for name, values in expected.items():
            with self.subTest(endpoint=name):
                resp = self._get(name)
                self.assertEqual(resp.status_code, status.HTTP_200_OK)
                got = [item["value"] for item in resp.json()["data"]]
                self.assertEqual(got, values)

        bad_resp = self._get("events-tenants", "?unsupported=1")
        self.assertEqual(bad_resp.status_code, status.HTTP_400_BAD_REQUEST)

        disc = self._get("resource-types")
        self.assertEqual(disc.status_code, status.HTTP_200_OK)
        rt_values = {item["value"] for item in disc.json()["data"]}
        self.assertIn("events.tenant", rt_values)
        self.assertIn("events.project", rt_values)

    @override_settings(ONPREM=True, COST_EVENTS_URL="")
    def test_feature_flag_off_onprem_returns_404_and_hides_resource_types(self):
        """When ONPREM=True and COST_EVENTS_URL is empty, all Events endpoints return 404."""
        for name in (
            "reports-events-costs",
            "reports-events-usage",
            "events-tags",
            "events-cost-forecasts",
            "events-tenants",
            "events-projects",
            "events-services",
            "events-meters",
            "events-catalog-items",
            "events-instance-types",
            "events-users",
        ):
            with self.subTest(endpoint=name):
                self.assertEqual(self._get(name).status_code, status.HTTP_404_NOT_FOUND)

        disc = self._get("resource-types")
        self.assertEqual(disc.status_code, status.HTTP_200_OK)
        rt_values = {item["value"] for item in disc.json()["data"]}
        self.assertNotIn("events.tenant", rt_values)
        self.assertNotIn("events.project", rt_values)

    @override_settings(ONPREM=False)
    def test_feature_flag_off_saas_returns_404(self):
        """When ONPREM=False and Unleash flag is False, Events endpoints return 404."""
        with patch("api.common.permissions.events_access.is_events_source_enabled", return_value=False):
            self.assertEqual(self._get("reports-events-costs").status_code, status.HTTP_404_NOT_FOUND)

    @RbacPermissions(_events_rbac())
    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_rbac_no_access_returns_403(self):
        """Users without events.tenant or events.project permission get 403."""
        self.assertEqual(self._get("reports-events-costs").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._get("events-tags").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._get("events-cost-forecasts").status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._get("events-tenants").status_code, status.HTTP_403_FORBIDDEN)

        ua = self._get("user-access", "?type=events")
        self.assertEqual(ua.status_code, status.HTTP_200_OK)
        self.assertFalse(ua.json()["data"])

    @RbacPermissions(_events_rbac({"events.tenant": {"read": ["tenant-alpha"]}}))
    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_rbac_tenant_scoped_user_sees_only_allowed_tenant(self):
        """Tenant-scoped RBAC filters cost report and resource-types to tenant-alpha."""
        resp = self._get("reports-events-costs", "?filter[resolution]=monthly&filter[time_scope_value]=-1")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertAlmostEqual(resp.json()["meta"]["total"]["cost"]["raw"]["value"], 8.0, places=4)

        rt = self._get("events-tenants")
        self.assertEqual([item["value"] for item in rt.json()["data"]], ["tenant-alpha"])

        ua = self._get("user-access", "?type=events")
        self.assertTrue(ua.json()["data"])

    @RbacPermissions(_events_rbac({"events.project": {"read": ["proj-llm"]}}))
    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_rbac_project_scoped_user_sees_only_allowed_project_and_tenant(self):
        """Project-scoped user accesses reports and /events-tenants/ without FieldError."""
        resp = self._get("reports-events-costs", "?filter[resolution]=monthly&filter[time_scope_value]=-1")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertAlmostEqual(resp.json()["meta"]["total"]["cost"]["raw"]["value"], 5.0, places=4)

        tenants_resp = self._get("events-tenants")
        self.assertEqual(tenants_resp.status_code, status.HTTP_200_OK)
        self.assertEqual([item["value"] for item in tenants_resp.json()["data"]], ["tenant-beta"])

        projects_resp = self._get("events-projects")
        self.assertEqual([item["value"] for item in projects_resp.json()["data"]], ["proj-llm"])

    @override_settings(ONPREM=True, COST_EVENTS_URL="http://cost-event-consumer:8020")
    def test_query_table_selection_uses_lean_summary_tables(self):
        """Verify UI summary table routing and daily_summary fallback for catalog_item/user."""
        from api.report.events.view import EventsCostView

        cases = [
            ("", EventsCostSummaryP),
            ("group_by[tenant]=*", EventsCostSummaryByTenantP),
            ("group_by[project]=*", EventsCostSummaryByProjectP),
            ("group_by[service]=*", EventsCostSummaryByServiceP),
            ("group_by[meter]=*", EventsUsageSummaryByMeterP),
            ("group_by[catalog_item]=*", EventsCostEntryLineItemDailySummary),
            ("group_by[user]=*", EventsCostEntryLineItemDailySummary),
            ("group_by[tenant]=*&group_by[project]=*", EventsCostEntryLineItemDailySummary),
        ]
        for qs, expected_model in cases:
            with self.subTest(qs=qs):
                url = f"?{qs}" if qs else ""
                params = self.mocked_query_params(url, EventsCostView)
                handler = EventsReportQueryHandler(params)
                self.assertIs(handler.query_table, expected_model)
