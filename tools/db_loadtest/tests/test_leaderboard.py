"""Offline comparison of recorded environments. All fixtures are synthetic."""

import csv
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tapdb_benchmark.report import export, report_cli


def submission(run, pool, rates=(20, 28), **changes):
    parameters = {
        "work": ["W-1/typed"],
        "clients": [1, 2],
        "size": 10000,
        "warm": 60,
        "seconds": 300,
        "telemetry": "postgres",
        "offset": 765,
        **changes,
    }
    stages = []
    for n, rate in enumerate(rates, 1):
        count = int(rate * parameters["seconds"])
        stages.append(
            dict(
                number=n,
                op="W-1/typed",
                tier=parameters["size"],
                threads=n,
                mode="closed",
                offset=parameters["offset"],
                warm=parameters["warm"],
                telemetry=parameters["telemetry"],
                started_utc="2026-12-14T00:00:00Z",
                sequence_start=0,
                errors_including_warmup={},
                conflicts_including_warmup=0,
                intervals=[
                    dict(
                        seconds=parameters["seconds"],
                        useful=count,
                        terminal=count,
                        started=count,
                        offers=count,
                        partial=0,
                        unexpected=0,
                        goodput=rate,
                        total=[1, 2, 3],
                        outcomes={"ok": count},
                    )
                ],
            )
        )
    return dict(
        format="tapdb-benchmark/2",
        run=run,
        label="same-label",
        started_utc="2026-12-14T00:00:00Z",
        command="closed",
        revision="16.0.0",
        tool_version="2.0.0",
        schema_revision="16.0.0",
        python="3.12",
        backend="local",
        pool=pool,
        pool_overflow=0,
        issuance_version=1,
        versions={"daylily-tapdb": "16.0.0", "meridian-euid": "2.1.0"},
        environment=dict(
            runner_provider="local",
            database_provider="local",
            database_service="postgresql",
            postgresql_version="18.6",
            placement="same-host",
        ),
        parameters=parameters,
        result={"exit_code": 0, "stages": stages},
    )


class ConfigurationReportTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.out = Path(workspace.name) / "comparison"

    def test_pool_settings_compete_once_per_run_and_keep_each_configuration(self):
        first = submission("first", 4, (33, 30))
        second = submission("second", 8)
        third = submission("third", 16)
        export([first, second, third], self.out, "Pool study")
        with (self.out / "leaderboard.csv").open() as stream:
            records = list(csv.DictReader(stream))
        self.assertEqual(
            [(r["run"], r["rank"], r["entries"], r["stage"]) for r in records],
            [
                ("first", "1", "3", "1"),
                ("second", "2", "3", "2"),
                ("third", "2", "3", "2"),
            ],
        )
        config = json.loads((self.out / "configurations.json").read_text())
        self.assertEqual(config["second"]["pool"], 8)
        self.assertEqual(config["first"]["parameters"]["clients"], [1, 2])
        self.assertIn("Rank 2 of 3", (self.out / "badges/second.svg").read_text())
        self.assertIn(
            "leaderboard.html#second-2-1", (self.out / "BADGES.md").read_text()
        )

    def test_different_protocols_and_ineligible_sweeps_do_not_inflate_denominator(self):
        good = submission("sample", 8)
        partial = submission("truncated", 8)
        partial["result"]["stages"][0]["intervals"][0]["partial"] = 1
        failed = submission("failed", 8)
        failed["result"]["exit_code"] = 1
        export(
            [
                good,
                partial,
                failed,
                submission("short", 8, seconds=20),
                submission("offset", 8, offset=500),
                submission("observer", 8, telemetry="client"),
                submission("small", 8, size=1000),
            ],
            self.out,
            "Comparisons",
        )
        with (self.out / "leaderboard.csv").open() as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(
            {r["run"] for r in rows}, {"sample", "offset", "observer", "small"}
        )
        self.assertEqual({r["entries"] for r in rows}, {"1"})
        self.assertIn(
            "Rank 1 of 1 · baseline", (self.out / "badges/sample.svg").read_text()
        )
        with (self.out / "measurements.csv").open() as stream:
            self.assertEqual(len(list(csv.DictReader(stream))), 14)

    def test_duplicate_submission_cannot_vote_twice(self):
        doc = submission("copy", 8)
        with self.assertRaisesRegex(ValueError, "Duplicate run"):
            export([doc, doc], self.out, "Reused IDs")

    def test_matching_regions_share_a_rank_group_but_distinct_tags_do_not(self):
        east = submission("east", 8)
        west = submission("west", 8, rates=(24, 30))
        dev = submission("development", 8)
        release = Path(__file__).parents[1] / "releases" / "16.0.0.json"
        for doc, region in ((east, "us-east-1"), (west, "us-west-1")):
            doc["environment"].update(runner_region=region, database_region=region)
            doc.update(json.loads(release.read_text()))
        export([east, west, dev], self.out, "Placement and software")
        with (self.out / "leaderboard.csv").open() as stream:
            index = {row["run"]: row for row in csv.DictReader(stream)}
        self.assertEqual(index["east"]["rank"], "2")
        self.assertEqual(index["west"]["entries"], "2")
        self.assertEqual(index["development"]["entries"], "1")
        self.assertEqual(index["west"]["release_tag"], "16.0.0")
        self.assertEqual(index["west"]["database_region"], "us-west-1")

    def test_release_attribution_cannot_relabel_another_package(self):
        doc = submission("untagged", 8)
        doc["versions"]["daylily-tapdb"] = "15.0.0.dev0"
        source = self.out.parent / "development.json"
        source.write_text(json.dumps(doc))
        release = Path(__file__).parents[1] / "releases" / "16.0.0.json"
        with self.assertRaisesRegex(ValueError, "installed TapDB"):
            report_cli(
                [
                    "--inputs",
                    str(source),
                    "--release",
                    str(release),
                    "--title",
                    "Board",
                    "--dest",
                    str(self.out),
                ]
            )

    def test_public_alias_survives_contribution_and_rebuild(self):
        source = self.out.parent / "original.json"
        source.write_text(json.dumps(submission("paper", 8)))
        contribution = self.out.parent / "contribution"
        report_cli(
            [
                "--inputs",
                str(source),
                "--title",
                "My entry",
                "--dest",
                str(contribution),
                "--contributor",
                "example",
            ]
        )
        report_cli(
            [
                "--inputs",
                str(contribution / "aggregates.json"),
                "--title",
                "Board",
                "--dest",
                str(self.out),
            ]
        )
        with (self.out / "leaderboard.csv").open() as stream:
            self.assertEqual(next(csv.DictReader(stream))["contributor"], "example")
