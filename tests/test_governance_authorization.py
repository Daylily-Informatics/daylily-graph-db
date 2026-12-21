"""Explicit reserved-domain authorization; all fixtures are local and offline."""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from meridian_euid.exceptions import EUIDGovernanceError
from typer.testing import CliRunner

from daylily_tapdb.cli import framework_app
from daylily_tapdb.cli.context import clear_cli_context
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.governance import (
    GovernanceAuthorization,
    GovernanceContext,
    assert_registered_domain,
    load_domain_registry,
    load_prefix_ownership_registry,
)
from daylily_tapdb.issuance import IssuanceProfile
from daylily_tapdb.templates import loader, repository

# The offline ACME reservation exercises the configurable holder policy.
# Site M has a separate protected reservation enforced by Meridian.
RESERVED_SITE = "Q"
DOMAIN_METADATA = {
    RESERVED_SITE: {
        "name": "ACME",
        "status": "reserved",
        "reserved_for": "ACME",
        "non_production_policy": "triple_approval_required",
    },
    "Z": {"name": "test"},
}
PRODUCTION_AUTHORIZATION = {
    "reserved_for": "ACME",
    "deployment_environment": "production",
    "approval_tokens": [],
}


@pytest.fixture(autouse=True)
def _isolated_context():
    clear_cli_context()
    yield
    clear_cli_context()


def test_discovery_does_not_make_an_inactive_domain_issuable(tmp_path):
    path = tmp_path / "domains.json"
    path.write_text(json.dumps({"domains": {"Z": {"status": "inactive"}}}))
    assert load_domain_registry(path) == frozenset({"Z"})
    with pytest.raises(EUIDGovernanceError, match="Inactive domain policy"):
        assert_registered_domain("Z", path=path)
    path.write_text(json.dumps({"domains": {"Z": "inactive"}}))
    with pytest.raises(EUIDGovernanceError, match="policy mapping"):
        load_domain_registry(path)


@pytest.mark.parametrize(
    ("ownership", "message"),
    [
        ([], "ownership mapping"),
        ({"Z": []}, "Invalid prefix ownership"),
        ({"Z": {"LAB": {}}}, "issuer_app_code"),
    ],
)
def test_incomplete_prefix_grants_are_never_inferred(tmp_path, ownership, message):
    path = tmp_path / "owners.json"
    path.write_text(json.dumps({"ownership": ownership}))
    with pytest.raises(EUIDGovernanceError, match=message):
        load_prefix_ownership_registry(path)


def _registries(tmp_path: Path) -> tuple[Path, Path]:
    domains = tmp_path / "domains.json"
    prefixes = tmp_path / "prefixes.json"
    domains.write_text(json.dumps({"version": "0.4.8", "domains": DOMAIN_METADATA}))
    prefixes.write_text(
        json.dumps(
            {
                "version": "0.4.8",
                "ownership": {
                    RESERVED_SITE: {
                        "ASY": {"issuer_app_code": "example-owner"},
                        "TPX": {"issuer_app_code": "daylily-tapdb"},
                    },
                    "Z": {"ASY": {"issuer_app_code": "example-owner"}},
                },
            }
        )
    )
    return domains, prefixes


def _config(tmp_path: Path, authorization=None) -> Path:
    domains, prefixes = _registries(tmp_path)
    config = tmp_path / "tapdb.yaml"
    root = {
        "meta": {
            "config_version": 4,
            "issuance_profile": {"version": 1, "mode": "canonical"},
            "client_id": "qualification",
            "database_name": "governance",
            "owner_repo_name": "example-owner",
            "domain_registry_path": str(domains),
            "prefix_ownership_registry_path": str(prefixes),
        },
        "target": {
            "engine_type": "local",
            "host": "localhost",
            "port": "5533",
            "ui_port": "8911",
            "domain_code": RESERVED_SITE,
            "user": "runtime",
            "password": "",
            "database": "qualification",
            "schema_name": "governance",
        },
        "safety": {"safety_tier": "production", "destructive_operations": "blocked"},
    }
    if authorization is not None:
        root["meta"]["governance_authorization"] = authorization
    config.write_text(yaml.safe_dump(root))
    return config


