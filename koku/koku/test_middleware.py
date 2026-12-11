#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test the project middleware."""
import base64
import copy
import json
import logging
import sys
import threading
import time
from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import patch

from cachetools import TTLCache
from django.conf import settings
from django.core.cache import caches
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.utils import IntegrityError
from django.db.utils import OperationalError
from django.db.utils import ProgrammingError
from django.http import JsonResponse
from django.test.utils import CaptureQueriesContext
from django.test.utils import override_settings
from django.urls import reverse
from faker import Faker
from requests.exceptions import ConnectionError
from rest_framework import status
from rest_framework.test import APIClient

from api.common import RH_IDENTITY_HEADER
from api.iam.models import Customer
from api.iam.models import Tenant
from api.iam.models import User
from api.iam.test.iam_test_case import IamTestCase
from koku import middleware as MD
from koku.cache import CacheEnum
from koku.middleware import _extract_masu_admin_token
from koku.middleware import _path_after_api_prefix
from koku.middleware import capture_soft_timeout_exception
from koku.middleware import check_masu_admin_token
from koku.middleware import HttpResponseUnauthorizedRequest
from koku.middleware import IdentityHeaderMiddleware
from koku.middleware import KokuTenantMiddleware
from koku.middleware import KokuTenantSchemaExistsMiddleware
from koku.middleware import RequestTimeoutError
from koku.middleware import RequestTimeoutMiddleware
from koku.middleware import RequestTimingMiddleware
from koku.middleware import requires_masu_admin_token
from koku.middleware import sentry_before_send
from koku.test_rbac import mocked_requests_get_500_text


class KokuTenantSchemaExistsMiddlewareTest(IamTestCase):
    def test_process_exception_empty_response(self):
        """Assert that an exception raised for a non-existent Tenant returns empty result set."""
        mock_request = MagicMock(user=Mock(customer=Mock(schema_name="nope")))
        result = KokuTenantSchemaExistsMiddleware(Mock()).process_exception(mock_request, Exception())
        self.assertIsInstance(result, JsonResponse)

    def test_process_exception_not_empty_response(self):
        """Assert that an exception raised for a valid tenant does not return emtpy result set."""
        mock_request = self.request_context["request"]
        result = KokuTenantSchemaExistsMiddleware(Mock()).process_exception(mock_request, Exception())
        self.assertIsNone(result)

    @patch("koku.middleware.schema_exists", return_value=False)
    def test_process_exception_schema_not_yet_created(self, _mock_schema_exists):
        """Assert empty result set when Tenant exists but PG schema is not yet created."""
        mock_request = self.request_context["request"]
        result = KokuTenantSchemaExistsMiddleware(Mock()).process_exception(mock_request, ProgrammingError())
        self.assertIsInstance(result, JsonResponse)

    @patch("koku.middleware.schema_exists", return_value=False)
    def test_process_exception_non_programming_error_not_intercepted(self, _mock_schema_exists):
        """Assert that non-ProgrammingError exceptions are not intercepted when PG schema is missing."""
        mock_request = self.request_context["request"]
        result = KokuTenantSchemaExistsMiddleware(Mock()).process_exception(mock_request, Exception())
        self.assertIsNone(result)


class KokuTenantMiddlewareTest(IamTestCase):
    """Tests against the koku tenant middleware."""

    def setUp(self):
        """Set up middleware tests."""
        super().setUp()
        self.request = copy.deepcopy(self.request_context["request"])
        self.request.path = "/api/v1/tags/aws/"
        mock_get_response = Mock()
        self.middleware = KokuTenantMiddleware(mock_get_response)

    def test_get_tenant_from_cache(self):
        """Test that a tenant is returned when exists in tenant_cache"""
        tenant = MagicMock()
        tenant.schema_name = self.schema_name
        mock_request = self.request
        tenant_username = mock_request.user.username
        KokuTenantMiddleware.tenant_cache[tenant_username] = tenant

        with patch("koku.middleware.KokuTenantMiddleware.tenant_cache.get") as mock_cache_get:
            mock_cache_get.return_value = tenant
            result = self.middleware._get_tenant(mock_request)

        self.assertEqual(result, tenant)
        self.assertEqual(result.schema_name, tenant.schema_name)

    def test_get_tenant_from_db(self):
        """Test that a tenant is returned when exists in Tenant database"""
        mock_request = self.request
        result = self.middleware._get_tenant(mock_request)
        self.assertIsNotNone(result)
        self.assertEqual(result.schema_name, self.schema_name)

    def test_get_tenant_with_no_user(self):
        """Test that a 401 is returned."""
        mock_request = self.request
        mock_request.user = None
        result = self.middleware.process_request(mock_request)
        self.assertIsInstance(result, HttpResponseUnauthorizedRequest)

    def test_get_tenant_user_not_found(self):
        """Test that a 401 is returned."""
        mock_user = Mock(spec=["not-username"])
        mock_request = Mock(path="/api/v1/tags/aws/", user=mock_user)
        result = self.middleware.process_request(mock_request)
        self.assertIsInstance(result, HttpResponseUnauthorizedRequest)

    @patch("koku.rbac.RbacService.get_access_for_user")
    def test_process_request_user_access_no_permissions(self, get_access_mock):
        """Test PermissionDenied is not raised for user-access calls"""
        get_access_mock.return_value = {}
        mock_request = self.request
        mock_request.path = reverse("user-access")
        try:
            self.middleware.process_request(mock_request)
        except PermissionDenied:
            self.fail("test raised PermissionDenied")

    @patch("koku.rbac.RbacService.get_access_for_user")
    def test_process_request_denied(self, get_access_mock):
        """Test PermissionDenied is raised for non-user-access calls"""
        get_access_mock.return_value = {}
        mock_request = self.request
        with self.assertRaises(PermissionDenied):
            _ = self.middleware.process_request(mock_request)

    @patch("koku.middleware.KokuTenantMiddleware.tenant_cache", TTLCache(5, 1))
    def test_tenant_caching(self):
        """Test that the tenant cache is successfully storing and expiring."""
        # Check that the cache is initially empty
        self.assertEqual(KokuTenantMiddleware.tenant_cache.currsize, 0)

        mock_request = self.request
        self.middleware._get_tenant(mock_request)

        self.assertEqual(KokuTenantMiddleware.tenant_cache.currsize, 1)
        time.sleep(1.1)  # Wait more than the ttl
        self.assertEqual(KokuTenantMiddleware.tenant_cache.currsize, 0)


