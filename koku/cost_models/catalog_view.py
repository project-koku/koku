#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Views for unified Catalogs and Catalog Items API (PRD-COST-8021 S4)."""
import logging

from django.db.models import Count
from django.db.models import Q
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django_filters import BooleanFilter
from django_filters import CharFilter
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework import status
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.exceptions import ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response

from api.common.pagination import ListPaginator
from api.common.permissions.cost_models_access import CostModelsAccessPermission
from api.settings.utils import ListFilter
from api.settings.utils import SettingsFilter
from cost_models.catalog_manager import CatalogException
from cost_models.catalog_manager import CatalogManager
from cost_models.catalog_manager import CatalogReadOnlyError
from cost_models.catalog_serializer import CatalogDetailSerializer
from cost_models.catalog_serializer import CatalogItemSerializer
from cost_models.catalog_serializer import CatalogSerializer
from cost_models.models import Catalog
from cost_models.models import CatalogItem

LOG = logging.getLogger(__name__)


class CatalogFilter(SettingsFilter):
    """Filter for Catalog list endpoint."""

    name = ListFilter(field_name="name", lookup_expr="icontains")
    source = CharFilter(field_name="source", lookup_expr="iexact")
    enabled = BooleanFilter(field_name="enabled")

    class Meta:
        model = Catalog
        fields = ["name", "source", "enabled"]
        default_ordering = ["name"]


class CatalogViewSet(viewsets.ModelViewSet):
    """CRUD ViewSet for Service Catalogs and nested Catalog Items."""

    serializer_class = CatalogSerializer
    permission_classes = (CostModelsAccessPermission,)
    lookup_field = "uuid"
    filter_backends = (DjangoFilterBackend,)
    filterset_class = CatalogFilter
    http_method_names = ["get", "post", "put", "patch", "delete", "head"]

    def get_queryset(self):
        return (
            Catalog.objects.filter(deleted_at__isnull=True)
            .annotate(active_item_count=Count("items", filter=Q(items__deleted_at__isnull=True), distinct=True))
            .order_by("name")
        )

    def get_serializer_class(self):
        if self.action == "retrieve":
            return CatalogDetailSerializer
        return CatalogSerializer

    @method_decorator(never_cache)
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)

    @method_decorator(never_cache)
    def retrieve(self, request, *args, **kwargs):
        return super().retrieve(request, *args, **kwargs)

    @method_decorator(never_cache)
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            catalog = CatalogManager.create_catalog(
                name=serializer.validated_data.get("name"),
                description=serializer.validated_data.get("description", ""),
                enabled=serializer.validated_data.get("enabled", True),
            )
        except CatalogException as err:
            raise ValidationError(str(err))
        return Response(CatalogDetailSerializer(catalog).data, status=status.HTTP_201_CREATED)

    @method_decorator(never_cache)
    def update(self, request, *args, **kwargs):
        return self._do_update(request, partial=False)

    @method_decorator(never_cache)
    def partial_update(self, request, *args, **kwargs):
        return self._do_update(request, partial=True)

    def _do_update(self, request, *, partial):
        catalog = self.get_object()
        serializer = self.get_serializer(catalog, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            updated = CatalogManager.update_catalog(
                catalog,
                name=data.get("name") if "name" in request.data else None,
                description=data.get("description") if "description" in request.data else None,
                enabled=data.get("enabled") if "enabled" in request.data else None,
            )
        except CatalogReadOnlyError as err:
            raise PermissionDenied(str(err))
        except CatalogException as err:
            raise ValidationError(str(err))
        return Response(CatalogDetailSerializer(updated).data, status=status.HTTP_200_OK)

    @method_decorator(never_cache)
    def destroy(self, request, *args, **kwargs):
        catalog = self.get_object()
        try:
            CatalogManager.delete_catalog(catalog)
        except CatalogReadOnlyError as err:
            raise PermissionDenied(str(err))
        except CatalogException as err:
            raise ValidationError(str(err))
        return Response(status=status.HTTP_204_NO_CONTENT)

    @method_decorator(never_cache)
    @action(detail=True, methods=["get"], url_path="affected-price-lists")
    def affected_price_lists(self, request, uuid=None):
        """Preview price lists whose catalog SKU rates will be removed if this catalog is deleted."""
        catalog = self.get_object()
        return Response(CatalogManager.affected_price_lists_for_catalog(catalog))

    @method_decorator(never_cache)
    @action(detail=True, methods=["get", "post"], url_path="items")
    def items(self, request, uuid=None):
        """List active items in this catalog or create a new manual item."""
        catalog = self.get_object()
        if request.method == "GET":
            qs = CatalogItem.objects.filter(catalog=catalog, deleted_at__isnull=True).order_by("name")
            search = request.query_params.get("search")
            if search:
                qs = qs.filter(Q(name__icontains=search) | Q(external_sku__icontains=search))
            object_type = request.query_params.get("object_type")
            if object_type:
                qs = qs.filter(object_type=object_type)
            data = CatalogItemSerializer(qs, many=True).data
            paginator = ListPaginator(data, request)
            return paginator.paginated_response

        serializer = CatalogItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            item = CatalogManager.create_item(
                catalog,
                external_sku=serializer.validated_data["external_sku"],
                name=serializer.validated_data["name"],
                object_type=serializer.validated_data["object_type"],
                description=serializer.validated_data.get("description", ""),
            )
        except CatalogReadOnlyError as err:
            raise PermissionDenied(str(err))
        except CatalogException as err:
            raise ValidationError(str(err))
        return Response(CatalogItemSerializer(item).data, status=status.HTTP_201_CREATED)

    @method_decorator(never_cache)
    @action(detail=True, methods=["get", "put", "patch", "delete"], url_path=r"items/(?P<item_uuid>[^/.]+)")
    def item_detail(self, request, uuid=None, item_uuid=None):
        """Retrieve, update, or soft-delete a single catalog item."""
        catalog = self.get_object()
        item = get_object_or_404(CatalogItem, uuid=item_uuid, catalog=catalog, deleted_at__isnull=True)

        if request.method == "GET":
            return Response(CatalogItemSerializer(item).data)

        if request.method == "DELETE":
            try:
                CatalogManager.delete_item(catalog, item)
            except CatalogReadOnlyError as err:
                raise PermissionDenied(str(err))
            except CatalogException as err:
                raise ValidationError(str(err))
            return Response(status=status.HTTP_204_NO_CONTENT)

        partial = request.method == "PATCH"
        serializer = CatalogItemSerializer(item, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            updated = CatalogManager.update_item(
                catalog,
                item,
                external_sku=data.get("external_sku") if "external_sku" in request.data else None,
                name=data.get("name") if "name" in request.data else None,
                object_type=data.get("object_type") if "object_type" in request.data else None,
                description=data.get("description") if "description" in request.data else None,
            )
        except CatalogReadOnlyError as err:
            raise PermissionDenied(str(err))
        except CatalogException as err:
            raise ValidationError(str(err))
        return Response(CatalogItemSerializer(updated).data, status=status.HTTP_200_OK)

    @method_decorator(never_cache)
    @action(
        detail=True,
        methods=["get"],
        url_path=r"items/(?P<item_uuid>[^/.]+)/affected-price-lists",
    )
    def item_affected_price_lists(self, request, uuid=None, item_uuid=None):
        """Preview price lists whose SKU rate will be removed if this catalog item is deleted."""
        catalog = self.get_object()
        item = get_object_or_404(CatalogItem, uuid=item_uuid, catalog=catalog, deleted_at__isnull=True)
        return Response(CatalogManager.affected_price_lists_for_item(item))