@pytest.mark.parametrize(
    "authorization, message",
    [
        (None, "reserved_for is required"),
        (
            {"reserved_for": "other", "deployment_environment": "production"},
            "not 'other'",
        ),
        ({"reserved_for": "ACME"}, "deployment_environment is required"),
        (
            {"reserved_for": "ACME", "deployment_environment": "development"},
            "three explicit approval tokens",
        ),
        (
            {
                "reserved_for": "ACME",
                "deployment_environment": "development",
                "approval_tokens": ["fixture-approval-one", "fixture-approval-two"],
            },
            "three explicit approval tokens",
        ),
        (
            {
                "reserved_for": "ACME",
                "deployment_environment": "development",
                "approval_tokens": [
                    "fixture-approval-one",
                    "fixture-approval-one",
                    "fixture-approval-three",
                ],
            },
            "distinct",
        ),
        (
            {
                "reserved_for": "ACME",
                "deployment_environment": "development",
                "approval_tokens": ["one", "two", "three", "four"],
            },
            "three explicit approval tokens",
        ),
    ],
)
def test_meridian_policy_rejections_are_preserved(authorization, message):
    with pytest.raises(EUIDGovernanceError, match=message):
        assert_registered_domain(
            RESERVED_SITE,
            registry_metadata=DOMAIN_METADATA,
            governance_authorization=authorization,
        )


def test_custom_holder_cannot_replace_the_protected_meridian_reservation():
    with pytest.raises(EUIDGovernanceError, match="reservation policy"):
        assert_registered_domain(
            "M",
            registry_metadata={"M": DOMAIN_METADATA[RESERVED_SITE]},
            governance_authorization=PRODUCTION_AUTHORIZATION,
        )


@pytest.mark.parametrize(
    "authorization",
    [
        PRODUCTION_AUTHORIZATION,
        {
            "reserved_for": "ACME",
            "deployment_environment": "development",
            "approval_tokens": [
                "fixture-approval-one",
                "fixture-approval-two",
                "fixture-approval-three",
            ],
        },
    ],
)
def test_reserved_authorization_works_through_context_and_config(
    tmp_path, authorization
):
    config = _config(tmp_path, authorization)
    cfg = get_db_config(config_path=config)
    assert cfg["governance_authorization"] == authorization
    context = GovernanceContext.load(
        domain_code=cfg["domain_code"],
        owner_repo_name=cfg["owner_repo_name"],
        domain_registry_path=cfg["domain_registry_path"],
        prefix_ownership_registry_path=cfg["prefix_ownership_registry_path"],
        governance_authorization=cfg["governance_authorization"],
        issuance_profile=cfg["issuance_profile"],
    )
    assert context.require_prefix("ASY") == "example-owner"
    assert context.governance_authorization.to_dict() == authorization


def test_archived_namespace_can_be_planned_without_authorizing_issuance(tmp_path):
    from daylily_tapdb.backup import historical, service, verify
    from daylily_tapdb.backup.errors import BackupVerificationError
    from daylily_tapdb.cli.backup import _restore_inputs
    from daylily_tapdb.cli.context import set_cli_context

    config = _config(tmp_path)
    config.chmod(0o600)
    set_cli_context(
        client_id="qualification", database_name="governance", config_path=config
    )
    proof = tmp_path / "purpose.json"
    proof.write_text(json.dumps({"purpose": "historical_copy"}))
    cfg, _, source, control = _restore_inputs(proof, config)
    assert source == {"purpose": "historical_copy"}
    assert cfg["historical_copy_only"] and control["historical_copy_only"]
    with pytest.raises(EUIDGovernanceError, match="reserved_for is required"):
        get_db_config(config_path=config)
    with pytest.raises(BackupVerificationError, match="cannot authorize a writer"):
        verify.plan_restore(
            cfg,
            {},
            backup_id="archive",
            recovery_source={"purpose": "isolated_rehearsal"},
        )
    for options in (
        verify.RestoreOptions(mode=verify.MODE_IN_PLACE),
        verify.RestoreOptions(target_database=cfg["database"]),
        verify.RestoreOptions(
            target_database="archive", allow_unclaimable_prefixes=True
        ),
    ):
        with pytest.raises(BackupVerificationError, match="new isolated database"):
            verify.plan_restore(
                cfg,
                {},
                backup_id="archive",
                options=options,
                recovery_source=source,
                control_cfg=control,
            )
    with pytest.raises(BackupVerificationError, match="same destination"):
        verify.plan_restore(
            cfg,
            {},
            backup_id="archive",
            options=verify.RestoreOptions(target_database="archive"),
            recovery_source=source,
            control_cfg=dict(control, host="elsewhere.example.org"),
        )
    manifest = SimpleNamespace(
        target_identity=service._target_identity(cfg),
        governance=service._governance_block(cfg),
    )
    other_host = dict(cfg, host="other.example.org", database="archive")
    assert not historical.check_provenance(other_host, manifest).failed
    for key, value in (
        ("domain_code", "Z"),
        ("owner_repo_name", "other-owner"),
        ("database_name", "other"),
    ):
        assert historical.check_provenance(dict(cfg, **{key: value}), manifest).failed
    manifest.governance["issuance_profile"] = {"version": 2}
    assert historical.check_provenance(cfg, manifest).failed
    del manifest.governance["issuance_profile"]
    assert not historical.check_provenance(cfg, manifest).failed
    manifest.governance["owner_repo_name"] = "other-owner"
    assert historical.check_provenance(cfg, manifest).failed


