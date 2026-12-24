#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Describes the urls and patterns for the API application."""
from django.conf.urls import include
from django.urls import path
from rest_framework.routers import DefaultRouter

from cost_models.catalog_view import CatalogViewSet
from cost_models.price_list_view import PriceListViewSet
from cost_models.views import CostModelViewSet

ROUTER = DefaultRouter()
ROUTER.trailing_slash = "/?"
ROUTER.register(r"cost-models", CostModelViewSet, basename="cost-models")
ROUTER.register(r"price-lists", PriceListViewSet, basename="price-lists")
ROUTER.register(r"catalogs", CatalogViewSet, basename="catalogs")

urlpatterns = [path("", include(ROUTER.urls))]
