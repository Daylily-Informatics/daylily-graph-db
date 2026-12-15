from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from daylily_tapdb.issuance import IssuanceProfile
from daylily_tapdb.models.audit import audit_log
from daylily_tapdb.models.instance import generic_instance
from daylily_tapdb.models.lineage import generic_instance_lineage
from daylily_tapdb.models.template import generic_template
from daylily_tapdb.revisions import RevisionConflict
from daylily_tapdb.templates.manager import TemplateManager
from daylily_tapdb.validation.governance import (
    DEFAULT_VALIDATOR_REF,
    REPAIR_RECORD_TEMPLATE_CODE,
    assess_object,
    create_repair_record,
    editor_data,
    editor_data_for_object,
    ensure_core_governance_objects,
    normalize_validator_ref,
    repair_template,
    validator_ref_for_object,
)


class _Query:
    def __init__(self, rows):
        self._rows = list(rows)

    def filter_by(self, **kwargs):
        return _Query(
            [
                row
                for row in self._rows
                if all(
                    getattr(row, key, None) == value for key, value in kwargs.items()
                )
            ]
        )

    def filter(self, *args, **kwargs):
        del args, kwargs
        return self

    def order_by(self, *args, **kwargs):
        del args, kwargs
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _Session:
    def __init__(self, rows):
        self.rows = rows
        self.added = []
        self.info = {"tapdb.issuance_profile": IssuanceProfile(1, "canonical")}
        self.bind = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    def begin_nested(self):
        return nullcontext()

    def refresh(self, obj, *, with_for_update):
        assert with_for_update is True

    def query(self, model):
        return _Query(self.rows.get(model, []))

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        for index, obj in enumerate(self.added, start=700):
            if getattr(obj, "uid", None) is None:
                obj.uid = index
            if getattr(obj, "euid", None) is None:
                obj.euid = f"stored-row-{index}"

    @property
    def no_autoflush(self):
        return nullcontext()


def _template(
    *,
    uid=1,
    euid="stored-template",
    category="container",
    type_name="plate",
    subtype="96well-generic",
    validator_ref="UNIVERSAL_PASS@1",
):
    return SimpleNamespace(
        uid=uid,
        euid=euid,
        name=f"{category}/{type_name}/{subtype}",
        domain_code="Z",
        issuer_app_code="daylily-tapdb",
        tenant_id=None,
        bstatus="active",
        is_singleton=False,
        category=category,
        type=type_name,
        subtype=subtype,
        version="1.0",
        instance_prefix="GVR" if category in {"governance", "evidence"} else "SMP",
        instance_polymorphic_identity="generic_instance",
        validator_ref=validator_ref,
        is_deleted=False,
    )


def _instance():
    return SimpleNamespace(
        __table__=generic_instance.__table__,
        uid=10,
        euid="stored-subject",
        issuer_app_code="daylily-tapdb",
        domain_code="Z",
        record_revision=7,
        polymorphic_discriminator="generic_instance",
        name="Sample",
        template_uid=1,
        tenant_id=None,
        category="container",
        type="plate",
        subtype="96well-generic",
        version="1.0",
        json_addl={"properties": {"color": "blue"}},
        is_deleted=False,
    )


def test_assess_object_uses_template_validator_without_mutating_subject(monkeypatch):
    subject = _instance()
    session = _Session(
        {
            generic_template: [_template(validator_ref="CUSTOM_VALIDATOR@1")],
            generic_instance: [subject],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )

    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.find_object_by_euid",
        lambda _session, euid: (
            (subject, "instance") if euid == subject.euid else (None, None)
        ),
    )
    assessment = assess_object(session, "stored-subject")

    assert assessment.validator_ref == "CUSTOM_VALIDATOR@1"
    assert assessment.state == "not_evaluated_current"
    assert assessment.subject_mutated is False
    assert subject.json_addl == {"properties": {"color": "blue"}}


