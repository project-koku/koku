#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Test the database health checks."""
import time
from unittest.mock import patch

import psycopg2
from django.db import connection
from django.db.utils import OperationalError
from django.test import SimpleTestCase
from psycopg2.extras import wait_select

from koku.celery import app
from masu.celery import tasks
from masu.database import db_health
from masu.prometheus_stats import DB_DEAD_ROW_RATIO
from masu.prometheus_stats import DB_HEALTH_CHECK_TIMESTAMP
from masu.prometheus_stats import DB_OLDEST_TRANSACTION_AGE
from masu.prometheus_stats import DB_STALLED_CLIENT_WRITE_SESSIONS


def _value(gauge):
    return gauge._value.get()


class DBHealthTest(SimpleTestCase):
    """Run the checks against real sessions, outside the transaction that TestCase would open."""

    databases = {"default"}

    def _connect(self, **kwargs):
        params = connection.get_connection_params()
        keys = ("host", "port", "user", "password", "sslmode", "sslrootcert")
        conn = psycopg2.connect(
            dbname=connection.settings_dict["NAME"],
            **{key: params[key] for key in keys if params.get(key)},
            **kwargs,
        )
        self.addCleanup(conn.close)
        return conn

    def _wait_event(self, pid):
        with connection.cursor() as cursor:
            cursor.execute("SELECT wait_event FROM pg_stat_activity WHERE pid = %s", [pid])
            return cursor.fetchone()[0]

    def _stall_session(self):
        """Leave a session blocked on sending a result that its client does not read."""
        conn = self._connect(async_=True)
        wait_select(conn)
        pid = conn.get_backend_pid()
        conn.cursor().execute("SELECT repeat('x', 1000) FROM generate_series(1, 200000)")
        deadline = time.monotonic() + 10
        while self._wait_event(pid) != "ClientWrite":
            self.assertLess(time.monotonic(), deadline, "the session did not stall")
            time.sleep(0.05)

    def test_counts_stalled_session(self):
        """A session blocked on its client is counted once it passes the threshold."""
        self._stall_session()
        tasks.collect_db_session_metrics()
        self.assertEqual(_value(DB_STALLED_CLIENT_WRITE_SESSIONS), 0)
        with patch.object(db_health, "STALLED_AFTER_MINUTES", 0):
            tasks.collect_db_session_metrics()
        self.assertEqual(_value(DB_STALLED_CLIENT_WRITE_SESSIONS), 1)

    def test_idle_transaction_is_old_but_not_stalled(self):
        """An open transaction raises the age without counting as stalled."""
        conn = self._connect()
        conn.cursor().execute("SELECT 1")
        time.sleep(1.1)
        with patch.object(db_health, "STALLED_AFTER_MINUTES", 0):
            tasks.collect_db_session_metrics()
        self.assertEqual(_value(DB_STALLED_CLIENT_WRITE_SESSIONS), 0)
        self.assertGreaterEqual(_value(DB_OLDEST_TRANSACTION_AGE), 1)

    def test_dead_row_ratio(self):
        """The ratio covers only tables above the dead row threshold."""
        self.addCleanup(self._execute, "DROP TABLE IF EXISTS public.db_health_test")
        self._execute("CREATE TABLE public.db_health_test (id int) WITH (autovacuum_enabled = false)")
        self._execute("INSERT INTO public.db_health_test SELECT generate_series(1, 4000)")
        self._execute("DELETE FROM public.db_health_test WHERE id > 1000")
        self._execute("SELECT pg_stat_force_next_flush()")
        with patch.object(db_health, "DEAD_ROWS_MIN", 2999):
            tasks.collect_db_dead_row_metrics()
        self.assertEqual(_value(DB_DEAD_ROW_RATIO), 3)
        tasks.collect_db_dead_row_metrics()
        self.assertEqual(_value(DB_DEAD_ROW_RATIO), 0)

    def _execute(self, sql):
        with connection.cursor() as cursor:
            cursor.execute(sql)

    def test_failed_check_keeps_old_timestamp(self):
        """A failed check does not look fresh, and the timeout does not outlive the check."""
        timestamp = DB_HEALTH_CHECK_TIMESTAMP.labels(check=db_health.SESSIONS_CHECK)
        tasks.collect_db_session_metrics()
        before = _value(timestamp)
        self.assertGreater(before, 0)
        with (
            patch.object(db_health, "STATEMENT_TIMEOUT_MS", 50),
            patch.object(db_health, "SESSIONS_SQL", "SELECT pg_sleep(5), %s"),
            self.assertRaises(OperationalError),
        ):
            tasks.collect_db_session_metrics()
        self.assertEqual(_value(timestamp), before)
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_sleep(0.1)")

    def test_tasks_are_scheduled(self):
        """Both checks run from beat and expire before the next run."""
        for name, expires in (("collect_db_session_metrics", 300), ("collect_db_dead_row_metrics", 3600)):
            with self.subTest(name=name):
                entry = app.conf.beat_schedule[name]
                self.assertIn(entry["task"], app.tasks)
                self.assertEqual(entry["options"]["expires"], expires)
