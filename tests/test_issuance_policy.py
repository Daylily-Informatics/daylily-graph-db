"""Exact allocation policies and the operator's profile-change boundary."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from meridian_euid.exceptions import EUIDGovernanceError

from daylily_tapdb.cli import issuance as commands
from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.issuance import (
    IssuanceProfile,
    claim_configured_template_prefix,
    issuance_profile_binding_sql,
    owner_for_session,
    profile_for_session,
    profile_from_config,
)
from daylily_tapdb.issuance_lifecycle import (
    IssuanceTransitionError,
    _governance,
    _profiles,
)
from daylily_tapdb.role_prefixes import RolePrefixes

CANONICAL = {"version": 1, "mode": "canonical"}
SINGLE = {"version": 1, "mode": "single_prefix", "prefix": "SA"}
SPLIT = {**SINGLE, "mode": "template_split", "template_prefix": "TA"}
ROLES = {"generic": "AA", "template": "BB", "lineage": "CC", "instances": {}}


@pytest.mark.parametrize(
    "mapping,instance,template,core_owner,template_owner",
    [
        (CANONICAL, "SYS", "TPX", "daylily-tapdb", "daylily-tapdb"),
        (
            {**CANONICAL, "template_prefix": "TA"},
            "SYS",
            "TA",
            "daylily-tapdb",
            "issuer",
        ),
        (SINGLE, "SA", "SA", "issuer", "issuer"),
        (SPLIT, "SA", "TA", "issuer", "issuer"),
    ],
)
def test_historical_profile_preserves_template_type_and_issuer(
    mapping, instance, template, core_owner, template_owner
):
    profile = IssuanceProfile.from_mapping(mapping)
    assert profile.to_dict() == mapping
    assert profile.identity_prefix("generic_template") == template
    assert profile.core_prefix_owner("issuer") == core_owner
    assert profile.identity_prefix_owner("generic_template", "issuer") == template_owner
    assert profile.identity_prefix_owner("audit_log", "issuer") == core_owner
    bundled = {"instance_prefix": "SYS", "type": "user", "json_addl": {"v": 1}}
    projected = profile.project_core_template(bundled)
    assert projected == {**bundled, "instance_prefix": instance}
    projected["json_addl"]["v"] = 2
    assert bundled["json_addl"]["v"] == 1
    assert profile.accepts_template_prefix(instance)
    assert profile.accepts_stored_core_prefix(
        SimpleNamespace(instance_prefix=instance), "SYS"
    )
    assert profile.accepts_template_prefix("X") == (mapping["mode"] == "canonical")
    for token in ("L", " sys", "sys", "A/B", ""):
        assert not profile.accepts_template_prefix(token)
    with pytest.raises(ValueError, match="Unknown native identity"):
        profile.declared_core_prefix("unknown")
    with pytest.raises(ValueError, match="declared instance"):
        profile.instance_prefix("")


@pytest.mark.parametrize(
    "mapping",
    [
        None,
        {**CANONICAL, "version": True},
        {**CANONICAL, "version": 3},
        {**CANONICAL, "mode": "other"},
        {**CANONICAL, "mode": ["canonical"]},
        {**CANONICAL, "site": "LAB"},
        {**CANONICAL, "template_prefix": None},
        {**CANONICAL, "external_reference_prefix": None},
        {**CANONICAL, "external_reference_prefix": "ab"},
        {**CANONICAL, "prefix": "X"},
        {**SINGLE, "prefix": "X "},
        {**SINGLE, "prefix": "L"},
        {**SINGLE, "template_prefix": "TPX"},
        {**SINGLE, "external_reference_prefix": "XRF"},
        {**SINGLE, "prefix": None},
        {**SPLIT, "template_prefix": "SA"},
        {**SPLIT, "prefix": None},
    ],
)
def test_profile_refuses_mixed_or_ambiguous_configuration(mapping):
    with pytest.raises(ValueError):
        IssuanceProfile.from_mapping(mapping)


@pytest.mark.parametrize(
    "change",
    [
        {"generic": "BB"},
        {"generic": "aa"},
        {"lineage": 42},
        {"instances": []},
        {"instances": {1: "AA"}},
        {"instances": {"obj/type/subtype/1.0": "AA"}},
        {"instances": {"obj//subtype": "AA"}},
        {"instances": {"obj": "BB"}},
        {"instances": {"obj": "CC"}},
        {"instances": {"obj": {"property": "kind", "values": {}}}},
        {"instances": {"obj": {"property": "kind", "values": {"bad key": "AA"}}}},
        {"instances": {"obj": {"property": "a.b", "values": {"x": "AA"}}}},
        {"unexpected": True},
    ],
)
def test_role_policy_rejects_ambiguous_routes_or_cross_role_reuse(change):
    with pytest.raises(ValueError):
        RolePrefixes.from_mapping({**ROLES, **change})


def test_roles_freeze_nested_rules_and_prefer_the_most_specific_coordinate(
    versioned_issuance_config,
):
    cfg = versioned_issuance_config
    source = cfg["issuance_profile"]
    original = deepcopy(source)
    profile = profile_from_config(cfg)
    roles = profile.role_prefixes
    tube = ("specimen", "sample", "tube")
    rule = "/".join(tube)
    source["role_prefixes"]["instances"][rule]["values"]["frozen"] = "TX"
    exported = roles.effective_policy()
    exported["instances"][rule]["values"].clear()
    with pytest.raises(TypeError):
        roles.instances[rule]["values"]["frozen"] = "GX"
    assert profile.to_dict() == original
    assert profile.instance_prefix("SYS") == "GX"
    assert profile.identity_prefix("generic_template") == "TX"
    assert profile.identity_prefix("generic_instance_lineage") == "LX"
    assert profile.identity_prefix("audit_log") == "GX"
    assert profile.core_prefix_owner("lab-owner") == "lab-owner"
    assert roles.instance_prefixes(tube) == {"GX", "FR"}
    assert roles.instance_prefixes(("specimen", "sample", "swab")) == {"GX", "SA"}
    assert roles.instance_prefixes(("specimen", "pool", "tube")) == {"GX", "SP"}
    assert roles.instance_prefixes(("actor", "user", "system")) == {"GX"}
    assert not profile.accepts_template_prefix("GX")
    assert not profile.accepts_template_prefix("TX", coordinate=tube)
    assert not profile.accepts_template_prefix("SA", coordinate=tube)
    assert profile.accepts_template_prefix("GX", coordinate=tube)
    assert profile.accepts_template_prefix("FR", coordinate=tube)


def test_stored_declarations_are_independent_of_the_new_issuer(
    versioned_issuance_config,
):
    profile = profile_from_config(versioned_issuance_config)
    legacy = SimpleNamespace(
        instance_prefix="SYS",
        euid_site=None,
        euid_registry_revision=None,
        euid_spec_version=None,
    )
    assert profile.accepts_stored_core_prefix(legacy, "SYS")
    legacy.euid_site = "LAB"
    assert not profile.accepts_stored_core_prefix(legacy, "SYS")
    registered = SimpleNamespace(
        instance_prefix="LX",
        euid_site="LAB",
        euid_registry_revision="old",
        euid_spec_version="2.0.0",
    )
    assert profile.accepts_stored_core_prefix(registered, "SYS")
    registered.euid_registry_revision = None
    assert not profile.accepts_stored_core_prefix(registered, "SYS")


def test_governance_rejects_scope_reuse_and_delegation(versioned_issuance_config):
    cfg = versioned_issuance_config
    profile = profile_from_config(cfg)
    context = GovernanceContext.for_config(cfg, profile)
    with pytest.raises(EUIDGovernanceError, match="cannot delegate"):
        context.require_prefix("GX", owner="another-owner")
    with pytest.raises(ValueError, match="configured owner scope"):
        issuance_profile_binding_sql({**cfg, "domain_code": "Y"}, governance=context)
    changed = {**profile.to_dict(), "registry_revision": "updated"}
    with pytest.raises(EUIDGovernanceError, match="snapshot differ"):
        issuance_profile_binding_sql(
            {**cfg, "issuance_profile": changed}, governance=context
        )
    for revision in ("", "x ", None, 2):
        with pytest.raises(ValueError, match="registry_revision"):
            IssuanceProfile.from_mapping({**changed, "registry_revision": revision})
    with pytest.raises(ValueError, match="canonical mode"):
        IssuanceProfile.from_mapping({**changed, "template_prefix": "TA"})


def test_operator_cannot_downgrade_replay_or_combine_unrelated_changes(
    versioned_issuance_config,
):
    cfg = versioned_issuance_config
    new = cfg["issuance_profile"]
    with pytest.raises(IssuanceTransitionError, match="cannot downgrade"):
        _profiles(cfg, new, CANONICAL)
    with pytest.raises(IssuanceTransitionError, match="changed profile"):
        _profiles(cfg, new, new)
    with pytest.raises(IssuanceTransitionError, match="retain the expected"):
        _profiles(cfg, CANONICAL, new)
    old = {"issuance_profile": CANONICAL}
    both = {**CANONICAL, "template_prefix": "AA", "external_reference_prefix": "AB"}
    with pytest.raises(IssuanceTransitionError, match="exactly one"):
        _profiles(old, CANONICAL, both)
    with pytest.raises(IssuanceTransitionError, match="only the prospective role"):
        _profiles(old, CANONICAL, {**SINGLE, "role_prefixes": ROLES})
    before, after = _profiles(old, CANONICAL, {**CANONICAL, "role_prefixes": ROLES})
    assert before.role_prefixes is None
    assert after.role_prefixes.prefixes() == {"AA", "BB", "CC"}
    before, after = _profiles({"issuance_profile": SINGLE}, SINGLE, SPLIT)
    assert before.prefix == after.prefix and after.template_prefix == "TA"


def test_legacy_holder_controls_prospective_template_and_reference_prefixes(tmp_path):
    domain = tmp_path / "domain.json"
    grants = tmp_path / "grants.json"
    domain.write_text(json.dumps({"domains": {"Z": {"name": "test"}}}))
    grants.write_text(json.dumps({"version": "0.4.8", "ownership": {"Z": {}}}))
    cfg = {
        "domain_code": "Z",
        "owner_repo_name": "lab-owner",
        "issuance_profile": CANONICAL,
        "domain_registry_path": str(domain),
        "prefix_ownership_registry_path": str(grants),
    }
    with pytest.raises(ValueError, match="canonical template_prefix"):
        claim_configured_template_prefix(cfg)
    updated = {**CANONICAL, "template_prefix": "TA"}
    template_cfg = {**cfg, "issuance_profile": updated}
    claim_configured_template_prefix(template_cfg)
    claim_configured_template_prefix(template_cfg)
    owners = json.loads(grants.read_text())
    assert owners["ownership"]["Z"] == {"TA": {"issuer_app_code": "lab-owner"}}
    owners["ownership"]["Z"].update(
        {
            prefix: {"issuer_app_code": "daylily-tapdb"}
            for prefix in profile_from_config(cfg).identity_prefixes().values()
        }
    )
    owners["ownership"]["Z"]["XC"] = {"issuer_app_code": "lab-owner"}
    grants.write_text(json.dumps(owners))
    for new in (updated, {**CANONICAL, "external_reference_prefix": "XC"}):
        _, next_profile = _profiles(cfg, CANONICAL, new)
        plan = _governance(cfg, next_profile)
        assert {
            claim["prefix"]
            for claim in plan["governed_claims"]
            if claim["owner_repo_name"] == "lab-owner"
        } == {new.get("template_prefix") or new["external_reference_prefix"]}


def test_unbound_connections_do_not_infer_an_issuer():
    with pytest.raises(ValueError, match="attached native session"):
        profile_for_session(None)
    with pytest.raises(ValueError, match="explicit issuance profile"):
        profile_for_session(SimpleNamespace(info={}))
    with pytest.raises(ValueError, match="explicit issuance owner"):
        owner_for_session(SimpleNamespace(info={}))


@pytest.mark.parametrize("dry_run,apply", [(False, False), (False, True), (True, True)])
def test_operator_transition_cli_preserves_explicit_input(
    dry_run, apply, monkeypatch, attributed_write, tmp_path
):
    calls = []
    out = []
    monkeypatch.setattr(commands, "get_db_config", lambda: {"issuance_profile": SINGLE})
    monkeypatch.setattr(commands, "dry_run_requested", lambda: dry_run)
    monkeypatch.setattr(commands.ccyo_out, "emit_json", out.append)

    def operator(cfg, **request):
        calls.append((cfg, request))
        return {"status": "applied" if request["apply"] else "planned"}

    monkeypatch.setattr(commands, "transition_issuance_profile", operator)
    receipt = tmp_path / "plan.json"
    commands.transition(json.dumps(SINGLE), json.dumps(SPLIT), receipt, apply)
    assert calls == [
        (
            {"issuance_profile": SINGLE},
            {
                "expected_profile": SINGLE,
                "new_profile": SPLIT,
                "receipt_path": receipt,
                "apply": apply and not dry_run,
                "preview_only": dry_run,
                "accept_euid_format_change": None,
                "attribution": attributed_write,
            },
        )
    ]
    assert out == [{"status": "applied" if apply and not dry_run else "planned"}]


def test_operator_cli_denies_unattributed_claims_and_cutover(monkeypatch, tmp_path):
    errors = []
    monkeypatch.setattr(commands, "invocation_attribution", lambda: None)
    monkeypatch.setattr(
        commands.ccyo_out, "emit_error_json", lambda *args: errors.append(args)
    )
    with pytest.raises(SystemExit) as claim:
        commands.claim_external_reference_prefix("XC")
    with pytest.raises(SystemExit) as migration:
        commands.transition(
            json.dumps(SINGLE), json.dumps(SPLIT), tmp_path / "plan.json", True
        )
    assert claim.value.code == migration.value.code == 2
    assert [entry[0] for entry in errors] == [
        "issuance_claim_error",
        "issuance_transition_error",
    ]
    assert all("--attribution" in message for _, message in errors)


def test_explicit_profile_constructor_rejects_unvalidated_or_mixed_authority():
    from daylily_tapdb.issuance import install_engine_profile

    with pytest.raises(ValueError, match="validated RolePrefixes"):
        IssuanceProfile(1, "canonical", role_prefixes=ROLES)
    with pytest.raises(ValueError, match="cannot select a Meridian"):
        IssuanceProfile(1, "canonical", site="LAB")
    with pytest.raises(ValueError, match="must not specify prefix"):
        IssuanceProfile(1, "canonical", prefix="PX")
    with pytest.raises(ValueError, match="explicit issuance profile and owner"):
        install_engine_profile(
            object(), IssuanceProfile(1, "canonical"), owner_repo_name=""
        )


def test_failed_group_publication_retains_the_original_prefixes(tmp_path, monkeypatch):
    from daylily_tapdb.issuance import claim_issuer_prefixes

    domain = tmp_path / "domains.json"
    owners = tmp_path / "claims.json"
    domain.write_text(json.dumps({"domains": {"Z": {"name": "local"}}}))
    claims = {"XA": {"issuer_app_code": "lab-owner"}}
    owners.write_text(json.dumps({"version": "0.4.8", "ownership": {"Z": claims}}))
    cfg = {
        "domain_code": "Z",
        "owner_repo_name": "lab-owner",
        "issuance_profile": CANONICAL,
        "domain_registry_path": str(domain),
        "prefix_ownership_registry_path": str(owners),
    }
    staged = []

    def interrupted(path, target):
        assert target == owners
        staged.append(path)
        raise OSError("publication interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(type(owners), "replace", interrupted)
        with pytest.raises(OSError, match="publication interrupted"):
            claim_issuer_prefixes(cfg, ["XB", "XC"])
    assert not staged[0].exists()
    assert json.loads(owners.read_text())["ownership"]["Z"] == claims
    claim_issuer_prefixes(cfg, ["XB", "XC"])
    assert set(json.loads(owners.read_text())["ownership"]["Z"]) == {"XA", "XB", "XC"}


def test_existing_role_claims_cannot_be_delegated_or_made_grantable():
    from unittest.mock import MagicMock

    from daylily_tapdb.issuance_lifecycle import _displaced_runtime_grants

    conn = MagicMock()
    scope = {"schema_name": "schema", "operator_user": "owner", "user": "runtime"}
    assert _displaced_runtime_grants(conn, scope, set()) == []
    conn.execute.assert_not_called()
    grant = {
        "owner": "owner",
        "grantor": "owner",
        "name": "sa_instance_seq",
        "privilege": "USAGE",
        "grantable": False,
    }
    for invalid in (
        {"owner": "other"},
        {"grantor": "other"},
        {"privilege": "UPDATE"},
        {"grantable": True},
    ):
        conn.execute.return_value.mappings.return_value = [{**grant, **invalid}]
        with pytest.raises(
            IssuanceTransitionError, match="Unexpected existing allocator grant"
        ):
            _displaced_runtime_grants(conn, scope, {"SA"})


def test_legacy_cli_claim_is_attributed_and_assigned_only_exports_cannot_be_modified(
    monkeypatch, tmp_path, attributed_write, versioned_issuance_config
):
    from daylily_tapdb.issuance import claim_issuer_prefixes

    domain = tmp_path / "local-domain.json"
    owner = tmp_path / "local-claims.json"
    domain.write_text(json.dumps({"domains": {"Z": {"name": "local"}}}))
    owner.write_text(json.dumps({"version": "0.4.8", "ownership": {"Z": {}}}))
    cfg = {
        "domain_code": "Z",
        "owner_repo_name": "lab-owner",
        "issuance_profile": CANONICAL,
        "domain_registry_path": str(domain),
        "prefix_ownership_registry_path": str(owner),
    }
    successes, errors = [], []
    monkeypatch.setattr(commands, "get_db_config", lambda: cfg)
    monkeypatch.setattr(commands.ccyo_out, "emit_json", successes.append)
    monkeypatch.setattr(
        commands.ccyo_out, "emit_error_json", lambda *args: errors.append(args)
    )
    commands.claim_external_reference_prefix("XC")
    assert successes == [
        {
            "status": "assigned",
            "domain": "Z",
            "prefix": "XC",
            "issuer_app_code": "lab-owner",
            "registry": str(owner),
            "actor": attributed_write.actor_subject,
        }
    ]
    assert json.loads(owner.read_text())["ownership"]["Z"]["XC"] == {
        "issuer_app_code": "lab-owner"
    }
    owner.write_text(json.dumps({"version": "1", "ownership": {"Z": {}}}))
    with pytest.raises(ValueError, match="read-only"):
        claim_issuer_prefixes(cfg, ["XC"])
    owner.write_text(json.dumps({"version": "0.4.8", "ownership": {}}))
    with pytest.raises(ValueError, match="explicit ownership mapping"):
        claim_issuer_prefixes(cfg, ["XC"])
    with pytest.raises(ValueError, match="absolute"):
        claim_issuer_prefixes(
            {**cfg, "prefix_ownership_registry_path": "relative.json"}, ["XC"]
        )
    cfg = versioned_issuance_config
    with pytest.raises(SystemExit) as rejected:
        commands.claim_external_reference_prefix("XC")
    assert rejected.value.code == 2
    assert errors[0][0] == "issuance_claim_error"
    assert "canonical mode" in errors[0][1]


def test_format_change_option_reaches_native_service(
    tmp_path, monkeypatch, attributed_write, versioned_issuance_config, capsys
):
    from typer.testing import CliRunner

    config = dict(versioned_issuance_config, issuance_profile=CANONICAL)
    requests = []

    def capture(cfg, **kwargs):
        requests.append(kwargs)
        return {"status": "applied"}

    monkeypatch.setattr(commands, "invocation_attribution", lambda: attributed_write)
    monkeypatch.setattr(commands, "get_db_config", lambda: config)
    monkeypatch.setattr(commands, "transition_issuance_profile", capture)
    monkeypatch.setattr(commands, "dry_run_requested", lambda: False)
    monkeypatch.setattr(commands, "preview_or_emit", lambda result: result)
    result = CliRunner().invoke(
        commands.issuance_app,
        [
            "transition",
            "--expected-profile-json",
            json.dumps(CANONICAL),
            "--new-profile-json",
            json.dumps(versioned_issuance_config["issuance_profile"]),
            "--receipt",
            str(tmp_path / "transition.json"),
            "--apply",
            "--accept-euid-format-change",
            "2.0.0",
        ],
    )
    assert result.exit_code == 0, result.output
    assert requests[0]["accept_euid_format_change"] == "2.0.0"
    commands.announce_issuance(versioned_issuance_config)
    message = capsys.readouterr().err
    assert "spec 2.0.0, 2 hyphens" in message and "Warning" not in message
