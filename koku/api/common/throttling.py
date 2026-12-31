#
# Copyright 2021 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Custom throttling classes for the Koku API."""
import logging
import re
from datetime import datetime

from django.conf import settings
from rest_framework.throttling import SimpleRateThrottle

from api.report.constants import TIME_SCOPE_UNITS_MONTHLY
from api.report.constants import TIME_SCOPE_VALUES_MONTHLY
from masu.processor import get_feature_flag_value_by_schema
from masu.processor import is_feature_flag_enabled_by_schema
from masu.processor import OCP_INGRESS_POST_RATE_LIMIT_FLAG
from masu.processor import OCP_REPORT_RATE_LIMIT_FLAG
from masu.processor import TAG_QUERY_RATE_LIMIT_ASYNC_FLAG
from masu.processor import TAG_QUERY_RATE_LIMIT_FLAG

LOG = logging.getLogger(__name__)


class BaseTagQueryThrottle(SimpleRateThrottle):
    """
    Base throttle for tag-based report queries with a large time/date scope.

    Synchronous reports and async report jobs have separate Unleash flags, rates, and counters. The value of
    the flag sets the rate, for example 5/1h. A flag without a value uses the default rate.
    """

    rate = "1/12h"
    job_rate = "1/1h"
    RATE_PATTERN = re.compile(r"^[1-9]\d*/[1-9]\d*[smhd]$")

    cache_key_label = ""  # Subclass sets e.g. "aws" for "tag_query_throttle:aws:{schema}"
    for_jobs = False

    def use_job_limits(self):
        """Apply the limits of async report jobs instead of those of synchronous reports."""
        self.for_jobs = True

    def _load_rate(self, schema_name, flag):
        """Set the rate from the value of the flag, or the default without a valid value."""
        default = self.job_rate if self.for_jobs else type(self).rate
        value = get_feature_flag_value_by_schema(schema_name, flag)
        rate = str(value or "").strip().lower() or default
        if not self.RATE_PATTERN.match(rate):
            LOG.warning("Invalid rate %r in flag %s for %s. Using %s.", value, flag, schema_name, default)
            rate = default
        self.rate = rate
        self.num_requests, self.duration = self.parse_rate(rate)

    def parse_rate(self, rate):
        """Parse rate string; supports 43200s and 12h."""
        return self._parse_tag_throttle_rate(rate)

    def get_cache_key(self, request, view):
        """
        Return a cache key if this request should be throttled.

        Returns None to skip throttling when: no schema, no tag query, not heavy, or flag off.
        """
        schema_name = self._get_schema_name(request)
        if schema_name is None:
            return None

        if not self._has_tag_query(request.query_params):
            return None

        if not self._is_heavy_query(request.query_params):
            return None

        flag = TAG_QUERY_RATE_LIMIT_ASYNC_FLAG if self.for_jobs else TAG_QUERY_RATE_LIMIT_FLAG
        if not is_feature_flag_enabled_by_schema(schema_name, flag):
            return None

        self._load_rate(schema_name, flag)
        cache_key = self._build_cache_key(schema_name)
        LOG.debug("Tag query throttle check: %s", cache_key)
        return cache_key

    @staticmethod
    def _get_schema_name(request):
        """Return request.user.customer.schema_name or None if not available."""
        try:
            return request.user.customer.schema_name
        except AttributeError:
            return None

    @staticmethod
    def _get_param_keys_with_tag(query_params):
        """
        Return query param keys that contain 'tag:' in a filter or group_by context.

        E.g. filter[tag:namespace], group_by[tag:app].
        """
        return [key for key in query_params if "tag:" in key and ("filter" in key or "group_by" in key)]

    @staticmethod
    def _parse_tag_throttle_rate(rate):
        """
        Parse rate string 'num/duration' where duration is e.g. 43200s or 12h.

        DRF's default only supports a single unit letter (s/m/h/d), so we use this
        to support a numeric prefix like 43200s (43200 seconds).
        """
        if rate is None:
            return (None, None)
        num, period = rate.split("/")
        num_requests = int(num)
        match = re.match(r"^(\d+)([smhd])$", period.strip().lower())
        if match:
            amount, unit = int(match.group(1)), match.group(2)
            duration = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
            return (num_requests, duration)
        return (None, None)

    def _has_tag_query(self, query_params):
        """Return True if the request has a tag-based query (filter or group_by). Subclass implements."""
        raise NotImplementedError

    def _is_heavy_query(self, query_params):
        """Return True if the request uses a heavy time/date scope. Subclass implements."""
        raise NotImplementedError

    def _build_cache_key(self, schema_name):
        """Build the throttle cache key for this schema."""
        prefix = "async_tag_query_throttle" if self.for_jobs else "tag_query_throttle"
        if self.cache_key_label:
            return f"{prefix}:{self.cache_key_label}:{schema_name}"
        return f"{prefix}:{schema_name}"


