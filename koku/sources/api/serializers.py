#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Sources Model Serializers."""
import logging
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from rest_framework import serializers

from api.common import error_obj
from api.provider.models import Provider
from api.provider.models import Sources
from api.provider.provider_builder import ProviderBuilder
from api.provider.serializers import LCASE_PROVIDER_CHOICE_LIST
from providers.provider_errors import ProviderErrors
from providers.provider_errors import SkipStatusPush
from sources.api import get_auth_header
from sources.api import get_param_from_header
from sources.api.source_type_mapping import get_cmmo_id
from sources.api.source_type_mapping import get_provider_type

LOG = logging.getLogger(__name__)

ALLOWED_BILLING_SOURCE_PROVIDERS = (
    Provider.PROVIDER_AWS,
    Provider.PROVIDER_AWS_LOCAL,
    Provider.PROVIDER_AZURE,
    Provider.PROVIDER_AZURE_LOCAL,
    Provider.PROVIDER_GCP,
    Provider.PROVIDER_GCP_LOCAL,
)
ALLOWED_AUTHENTICATION_PROVIDERS = (Provider.PROVIDER_AZURE, Provider.PROVIDER_AZURE_LOCAL)


class SourcesDependencyError(Exception):
    """General Exception for sources dependency errors."""


def validate_field(data, valid_fields, key):
    """Validate a field."""
    message = f"One or more required fields is invalid/missing. Required fields are {valid_fields}"
    diff = set(valid_fields) - set(data)
    if not diff:
        return data
    raise serializers.ValidationError(error_obj(key, message))


class SourcesSerializer(serializers.ModelSerializer):
    """Serializer for the Sources model."""

    id = serializers.SerializerMethodField("get_source_id", read_only=True)
    name = serializers.CharField(max_length=256, required=False, allow_null=False, allow_blank=False, read_only=True)
    authentication = serializers.JSONField(required=False)
    billing_source = serializers.JSONField(required=False)
    source_type = serializers.CharField(
        max_length=50, required=False, allow_null=False, allow_blank=False, read_only=True
    )
    uuid = serializers.SerializerMethodField("get_source_uuid", read_only=True)
    source_type_id = serializers.SerializerMethodField("get_source_type_id", read_only=True)
    source_ref = serializers.SerializerMethodField("get_source_ref", read_only=True)
    paused = serializers.BooleanField(read_only=True)
    updated_timestamp = serializers.DateTimeField(read_only=True)

    class Meta:
        """Metadata for the serializer."""

        model = Sources
        fields = (
            "id",
            "uuid",
            "name",
            "source_type",
            "source_type_id",
            "source_ref",
            "authentication",
            "billing_source",
            "paused",
            "updated_timestamp",
        )

    def get_source_id(self, obj):
        """Get the source_id."""
        return str(obj.source_id)

    def get_source_uuid(self, obj):
        """Get the source_uuid."""
        return obj.source_uuid

    def get_source_type_id(self, obj):
        """Get CMMO source_type_id from source_type (e.g., "OCP" -> "1")."""
        return get_cmmo_id(obj.source_type)

    def get_source_ref(self, obj):
        """Get source_ref from authentication.credentials.cluster_id for OCP sources."""
        if obj.source_type == Provider.PROVIDER_OCP and obj.authentication:
            return obj.authentication.get("credentials", {}).get("cluster_id")
        return None