def test_no_authorization_is_inferred_from_safety_registry_or_environment(
    tmp_path, monkeypatch
):
    config = _config(tmp_path)
    monkeypatch.setenv("QEO_TAPDB_RESERVED_FOR", "ACME")
    monkeypatch.setenv("QEO_TAPDB_GOVERNANCE_ENVIRONMENT", "production")
    with pytest.raises(EUIDGovernanceError, match="reserved_for is required"):
        get_db_config(config_path=config)


def test_unrestricted_domain_remains_usable_without_authorization(tmp_path):
    config = _config(tmp_path)
    root = yaml.safe_load(config.read_text())
    root["target"]["domain_code"] = "Z"
    config.write_text(yaml.safe_dump(root))
    cfg = get_db_config(config_path=config)
    assert cfg["domain_code"] == "Z"
    assert cfg["governance_authorization"] is None


@pytest.mark.parametrize(
    "malformed",
    [
        "ACME",
        [],
        {"owner": "ACME"},
        {"reserved_for": 1},
        {"deployment_environment": " "},
        {"approval_tokens": "abc"},
        {"approval_tokens": None},
        {"approval_tokens": [1]},
        {"approval_tokens": [""]},
    ],
)
def test_structured_authorization_rejects_malformed_values(malformed):
    with pytest.raises(ValueError, match="governance_authorization"):
        GovernanceAuthorization.from_value(malformed)


def test_authorization_copies_tokens_and_does_not_show_them_in_repr():
    tokens = ["fixture-approval-one"]
    authorization = GovernanceAuthorization.from_value({"approval_tokens": tokens})
    tokens.append("fixture-approval-two")
    assert authorization.approval_tokens == ("fixture-approval-one",)
    assert "fixture-approval-one" not in repr(authorization)


