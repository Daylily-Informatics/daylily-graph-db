"""Offline report contracts. No workload or cloud resources are needed."""

from contextlib import nullcontext
import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock

from tapdb_benchmark.environment import collect, deployment
from tapdb_benchmark.report import export


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.path = self.root / "deployment.json"
        self.public = {
            "runner_provider": "aws",
            "runner_region": "us-east-1",
            "runner_zone": "us-east-1a",
            "runner_instance_type": "t3.medium",
            "database_provider": "aws",
            "database_region": "us-east-1",
            "database_zone": "us-east-1a",
            "database_instance_type": "db.t4g.medium",
            "database_service": "aurora-postgresql",
            "placement": "same-zone",
        }

    def test_incomplete_and_private_cloud_inputs_fail(self):
        for edit in (
            {"host": "private"},
            {"database_region": "us-west-2"},
            {"runner_zone": None},
            {"runner_instance_type": ""},
        ):
            with self.subTest(edit=edit):
                self.path.write_text(json.dumps(self.public | edit))
                with self.assertRaises(ValueError):
                    deployment(self.path, engine="aurora", region="us-east-1")
        del self.public["database_instance_type"]
        self.path.write_text(json.dumps(self.public))
        with self.assertRaisesRegex(ValueError, "database_instance_type"):
            deployment(self.path, engine="aurora", region="us-east-1")

    def test_non_cloud_backend(self):
        private = {
            "runner_provider": "local",
            "database_provider": "local",
            "database_service": "postgresql",
            "placement": "same-host",
        }
        self.path.write_text(json.dumps(private))
        self.assertEqual(deployment(self.path, engine="local", region=""), private)

    def test_aurora_telemetry_avoids_unsupported_wal_functions(self):
        from tapdb_benchmark.runner import snapshot

        for backend in ("local", "aurora"):
            with self.subTest(backend=backend):
                rt = MagicMock(engine_type=backend, schema="study")
                session = MagicMock()
                session.execute.return_value.mappings.return_value.one.return_value = {
                    "db_bytes": 1024,
                    "temp_bytes": 0,
                    "blocks_read": 1,
                }
                session.execute.return_value.scalar_one.return_value = 100
                conn = MagicMock()
                conn.session_scope.return_value = nullcontext(session)
                result = snapshot(rt, conn)
                sql = " ".join(
                    str(call.args[0]) for call in session.execute.call_args_list
                )
                self.assertEqual(result["blocks_read"], 1)
                if backend == "aurora":
                    self.assertNotIn("wal", sql)
                    self.assertNotIn("wal_bytes", result)
                else:
                    self.assertEqual(result["wal_bytes"], 100)

    def test_saved_report_exposes_region_class_and_patches_per_run(self):
        self.path.write_text(json.dumps(self.public))
        rt = MagicMock(engine_type="aurora", region="us-east-1")
        session = MagicMock()
        session.execute.return_value.mappings.return_value.one.return_value = {
            "postgresql_version": "18.6",
            "max_connections": 100,
        }
        session.execute.return_value.scalar_one.return_value = "18.6.2"
        rt.connect.return_value.__enter__.return_value.session_scope.return_value = (
            nullcontext(session)
        )
        conditions = collect(rt, self.path)
        doc = dict(
            format="tapdb-benchmark/2",
            run="experiment",
            started_utc="2026-12-14",
            label="test",
            revision="16.0.0",
            command="populate",
            pool=1,
            backend="aurora",
            tool_version="2.0.0",
            environment=conditions,
            schema_revision="16.0.0",
            python="3.12",
            versions={},
            result={"exit_code": 0, "objects": 1000},
        )
        out = self.root / "report"
        export([doc], out, "Study")
        with (out / "environment.csv").open() as stream:
            (row,) = csv.DictReader(stream)
        self.assertEqual(row["runner_instance_type"], "t3.medium")
        self.assertEqual(row["database_region"], "us-east-1")
        self.assertEqual(row["aurora_version"], "18.6.2")
        self.assertIn("db.t4g.medium", (out / "index.html").read_text())
        self.assertEqual(
            json.loads((out / "aggregates.json").read_text())[0]["environment"],
            conditions,
        )
