#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test the sources serializer."""
from datetime import datetime
from datetime import timezone
from unittest.mock import Mock
from unittest.mock import patch

from django.db.models.signals import post_save
from django.test.utils import override_settings
from faker import Faker
from model_bakery import baker
from rest_framework.serializers import ValidationError

from api.iam import models as iam_models
from api.iam.test.iam_test_case import IamTestCase
from api.provider.models import Provider
from api.provider.models import Sources
from api.provider.provider_builder import ProviderBuilder
from providers.provider_access import ProviderAccessor
from providers.provider_errors import SkipStatusPush
from sources.api import get_param_from_header
from sources.api import HEADER_X_RH_IDENTITY
from sources.api.serializers import AdminSourcesSerializer
from sources.api.serializers import SourcesSerializer
from sources.api.source_type_mapping import PROVIDER_TYPE_TO_CMMO_ID
from sources.config import Config
from sources.kafka_listener import storage_callback
from sources.kafka_listener import STORAGE_CALLBACK_DISPATCH_UID

fake = Faker()


class MockSourcesClient:
    def __init__(self, address):
        self._url = address


@override_settings(ONPREM=False)
class AdminSourcesSerializerTests(IamTestCase):
    """Test Cases for the sources endpoint (SaaS admin create paths)."""

    def setUp(self):
        """Set up tests."""
        super().setUp()
        customer = self._create_customer_data()
        self.User = baker.make(iam_models.User)
        self.Customer = iam_models.Customer.objects.get(schema_name=self.tenant.schema_name)

        self.azure_name = "Test Azure Source"
        azure_user_data = self._create_user_data()
        self.azure_request_context = self._create_request_context(
            customer, azure_user_data, create_customer=True, is_admin=False
        )
        self.test_azure_source_id = 1

        self.azure_obj = Sources(
            source_id=self.test_azure_source_id,
            auth_header=self.azure_request_context["request"].META,
            account_id=customer.get("account_id"),
            offset=1,
            source_type=Provider.PROVIDER_AZURE,
            name=self.azure_name,
            authentication={
                "credentials": {"client_id": "test_client", "tenant_id": "test_tenant", "client_secret": "test_secret"}
            },
        )
        self.azure_obj.save()

        self.aws_name = "Test AWS Source"
        aws_user_data = self._create_user_data()
        self.aws_request_context = self._create_request_context(
            customer, aws_user_data, create_customer=True, is_admin=False
        )
        self.test_aws_source_id = 2

        self.aws_obj = Sources(
            source_id=self.test_aws_source_id,
            auth_header=self.aws_request_context["request"].META,
            account_id=customer.get("account_id"),
            offset=2,
            source_type=Provider.PROVIDER_AWS,
            name=self.aws_name,
        )
        self.aws_obj.save()

    def test_create_via_admin_serializer(self):
        """Test create source with admin serializer."""
        source_data = {
            "name": "test1",
            "source_type": "AWS",
            "authentication": {"credentials": {"role_arn": "arn:aws::foo:bar"}},
            "billing_source": {"data_source": {"bucket": "/tmp/s3bucket"}},
        }
        mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        context = {"request": mock_request}
        serializer = AdminSourcesSerializer(data=source_data, context=context)
        with patch.object(ProviderAccessor, "cost_usage_source_ready", returns=True):
            if serializer.is_valid(raise_exception=True):
                instance = serializer.save()
                provider = Provider.objects.get(uuid=instance.koku_uuid)
                self.assertIsNotNone(provider)
                self.assertEqual(provider.name, instance.name)
                self.assertEqual(instance.source_uuid, instance.koku_uuid)
            else:
                self.fail("test_create_via_admin_serializer failed")

        source_data["name"] = "test2"
        source_data["authentication"] = {"credentials": {"role_arn": "arn:aws::foo:bar2"}}
        source_data["billing_source"] = {"data_source": {"bucket": "/tmp/mybucket"}}
        serializer = AdminSourcesSerializer(data=source_data, context=context)
        with patch.object(ProviderAccessor, "cost_usage_source_ready", returns=True):
            if serializer.is_valid(raise_exception=True):
                instance = serializer.save()
                provider = Provider.objects.get(uuid=instance.koku_uuid)
                self.assertIsNotNone(provider)
                self.assertEqual(provider.name, instance.name)
                self.assertEqual(instance.source_uuid, instance.koku_uuid)
            else:
                self.fail("test_create_via_admin_serializer failed")

    def test_create_via_admin_serializer_bad_source_type(self):
        """Raise error for bad source type on create."""
        source_data = {
            "name": "test",
            "source_type": "BAD",
            "authentication": {"credentials": {"role_arn": "arn:aws::foo:bar"}},
            "billing_source": {"data_source": {"bucket": "/tmp/s3bucket"}},
        }
        mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        context = {"request": mock_request}
        serializer = AdminSourcesSerializer(data=source_data, context=context)
        with self.assertRaises(ValidationError):
            if serializer.is_valid(raise_exception=True):
                serializer.save()

    def test_negative_get_param_from_header(self):
        """Test flow with out header."""
        account = get_param_from_header(Mock(headers={}), "account_number")
        self.assertIsNone(account)

        account = get_param_from_header(Mock(headers={HEADER_X_RH_IDENTITY: "badencoding&&&"}), "account_number")
        self.assertIsNone(account)

    @patch("api.provider.serializers.ProviderSerializer.get_request_info")
    @patch("sources.api.serializers.get_auth_header", return_value=Config.SOURCES_FAKE_HEADER)
    def test_provider_create(self, mock_header, mock_request_info):
        mock_request_info.return_value = self.User, self.Customer

        serializer = AdminSourcesSerializer(context=self.request_context)
        source = {
            "source_id": 10,
            "name": "ProviderAWS",
            "source_type": "AWS",
            "authentication": {"credentials": {"role_arn": "arn:aws:iam::111111111111:role/CostManagement"}},
            "billing_source": {"data_source": {"bucket": "first-bucket"}},
            "auth_header": Config.SOURCES_FAKE_HEADER,
            "account_id": "org1234567",
            "org_id": "org1234567",
            "offset": 10,
        }
        with patch.object(ProviderAccessor, "cost_usage_source_ready", returns=True):
            instance = serializer.create(source)
        self.assertEqual(instance.billing_source.get("data_source", {}).get("bucket"), "first-bucket")

    @patch("api.provider.serializers.ProviderSerializer.get_request_info")
    @patch("sources.api.serializers.get_auth_header", return_value=Config.SOURCES_FAKE_HEADER)
    def test_gcp_admin_add_table_not_ready(self, mock_header, mock_request_info):
        """Test a GCP Admin Source add where the billing table is not ready."""
        mock_request_info.return_value = self.User, self.Customer

        serializer = AdminSourcesSerializer(context=self.request_context)
        with self.assertRaises(ValidationError):
            with patch.object(ProviderAccessor, "cost_usage_source_ready", returns=True):
                with patch.object(ProviderBuilder, "create_provider_from_source", side_effect=SkipStatusPush):
                    serializer.create(
                        {
                            "source_id": 10,
                            "name": "ProviderGCP",
                            "source_type": "GCP",
                            "authentication": {"credentials": {"project_id": "test-project"}},
                            "billing_source": {"data_source": {"dataset": "first-dataset"}},
                            "auth_header": Config.SOURCES_FAKE_HEADER,
                            "account_id": "org1234567",
                            "org_id": "org1234567",
                            "offset": 10,
                        }
                    )