@pytest.mark.parametrize("authorize_at_init", [False, True])
def test_public_config_controls_can_authorize_an_existing_rejected_config(
    tmp_path, authorize_at_init
):
    domains, prefixes = _registries(tmp_path)
    config = tmp_path / "canonical.yaml"
    runner = CliRunner()
    args = [
        "--config",
        str(config),
        "db-config",
        "init",
        "--issuance-profile-json",
        '{"version":1,"mode":"canonical"}',
        "--client-id",
        "qualification",
        "--database-name",
        "governance",
        "--owner-repo-name",
        "example-owner",
        "--domain-code",
        RESERVED_SITE,
        "--domain-registry-path",
        str(domains),
        "--prefix-ownership-registry-path",
        str(prefixes),
        "--engine-type",
        "local",
        "--host",
        "localhost",
        "--port",
        "5533",
        "--ui-port",
        "8911",
        "--user",
        "runtime",
        "--database",
        "qualification",
        "--schema-name",
        "governance",
    ]
    if authorize_at_init:
        args += [
            "--governance-authorization-json",
            json.dumps(PRODUCTION_AUTHORIZATION),
        ]
    result = runner.invoke(framework_app, args)
    assert result.exit_code == 0, result.output
    before = yaml.safe_load(config.read_text())
    if authorize_at_init:
        assert (
            get_db_config(config_path=config)["governance_authorization"]
            == PRODUCTION_AUTHORIZATION
        )
    else:
        with pytest.raises(EUIDGovernanceError, match="reserved_for is required"):
            get_db_config(config_path=config)
    result = runner.invoke(
        framework_app,
        [
            "--config",
            str(config),
            "db-config",
            "update",
            "--governance-authorization-json",
            json.dumps(PRODUCTION_AUTHORIZATION),
        ],
    )
    assert result.exit_code == 0, result.output
    after = yaml.safe_load(config.read_text())
    assert after["target"] == before["target"]
    assert {
        key: value
        for key, value in after["meta"].items()
        if key != "governance_authorization"
    } == {
        key: value
        for key, value in before["meta"].items()
        if key != "governance_authorization"
    }
    assert (
        get_db_config(config_path=config)["governance_authorization"]
        == PRODUCTION_AUTHORIZATION
    )
    # Unrelated updates preserve the explicit envelope, and malformed input
    # cannot partially replace the existing canonical config.
    result = runner.invoke(
        framework_app,
        [
            "--config",
            str(config),
            "db-config",
            "update",
            "--support-email",
            "support@example.test",
        ],
    )
    assert result.exit_code == 0, result.output
    saved = config.read_bytes()
    result = runner.invoke(
        framework_app,
        [
            "--config",
            str(config),
            "db-config",
            "update",
            "--governance-authorization-json",
            '"ACME"',
        ],
    )
    assert result.exit_code != 0
    assert config.read_bytes() == saved
    assert (
        get_db_config(config_path=config)["governance_authorization"]
        == PRODUCTION_AUTHORIZATION
    )


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_dedicated_public_update_preserves_operator_config_without_admin(
    tmp_path, as_json, newline
):
    from daylily_tapdb.cli._command_policy import policy_for_command

    config = _config(tmp_path)
    root = yaml.safe_load(config.read_text())
    assert "admin" not in root
    if as_json:
        raw = json.dumps(root, indent=2) + "\n"
    else:
        raw = (
            "# Operator config: preserve comments and café text.\n" + config.read_text()
        )
    config.write_bytes(raw.replace("\n", newline).encode("utf-8"))
    config.chmod(0o640)
    before = config.read_bytes()
    with pytest.raises(EUIDGovernanceError, match="reserved_for is required"):
        get_db_config(config_path=config)
    policy = policy_for_command("db-config", "set-governance-authorization")
    assert policy.mutates_state is True
    result = CliRunner().invoke(
        framework_app,
        [
            "--config",
            str(config),
            "db-config",
            "set-governance-authorization",
            "--authorization-json",
            json.dumps(PRODUCTION_AUTHORIZATION),
        ],
    )
    assert result.exit_code == 0, result.output
    after = config.read_bytes()
    # Adding the object must be a single insertion, preserving every old byte.
    offset = next(
        index for index, pair in enumerate(zip(before, after)) if pair[0] != pair[1]
    )
    added = len(after) - len(before)
    assert added > 0
    assert after[:offset] + after[offset + added :] == before
    assert config.stat().st_mode & 0o777 == 0o640
    updated = yaml.safe_load(after)
    assert "admin" not in updated
    assert updated["target"] == root["target"]
    assert (
        get_db_config(config_path=config)["governance_authorization"]
        == PRODUCTION_AUTHORIZATION
    )