class IdentityHeaderMiddlewareTest(IamTestCase):
    """Tests against the koku tenant middleware."""

    def setUp(self):
        """Set up middleware tests."""
        super().setUp()
        self.request = self.request_context["request"]
        self.request.path = "/api/v1/tags/aws/"
        self.request.META["QUERY_STRING"] = ""
        self.mock_get_response = Mock()

    def test_process_status(self):
        """Test that the request gets a user."""
        mock_request = Mock(path="/api/v1/status/")
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)
        self.assertTrue(hasattr(mock_request, "user"))

    def test_process_not_status(self):
        """Test that the customer, tenant and user are created."""
        mock_request = self.request
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)
        self.assertTrue(hasattr(mock_request, "user"))
        customer = Customer.objects.get(account_id=self.customer.account_id)
        self.assertIsNotNone(customer)
        user = User.objects.get(username=self.user_data["username"])
        self.assertIsNotNone(user)
        tenant = Tenant.objects.get(schema_name=self.schema_name)
        self.assertIsNotNone(tenant)

    @patch("koku.middleware.IdentityHeaderMiddleware.customer_cache", TTLCache(5, 0.1))
    @patch("koku.middleware.USER_CACHE", TTLCache(5, 0.1))
    def test_process_not_status_caching(self):
        """Test that the customer, tenant and user are created and cached"""
        mock_request = self.request
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        self.assertEqual(MD.USER_CACHE.currsize, 0)
        self.assertEqual(MD.USER_CACHE.maxsize, 5)  # Confirm that the size of the mocked user cache has been updated
        self.assertEqual(IdentityHeaderMiddleware.customer_cache.currsize, 0)
        middleware.process_request(mock_request)  # Adds 1 to the customer and user cache
        self.assertTrue(hasattr(mock_request, "user"))
        self.assertEqual(IdentityHeaderMiddleware.customer_cache.currsize, 1)
        self.assertEqual(MD.USER_CACHE.currsize, 1)
        middleware.process_request(mock_request)  # make the same request again and do not see any cache changes
        self.assertEqual(IdentityHeaderMiddleware.customer_cache.currsize, 1)
        self.assertEqual(MD.USER_CACHE.currsize, 1)
        customer = Customer.objects.get(account_id=self.customer.account_id)
        self.assertIsNotNone(customer)
        user = User.objects.get(username=self.user_data["username"])
        self.assertIsNotNone(user)
        time.sleep(0.2)  # Wait for the ttl
        self.assertEqual(IdentityHeaderMiddleware.customer_cache.currsize, 0)
        self.assertEqual(MD.USER_CACHE.currsize, 0)

    def test_process_no_customer(self):
        """Test that the customer, tenant and user are not created."""
        customer = self._create_customer_data()
        user_data = self._create_user_data()
        account_id = "99999"
        del customer["account_id"]
        del customer["org_id"]
        request_context = self._create_request_context(customer, user_data, create_customer=False, create_user=False)
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)
        self.assertTrue(hasattr(mock_request, "user"))
        with self.assertRaises(Customer.DoesNotExist):
            customer = Customer.objects.get(account_id=account_id)

        with self.assertRaises(User.DoesNotExist):
            User.objects.get(username=user_data["username"])

    def test_process_customer_new_account_id(self):
        """Test that a customer that later recieves an account_id is updated appropriately."""
        org_id = "88888"
        account_id = "88888888"
        # create customer initially without an account_id
        customer = self._create_customer_data(account=None, org_id=org_id)
        user_data = self._create_user_data()
        request_context = self._create_request_context(customer, user_data, create_customer=True, create_user=False)
        mock_request = request_context["request"]
        mock_request.META["QUERY_STRING"] = ""
        mock_request.path = "/api/v1/tags/aws/"
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)
        self.assertTrue(hasattr(mock_request, "user"))
        customer = Customer.objects.get(org_id=org_id)
        self.assertIsNone(customer.account_id)

        # send another request with the new account_id and ensure it is updated
        customer = self._create_customer_data(account=account_id, org_id=org_id)
        request_context = self._create_request_context(customer, user_data, create_customer=False, create_user=False)
        mock_request = request_context["request"]
        mock_request.META["QUERY_STRING"] = ""
        mock_request.path = "/api/v1/tags/aws/"
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)
        customer = Customer.objects.get(org_id=org_id)
        self.assertEqual(customer.account_id, account_id)

    def test_race_condition_customer(self):
        """Test case where another request may create the customer in a race condition."""
        customer = self._create_customer_data()
        account_id = customer["account_id"]
        org_id = customer["org_id"]
        orig_cust = IdentityHeaderMiddleware.create_customer(account_id, org_id, "POST")
        dup_cust = IdentityHeaderMiddleware.create_customer(account_id, org_id, "POST")
        self.assertEqual(orig_cust, dup_cust)

    @patch("koku.middleware.IdentityHeaderMiddleware.customer_cache", TTLCache(5, 0.1))
    @patch("koku.middleware.USER_CACHE", TTLCache(5, 0.1))
    @patch("koku.rbac.RbacService.get_access_for_user", return_value={})
    def test_user_cache_hit_syncs_customer_after_get_then_write(self, _get_access_mock):
        """USER_CACHE hit must sync customer after GET leaves an unsaved instance cached."""
        org_id = "7962001"
        account_id = "7962001"
        customer_data = self._create_customer_data(account=account_id, org_id=org_id)
        user_data = self._create_user_data()
        request_context = self._create_request_context(
            customer_data, user_data, create_customer=False, create_user=False
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""
        middleware = IdentityHeaderMiddleware(self.mock_get_response)

        mock_request.method = "GET"
        middleware.process_request(mock_request)
        self.assertIsNone(mock_request.user.customer.pk)
        self.assertFalse(Customer.objects.filter(org_id=org_id).exists())

        mock_request.method = "DELETE"
        middleware.process_request(mock_request)
        persisted = Customer.objects.get(org_id=org_id)
        self.assertIsNotNone(mock_request.user.customer.pk)
        self.assertEqual(mock_request.user.customer.pk, persisted.pk)

        user_key = f"{org_id}_{user_data['username']}"
        self.assertEqual(MD.USER_CACHE[user_key].customer.pk, persisted.pk)

    def test_create_customer_get_does_not_persist(self):
        """GET/HEAD must not persist a Customer for a brand-new org (COST-5198)."""
        org_id = "7962002"
        account_id = "7962002"
        for method in ("GET", "HEAD"):
            with self.subTest(method=method):
                Customer.objects.filter(org_id=org_id).delete()
                customer = IdentityHeaderMiddleware.create_customer(account_id, org_id, method)
                self.assertIsNone(customer.pk)
                self.assertFalse(Customer.objects.filter(org_id=org_id).exists())

    @override_settings(CACHES={CacheEnum.rbac: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
    @patch("koku.rbac.RbacService.get_access_for_user")
    def test_process_non_admin(self, get_access_mock):
        """Test case for process_request as a non-admin user."""
        mock_access = {
            "aws.account": {"read": ["999999999999"]},
            "gcp.account": {"read": ["999999999999"]},
            "gcp.project": {"read": ["999999999999"]},
            "openshift.cluster": {"read": ["999999999999"]},
            "openshift.node": {"read": ["999999999999"]},
            "openshift.project": {"read": ["999999999999"]},
            "provider": {"read": ["999999999999"], "write": []},
            "cost_model": {"read": ["999999999999"], "write": []},
        }
        get_access_mock.return_value = mock_access

        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=False
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""

        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)

        user_uuid = mock_request.user.uuid
        org_id = customer.get("org_id")
        cache = caches[CacheEnum.rbac]
        cache_key = f"{user_uuid}_{org_id}"
        self.assertEqual(cache.get(cache_key), mock_access)

        middleware.process_request(mock_request)
        cache = caches[CacheEnum.rbac]
        self.assertEqual(cache.get(cache_key), mock_access)

    def test_process_not_entitled(self):
        """Test that the a request cannot be made if not entitled."""
        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=True, is_cost_management=False
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""

        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        with self.assertRaises(PermissionDenied):
            middleware.process_request(mock_request)

    def test_process_malformed_header(self):
        """Test that malformed header in request results in 403."""
        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=True, is_cost_management=False
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["HTTP_X_RH_IDENTITY"] = "not a header"

        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        with self.assertRaises(PermissionDenied):
            middleware.process_request(mock_request)

    def test_process_beta_url_path(self):
        """Test that user beta flag is True for beta url path."""
        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=True, is_cost_management=True
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""
        mock_request.META["HTTP_REFERER"] = "http://cost.com/beta/report"

        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)
        self.assertTrue(mock_request.user.beta)

    def test_process_non_beta_url_path(self):
        """Test that user non-beta flag is False for beta url path."""
        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=True, is_cost_management=True
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""
        mock_request.META["HTTP_REFERER"] = "http://cost.com/report"

        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)
        self.assertFalse(mock_request.user.beta)

    @patch("koku.middleware.IdentityHeaderMiddleware.customer_cache", TTLCache(5, 3))
    def test_process_operational_error_return_424(self):
        """Test OperationalError causes 424 Reponse."""
        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=True, is_cost_management=True
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""

        with patch("koku.middleware.Customer.objects") as mock_customer:
            mock_customer.filter.side_effect = OperationalError

            middleware = IdentityHeaderMiddleware(self.mock_get_response)
            response = middleware.process_request(mock_request)
            self.assertEqual(response.status_code, status.HTTP_424_FAILED_DEPENDENCY)

    @patch("koku.rbac.requests.get", side_effect=ConnectionError("test exception"))
    def test_rbac_connection_error_return_424(self, mocked_get):
        """Test RbacConnectionError causes 424 Reponse."""
        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=False, is_cost_management=True
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""

        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        response = middleware.process_request(mock_request)
        self.assertEqual(response.status_code, status.HTTP_424_FAILED_DEPENDENCY)
        mocked_get.assert_called()

    @patch("koku.rbac.requests.get", side_effect=mocked_requests_get_500_text)
    def test_rbac_500_response_return_424(self, mocked_get):
        """Test 500 RBAC response causes 424 Reponse."""
        user_data = self._create_user_data()
        customer = self._create_customer_data()
        request_context = self._create_request_context(
            customer, user_data, create_customer=True, create_tenant=True, is_admin=False, is_cost_management=True
        )
        mock_request = request_context["request"]
        mock_request.path = "/api/v1/tags/aws/"
        mock_request.META["QUERY_STRING"] = ""

        middleware = IdentityHeaderMiddleware(self.mock_get_response)

        response = middleware.process_request(mock_request)
        self.assertEqual(response.status_code, status.HTTP_424_FAILED_DEPENDENCY)
        mocked_get.assert_called()

    @override_settings(DEVELOPMENT=True)
    def test_process_developer_identity(self):
        """Test that process_request() passes-through a custom identity."""
        fake = Faker()

        identity = {
            "identity": {
                "account_number": str(fake.pyint()),
                "org_id": str(fake.pyint()),
                "type": "User",
                "user": {
                    "username": fake.word(),
                    "email": fake.email(),
                    "is_org_admin": False,
                    "access": {
                        "aws.account": {"read": ["1234567890AB", "234567890AB1"]},
                        "azure.subscription_guid": {"read": ["*"]},
                    },
                },
            },
            "entitlements": {"cost_management": {"is_entitled": True}},
        }

        mock_request = Mock(path="/api/v1/reports/azure/costs/", META={"QUERY_STRING": ""})

        user = Mock(
            access={
                "aws.account": {"read": ["1234567890AB", "234567890AB1"]},
                "azure.subscription_guid": {"read": ["*"]},
            },
            username=fake.word(),
            email=fake.email(),
            admin=False,
            customer=Mock(account_id=fake.pyint()),
            req_id="DEVELOPMENT",
        )

        mock_request.user = user
        mock_request.META[RH_IDENTITY_HEADER] = base64.b64encode(json.dumps(identity).encode("utf-8"))

        logging.disable(logging.NOTSET)
        with self.assertLogs(logger="koku.middleware", level=logging.WARNING):
            middleware = IdentityHeaderMiddleware(self.mock_get_response)
            middleware.process_request(mock_request)

    @override_settings(DEVELOPMENT=True)
    def test_process_service_account_identity(self):
        """Test that process_request() passes-through a custom identity."""
        fake = Faker()

        identity = {
            "identity": {
                "account_number": str(fake.pyint()),
                "org_id": str(fake.pyint()),
                "type": "ServiceAccount",
                "service_account": {
                    "username": fake.word(),
                    "client_id": fake.word(),
                },
            },
            "entitlements": {"cost_management": {"is_entitled": True}},
        }

        mock_request = Mock(path="/api/v1/reports/azure/costs/", META={"QUERY_STRING": ""})

        user = Mock(
            access={
                "aws.account": {"read": ["1234567890AB", "234567890AB1"]},
                "azure.subscription_guid": {"read": ["*"]},
            },
            username=fake.word(),
            email="",
            admin=False,
            customer=Mock(account_id=fake.pyint()),
            req_id="DEVELOPMENT",
        )

        mock_request.user = user
        mock_request.META[RH_IDENTITY_HEADER] = base64.b64encode(json.dumps(identity).encode("utf-8"))
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        middleware.process_request(mock_request)

    REPORTING_ACCOUNT = {
        "username": "cost-mgmt-operator",
        "client_id": "cost-mgmt-operator",
        "issuer": "https://keycloak.example/realms/kubernetes",
        "subject": "reporting-subject",
    }

    def _identity_request(self, token_type, **principal):
        """Return the test request with the given gateway principal in the identity header."""
        original = self.request.META[RH_IDENTITY_HEADER]
        self.addCleanup(self.request.META.__setitem__, RH_IDENTITY_HEADER, original)
        header = json.loads(base64.b64decode(original))
        identity = header["identity"]
        identity["type"] = token_type
        identity.pop("user", None)
        identity.pop("service_account", None)
        if token_type == "User":
            identity["user"] = {
                "username": principal["username"],
                "email": "person@example.com",
                "is_org_admin": False,
            }
        else:
            identity["service_account"] = principal
        self.request.META[RH_IDENTITY_HEADER] = base64.b64encode(json.dumps(header).encode())
        return self.request

    @patch("koku.middleware.IdentityHeaderMiddleware.customer_cache", TTLCache(5, 30))
    @patch("koku.middleware.USER_CACHE", TTLCache(5, 30))
    @patch("koku.middleware.IdentityHeaderMiddleware._get_access")
    def test_onprem_reporting_service_account_never_reuses_human_access(self, get_access):
        """A bound reporting token gets its own User and RBAC cache entry, even with a human's username."""
        rbac_cache = {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "reporting-binding"}
        self.enterContext(override_settings(ONPREM=True, CACHES={**settings.CACHES, CacheEnum.rbac: rbac_cache}))
        caches[CacheEnum.rbac].clear()
        human_access = {"cost_model": {"read": ["*"], "write": ["*"]}}
        reporting_access = {"cost_model": {"read": [], "write": []}}
        get_access.side_effect = [human_access, reporting_access, {}]
        middleware = IdentityHeaderMiddleware(self.mock_get_response)

        middleware.process_request(self._identity_request("User", username="cost-mgmt-operator"))
        human = self.request.user
        self.assertEqual(human.access, human_access)

        for _ in range(2):
            middleware.process_request(self._identity_request("ServiceAccount", **self.REPORTING_ACCOUNT))
            self.assertIsNot(self.request.user, human)
            self.assertEqual(self.request.user.access, reporting_access)
        self.assertEqual(get_access.call_count, 2)
        self.assertEqual(list(MD.USER_CACHE.values()), [human])

        other_client = {**self.REPORTING_ACCOUNT, "client_id": "other-client"}
        middleware.process_request(self._identity_request("ServiceAccount", **other_client))
        self.assertEqual(self.request.user.access, {})
        self.assertEqual(get_access.call_count, 3)

    @override_settings(ONPREM=True)
    @patch("koku.middleware.IdentityHeaderMiddleware._get_access", side_effect=AssertionError("no RBAC lookup"))
    def test_onprem_incomplete_reporting_binding_is_rejected(self, _get_access):
        """Issuer or subject without a complete string binding is refused before any RBAC lookup."""
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        for field, value in (("issuer", ""), ("subject", ""), ("client_id", ""), ("client_id", None), ("issuer", 1)):
            principal = {**self.REPORTING_ACCOUNT, field: value}
            if value is None:
                del principal[field]
            with self.subTest(field=field, value=value), self.assertRaises(PermissionDenied):
                middleware.process_request(self._identity_request("ServiceAccount", **principal))

    @patch("koku.middleware.IdentityHeaderMiddleware.customer_cache", TTLCache(5, 30))
    @patch("koku.middleware.USER_CACHE", TTLCache(5, 30))
    @patch("koku.middleware.IdentityHeaderMiddleware._get_access", return_value={})
    def test_service_account_without_onprem_binding_uses_user_cache(self, _get_access):
        """SaaS service accounts and on-prem tokens without issuer/subject keep the existing user cache."""
        unbound = {"username": "cost-mgmt-operator", "client_id": "cost-mgmt-operator"}
        for onprem, principal in ((False, self.REPORTING_ACCOUNT), (True, unbound)):
            with self.subTest(onprem=onprem), override_settings(ONPREM=onprem):
                MD.USER_CACHE.clear()
                IdentityHeaderMiddleware(self.mock_get_response).process_request(
                    self._identity_request("ServiceAccount", **principal)
                )
                self.assertEqual(list(MD.USER_CACHE.values()), [self.request.user])

    @patch("api.iam.models.Customer.save")
    def test_create_customer(self, mock_save):
        """Test creating a customer."""

        mock_save.return_value = None
        customer = IdentityHeaderMiddleware.create_customer("test_account", "test_org", "POST")

        self.assertIsNotNone(customer)
        self.assertEqual(customer.account_id, "test_account")
        mock_save.assert_called_once()

    @patch("api.iam.models.Customer.objects.filter")
    @patch("api.iam.models.Customer.save", side_effect=IntegrityError)
    def test_create_customer_integrity_error_existing_customer(self, mock_save, mock_filter):
        """Test fetching an  existing customer when an IntegrityError occurs."""

        mock_query_set = MagicMock()
        mock_filter.return_value = mock_query_set
        mock_query_set.get.return_value = MagicMock(account_id="test_account", org_id="test_org")

        customer = IdentityHeaderMiddleware.create_customer("test_account", "test_org", "POST")

        self.assertIsNotNone(customer)
        mock_save.assert_called_once()
        self.assertEqual(customer.org_id, "test_org")
        mock_filter.assert_called_once_with(org_id="test_org")