class SourcesSerializerFieldsTest(IamTestCase):
    """Test Cases for new SourcesSerializer fields (source_type_id, source_ref)."""

    def setUp(self):
        """Set up tests."""
        super().setUp()
        customer = self._create_customer_data()
        user_data = self._create_user_data()
        self.request_context = self._create_request_context(customer, user_data, create_customer=True, is_admin=True)

        self.ocp_obj = Sources(
            source_id=100,
            auth_header=self.request_context["request"].META,
            account_id=customer.get("account_id"),
            offset=100,
            source_type=Provider.PROVIDER_OCP,
            name="Test OCP Source",
            authentication={"credentials": {"cluster_id": "my-cluster-id-123"}},
        )
        self.ocp_obj.save()

        self.aws_obj = Sources(
            source_id=101,
            auth_header=self.request_context["request"].META,
            account_id=customer.get("account_id"),
            offset=101,
            source_type=Provider.PROVIDER_AWS,
            name="Test AWS Source",
            authentication={"credentials": {"role_arn": "arn:aws:iam::111:role/Test"}},
        )
        self.aws_obj.save()

    def test_get_source_id_returns_string(self):
        """Test that get_source_id returns source_id as a string."""
        serializer = SourcesSerializer(self.ocp_obj)
        self.assertEqual(serializer.data["id"], str(self.ocp_obj.source_id))
        self.assertIsInstance(serializer.data["id"], str)

    def test_get_source_type_id_ocp(self):
        """Test that source_type_id is correctly mapped for OCP."""
        serializer = SourcesSerializer(self.ocp_obj)
        self.assertEqual(serializer.data["source_type_id"], PROVIDER_TYPE_TO_CMMO_ID[Provider.PROVIDER_OCP])

    def test_get_source_type_id_aws(self):
        """Test that source_type_id is correctly mapped for AWS."""
        serializer = SourcesSerializer(self.aws_obj)
        self.assertEqual(serializer.data["source_type_id"], PROVIDER_TYPE_TO_CMMO_ID[Provider.PROVIDER_AWS])

    def test_get_source_ref_ocp(self):
        """Test that source_ref returns cluster_id for OCP sources."""
        serializer = SourcesSerializer(self.ocp_obj)
        self.assertEqual(serializer.data["source_ref"], "my-cluster-id-123")

    def test_get_source_ref_aws_returns_none(self):
        """Test that source_ref returns None for non-OCP sources."""
        serializer = SourcesSerializer(self.aws_obj)
        self.assertIsNone(serializer.data["source_ref"])

    def test_get_source_ref_ocp_no_authentication(self):
        """Test source_ref returns None for OCP source with no authentication."""
        self.ocp_obj.authentication = None
        # Don't save - authentication=None violates the NOT NULL constraint.
        # Just test serializer behavior with the in-memory object.
        serializer = SourcesSerializer(self.ocp_obj)
        self.assertIsNone(serializer.data["source_ref"])

    def test_get_source_ref_ocp_no_credentials(self):
        """Test source_ref returns None for OCP source with empty authentication."""
        self.ocp_obj.authentication = {}
        self.ocp_obj.save()
        serializer = SourcesSerializer(self.ocp_obj)
        self.assertIsNone(serializer.data["source_ref"])

    def test_updated_timestamp_updates_on_save(self):
        """Test that updated_timestamp is set after save and advances on subsequent saves."""
        t1 = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 1, 1, 13, 0, 0, tzinfo=timezone.utc)

        with patch("django.utils.timezone.now", return_value=t1):
            self.ocp_obj.name = "Renamed OCP Source"
            self.ocp_obj.save()
        self.ocp_obj.refresh_from_db()
        self.assertEqual(self.ocp_obj.updated_timestamp, t1)

        with patch("django.utils.timezone.now", return_value=t2):
            self.ocp_obj.name = "Renamed Again"
            self.ocp_obj.save()
        self.ocp_obj.refresh_from_db()
        self.assertEqual(self.ocp_obj.updated_timestamp, t2)
        self.assertGreater(self.ocp_obj.updated_timestamp, t1)