def test_dedicated_update_replaces_existing_block_and_validates_before_write(tmp_path):
    from daylily_tapdb.cli.governance_config import set_governance_authorization

    config = _config(tmp_path, {"reserved_for": "ACME"})
    config.write_text(
        config.read_text().replace(
            "    reserved_for: ACME\n",
            "    reserved_for: ACME\n  # Keep this metadata comment verbatim.\n",
        )
    )
    before = config.read_bytes()
    invalid = {"reserved_for": "ACME", "deployment_environment": "development"}
    with pytest.raises(EUIDGovernanceError, match="three explicit approval tokens"):
        set_governance_authorization(config, invalid)
    assert config.read_bytes() == before
    set_governance_authorization(config, PRODUCTION_AUTHORIZATION)
    assert "  # Keep this metadata comment verbatim.\n" in config.read_text()
    updated = yaml.safe_load(config.read_bytes())
    original = yaml.safe_load(before)
    original["meta"]["governance_authorization"] = PRODUCTION_AUTHORIZATION
    assert updated == original
    assert (
        get_db_config(config_path=config)["governance_authorization"]
        == PRODUCTION_AUTHORIZATION
    )
    root = yaml.safe_load(config.read_text())
    root["target"].pop("host")
    config.write_text(yaml.safe_dump(root))
    before = config.read_bytes()
    with pytest.raises(RuntimeError, match="host"):
        set_governance_authorization(config, PRODUCTION_AUTHORIZATION)
    assert config.read_bytes() == before
    assert not list(tmp_path.glob(".tapdb-governance-*"))


def test_dedicated_update_rejects_ambiguous_metadata_without_rewriting(tmp_path):
    from daylily_tapdb.cli.governance_config import set_governance_authorization

    config = _config(tmp_path)
    raw = config.read_text().replace("meta:\n", "meta: &shared_metadata\n")
    config.write_text(raw)
    with pytest.raises(ValueError, match="anchors or aliases"):
        set_governance_authorization(config, PRODUCTION_AUTHORIZATION)
    assert config.read_text() == raw


def test_gui_meridian_validation_reuses_explicit_config_authorization(tmp_path):
    from daylily_tapdb.web.management import _meridian_validation_payload

    config = _config(tmp_path, PRODUCTION_AUTHORIZATION)
    result = _meridian_validation_payload(
        config_path=str(config), euid="", prefix="ASY", spec_version="1.0.1"
    )
    assert result["domain_code"] == RESERVED_SITE
    assert result["prefix_owner"] == "example-owner"
    assert (
        result["governance"].governance_authorization.to_dict()
        == PRODUCTION_AUTHORIZATION
    )


def test_direct_template_seed_rejects_missing_authorization_before_session_use(
    tmp_path,
):
    domains, prefixes = _registries(tmp_path)
    with pytest.raises(EUIDGovernanceError, match="reserved_for is required"):
        loader.seed_templates(
            object(),
            [],
            overwrite=False,
            core_config_dir=tmp_path / "core",
            issuance_profile=IssuanceProfile(1, "canonical"),
            domain_code=RESERVED_SITE,
            owner_repo_name="example-owner",
            domain_registry_path=domains,
            prefix_registry_path=prefixes,
        )


def test_seed_authorization_does_not_relax_prefix_ownership(tmp_path):
    domains, prefixes = _registries(tmp_path)
    kwargs = dict(
        domain_code=RESERVED_SITE,
        issuance_profile=IssuanceProfile(1, "canonical"),
        core_config_dir=tmp_path / "core",
        domain_registry_path=domains,
        prefix_registry_path=prefixes,
        governance_authorization=PRODUCTION_AUTHORIZATION,
    )
    loader._validate_seed_ownership(
        [{"instance_prefix": "ASY"}], owner_repo_name="example-owner", **kwargs
    )
    with pytest.raises(ValueError, match="claimed by"):
        loader._validate_seed_ownership(
            [{"instance_prefix": "ASY"}], owner_repo_name="other-owner", **kwargs
        )


