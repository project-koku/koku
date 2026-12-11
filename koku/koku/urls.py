#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""koku URL Configuration.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/2.0/topics/http/urls/
"""
from django.conf import settings
from django.conf.urls import include
from django.urls import path

API_PATH_PREFIX = settings.API_PATH_PREFIX
if API_PATH_PREFIX != "":
    if API_PATH_PREFIX.startswith("/"):
        API_PATH_PREFIX = API_PATH_PREFIX[1:]
    if not API_PATH_PREFIX.endswith("/"):
        API_PATH_PREFIX = API_PATH_PREFIX + "/"


def get_onprem_upload_urlpatterns():
    if not (settings.ONPREM and settings.ONPREM_DIRECT_UPLOAD):
        return []

    from api.onprem_upload import onprem_upload

    return [path(settings.ONPREM_UPLOAD_PATH.lstrip("/"), onprem_upload, name="onprem-upload")]


urlpatterns = [
    path(f"{API_PATH_PREFIX}v1/", include("api.urls")),
    path(f"{API_PATH_PREFIX}v1/", include("cost_models.urls")),
    *get_onprem_upload_urlpatterns(),
]