class RequestTimingMiddlewareTest(IamTestCase):
    """Tests against the koku tenant middleware."""

    def setUp(self):
        """Set up middleware tests."""
        super().setUp()
        self.request = self.request_context["request"]
        self.request.path = "/api/v1/status/"
        self.request.META["QUERY_STRING"] = ""

    def test_process_request(self):
        """Test that the request gets a user."""
        mock_get_response = Mock()
        middleware = RequestTimingMiddleware(mock_get_response)
        middleware.process_request(self.request)
        self.assertTrue(hasattr(self.request, "start_time"))

    @patch("koku.middleware.KokuTenantMiddleware._get_tenant")
    def test_process_response(self, mock_get_tenant):
        """Test that the request gets a user."""

        mock_get_tenant.return_value = self.tenant
        client = APIClient()
        url = reverse("server-status")
        with self.assertLogs(logger="koku.middleware", level="INFO") as logger:
            client.get(url, **self.headers)
            output = logger.output
            logged = False
            for msg in output:
                if "response_time" in msg:
                    logged = True
            self.assertTrue(logged)


class RequestTimeoutMiddlewareTest(IamTestCase):
    """Tests for the request timeout middleware."""

    def setUp(self):
        super().setUp()
        self.middleware = RequestTimeoutMiddleware(Mock())

    @patch("koku.middleware.threading.current_thread")
    @patch("koku.middleware.faulthandler.dump_traceback_later")
    @patch("koku.middleware.signal.alarm")
    @patch("koku.middleware.signal.signal")
    def test_process_request_sets_timeouts(self, mock_signal, mock_alarm, mock_faulthandler, mock_thread):
        mock_thread.return_value = threading.main_thread()
        request = Mock(method="GET", path="/api/v1/reports/aws/costs/")
        self.middleware.process_request(request)
        mock_signal.assert_called_once()
        mock_alarm.assert_called_once_with(RequestTimeoutMiddleware.SOFT_TIMEOUT)
        mock_faulthandler.assert_called_once_with(
            RequestTimeoutMiddleware.FAULTHANDLER_TIMEOUT,
            repeat=False,
            file=sys.stderr,
            exit=False,
        )

    @patch("koku.middleware.threading.current_thread")
    @patch("koku.middleware.faulthandler.cancel_dump_traceback_later")
    @patch("koku.middleware.signal.alarm")
    def test_process_response_cancels_timeouts(self, mock_alarm, mock_faulthandler, mock_thread):
        mock_thread.return_value = threading.main_thread()
        request = Mock()
        response = Mock(status_code=200)
        result = self.middleware.process_response(request, response)
        mock_alarm.assert_called_once_with(0)
        mock_faulthandler.assert_called_once_with()
        self.assertEqual(result, response)

    @patch("koku.middleware.threading.current_thread")
    @patch("koku.middleware.faulthandler.dump_traceback_later")
    @patch("koku.middleware.signal.alarm")
    def test_timeout_raises_request_timeout_error(self, mock_alarm, mock_faulthandler, mock_thread):
        mock_thread.return_value = threading.main_thread()
        request = Mock(method="GET", path="/api/v1/reports/openshift/costs/", start_time=time.time() - 85)
        with patch("koku.middleware.signal.signal") as mock_signal:
            self.middleware.process_request(request)
            handler = mock_signal.call_args[0][1]
        with self.assertRaises(RequestTimeoutError) as ctx:
            handler(None, None)
        self.assertIn("GET", str(ctx.exception))
        self.assertIn("/api/v1/reports/openshift/costs/", str(ctx.exception))

    @patch("koku.middleware.threading.current_thread")
    @patch("koku.middleware.faulthandler.dump_traceback_later")
    @patch("koku.middleware.signal.alarm")
    def test_timeout_handler_without_start_time(self, mock_alarm, mock_faulthandler, mock_thread):
        mock_thread.return_value = threading.main_thread()
        request = Mock(method="POST", path="/api/v1/cost-models/", spec=["method", "path"])
        with patch("koku.middleware.signal.signal") as mock_signal:
            self.middleware.process_request(request)
            handler = mock_signal.call_args[0][1]
        with self.assertRaises(RequestTimeoutError) as ctx:
            handler(None, None)
        self.assertIn("POST", str(ctx.exception))
        self.assertIn("/api/v1/cost-models/", str(ctx.exception))

    def test_process_exception_reports_soft_timeout_and_returns_gateway_timeout(self):
        request = Mock()
        timeout = RequestTimeoutError("Request exceeded 28s")

        with patch("koku.middleware.capture_soft_timeout_exception") as mock_capture:
            response = self.middleware.process_exception(request, timeout)

        mock_capture.assert_called_once_with(timeout)
        self.assertEqual(response.status_code, 504)
        self.assertJSONEqual(response.content, {"errors": [{"detail": "Request timed out.", "status": 504}]})

    def test_process_exception_returns_gateway_timeout_when_sentry_capture_fails(self):
        timeout = RequestTimeoutError("Request exceeded 28s")

        with patch(
            "koku.middleware.capture_soft_timeout_exception",
            side_effect=RuntimeError("Sentry unavailable"),
        ), self.assertLogs("koku.middleware", "WARNING"):
            response = self.middleware.process_exception(Mock(), timeout)

        self.assertEqual(response.status_code, 504)

    def test_process_exception_ignores_other_exceptions(self):
        self.assertIsNone(self.middleware.process_exception(Mock(), ValueError("not a timeout")))

    def test_capture_soft_timeout_event_has_frames_without_vars(self):
        def raise_timeout():
            local_value = {"keep": "me"}
            raise RequestTimeoutError(f"Request exceeded 28s ({id(local_value)})")

        try:
            raise_timeout()
        except RequestTimeoutError as timeout:
            with patch("sentry_sdk.capture_event") as mock_capture:
                capture_soft_timeout_exception(timeout)

        event = mock_capture.call_args.args[0]
        frames = event["exception"]["values"][0]["stacktrace"]["frames"]
        self.assertTrue(frames)
        for frame in frames:
            self.assertNotIn("vars", frame)

    def test_capture_soft_timeout_does_not_evaluate_dangerous_repr(self):
        class SqlOnRepr:
            def __repr__(self):
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                return "sql-on-repr"

        def raise_timeout():
            dangerous = SqlOnRepr()
            raise RequestTimeoutError(f"Request exceeded 28s ({id(dangerous)})")

        try:
            raise_timeout()
        except RequestTimeoutError as timeout:
            with patch("sentry_sdk.capture_event"), CaptureQueriesContext(connection) as ctx:
                capture_soft_timeout_exception(timeout)

        self.assertEqual(len(ctx), 0)

    def test_capture_soft_timeout_passes_exc_info_hint_for_before_send(self):
        def raise_timeout():
            raise RequestTimeoutError("Request exceeded 28s")

        try:
            raise_timeout()
        except RequestTimeoutError as timeout:
            with patch("sentry_sdk.capture_event") as mock_capture:
                capture_soft_timeout_exception(timeout)

        hint = mock_capture.call_args.kwargs["hint"]
        self.assertIn("exc_info", hint)
        self.assertIs(hint["exc_info"][0], RequestTimeoutError)
        tagged = sentry_before_send({}, hint)
        self.assertEqual(tagged["tags"]["timeout"], "soft")

    def test_capture_soft_timeout_disables_local_variables_in_client_options(self):
        timeout = RequestTimeoutError("Request exceeded 28s")
        mock_client = Mock()
        mock_client.options = {"include_local_variables": True, "max_value_length": 1024}

        with patch("sentry_sdk.get_client", return_value=mock_client), patch(
            "sentry_sdk.utils.event_from_exception", return_value=({}, {})
        ) as mock_efe, patch("sentry_sdk.capture_event"):
            capture_soft_timeout_exception(timeout)

        client_options = mock_efe.call_args.kwargs["client_options"]
        self.assertFalse(client_options["include_local_variables"])
        self.assertEqual(client_options["max_value_length"], 1024)

    @patch("koku.middleware.signal.alarm")
    @patch("koku.middleware.signal.signal")
    @patch("koku.middleware.faulthandler.dump_traceback_later")
    def test_skips_timeouts_in_non_main_thread(self, mock_faulthandler, mock_signal, mock_alarm):
        with patch("koku.middleware.threading.current_thread", return_value=threading.Thread()):
            request = Mock(method="GET", path="/api/v1/reports/aws/costs/")
            self.middleware.process_request(request)
        mock_signal.assert_not_called()
        mock_alarm.assert_not_called()
        mock_faulthandler.assert_not_called()

    def test_soft_timeout_default(self):
        self.assertEqual(RequestTimeoutMiddleware.SOFT_TIMEOUT, 90)

    def test_faulthandler_timeout_default(self):
        self.assertEqual(RequestTimeoutMiddleware.FAULTHANDLER_TIMEOUT, 95)

    def test_faulthandler_timeout_uses_default_for_invalid_value(self):
        for value in ("0", "-1", "invalid"):
            with self.subTest(value=value), patch.dict(
                "koku.middleware.os.environ", {"REQUEST_FAULTHANDLER_TIMEOUT": value}
            ):
                self.assertEqual(MD._parse_faulthandler_timeout(), 95)