@pytest.mark.parametrize("dry_run", [False, True])
def test_repository_import_requires_authorization_and_carries_it_to_seed(
    tmp_path, monkeypatch, dry_run
):
    domains, prefixes = _registries(tmp_path)
    pack = tmp_path / "pack.json"
    payload = {
        "templates": [
            {
                "category": "assay",
                "type": "sequencing",
                "subtype": "short_read",
                "version": "1.0",
                "instance_prefix": "ASY",
            }
        ]
    }
    monkeypatch.setattr(
        repository, "read_repository_pack", lambda _: (pack, payload, b"fixture")
    )
    monkeypatch.setattr(repository, "_verified_receipt", lambda *args, **kwargs: None)
    kwargs = dict(
        domain_code=RESERVED_SITE,
        owner_repo_name="example-owner",
        domain_registry_path=domains,
        prefix_registry_path=prefixes,
        dry_run=dry_run,
        issuance_profile=IssuanceProfile(1, "canonical"),
        execution="operator",
    )
    with pytest.raises(EUIDGovernanceError, match="reserved_for is required"):
        repository.import_repository_pack(object(), pack, **kwargs)
    observed = []

    def seed(_session, _templates, **seed_kwargs):
        observed.append(seed_kwargs["governance_authorization"])
        return SimpleNamespace(inserted=1, skipped=0)

    monkeypatch.setattr(repository, "seed_templates", seed)
    session = SimpleNamespace(execute=lambda _: SimpleNamespace(scalars=lambda: []))
    result = repository.import_repository_pack(
        session,
        pack,
        governance_authorization=PRODUCTION_AUTHORIZATION,
        **kwargs,
    )
    assert result.dry_run is dry_run
    assert observed == ([] if dry_run else [PRODUCTION_AUTHORIZATION])


def test_cli_template_import_forwards_canonical_authorization(tmp_path, monkeypatch):
    from daylily_tapdb.cli import templates as templates_cli

    config = _config(tmp_path, PRODUCTION_AUTHORIZATION)
    monkeypatch.setattr(
        templates_cli, "get_db_config", lambda: get_db_config(config_path=config)
    )
    observed = []

    @contextmanager
    def scope(**kwargs):
        yield object()

    @contextmanager
    def connection(*args, **kwargs):
        yield SimpleNamespace(session_scope=scope)

    def import_pack(*args, **kwargs):
        observed.append(kwargs["governance_authorization"])
        return repository.RepositoryImportResult(True, 0, 0, 0, (), "fixture-checksum")

    monkeypatch.setattr(templates_cli, "_tapdb_connection_for_env", connection)
    monkeypatch.setattr(templates_cli, "import_repository_pack", import_pack)
    monkeypatch.setattr(templates_cli, "_emit", lambda _: None)
    templates_cli.templates_import(
        repository_pack=tmp_path / "pack.json", apply=False, actor="fixture-actor"
    )
    assert observed == [PRODUCTION_AUTHORIZATION]


def test_versioned_issuance_uses_one_snapshot_and_the_exact_private_site(
    versioned_issuance_config,
):
    from daylily_tapdb.issuance import issuance_profile_binding_sql, profile_from_config
    from daylily_tapdb.issuance_lifecycle import _governance

    cfg = versioned_issuance_config
    profile = profile_from_config(cfg)
    assert profile.to_dict() == cfg["issuance_profile"]
    context = GovernanceContext.for_config(cfg, profile)
    assert context.domain_code == "Z"
    assert context.site == "LAB"
    assert context.registry_revision == "approved-revision"
    assert context.require_prefix("LX") == "lab-owner"
    assert profile.accepts_template_prefix(
        "FR", coordinate=("specimen", "sample", "tube")
    )
    assert not profile.accepts_template_prefix(
        "SP", coordinate=("specimen", "sample", "tube")
    )
    plan = _governance(cfg, profile)
    assert plan["effective_roles"]["unmapped_property"] == "reject"
    assert plan["issuance_policy"]["policy"] == {"status": "assigned"}
    assert "approval_tokens" not in json.dumps(plan)
    path = Path(cfg["prefix_ownership_registry_path"])
    path.write_text(json.dumps({"version": "1", "ownership": {"LAB": {}}}))
    # The original action still holds its pinned assignments. A new action does not.
    sql = issuance_profile_binding_sql(cfg, governance=context)
    assert "'approved-revision'" in sql and "'LAB'" in sql
    with pytest.raises(EUIDGovernanceError, match="no matching assigned"):
        issuance_profile_binding_sql(cfg)


@pytest.mark.parametrize(
    "missing", ["site", "spec_version", "registry_revision", "role_prefixes"]
)
def test_versioned_profile_requires_all_declarations(
    versioned_issuance_config, missing
):
    cfg = versioned_issuance_config
    del cfg["issuance_profile"][missing]
    with pytest.raises(ValueError, match="must contain exactly"):
        IssuanceProfile.from_mapping(cfg["issuance_profile"])