def test_governance_helpers_cover_defaults_and_editor_data(monkeypatch):
    subject = _instance()
    session = _Session(
        {
            generic_template: [_template(validator_ref="  ")],
            generic_instance: [subject],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )

    assert normalize_validator_ref(None) == DEFAULT_VALIDATOR_REF
    assert (
        validator_ref_for_object(session, _template(validator_ref="V@2"), "template")
        == "V@2"
    )
    assert (
        validator_ref_for_object(session, SimpleNamespace(), "instance")
        == DEFAULT_VALIDATOR_REF
    )

    payload = editor_data(
        subject_ref="stored-subject",
        validator_ref="CUSTOM@1",
        evidence={"bad": "shape"},
        context={"source": "unit"},
    )
    assert payload["assessment"]["state"] == "not_evaluated_current"
    assert payload["raw"]["supports_jump_to_finding"] is True
    assert payload["structured"]["last_valid_state_policy"] == (
        "freeze_structured_view_on_invalid_raw_json"
    )

    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.find_object_by_euid",
        lambda _session, euid: (
            (subject, "instance") if euid == "stored-subject" else (None, None)
        ),
    )
    object_payload = editor_data_for_object(
        session, "stored-subject", context={"ui": "test"}
    )
    assert object_payload["assessment"]["context"]["ui"] == "test"

    with pytest.raises(LookupError, match="Object not found"):
        assess_object(session, "missing-subject")


def test_ensure_core_governance_objects_inserts_and_skips_existing_refs():
    existing = SimpleNamespace(
        json_addl={"properties": {"governance_ref": "UNIVERSAL_PASS@1"}}
    )
    session = _Session(
        {
            generic_template: [
                _template(
                    category="governance", type_name="validator", subtype="definition"
                )
            ],
            generic_instance: [existing],
        }
    )

    inserted = ensure_core_governance_objects(
        session,
        domain_code="Z",
        owner_repo_name="daylily-tapdb",
        issuance_profile=IssuanceProfile(1, "canonical"),
    )

    assert inserted == 3
    assert len(session.added) == 3
    assert {obj.json_addl["properties"]["governance_ref"] for obj in session.added} == {
        "TAPDB_EMPTY_TERMINOLOGY@1",
        "TAPDB_ANY_RELATIONSHIP@1",
        "TAPDB_NO_POSITION@1",
    }


def test_ensure_core_governance_objects_skips_non_postgres_sessions():
    session = _Session({})
    session.bind = SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    assert (
        ensure_core_governance_objects(
            session,
            domain_code="Z",
            owner_repo_name="daylily-tapdb",
            issuance_profile=IssuanceProfile(1, "canonical"),
        )
        == 0
    )


def test_create_repair_record_creates_evidence_without_mutating_subject(monkeypatch):
    subject = _instance()
    template = _template(
        uid=99,
        euid="repair-template",
        category="evidence",
        type_name="repair",
        subtype="record",
    )
    session = _Session(
        {
            generic_template: [_template(), template],
            generic_instance: [subject],
            generic_instance_lineage: [],
            audit_log: [],
        }
    )

    def resolve(manager, target, code, *, domain_code):
        assert target is session
        assert code == REPAIR_RECORD_TEMPLATE_CODE
        assert domain_code == "Z"
        return template

    monkeypatch.setattr(TemplateManager, "get_template", resolve)
    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.find_object_by_euid",
        lambda _session, euid: (
            (subject, "instance") if euid == subject.euid else (None, None)
        ),
    )
    result = create_repair_record(
        session,
        domain_code="Z",
        subject_euid="stored-subject",
        actor="tester",
        reason="correct color",
        repair_payload={"properties": {"color": "red"}},
    )

    assert result["subject_euid"] == "stored-subject"
    assert result["subject_record_revision"] == 7
    record, edge = session.added
    assert record.json_addl["properties"]["subject_record_revision"] == 7
    assert result["lineage_euid"] == edge.euid
    assert edge.relationship_type == "has_repair_evidence"
    assert (edge.parent_instance_uid, edge.child_instance_uid) == (
        subject.uid,
        record.uid,
    )
    assert result["properties"]["new_evidence_ref"] == "#/properties/repair_payload"
    assert result["subject_mutated"] is False
    assert result["template_code"] == "evidence/repair/record/1.0/"
    assert session.added[0].json_addl["properties"]["repair_payload"] == {
        "properties": {"color": "red"}
    }
    assert session.added[0].json_addl["properties"]["recorded_at"]
    assert session.added[0].json_addl["properties"]["governance_context"] == {
        "repair_model": "explicit_evidence",
        "subject_mutated": False,
        "assessment_persistence": "ephemeral_not_persisted",
    }
    assert subject.json_addl == {"properties": {"color": "blue"}}


