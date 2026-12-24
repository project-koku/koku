#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Listener-facing errors and confirmation statuses for HCCM ingress."""


class KafkaMsgHandlerError(Exception):
    """Raised so the Kafka consumer rewinds and retries the message."""


class AssemblyInFlight(KafkaMsgHandlerError):
    """Another request ID holds the in-flight lock for this assembly.

    Registration leaves the marker in place and the beat retries once the
    lock stages its tar or stale-lock cleanup frees the assembly key. Unlike
    a database failure, this does not stop the rest of the marker batch.
    """


SUCCESS_CONFIRM_STATUS = "success"
FAILURE_CONFIRM_STATUS = "failure"