@pytest.mark.parametrize(
    "malformed", ["site", "issuer", "app", "environment", "policy"]
)
def test_new_profile_cannot_gain_implicit_grants(versioned_issuance_config, malformed):
    from daylily_tapdb.issuance import issuance_profile_binding_sql

    cfg = versioned_issuance_config
    if malformed == "site":
        cfg["issuance_profile"]["site"] = "lab"
    elif malformed == "issuer":
        cfg["owner_repo_name"] = "other"
    elif malformed == "app":
        cfg["issuance_profile"]["role_prefixes"]["instances"]["specimen"] = "L2"
    elif malformed == "environment":
        del cfg["governance_authorization"]
    else:
        Path(cfg["domain_registry_path"]).write_text(
            json.dumps({"domains": {"LAB": {}}})
        )
    with pytest.raises(ValueError):
        issuance_profile_binding_sql(cfg)


def test_local_prefix_claims_are_atomic_and_reject_foreign_authority(tmp_path):
    from daylily_tapdb.issuance import claim_issuer_prefixes

    domains, owners = _registries(tmp_path)
    cfg = {
        "issuance_profile": {"version": 1, "mode": "canonical"},
        "domain_code": "Z",
        "owner_repo_name": "other-owner",
        "domain_registry_path": str(domains),
        "prefix_ownership_registry_path": str(owners),
    }
    initial = owners.read_text()
    with pytest.raises(ValueError, match="already owned"):
        claim_issuer_prefixes(cfg, ["AB", "ASY"])
    assert owners.read_text() == initial
    for invalid in ("AB", ["L"], ["ab"], [" AB"]):
        with pytest.raises(ValueError):
            claim_issuer_prefixes(cfg, invalid)
    claim_issuer_prefixes(cfg, ["AB", "TG"])
    claims = json.loads(owners.read_text())["ownership"]["Z"]
    assert claims == {
        "ASY": {"issuer_app_code": "example-owner"},
        "AB": {"issuer_app_code": "other-owner"},
        "TG": {"issuer_app_code": "other-owner"},
    }


def test_assigned_export_never_gains_grants_from_a_local_claim(
    versioned_issuance_config,
):
    from daylily_tapdb.issuance import claim_issuer_prefixes

    cfg = versioned_issuance_config
    owners = Path(cfg["prefix_ownership_registry_path"])
    initial = owners.read_text()
    claim_issuer_prefixes(cfg, ["LX", "GX"])
    with pytest.raises(EUIDGovernanceError, match="no matching assigned"):
        claim_issuer_prefixes(cfg, ["GX", "XX"])
    assert owners.read_text() == initial


def test_versioned_private_holder_and_approval_requirements(
    versioned_issuance_config,
):
    from daylily_tapdb.issuance import profile_from_config

    cfg = versioned_issuance_config
    cfg["issuance_profile"]["site"] = RESERVED_SITE
    domains = Path(cfg["domain_registry_path"])
    owners = Path(cfg["prefix_ownership_registry_path"])
    domains.write_text(
        json.dumps({"domains": {RESERVED_SITE: DOMAIN_METADATA[RESERVED_SITE]}})
    )
    assigned = json.loads(owners.read_text())
    assigned["ownership"][RESERVED_SITE] = assigned["ownership"].pop("LAB")
    owners.write_text(json.dumps(assigned))
    profile = profile_from_config(cfg)
    with pytest.raises(EUIDGovernanceError, match="authorized holder"):
        GovernanceContext.for_config(cfg, profile)
    authorization = cfg["governance_authorization"]
    authorization["reserved_for"] = "ACME"
    with pytest.raises(EUIDGovernanceError, match="three explicit"):
        GovernanceContext.for_config(cfg, profile)
    authorization["approval_tokens"] = ["one", "two", "three"]
    authority = GovernanceContext.for_config(cfg, profile)
    authority.require_profile(profile)
    with pytest.raises(TypeError):
        authority.domain_registry_metadata[RESERVED_SITE]["status"] = "assigned"
    with pytest.raises(EUIDGovernanceError, match="cannot delegate"):
        authority.require_prefix("LX", owner="unrelated")
    assert "approval_tokens" not in json.dumps(authority.effective_policy())
