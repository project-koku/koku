#
# Copyright 2026 Red Hat Inc.
# SPDX-License-Identifier: Apache-2.0
#
"""Check the driver arguments for tag rates on both database backends."""
import pkgutil
from unittest.mock import Mock

from django.test import SimpleTestCase
from jinjasql import JinjaSql

from koku.trino_database import executescript


class TagRateBindingsTest(SimpleTestCase):
    def test_tag_templates_bind_labels_per_statement(self):
        templates = (
            "hourly_cost_vm_tag_based",
            "hourly_vm_core_tag_based",
            "monthly_vm_core_tag_based",
            "monthly_project_tag_based",
            "monthly_cost_gpu",
        )
        for folder, style in (("trino_sql", "qmark"), ("self_hosted_sql", "pyformat")):
            prepare = JinjaSql(param_style=style).prepare_query
            for name in templates:
                for suffix in ("", "_rtu"):
                    path = f"{folder}/openshift/cost_model/{name}{suffix}.sql"
                    sql = pkgutil.get_data("masu.database", path).decode()
                    for rates in ("explicit", "mixed", "default"):
                        with self.subTest(path=path, rates=rates):
                            self._check_bindings(sql, prepare, name, rates)

    def _check_bindings(self, sql, prepare, name, rates):
        gpu = name == "monthly_cost_gpu"
        key = "amd" if gpu else "app.kubernetes.io/team"
        values = {"MI250": 10, "MI300X": 20} if gpu else {"West Coast": 10, "Montréal": 20}
        params = {
            "schema": "org1234567",
            "report_period_id": 1,
            "source_uuid": "00000000-0000-0000-0000-000000000001",
            "start_date": "2026-01-01",
            "end_date": "2026-01-31",
            "year": "2026",
            "month": "01",
            "cluster_id": "ocp",
            "cluster_alias": "ocp",
            "cost_model_id": "00000000-0000-0000-0000-000000000003",
            "rate_uuid": "00000000-0000-0000-0000-000000000002",
            "custom_name": "Team cost",
            "metric_type": "cpu",
            "rate_type": "Infrastructure",
            "amortized_denominator": 31,
            "use_fractional_hours": True,
            "tag_key": key,
        }
        if rates != "default":
            params["value_rates"] = values
        if rates != "explicit":
            params["default_rate"] = 5

        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.fetchall.return_value = []
        executescript(connection, sql, params=params, preprocessor=prepare)
        self.assertEqual(cursor.execute.call_count, 2 if gpu else 1)
        for execution in cursor.execute.call_args_list:
            statement = execution.args[0]
            bindings = execution.kwargs["params"]
            if isinstance(bindings, dict):
                for param in bindings:
                    self.assertIn(f"%({param})s", statement)
                bindings = list(bindings.values())
            else:
                self.assertEqual(statement.count("?"), len(bindings))
            for label in (key, *params.get("value_rates", {})):
                self.assertNotIn(label, statement)
                self.assertIn(label, bindings)
