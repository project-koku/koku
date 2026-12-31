#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Limits of the async report jobs and of heavy tag queries, read from environment variables."""
import re

from django.core.exceptions import ImproperlyConfigured

RATE_PATTERN = re.compile(r"^(\d+)/([smhd])$")
TAG_QUERY_RATE_PATTERN = re.compile(r"^[1-9]\d*/[1-9]\d*[smhd]$")
RATE_PERIOD_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

DEFAULTS = {
    "ASYNC_REPORT_MAX_RUN_SECONDS": 300,
    "ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER": 1,
    "ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER": 2,
    "ASYNC_REPORT_MAX_RESULTS_PER_CUSTOMER": 3,
    "ASYNC_REPORT_MAX_RUNNING_TOTAL": 2,
    "ASYNC_REPORT_MAX_QUEUED_TOTAL": 50,
    "ASYNC_REPORT_MAX_RESULT_BYTES": 10 * 1024 * 1024,
    "ASYNC_REPORT_RESULT_TTL_SECONDS": 3600,
    "ASYNC_REPORT_DOWNLOADED_TTL_SECONDS": 300,
    "ASYNC_REPORT_RECORD_TTL_SECONDS": 86400,
}
MAY_BE_ZERO = {"ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER", "ASYNC_REPORT_MAX_QUEUED_TOTAL"}


def _read_int(env, name, default):
    """Return an integer variable. An empty value, as sent by an unset template parameter, means the default."""
    raw = str(env.get_value(name, default="") or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as error:
        raise ImproperlyConfigured(f"{name} must be an integer, got {raw!r}") from error


def parse_submit_rate(rate):
    """Return (number of jobs, period in seconds) of a rate such as 6/m."""
    match = RATE_PATTERN.match(rate.strip())
    if not match or int(match.group(1)) < 1:
        raise ImproperlyConfigured(f"ASYNC_REPORT_SUBMIT_RATE must look like 6/m (s, m, h or d), got {rate!r}")
    return int(match.group(1)), RATE_PERIOD_SECONDS[match.group(2)]


def read_tag_query_rate(env, name, default):
    """Return a rate such as 1/12h. An empty value, as sent by an unset template parameter, means the default."""
    rate = str(env.get_value(name, default="") or "").strip().lower() or default
    if not TAG_QUERY_RATE_PATTERN.match(rate):
        raise ImproperlyConfigured(f"{name} must look like 1/12h (s, m, h or d), got {rate!r}")
    return rate


def load_async_report_settings(env):
    """Read and validate all limits. Raise ImproperlyConfigured for values that cannot work."""
    values = {name: _read_int(env, name, default) for name, default in DEFAULTS.items()}

    # By default the last queued job of a customer can still start after the earlier ones used their full run time.
    queue_seconds = values["ASYNC_REPORT_MAX_RUN_SECONDS"] * (values["ASYNC_REPORT_MAX_QUEUED_PER_CUSTOMER"] + 1)
    values["ASYNC_REPORT_MAX_QUEUE_SECONDS"] = _read_int(env, "ASYNC_REPORT_MAX_QUEUE_SECONDS", queue_seconds)

    for name, value in values.items():
        minimum = 0 if name in MAY_BE_ZERO else 1
        if value < minimum:
            raise ImproperlyConfigured(f"{name} must be at least {minimum}, got {value}")
    if values["ASYNC_REPORT_MAX_RESULTS_PER_CUSTOMER"] < values["ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER"]:
        raise ImproperlyConfigured(
            "ASYNC_REPORT_MAX_RESULTS_PER_CUSTOMER must not be lower than ASYNC_REPORT_MAX_RUNNING_PER_CUSTOMER"
        )

    values["ASYNC_REPORT_SUBMIT_RATE"] = str(env.get_value("ASYNC_REPORT_SUBMIT_RATE", default="") or "6/m")
    parse_submit_rate(values["ASYNC_REPORT_SUBMIT_RATE"])
    return values
