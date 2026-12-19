#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Skip concurrent processing of the same OCP payload on the legacy Kafka listener (COST-8751).

The same payload can be delivered twice within seconds (for example uploaded twice), and two
listener pods then process it at the same time. Both pass the ``completed_datetime`` check in
``record_report_status`` and both write the report, which duplicates its usage data.

``process_messages`` opens a scope with ``payload_lock_scope``; ``extract_payload`` calls
``try_lock_payload`` once it knows which report files the payload carries. The lock is a
session-scoped PostgreSQL advisory lock held until the scope ends, so it covers extraction and
line item processing, which run in the same thread and database session on the legacy path.

A delivery that finds the payload locked is not dropped: ``extract_payload`` raises
``PayloadInProgressError`` and the listener rewinds the Kafka offset, so the delivery is retried
until the holder finishes (the files it completed are then skipped by ``record_report_status``) or
dies (PostgreSQL releases its session lock and the retry processes the payload). The offset is
never committed for a delivery that did no work.

Outside a scope (the staged ingress path, which extracts and processes in separate Celery tasks)
no lock is taken.

Design: docs/architecture/ocp-idempotent-report-processing.md
"""
import contextvars
import hashlib
import logging
from contextlib import contextmanager

from django.db import connection
from django.db import DatabaseError

from api.common import log_json

LOG = logging.getLogger(__name__)

LOCK_NAMESPACE = "ocp_payload"


class PayloadInProgressError(Exception):
    """Another worker is processing the same payload; retry the delivery later."""


_held_keys = contextvars.ContextVar("ocp_payload_lock_held_keys", default=None)


def payload_lock_key(provider_uuid, manifest_uuid, report_files):
    """Return the 64-bit advisory lock key for one payload.

    The key covers the provider the payload was resolved to, the manifest and the report files in
    this payload: duplicates of the same payload share it; size-split payloads of one manifest (one
    file per tarball) and uploads resolved to different providers do not. A 64-bit key from sha256
    keeps collisions between different payloads, which would delay one of them, negligible.
    """
    files = "\n".join(sorted(str(name) for name in report_files))
    digest = hashlib.sha256(
        f"{LOCK_NAMESPACE}\n{provider_uuid}\n{manifest_uuid}\n{files}".encode(), usedforsecurity=False
    ).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@contextmanager
def payload_lock_scope():
    """Hold the payload locks taken inside this scope until it ends."""
    held = []
    token = _held_keys.set(held)
    try:
        yield
    finally:
        _held_keys.reset(token)
        for key in held:
            _unlock(key)


def try_lock_payload(provider_uuid, manifest_uuid, report_files, context=None):
    """Try to take the payload lock; return False when another session holds it.

    Returns True without locking when called outside ``payload_lock_scope``.
    """
    held = _held_keys.get()
    if held is None:
        return True
    key = payload_lock_key(provider_uuid, manifest_uuid, report_files)
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [key])
        acquired = cursor.fetchone()[0]
    if acquired:
        held.append(key)
    else:
        LOG.info(
            log_json(
                manifest_uuid,
                msg="payload is being processed by another worker, retrying later",
                context=context or {},
                report_files=sorted(str(name) for name in report_files),
            )
        )
    return acquired


def _unlock(key):
    """Release a payload lock taken by this session.

    When the connection was closed in the meantime (the listener closes it after database
    errors), PostgreSQL has already released the session's locks; that is logged, not raised.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [key])
    except DatabaseError as error:
        LOG.warning(log_json(msg="could not release OCP payload lock", lock_key=key, error=str(error)))