class AdminSourcesSerializerValidateTest(IamTestCase):
    """Test Cases for AdminSourcesSerializer.validate with source_type_id and source_ref."""

    def setUp(self):
        """Set up tests."""
        super().setUp()
        customer = self._create_customer_data()
        user_data = self._create_user_data()
        self.request_context = self._create_request_context(customer, user_data, create_customer=True, is_admin=True)

    def test_validate_with_source_type_id(self):
        """Test validate converts source_type_id to source_type."""
        source_data = {
            "name": "test-ocp-via-type-id",
            "source_type_id": "1",  # OCP
            "authentication": {"credentials": {"cluster_id": "test-cluster"}},
        }
        mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        context = {"request": mock_request}
        serializer = AdminSourcesSerializer(data=source_data, context=context)
        self.assertTrue(serializer.is_valid(raise_exception=True))
        self.assertEqual(serializer.validated_data["source_type"], Provider.PROVIDER_OCP)

    def test_validate_with_invalid_source_type_id(self):
        """Test validate raises error for invalid source_type_id."""
        source_data = {
            "name": "test-invalid",
            "source_type_id": "999",
        }
        mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        context = {"request": mock_request}
        serializer = AdminSourcesSerializer(data=source_data, context=context)
        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)

    def test_validate_without_source_type_or_source_type_id(self):
        """Test validate raises error when neither source_type nor source_type_id provided."""
        source_data = {
            "name": "test-no-type",
            "authentication": {"credentials": {"cluster_id": "test-cluster"}},
        }
        mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        context = {"request": mock_request}
        serializer = AdminSourcesSerializer(data=source_data, context=context)
        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)

    def test_validate_source_ref_ocp(self):
        """Test validate converts source_ref to authentication.credentials.cluster_id for OCP."""
        source_data = {
            "name": "test-ocp-ref",
            "source_type_id": "1",  # OCP
            "source_ref": "my-cluster-uuid",
        }
        mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        context = {"request": mock_request}
        serializer = AdminSourcesSerializer(data=source_data, context=context)
        self.assertTrue(serializer.is_valid(raise_exception=True))
        cluster_id = serializer.validated_data["authentication"]["credentials"]["cluster_id"]
        self.assertEqual(cluster_id, "my-cluster-uuid")

    def test_validate_source_ref_on_update_uses_instance_source_type(self):
        """source_ref in PATCH without source_type still maps when instance is OCP."""
        customer = self._create_customer_data()
        ocp = Sources(
            source_id=9301,
            auth_header={},
            account_id=customer.get("account_id"),
            org_id=customer.get("org_id"),
            offset=9301,
            source_type=Provider.PROVIDER_OCP,
            name="ocp-patch-ref",
            authentication={"credentials": {"cluster_id": "old-id"}},
        )
        ocp.save()
        mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        serializer = AdminSourcesSerializer(
            instance=ocp,
            data={"source_ref": "new-cluster-id"},
            partial=True,
            context={"request": mock_request},
        )
        self.assertTrue(serializer.is_valid(raise_exception=True))
        self.assertEqual(
            serializer.validated_data["authentication"]["credentials"]["cluster_id"],
            "new-cluster-id",
        )