class SentryBeforeSendTest(IamTestCase):
    """Tests for the sentry before_send hook."""

    def test_before_send_tags_timeout_events(self):
        from koku.middleware import sentry_before_send

        event = {}
        hint = {"exc_info": (RequestTimeoutError, RequestTimeoutError("test"), None)}
        result = sentry_before_send(event, hint)
        self.assertEqual(result["tags"]["timeout"], "soft")

    def test_before_send_passes_through_other_events(self):
        from koku.middleware import sentry_before_send

        event = {"tags": {"existing": "value"}}
        hint = {"exc_info": (ValueError, ValueError("test"), None)}
        result = sentry_before_send(event, hint)
        self.assertEqual(result["tags"], {"existing": "value"})

    def test_before_send_handles_no_exc_info(self):
        from koku.middleware import sentry_before_send

        event = {"message": "test"}
        hint = {}
        result = sentry_before_send(event, hint)
        self.assertEqual(result, event)


class MasuAdminTokenGateTest(IamTestCase):
    """On-prem Masu shared-secret gate (COST-8059)."""

    def setUp(self):
        """Set up middleware tests."""
        super().setUp()
        self.mock_get_response = Mock()

    @classmethod
    def tearDownClass(cls):
        """Reload masu URLconf so ONPREM imports do not strip SaaS routes for later tests.

        ``masu.api.urls`` builds ``urlpatterns`` at import time from ``settings.ONPREM``.
        Client tests that set ``ONPREM=True`` + ``ROOT_URLCONF='masu.urls'`` can leave a
        truncated module cached in ``sys.modules``, breaking later ``reverse()`` calls.
        """
        import importlib
        import sys

        from django.urls import clear_url_caches

        for name in ("masu.api.urls", "masu.urls"):
            sys.modules.pop(name, None)
        clear_url_caches()
        # Re-import under default settings (ONPREM=False) so SaaS routes are restored.
        importlib.import_module("masu.api.urls")
        super().tearDownClass()

    def _request(self, path, authorization=None):
        request = Mock(path=path, META={})
        if authorization is not None:
            request.META["HTTP_AUTHORIZATION"] = authorization
        return request

    @override_settings(ONPREM=True)
    @patch("koku.middleware.MASU", True)
    def test_requires_token_for_admin_paths(self):
        """Allow-listed admin paths require the token when ONPREM+MASU."""
        for path in (
            "/api/cost-management/v1/report_data/",
            "/api/cost-management/v1/running_celery_tasks/",
            "/api/cost-management/v1/celery_queue_tasks/",
            "/api/cost-management/v1/celery_queue_lengths/",
            "/api/cost-management/v1/db-performance/db-settings/",
        ):
            self.assertTrue(requires_masu_admin_token(self._request(path)), path)

    @override_settings(ONPREM=True)
    @patch("koku.middleware.MASU", True)
    def test_exempts_status_and_probes(self):
        """Health and probe paths stay open without a token."""
        for path in (
            "/api/cost-management/v1/status/",
            "/api/cost-management/v1/openapi.json",
            "/livez",
            "/readyz",
        ):
            self.assertFalse(requires_masu_admin_token(self._request(path)), path)

    @override_settings(ONPREM=True, API_PATH_PREFIX="/api/status")
    @patch("koku.middleware.MASU", True)
    def test_exempt_substring_in_prefix_does_not_bypass_gate(self):
        """Exempt text inside API_PATH_PREFIX must not skip the token on admin routes."""
        self.assertTrue(requires_masu_admin_token(self._request("/api/status/v1/report_data/")))
        self.assertFalse(requires_masu_admin_token(self._request("/api/status/v1/status/")))

    def test_path_after_api_prefix_edge_cases(self):
        """Cover prefix strip branches used by exempt matching (codecov patch)."""
        with override_settings(API_PATH_PREFIX=""):
            self.assertEqual(_path_after_api_prefix("/livez"), "/livez")
        with override_settings(API_PATH_PREFIX="api/cost-management"):
            self.assertEqual(
                _path_after_api_prefix("/api/cost-management/v1/report_data/"),
                "/v1/report_data/",
            )
        with override_settings(API_PATH_PREFIX="/api/cost-management"):
            self.assertEqual(_path_after_api_prefix("/api/cost-management"), "/")
            self.assertEqual(
                _path_after_api_prefix("/api/cost-management/v1/status/"),
                "/v1/status/",
            )
            # Path outside the configured prefix is left unchanged.
            self.assertEqual(_path_after_api_prefix("/livez"), "/livez")

    def test_extract_masu_admin_token_edge_cases(self):
        """Cover Bearer parsing branches (missing / non-bearer / empty value)."""
        self.assertIsNone(_extract_masu_admin_token(self._request("/report_data/")))
        self.assertIsNone(_extract_masu_admin_token(self._request("/report_data/", authorization="Basic abc")))
        self.assertIsNone(_extract_masu_admin_token(self._request("/report_data/", authorization="Bearer ")))
        self.assertEqual(
            _extract_masu_admin_token(self._request("/report_data/", authorization="bearer  tok  ")),
            "tok",
        )

    @override_settings(ONPREM=False)
    @patch("koku.middleware.MASU", True)
    def test_saas_does_not_require_token(self):
        """SaaS Masu keeps relying on network isolation (no token gate)."""
        self.assertFalse(requires_masu_admin_token(self._request("/api/cost-management/v1/report_data/")))

    @override_settings(ONPREM=True, MASU_ADMIN_TOKEN="secret-token")
    def test_check_accepts_valid_bearer_token(self):
        """Valid Bearer token is accepted."""
        request = self._request("/report_data/", authorization="Bearer secret-token")
        self.assertIsNone(check_masu_admin_token(request))

    @override_settings(ONPREM=True, MASU_ADMIN_TOKEN="secret-token\n")
    def test_check_accepts_token_when_configured_has_trailing_whitespace(self):
        """Configured MASU_ADMIN_TOKEN is stripped so k8s Secret newlines do not 401."""
        request = self._request("/report_data/", authorization="Bearer secret-token")
        self.assertIsNone(check_masu_admin_token(request))

    @override_settings(ONPREM=True, MASU_ADMIN_TOKEN="secret-token")
    def test_check_rejects_missing_invalid_and_empty_config(self):
        """Missing/invalid tokens and empty configured secret fail closed."""
        cases = [
            self._request("/report_data/"),
            self._request("/report_data/", authorization="Bearer wrong"),
            self._request("/report_data/", authorization="Basic secret-token"),
        ]
        for request in cases:
            response = check_masu_admin_token(request)
            self.assertIsInstance(response, HttpResponseUnauthorizedRequest)

        with override_settings(MASU_ADMIN_TOKEN=""):
            response = check_masu_admin_token(self._request("/report_data/", authorization="Bearer anything"))
            self.assertIsInstance(response, HttpResponseUnauthorizedRequest)

    @override_settings(ONPREM=True, MASU_ADMIN_TOKEN="secret-token")
    @patch("koku.middleware.MASU", True)
    def test_process_request_returns_401_without_token(self):
        """Middleware short-circuits with 401 when the token is missing."""
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        response = middleware.process_request(self._request("/api/cost-management/v1/report_data/"))
        self.assertIsInstance(response, HttpResponseUnauthorizedRequest)

    # IQE_TEST_RUN=True keeps the full masu.api.urls surface when ONPREM reloads
    # the URLconf (avoids stripping SaaS-only routes from the cached module).
    @override_settings(ONPREM=True, IQE_TEST_RUN=True, MASU_ADMIN_TOKEN="secret-token", ROOT_URLCONF="masu.urls")
    @patch("koku.middleware.MASU", True)
    def test_report_data_missing_token_returns_401(self):
        """High-risk path /report_data/ rejects requests without a token."""
        response = self.client.get(reverse("report_data"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @override_settings(ONPREM=True, IQE_TEST_RUN=True, MASU_ADMIN_TOKEN="secret-token", ROOT_URLCONF="masu.urls")
    @patch("koku.middleware.MASU", True)
    def test_report_data_invalid_token_returns_401(self):
        """High-risk path /report_data/ rejects an invalid token."""
        response = self.client.get(reverse("report_data"), HTTP_AUTHORIZATION="Bearer wrong")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @override_settings(ONPREM=True, IQE_TEST_RUN=True, MASU_ADMIN_TOKEN="secret-token", ROOT_URLCONF="masu.urls")
    @patch("koku.middleware.MASU", True)
    def test_report_data_valid_token_passes_gate(self):
        """Valid token clears the gate (missing query params yield 400, not 401)."""
        response = self.client.get(reverse("report_data"), HTTP_AUTHORIZATION="Bearer secret-token")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_settings(ONPREM=True, IQE_TEST_RUN=True, MASU_ADMIN_TOKEN="", ROOT_URLCONF="masu.urls")
    @patch("koku.middleware.MASU", True)
    def test_report_data_empty_secret_fails_closed(self):
        """Empty MASU_ADMIN_TOKEN in on-prem mode denies even with a Bearer header."""
        response = self.client.get(reverse("report_data"), HTTP_AUTHORIZATION="Bearer anything")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    @override_settings(ONPREM=True, MASU_ADMIN_TOKEN="secret-token")
    @patch("koku.middleware.MASU", True)
    def test_status_remains_open_without_token(self):
        """/status/ is exempt from the admin-token gate."""
        middleware = IdentityHeaderMiddleware(self.mock_get_response)
        request = self._request("/api/cost-management/v1/status/")
        response = middleware.process_request(request)
        # Exempt path continues the MASU no-auth flow (sets anonymous user, no 401).
        self.assertIsNone(response)
        self.assertTrue(hasattr(request, "user"))

    @override_settings(ONPREM=True, IQE_TEST_RUN=True, MASU_ADMIN_TOKEN="secret-token", ROOT_URLCONF="masu.urls")
    @patch("koku.middleware.MASU", True)
    @patch("masu.api.running_celery_tasks.CELERY_INSPECT")
    def test_gate_applies_across_allow_list(self, mock_celery):
        """Shared gate covers the full on-prem allow list, not only report_data."""
        mock_celery.active.return_value = {}
        allow_list = (
            "running_celery_tasks",
            "celery_queue_tasks",
            "celery_queue_lengths",
            "db_settings",
        )
        for name in allow_list:
            denied = self.client.get(reverse(name))
            self.assertEqual(denied.status_code, status.HTTP_401_UNAUTHORIZED, name)

        # Valid token: exercise one allow-listed view end-to-end (others need Redis on host).
        allowed = self.client.get(reverse("running_celery_tasks"), HTTP_AUTHORIZATION="Bearer secret-token")
        self.assertEqual(allowed.status_code, status.HTTP_200_OK)