class AdminSourcesSerializer(SourcesSerializer):
    """Source serializer specific to administration."""

    name = serializers.CharField(max_length=256, required=True, allow_null=False, allow_blank=False)
    source_type = serializers.CharField(max_length=50, required=False, allow_null=False, allow_blank=False)
    source_type_id = serializers.CharField(max_length=10, required=False, write_only=True)
    source_ref = serializers.CharField(max_length=256, required=False, write_only=True)
    paused = serializers.BooleanField(required=False)

    class Meta(SourcesSerializer.Meta):
        """Metadata for the serializer."""

        fields = SourcesSerializer.Meta.fields + ("source_type_id", "source_ref")

    def validate_source_type(self, source_type):
        """Validate credentials field."""
        if source_type.lower() in LCASE_PROVIDER_CHOICE_LIST:
            mapped = Provider.PROVIDER_CASE_MAPPING.get(source_type.lower())
            self._validate_onprem_source_type(mapped)
            return mapped
        key = "source_type"
        message = f"Invalid source_type, {source_type}, provided."
        raise serializers.ValidationError(error_obj(key, message))

    def _validate_onprem_source_type(self, source_type):
        """On-prem deployments only support OpenShift sources."""
        if settings.ONPREM and source_type != Provider.PROVIDER_OCP:
            raise serializers.ValidationError(
                error_obj(
                    "source_type",
                    f"source_type '{source_type}' is not supported on-premise; only OCP is allowed.",
                )
            )

    def _validate_source_id(self, source_id):
        sources_set = Sources.objects.all()
        if not sources_set:
            return 1
        ordered_id = Sources.objects.all().order_by("-source_id").first().source_id
        return ordered_id + 1

    def _validate_offset(self, offset):
        sources_set = Sources.objects.all()
        if not sources_set:
            return 1
        ordered_offset = Sources.objects.all().order_by("-offset").first().offset
        return ordered_offset + 1

    def _validate_account_id(self, account_id):
        return get_param_from_header(self.context.get("request"), "account_number")

    def _validate_org_id(self, account_id):
        org_id = get_param_from_header(self.context.get("request"), "org_id")
        if not org_id.endswith(settings.SCHEMA_SUFFIX):
            org_id = f"{org_id}{settings.SCHEMA_SUFFIX}"
        return org_id

    def validate(self, data):
        # Convert source_type_id to source_type if provided (CMMO compatibility)
        if "source_type_id" in data:
            source_type_id = data.pop("source_type_id")
            provider_type = get_provider_type(source_type_id)
            if provider_type:
                data["source_type"] = provider_type
            else:
                raise serializers.ValidationError({"source_type_id": f"Invalid source_type_id: {source_type_id}"})

        # source_type_id bypasses field validators; enforce on create and update
        if "source_type" in data:
            self._validate_onprem_source_type(data["source_type"])

        if not self.instance:
            if "source_type" not in data:
                raise serializers.ValidationError({"source_type": "Either source_type or source_type_id is required"})
            data["source_id"] = self._validate_source_id(data.get("id"))
            data["offset"] = self._validate_offset(data.get("offset"))
            data["source_uuid"] = uuid4()
            data["account_id"] = self._validate_account_id(data.get("account_id"))
            data["org_id"] = self._validate_org_id(data.get("org_id"))

        # Handle source_ref -> authentication.credentials.cluster_id for OCP sources
        if "source_ref" in data:
            source_ref = data.pop("source_ref")
            source_type = data.get("source_type") or (self.instance.source_type if self.instance else None)
            if source_type == Provider.PROVIDER_OCP:
                authentication = data.setdefault("authentication", {})
                if not isinstance(authentication, dict):
                    raise serializers.ValidationError(error_obj("authentication", "authentication must be an object."))
                credentials = authentication.setdefault("credentials", {})
                if not isinstance(credentials, dict):
                    raise serializers.ValidationError(
                        error_obj("authentication", "authentication.credentials must be an object.")
                    )
                credentials["cluster_id"] = source_ref

        self._validate_onprem_ocp_cluster(data)
        return data

    @staticmethod
    def _ocp_cluster_id(authentication):
        """Return authentication.credentials.cluster_id, or None when either level is not an object."""
        credentials = authentication.get("credentials") if isinstance(authentication, dict) else None
        return credentials.get("cluster_id") if isinstance(credentials, dict) else None

    def _validate_onprem_ocp_cluster(self, data):
        """Reject on-prem OCP sources that the provider task would reject later.

        On-prem creates the provider in a Celery task after answering 201, so a
        missing or duplicate cluster_id surfaced only as a failed task and an
        orphaned Source. Check both here, scoped to the requesting org. An
        update is checked only when it changes the cluster_id, and never
        conflicts with the Source being updated.
        """
        source_type = data.get("source_type") or (self.instance.source_type if self.instance else None)
        if not settings.ONPREM or source_type != Provider.PROVIDER_OCP:
            return
        cluster_id = self._ocp_cluster_id(data.get("authentication"))
        if self.instance:
            if not cluster_id or cluster_id == self._ocp_cluster_id(self.instance.authentication):
                return
            org_id = self.instance.org_id
        else:
            if not cluster_id:
                raise serializers.ValidationError(
                    error_obj("source_ref", "source_ref (the OpenShift cluster ID) is required for OCP sources.")
                )
            org_id = data["org_id"]
        duplicates = Sources.objects.filter(
            org_id=org_id,
            source_type=Provider.PROVIDER_OCP,
            authentication__credentials__cluster_id=cluster_id,
            pending_delete=False,
        )
        if self.instance:
            duplicates = duplicates.exclude(source_id=self.instance.source_id)
        if duplicates.exists():
            raise serializers.ValidationError(
                error_obj(
                    ProviderErrors.DUPLICATE_AUTH,
                    "Cost management does not allow duplicate accounts. "
                    "An integration already exists with these details. "
                    "Edit integration settings to configure a new integration.",
                )
            )

    @transaction.atomic
    def update(self, instance, validated_data):
        """Update source and sync all changes to the linked Provider."""
        instance = super().update(instance, validated_data)
        if instance.koku_uuid and instance.provider_id:
            auth_header = get_auth_header(self.context.get("request"))
            manager = ProviderBuilder(auth_header, instance.account_id, instance.org_id)
            manager.update_provider_from_source(instance)
        return instance

    @transaction.atomic
    def create(self, validated_data):
        """Create a source from validated data."""
        auth_header = get_auth_header(self.context.get("request"))
        validated_data["auth_header"] = auth_header
        source = Sources.objects.create(**validated_data)
        if settings.ONPREM:
            # Provider/schema creation is queued asynchronously (see storage_callback).
            LOG.info("Admin created Source on-prem; provider creation queued.")
            return source
        manager = ProviderBuilder(source.auth_header, source.account_id, source.org_id)
        try:
            provider = manager.create_provider_from_source(source)
        except SkipStatusPush:
            raise serializers.ValidationError("GCP billing table not ready")
        source.koku_uuid = provider.uuid
        source.provider = provider
        source.save()
        LOG.info("Admin created Source and Provider.")
        return source
