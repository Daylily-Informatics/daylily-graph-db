"""Scientific answer keys use ordinal positions, never fabricated identifiers."""

import pytest

from tools.semantic_evaluation.cases import Answer, Bound, answers, fixture
from tools.semantic_evaluation.graphdb import query
from tools.semantic_evaluation.postgres import registry
from tools.semantic_evaluation.report import Scenario, decision, summarize, threshold


@pytest.mark.parametrize("size", [96, 384])
def test_shared_membership_is_not_an_input_or_origin(size):
    f = fixture(size)
    a, b = f.cases[:2]
    assert set(answers(f, "impact", 0, "full", 0)) == {c.specimen for c in f.cases}
    assert not [e for e in f.edges if e[0] == 0 and e[2] == "derived_from"]
    assert (a.analysis, b.first, "received") in f.edges
    assert set(answers(f, "provenance", 0, "full", 0)) == {a.specimen}
    assert set(answers(f, "provenance", 1, "full", 0)) == {b.specimen}
    placed = {source: loc for source, loc, rel in f.edges if rel == "placed_at"}
    assert placed[a.result] == placed[b.result]
    assert {src for src, _, rel in f.edges if rel == "produced_by"} == {b.result}
    declarations = registry()
    assert {r.relationship_type for r in declarations.rules} == {
        "member_of",
        "used",
        "derived_from",
        "output_of",
    }
    assert declarations.bindings()["has_member"][1] is True


def test_two_witnesses_collapse_then_one_and_final_support_are_withdrawn():
    f = fixture(2)
    case = f.cases[0]
    initial = answers(f, "provenance", 0, "full", 0)
    retained = answers(f, "provenance", 0, "full", 1)
    assert set(initial) == set(retained) == {case.specimen}
    assert len(initial[case.specimen]) == 2
    assert len(retained[case.specimen]) == 1
    (remaining,) = retained[case.specimen]
    assert remaining[3] == case.second_input
    assert remaining in initial[case.specimen]
    assert answers(f, "provenance", 0, "full", 2) == {}
    assert answers(f, "impact", 0, "full", 0) == answers(f, "impact", 0, "full", 2)
    assert answers(f, "provenance", 1, "full", 0) == answers(
        f, "provenance", 1, "full", 2
    )


def test_hidden_support_cannot_replace_a_retracted_visible_witness():
    f = fixture(96)
    c = f.cases[0]
    (path,) = answers(f, "provenance", 0, "restricted", 0)[c.specimen]
    assert path[3] == c.first_input
    assert not set(path[::2]).intersection(f.hidden("restricted"))
    assert answers(f, "provenance", 0, "restricted", 1) == {}
    assert len(answers(f, "impact", 0, "restricted", 0)) == 95


def test_truncated_or_incomplete_empty_answer_never_qualifies():
    bound = Bound(fixture(2), [], [])
    incomplete = Answer(frozenset(), (), complete=False, partial=True)
    assert incomplete.disposition(bound, {}, ids_only=False) == "partial"
    incomplete.truncated = True
    assert incomplete.disposition(bound, {}, ids_only=False) == "truncated"
    assert (
        Answer(frozenset(), None).disposition(bound, {}, ids_only=False)
        == "incorrect_evidence"
    )


@pytest.mark.parametrize("question", ["impact", "provenance"])
def test_graphdb_inference_does_not_replace_visible_assertion_evidence(question):
    direct = query("urn:eval:", question, 0, infer=False, ids_only=False)
    inferred = query("urn:eval:", question, 0, infer=True, ids_only=False)
    warm = query("urn:eval:", question, 0, infer=True, ids_only=True)
    assert "t:ancestor" not in direct
    assert "t:ancestor" in inferred and "t:ancestor" in warm
    for text in (direct, inferred):
        assert "t:property t:has_specimen" in text
        assert "t:revision" in text
    assert "t:revision" not in warm
    assert ("t:has_member" in inferred) == (question == "impact")


def test_latency_denominators_and_break_even_are_explicit():
    samples = [
        {"workload": "impact", "status": state, "elapsed_ms": value}
        for state, value in [
            ("partial", 1),
            ("complete", 7),
            ("complete", 10),
            ("stale", 2),
        ]
    ]
    data = summarize(samples)["impact"]
    assert (data["n"], data["p50_ms"], data["p95_ms"]) == (2, 7, 10)
    assert data["outcomes"]["partial"] == data["outcomes"]["stale"] == 1
    assert threshold(10, 7, 4)["reads_per_period"] == 4
    assert threshold(10, 7, 7)["status"] == "no_positive_read_saving"


def test_decision_uses_both_workloads_and_two_distinct_refreshes():
    # Unit arithmetic only. These inputs are not benchmark observations.
    def model(arm, impact, provenance):
        means = {
            "impact": impact,
            "provenance": provenance,
            "first_current": 1,
            "final_current": 1,
            "initial_build": 10,
            "first_rebuild": 2,
            "final_rebuild": 4,
        }
        return {
            "format": "tapdb.semantic-evaluation/v2",
            "arm": arm,
            "samples": [],
            "conditions": {
                "size": 96,
                "workload": "proof",
                "protocol": "separate-proof-and-id-series/v1",
            },
            "summary": {key: {"mean_ms": value} for key, value in means.items()},
        }

    scenario = Scenario(period="day", impact_share=0.5, full_builds=1, corrections=2)
    a, b = model("semantic", 4, 6), model("projection", 2, 4)
    evidence = decision(a, b, scenario)
    assert evidence["time_ms"]["reads_per_period"] == 8
    assert evidence["cost_usd"]["status"] == "unmeasured"
    b["samples"].append({"status": "stale"})
    assert decision(a, b, scenario)["time_ms"]["status"] == "unmeasured"
    b["conditions"]["size"] = 384
    with pytest.raises(ValueError, match="matched"):
        decision(a, b, scenario)
    with pytest.raises(ValueError, match="eligible"):
        decision(dict(a, arm="graphdb-on"), b, scenario)
    a["conditions"]["workload"] = "ids"
    with pytest.raises(ValueError, match="proof-series"):
        decision(a, b, scenario)