class OcpTagQueryThrottle(BaseTagQueryThrottle):
    """
    Throttle large date range tag queries for OCP (OpenShift) reports for flagged customers.

    This throttle limits tag group-by queries with date ranges > 30 days
    for customers flagged via Unleash (one request per 12 hours by default).

    Smaller date ranges are always allowed, encouraging customers to
    use more efficient query patterns. Applies only to OCP report views.
    """

    scope = "tag_query"
    DAYS_RANGE_LIMIT = 31

    def _has_tag_query(self, query_params):
        """OCP: only group_by with tag counts."""
        keys = [k for k in self._get_param_keys_with_tag(query_params) if "group_by" in k]
        return bool(keys)

    def _is_heavy_query(self, query_params):
        """OCP: heavy when start_date/end_date range >= DAYS_RANGE_LIMIT or dates are inverted."""
        days = self._get_date_range_days(query_params)
        # Inverted dates (end_date < start_date) are malformed requests; treat as heavy.
        return days < 0 or days >= self.DAYS_RANGE_LIMIT

    @staticmethod
    def _get_date_range_days(query_params):
        """Calculate the date range in days from query parameters."""
        start_date_str = query_params.get("start_date")
        end_date_str = query_params.get("end_date")

        if not start_date_str or not end_date_str:
            return 0

        try:
            start_date = datetime.strptime(start_date_str, "%Y-%m-%d")
            end_date = datetime.strptime(end_date_str, "%Y-%m-%d")
            return (end_date - start_date).days
        except (ValueError, TypeError):
            return 0


class OcpReportQueryThrottle(SimpleRateThrottle):
    """
    Global rate limit for all OCP report API requests (per schema).

    Baseline applies to every customer. Rate comes from settings
    (OCP_REPORT_THROTTLE_RATE, default 10000/m) so ops can tune via app-interface.
    Pair with OcpReportQueryTightenThrottle for Unleash-gated stricter limits.
    """

    scope = "ocp_report_query"

    def __init__(self):
        """Load rate from settings so app-interface can tune without a code change."""
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)

    def get_rate(self):
        """Return the configured global OCP report throttle rate."""
        return getattr(settings, "OCP_REPORT_THROTTLE_RATE", "10000/m")

    def get_cache_key(self, request, view):
        """Return a cache key for the schema; skip when customer is unavailable."""
        try:
            schema_name = request.user.customer.schema_name
        except AttributeError:
            return None

        cache_key = f"ocp_report_query_throttle:{schema_name}"
        LOG.debug("OCP report query throttle check: %s", cache_key)
        return cache_key