def test_create_repair_record_rejects_invalid_inputs(monkeypatch):
    session = _Session({generic_template: [], generic_instance: []})

    with pytest.raises(ValueError, match="actor"):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid="stored-subject",
            actor=" ",
            reason="fix",
            repair_payload={},
        )
    with pytest.raises(ValueError, match="subject_euid is required"):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid=" ",
            actor="tester",
            reason="fix",
            repair_payload={},
        )
    with pytest.raises(ValueError, match="reason is required"):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid="stored-subject",
            actor="tester",
            reason=" ",
            repair_payload={},
        )
    with pytest.raises(ValueError, match="repair_payload must be a JSON object"):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid="stored-subject",
            actor="tester",
            reason="fix",
            repair_payload=[],  # type: ignore[arg-type]
        )

    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.find_object_by_euid",
        lambda _session, _euid: (None, None),
    )
    with pytest.raises(LookupError, match="Object not found"):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid="stored-subject",
            actor="tester",
            reason="fix",
            repair_payload={},
        )


def test_create_repair_record_requires_seeded_repair_template(monkeypatch):
    subject = _instance()
    session = _Session({generic_template: [_template()], generic_instance: [subject]})
    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.find_object_by_euid",
        lambda _session, _euid: (subject, "instance"),
    )

    monkeypatch.setattr(TemplateManager, "get_template", lambda *args, **kwargs: None)
    with pytest.raises(LookupError, match="repair template is seeded"):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid="stored-subject",
            actor="tester",
            reason="fix",
            repair_payload={},
        )


def test_repair_will_not_retarget_a_newer_revision(monkeypatch):
    session = _Session({})
    subject = _instance()
    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.find_object_by_euid",
        lambda *_: (subject, "instance"),
    )

    def concurrent_edit(obj, *, with_for_update):
        assert with_for_update
        obj.record_revision += 1

    monkeypatch.setattr(session, "refresh", concurrent_edit)
    with pytest.raises(RevisionConflict):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid=subject.euid,
            actor="tester",
            reason="fix",
            repair_payload={},
        )
    assert not session.added


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("domain_code", "other", LookupError),
        ("issuer_app_code", "other", PermissionError),
        ("is_deleted", True, LookupError),
    ],
)
def test_repair_rejects_out_of_scope_or_retired_subject(
    monkeypatch, field, value, error
):
    session = _Session({})
    subject = _instance()
    setattr(subject, field, value)
    template = _template(category="evidence", type_name="repair", subtype="record")
    monkeypatch.setattr(
        "daylily_tapdb.services.object_lookup.find_object_by_euid",
        lambda *_: (subject, "instance"),
    )
    monkeypatch.setattr(
        TemplateManager, "get_template", lambda *args, **kwargs: template
    )
    with pytest.raises(error):
        create_repair_record(
            session,
            domain_code="Z",
            subject_euid=subject.euid,
            actor="tester",
            reason="fix",
            repair_payload={},
        )
    assert not session.added


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("bstatus", "inactive"),
        ("is_singleton", True),
        ("instance_prefix", "SMP"),
        ("instance_polymorphic_identity", "container_instance"),
        ("tenant_id", "private"),
    ],
)
def test_repair_rejects_invalid_core_template(monkeypatch, field, value):
    template = _template(category="evidence", type_name="repair", subtype="record")
    setattr(template, field, value)
    monkeypatch.setattr(
        TemplateManager, "get_template", lambda *args, **kwargs: template
    )
    with pytest.raises(ValueError, match="Invalid native repair template"):
        repair_template(_Session({}), domain_code="Z")
