"""Evaluation protocol examples with in-memory ordinal evidence only."""

import json
from contextlib import contextmanager
from io import StringIO
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy.sql.dml import Insert

from tools.semantic_evaluation import __main__ as runner
from tools.semantic_evaluation.cases import Answer, Bound, fixture
from tools.semantic_evaluation.projection import ProjectionSettings, StudyStore
from tools.semantic_evaluation.report import Scenario, decision


def settings(scope, **changes):
    private = dict(
        study_only=True,
        scope=scope,
        schema_name="study",
        loader_user="study_loader",
        reader_user="study_reader",
    )
    return ProjectionSettings(**(private | changes))


class Loader:
    """Expose INSERT only. The measured implementation cannot provision tables."""

    def __init__(self):
        self.rows = []
        self.fail = False

    @contextmanager
    def begin(self):
        yield self
        if self.fail:
            raise RuntimeError("study commit failed")

    def execute(self, statement, rows):
        assert isinstance(statement, Insert)
        self.rows.extend(rows)


class Reader:
    @contextmanager
    def connect(self):
        yield self

    def scalars(self, statement):
        self.statement = statement
        return SimpleNamespace(all=lambda: [])


def test_principals_and_scope_are_bound_before_issuance():
    with pytest.raises(ValidationError, match="separate"):
        settings("restricted", reader_user="study_loader")
    with pytest.raises(ValidationError):
        settings("restricted", study_only=False)
    with pytest.raises(ValidationError):
        settings("restricted", schema_name="public")
    rt = SimpleNamespace(name="runtime", schema="native")
    with pytest.raises(ValueError, match="matching policy"):
        settings("full").bind(rt, None, "restricted", None)
    with pytest.raises(ValueError, match="runtime"):
        settings("full", reader_user="runtime").bind(rt, None, "full", None)


def test_generation_changes_only_after_commit_and_failed_rebuild_cannot_serve():
    loader, reader = Loader(), Reader()
    study = StudyStore(settings("restricted"), loader=loader, reader=reader)
    full = StudyStore(settings("full"), loader=Loader(), reader=Reader())
    assert study.table.name != full.table.name
    assert study.series != full.series
    proof = [[1, 1], [2, 3], [4, 1]]
    study.publish([("impact", proof)])
    first = study.current
    assert loader.rows[0] == {
        "series": study.series,
        "generation": first,
        "policy": "restricted",
        "rule_version": "1",
        "question": "impact",
        "root_ordinal": 1,
        "target_ordinal": 4,
        "proof": proof,
    }
    study.publish([("impact", proof)])
    assert study.current != first
    study.read("impact", 1, ids_only=False)
    predicates = reader.statement.whereclause.clauses
    filters = {expr.left.name: expr.right.value for expr in predicates}
    assert filters == {
        "series": study.series,
        "generation": study.current,
        "policy": "restricted",
        "rule_version": "1",
        "question": "impact",
        "root_ordinal": 1,
    }
    loader.fail = True
    with pytest.raises(RuntimeError, match="commit"):
        study.publish([("impact", proof)])
    with pytest.raises(RuntimeError, match="No committed"):
        study.read("impact", 1, ids_only=True)


@pytest.mark.parametrize(
    ("arm", "workload"),
    [
        ("semantic", "ids"),
        ("projection", "proof"),
        ("graphdb-on", "proof"),
        ("graphdb-off", "ids"),
    ],
)
def test_unconfigured_arm_has_no_runtime_or_samples(arm, workload):
    args = SimpleNamespace(
        arm=arm,
        workload=workload,
        projection=None,
        graphdb=None,
        client_revision="client",
        schema_revision="schema",
        kit_revision="kit",
        size=96,
        seed=7,
        rounds=10,
        warmups=2,
        scope="restricted",
    )
    out = StringIO()
    runner.measure(args, out)
    record = json.loads(out.getvalue())
    assert record["status"] == "unmeasured"
    assert record["summary"] == {} and record["samples"] == []
    assert "environment" not in record["conditions"]
    if arm == "projection":
        scenario = Scenario(
            period="day", impact_share=0.5, full_builds=1, corrections=2
        )
        demand = {
            "arm": "fixed",
            "format": record["format"],
            "conditions": record["conditions"],
        }
        result = decision(demand, record, scenario)
        assert (
            result["time_ms"]["status"] == result["cost_usd"]["status"] == "unmeasured"
        )


def test_one_question_per_cycle_and_no_extra_cache_warming():
    series = list(runner.schedule(384, 2, 5, 77))
    assert len(series) == 14
    for k in range(-2, 5):
        group = [(name, idx) for cycle, name, idx in series if cycle == k]
        assert {name for name, _ in group} == {"impact", "provenance"}
        assert group[0][1] == group[1][1]


def test_answer_key_and_semantic_conversion_follow_the_stopwatch(monkeypatch):
    events = []

    def tick():
        events.append("clock")
        return len(events) * 1_000_000

    def expected(*args):
        events.append("answer-key")
        return {}

    class Example:
        # The reader ignores the selector. No persisted identity is invented.
        bound = Bound(fixture(2), [SimpleNamespace(euid=None)], [])

        def read(self, *args, **kwargs):
            events.append("read")
            return {}

        def for_comparison(self, question, response):
            events.append("convert")
            return Answer(frozenset(), ())

    monkeypatch.setattr(runner, "perf_counter_ns", tick)
    monkeypatch.setattr(runner, "answers", expected)
    sample = runner.sample(Example(), "impact", 0, "full", 0)
    assert events == ["clock", "read", "clock", "convert", "answer-key"]
    assert sample["status"] == "complete"
    events.clear()
    current = runner.sample(Example(), "impact", 0, "restricted", 2, since=0)
    assert events == ["read", "clock", "convert", "answer-key", "answer-key"]
    assert current["status"] == "no_visible_delta"