class AdminSourcesSerializerOnPremTest(IamTestCase):
    """On-prem Sources create accepts OCP only; cloud types are rejected."""

    def setUp(self):
        """Set up tests."""
        super().setUp()
        self.mock_request = Mock(headers={HEADER_X_RH_IDENTITY: Config.SOURCES_FAKE_HEADER})
        self.context = {"request": self.mock_request}

    @override_settings(ONPREM=True)
    def test_create_rejects_aws_source_when_onprem(self):
        """AWS source_type is rejected when ONPREM=True; no Sources row created."""
        source_data = {
            "name": "onprem-aws-rejected",
            "source_type": "AWS",
            "authentication": {"credentials": {"role_arn": "arn:aws::foo:bar"}},
            "billing_source": {"data_source": {"bucket": "/tmp/s3bucket"}},
        }
        before_count = Sources.objects.filter(name="onprem-aws-rejected").count()
        serializer = AdminSourcesSerializer(data=source_data, context=self.context)
        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)
        self.assertEqual(Sources.objects.filter(name="onprem-aws-rejected").count(), before_count)

    @override_settings(ONPREM=True)
    def test_create_rejects_aws_source_type_id_when_onprem(self):
        """Amazon source_type_id is rejected when ONPREM=True."""
        source_data = {
            "name": "onprem-amazon-id-rejected",
            "source_type_id": "2",  # amazon / AWS
        }
        serializer = AdminSourcesSerializer(data=source_data, context=self.context)
        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)

    @override_settings(ONPREM=True)
    def test_create_allows_ocp_source_when_onprem(self):
        """OCP source_type remains valid when ONPREM=True."""
        source_data = {
            "name": "onprem-ocp-allowed",
            "source_type": "OCP",
            "authentication": {"credentials": {"cluster_id": "onprem-cluster-1"}},
        }
        serializer = AdminSourcesSerializer(data=source_data, context=self.context)
        with patch.object(ProviderAccessor, "cost_usage_source_ready", returns=True):
            self.assertTrue(serializer.is_valid(raise_exception=True))
            self.assertEqual(serializer.validated_data["source_type"], Provider.PROVIDER_OCP)

    @override_settings(ONPREM=True)
    @patch("sources.tasks.create_provider.delay")
    @patch("api.provider.provider_builder.ProviderBuilder.create_provider_from_source")
    def test_create_onprem_returns_before_provider_linked(self, mock_create_provider, mock_create_provider_delay):
        """On-prem create returns quickly without waiting for provider/schema creation."""
        source_data = {
            "name": "onprem-ocp-async",
            "source_type": "OCP",
            "authentication": {"credentials": {"cluster_id": "onprem-cluster-async"}},
        }
        serializer = AdminSourcesSerializer(data=source_data, context=self.context)
        post_save.connect(
            storage_callback,
            sender=Sources,
            dispatch_uid=STORAGE_CALLBACK_DISPATCH_UID,
        )
        with (
            patch.object(ProviderAccessor, "cost_usage_source_ready", returns=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(serializer.is_valid(raise_exception=True))
            instance = serializer.save()

        self.assertIsNone(instance.koku_uuid)
        mock_create_provider.assert_not_called()
        mock_create_provider_delay.assert_called_once_with(instance.source_id)

    def _onprem_ocp_create(self, name, cluster_id=None):
        """Create an OCP source through the serializer the way the on-prem API does."""
        source_data = {"name": name, "source_type_id": "1"}  # OCP
        if cluster_id is not None:
            source_data["source_ref"] = cluster_id
        return AdminSourcesSerializer(data=source_data, context=self.context)

    @override_settings(ONPREM=True)
    def test_create_requires_cluster_id_when_onprem(self):
        """On-prem OCP create without source_ref fails in the API, not later in the worker."""
        serializer = self._onprem_ocp_create("onprem-ocp-no-ref")
        with self.assertRaises(ValidationError) as ctx:
            serializer.is_valid(raise_exception=True)
        self.assertIn("source_ref", str(ctx.exception.detail))
        self.assertFalse(Sources.objects.filter(name="onprem-ocp-no-ref").exists())

    @override_settings(ONPREM=True)
    @patch("sources.tasks.create_provider.delay")
    def test_create_rejects_duplicate_cluster_id_when_onprem(self, _mock_delay):
        """A second on-prem OCP source for the same cluster in the org is rejected up front."""
        first = self._onprem_ocp_create("onprem-ocp-first", "onprem-dup-cluster")
        self.assertTrue(first.is_valid(raise_exception=True))
        first.save()

        second = self._onprem_ocp_create("onprem-ocp-second", "onprem-dup-cluster")
        with self.assertRaises(ValidationError) as ctx:
            second.is_valid(raise_exception=True)
        self.assertIn("source.duplicate", str(ctx.exception.detail))
        self.assertFalse(Sources.objects.filter(name="onprem-ocp-second").exists())

    @override_settings(ONPREM=True)
    def test_create_allows_same_cluster_id_in_another_org_when_onprem(self):
        """The duplicate check is scoped to the requesting org."""
        customer = self._create_customer_data()
        Sources(
            source_id=9501,
            auth_header={},
            account_id=customer.get("account_id"),
            org_id="some_other_org",
            offset=9501,
            source_type=Provider.PROVIDER_OCP,
            name="other-org-ocp",
            authentication={"credentials": {"cluster_id": "shared-cluster-id"}},
        ).save()
        serializer = self._onprem_ocp_create("onprem-ocp-other-org", "shared-cluster-id")
        self.assertTrue(serializer.is_valid(raise_exception=True))

    @override_settings(ONPREM=False)
    def test_create_duplicate_cluster_id_not_checked_on_saas(self):
        """SaaS keeps its existing behaviour: the provider layer reports duplicates."""
        serializer = self._onprem_ocp_create("saas-ocp-first", "saas-dup-cluster")
        self.assertTrue(serializer.is_valid(raise_exception=True))
        org_id = serializer.validated_data["org_id"]
        Sources(
            source_id=9502,
            auth_header={},
            org_id=org_id,
            offset=9502,
            source_type=Provider.PROVIDER_OCP,
            name="saas-existing-ocp",
            authentication={"credentials": {"cluster_id": "saas-dup-cluster"}},
        ).save()
        again = self._onprem_ocp_create("saas-ocp-second", "saas-dup-cluster")
        self.assertTrue(again.is_valid(raise_exception=True))

    def _ocp_source(self, source_id, name, cluster_id):
        """Save an OCP Source in the test customer's org with the given cluster_id."""
        customer = self._create_customer_data()
        source = Sources(
            source_id=source_id,
            auth_header={},
            account_id=customer.get("account_id"),
            org_id=customer.get("org_id"),
            offset=source_id,
            source_type=Provider.PROVIDER_OCP,
            name=name,
            authentication={"credentials": {"cluster_id": cluster_id}},
        )
        source.save()
        return source

    @override_settings(ONPREM=True)
    def test_create_rejects_malformed_authentication_when_onprem(self):
        """A non-object authentication or credentials is a 400, not a server error.

        A top-level null is already refused by the field; the others reached the
        cluster_id lookup and raised AttributeError (500).
        """
        cases = [
            (None, "may not be null"),
            ([], "source_ref"),
            ("text", "source_ref"),
            ({"credentials": None}, "source_ref"),
            ({"credentials": []}, "source_ref"),
        ]
        for index, (authentication, message) in enumerate(cases):
            with self.subTest(authentication=authentication):
                name = f"onprem-ocp-malformed-{index}"
                source_data = {"name": name, "source_type_id": "1", "authentication": authentication}
                serializer = AdminSourcesSerializer(data=source_data, context=self.context)
                with self.assertRaises(ValidationError) as ctx:
                    serializer.is_valid(raise_exception=True)
                self.assertIn(message, str(ctx.exception.detail))
                self.assertFalse(Sources.objects.filter(name=name).exists())

    def test_source_ref_with_malformed_authentication_is_rejected(self):
        """source_ref next to a non-object authentication or credentials is a 400 in both modes."""
        cases = [
            (None, "may not be null"),
            ([], "authentication must be an object"),
            ({"credentials": None}, "credentials must be an object"),
            ({"credentials": "text"}, "credentials must be an object"),
        ]
        for onprem in (True, False):
            for index, (authentication, message) in enumerate(cases):
                with self.subTest(onprem=onprem, authentication=authentication), override_settings(ONPREM=onprem):
                    name = f"ocp-ref-malformed-{onprem}-{index}"
                    source_data = {
                        "name": name,
                        "source_type_id": "1",
                        "source_ref": "malformed-cluster",
                        "authentication": authentication,
                    }
                    serializer = AdminSourcesSerializer(data=source_data, context=self.context)
                    with self.assertRaises(ValidationError) as ctx:
                        serializer.is_valid(raise_exception=True)
                    self.assertIn(message, str(ctx.exception.detail))
                    self.assertFalse(Sources.objects.filter(name=name).exists())

    @override_settings(ONPREM=True)
    def test_update_rejects_moving_cluster_id_onto_duplicate_when_onprem(self):
        """PATCHing source_ref onto a cluster_id another Source in the org uses is rejected."""
        self._ocp_source(9601, "onprem-ocp-a", "cluster-a")
        other = self._ocp_source(9602, "onprem-ocp-b", "cluster-b")
        serializer = AdminSourcesSerializer(
            other, data={"source_ref": "cluster-a"}, partial=True, context=self.context
        )
        with self.assertRaises(ValidationError) as ctx:
            serializer.is_valid(raise_exception=True)
        self.assertIn("source.duplicate", str(ctx.exception.detail))
        other.refresh_from_db()
        self.assertEqual(other.authentication["credentials"]["cluster_id"], "cluster-b")

    @override_settings(ONPREM=True)
    def test_update_keeping_or_omitting_cluster_id_is_allowed_when_onprem(self):
        """An update that keeps the cluster_id, or does not touch it, does not conflict with itself."""
        source = self._ocp_source(9603, "onprem-ocp-c", "cluster-c")
        for data in ({"source_ref": "cluster-c"}, {"name": "onprem-ocp-c-renamed"}, {"source_ref": "cluster-new"}):
            with self.subTest(data=data):
                serializer = AdminSourcesSerializer(source, data=data, partial=True, context=self.context)
                self.assertTrue(serializer.is_valid(raise_exception=True))

    @override_settings(ONPREM=False)
    def test_update_cluster_id_not_checked_on_saas(self):
        """SaaS keeps its existing behaviour on update: the provider layer reports duplicates."""
        self._ocp_source(9604, "saas-ocp-a", "saas-cluster-a")
        other = self._ocp_source(9605, "saas-ocp-b", "saas-cluster-b")
        serializer = AdminSourcesSerializer(
            other, data={"source_ref": "saas-cluster-a"}, partial=True, context=self.context
        )
        self.assertTrue(serializer.is_valid(raise_exception=True))

    @override_settings(ONPREM=True)
    def test_update_rejects_aws_source_type_id_when_onprem(self):
        """PATCH with source_type_id for amazon is rejected on an OCP source when ONPREM."""
        customer = self._create_customer_data()
        ocp = Sources(
            source_id=9401,
            auth_header={},
            account_id=customer.get("account_id"),
            org_id=customer.get("org_id"),
            offset=9401,
            source_type=Provider.PROVIDER_OCP,
            name="ocp-patch-type-id",
            authentication={"credentials": {"cluster_id": "cluster-9401"}},
        )
        ocp.save()
        serializer = AdminSourcesSerializer(
            instance=ocp,
            data={"source_type_id": "2"},
            partial=True,
            context=self.context,
        )
        with self.assertRaises(ValidationError):
            serializer.is_valid(raise_exception=True)

    @override_settings(ONPREM=True)
    def test_create_rejects_azure_and_gcp_and_local_when_onprem(self):
        """Non-OCP provider types (including *-local) are rejected when ONPREM=True."""
        cases = (
            ("Azure", {"credentials": {"client_id": "c", "tenant_id": "t", "client_secret": "s"}}),
            ("GCP", {"credentials": {"project_id": "p"}}),
            ("AWS-local", {"credentials": {"role_arn": "arn:aws::local"}}),
            ("Azure-local", {"credentials": {"client_id": "c", "tenant_id": "t", "client_secret": "s"}}),
            ("GCP-local", {"credentials": {"project_id": "p"}}),
        )
        for source_type, authentication in cases:
            with self.subTest(source_type=source_type):
                source_data = {
                    "name": f"onprem-{source_type.lower()}-rejected",
                    "source_type": source_type,
                    "authentication": authentication,
                }
                serializer = AdminSourcesSerializer(data=source_data, context=self.context)
                with self.assertRaises(ValidationError):
                    serializer.is_valid(raise_exception=True)
