#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Database health checks published as Prometheus gauges."""
from django.db import connection
from django.db import transaction

from masu.prometheus_stats import DB_DEAD_ROW_RATIO
from masu.prometheus_stats import DB_HEALTH_CHECK_TIMESTAMP
from masu.prometheus_stats import DB_OLDEST_TRANSACTION_AGE
from masu.prometheus_stats import DB_STALLED_CLIENT_WRITE_SESSIONS

SESSIONS_CHECK = "sessions"
DEAD_ROWS_CHECK = "dead_rows"

STALLED_AFTER_MINUTES = 30
DEAD_ROWS_MIN = 5_000_000
STATEMENT_TIMEOUT_MS = 60_000

# A session in ClientWrite is blocked sending data to its client. One that stays there
# is stuck, and its open transaction stops vacuum from removing dead rows.
SESSIONS_SQL = """
SELECT count(*) FILTER (
         WHERE state = 'active'
           AND wait_event = 'ClientWrite'
           AND state_change < now() - make_interval(mins => %s)
       ),
       coalesce(extract(epoch FROM max(now() - xact_start)), 0)
FROM pg_stat_activity
WHERE backend_type = 'client backend'
  AND datname = current_database()
"""

DEAD_ROWS_SQL = """
SELECT coalesce(max(n_dead_tup::float8 / greatest(n_live_tup, 1)), 0)
FROM pg_stat_user_tables
WHERE n_dead_tup > %s
"""


def _fetch_row(sql, params):
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(STATEMENT_TIMEOUT_MS)])
        cursor.execute(sql, params)
        return cursor.fetchone()


def publish_session_health():
    """Publish the number of stalled sessions and the age of the oldest open transaction."""
    stalled, oldest_age = _fetch_row(SESSIONS_SQL, [STALLED_AFTER_MINUTES])
    DB_STALLED_CLIENT_WRITE_SESSIONS.set(stalled)
    DB_OLDEST_TRANSACTION_AGE.set(float(oldest_age))
    DB_HEALTH_CHECK_TIMESTAMP.labels(check=SESSIONS_CHECK).set_to_current_time()
    return {"stalled_sessions": stalled, "oldest_transaction_seconds": int(oldest_age)}


def publish_dead_row_ratio():
    """Publish the highest dead to live row ratio among tables with many dead rows."""
    (ratio,) = _fetch_row(DEAD_ROWS_SQL, [DEAD_ROWS_MIN])
    DB_DEAD_ROW_RATIO.set(ratio)
    DB_HEALTH_CHECK_TIMESTAMP.labels(check=DEAD_ROWS_CHECK).set_to_current_time()
    return {"dead_row_ratio": round(ratio, 2)}