class OcpReportQueryTightenThrottle(SimpleRateThrottle):
    """
    Stricter OCP report rate limit for schemas flagged via Unleash.

    When enabled, DRF applies this in addition to OcpReportQueryThrottle, so the
    effective limit is the tighter rate (OCP_REPORT_THROTTLE_TIGHT_RATE, default 500/m).
    """

    scope = "ocp_report_query_tight"

    def __init__(self):
        """Load tighten rate from settings."""
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)

    def get_rate(self):
        """Return the configured tight OCP report throttle rate."""
        return getattr(settings, "OCP_REPORT_THROTTLE_TIGHT_RATE", "500/m")

    def get_cache_key(self, request, view):
        """Return a cache key when the schema is flagged; otherwise skip throttling."""
        try:
            schema_name = request.user.customer.schema_name
        except AttributeError:
            return None

        if not is_feature_flag_enabled_by_schema(schema_name, OCP_REPORT_RATE_LIMIT_FLAG):
            return None

        cache_key = f"ocp_report_query_tighten_throttle:{schema_name}"
        LOG.debug("OCP report query tighten throttle check: %s", cache_key)
        return cache_key


class AwsTagQueryThrottle(BaseTagQueryThrottle):
    """
    Throttle heavy AWS report queries that use tag (filter or group_by) and large time scope.

    Uses the same rates and Unleash flags as OcpTagQueryThrottle, with a separate counter.
    """

    scope = "aws_tag_query"
    cache_key_label = "aws"

    def _has_tag_query(self, query_params):
        """AWS: any param with tag in filter or group_by."""
        return bool(self._get_param_keys_with_tag(query_params))

    @staticmethod
    def _get_param_value(query_params, key):
        """Return param value from either key or filter[key] (API sends filter[time_scope_units] etc)."""
        return query_params.get(key) or query_params.get(f"filter[{key}]") or ""

    def _is_heavy_query(self, query_params):
        """AWS: heavy when time_scope_units=month and time_scope_value in (-1, -2, -3)."""
        units = self._get_param_value(query_params, "time_scope_units").strip().lower()
        value_str = self._get_param_value(query_params, "time_scope_value").strip()
        return units == TIME_SCOPE_UNITS_MONTHLY and value_str in TIME_SCOPE_VALUES_MONTHLY


class IngressReportsPostThrottle(SimpleRateThrottle):
    """
    Rate limit for POST requests to the ingress reports endpoint (per schema).

    Applied to ``IngressReportsView``; GET requests are skipped (cache key returns None).
    Rate is controlled by ``INGRESS_REPORTS_POST_THROTTLE_RATE`` in settings
    (default 20/min). Ops can tune via app-interface without a code change.

    Throttling is only *enforced* when the ``OCP_INGRESS_POST_RATE_LIMIT_FLAG`` Unleash
    flag is enabled for the schema.  When the flag is off, ``get_cache_key`` returns
    ``None`` so DRF skips the check entirely, preserving current production behaviour
    until the flag is turned on.
    """

    scope = "ingress_reports_post"

    def __init__(self):
        """Load rate from settings so app-interface can tune without a code change."""
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)

    def get_rate(self):
        """Return the configured ingress reports POST throttle rate."""
        return getattr(settings, "INGRESS_REPORTS_POST_THROTTLE_RATE", "20/m")

    def get_cache_key(self, request, view):
        """Return a cache key for POST requests when throttling is enabled; None otherwise.

        Returns ``None`` (throttle skipped) for non-POST requests or when the
        ``OCP_INGRESS_POST_RATE_LIMIT_FLAG`` Unleash flag is off for the schema.
        """
        if request.method != "POST":
            return None
        try:
            schema_name = request.user.customer.schema_name
        except AttributeError:
            return None
        if not is_feature_flag_enabled_by_schema(schema_name, OCP_INGRESS_POST_RATE_LIMIT_FLAG, dev_fallback=True):
            LOG.debug("Ingress reports POST throttle not yet enforced for schema: %s", schema_name)
            return None
        cache_key = f"ingress_reports_post_throttle:{schema_name}"
        LOG.debug("Ingress reports POST throttle check: %s", cache_key)
        return cache_key
