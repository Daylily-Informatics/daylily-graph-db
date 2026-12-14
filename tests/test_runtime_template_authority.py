"""Authority and immutability of native runtime-authored template packs."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.exc import ProgrammingError

from daylily_tapdb.governance import GovernanceContext
from daylily_tapdb.issuance import IssuanceProfile, profile_from_config
from daylily_tapdb.templates import loader
from daylily_tapdb.templates import runtime as authoring


def tube(**changes):
    return {
        "name": "Frozen tube",
        "category": "specimen",
        "type": "sample",
        "subtype": "tube",
        "version": "1.0",
        "polymorphic_discriminator": "generic_template",
        "instance_polymorphic_identity": "generic_instance",
        "instance_prefix": "FR",
        "json_addl": {"properties": {"kind": "frozen"}},
        "validator_ref": "UNIVERSAL_PASS@1",
        **changes,
    }


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"version": "1.0 "}, "exact text"),
        ({"type": "sample/tube"}, "four exact"),
        ({"subtype": "*"}, "four exact"),
        ({"category": "fr"}, "semantic"),
        ({"instance_prefix": "fr"}, "exact uppercase"),
        ({"polymorphic_discriminator": "other"}, "unknown native template"),
        ({"instance_polymorphic_identity": "other"}, "unknown native instance"),
        ({"json_addl": {"properties": []}}, "must be an object"),
        ({"json_addl": {"instantiation_layouts": [{}]}}, "child_templates"),
        ({"tenant_id": "copied"}, "Extra inputs"),
        ({"euid_spec_version": "2.0.0"}, "Extra inputs"),
    ],
)
def test_authoring_requires_exact_typed_definitions(change, reason):
    with pytest.raises(ValueError, match=reason):
        authoring.RuntimeTemplateDefinition.model_validate(tube(**change))


@pytest.fixture
def author(versioned_issuance_config, monkeypatch):
    cfg = versioned_issuance_config
    profile = profile_from_config(cfg)
    context = GovernanceContext.for_config(cfg, profile)
    require_instance = MagicMock()
    require_template = MagicMock()
    monkeypatch.setattr(authoring, "require_identity_prefix_sequence", require_template)
    monkeypatch.setattr(authoring, "require_instance_prefix_sequence", require_instance)
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = None

    def publish(*templates, selected=profile):
        return authoring.author_templates(
            session,
            {"templates": list(templates)},
            governance=context,
            issuance_profile=selected,
        )

    return publish, session, require_template, require_instance


def test_operator_preprovisioned_routes_are_used_once_per_pack(author):
    publish, session, require_template, require_instance = author
    template = tube(
        json_addl={"properties": {"kind": "frozen"}, "instantiation_layouts": []}
    )
    report = publish(template, tube(version="2.0"))
    assert report["inserted"] == 2
    require_template.assert_called_once_with(session, "generic_template", "TX")
    require_instance.assert_called_once_with(session, "FR")
    assert session.add.call_count == 2
    created = session.add.call_args_list[0].args[0]
    assert created.domain_code == "Z" and created.issuer_app_code == "lab-owner"
    assert created.tenant_id is None
    template["json_addl"]["properties"].clear()
    assert created.json_addl["properties"] == {"kind": "frozen"}
    session.flush.assert_called_once_with()
    session.commit.assert_not_called()


def test_non_permission_sql_error_is_not_a_template_denial(author):
    publish, session, _, _ = author
    failure = ProgrammingError(None, None, RuntimeError("invalid statement"))
    session.flush.side_effect = failure
    with pytest.raises(ProgrammingError) as caught:
        publish(tube())
    assert caught.value is failure


def test_duplicate_or_occupied_coordinates_never_publish_a_partial_pack(author):
    publish, session, require_template, _ = author
    with pytest.raises(ValueError, match="duplicate exact coordinates"):
        publish(tube(), tube())
    require_template.assert_not_called()
    session.execute.return_value.scalar_one_or_none.side_effect = [
        None,
        SimpleNamespace(is_deleted=True),
    ]
    with pytest.raises(authoring.TemplateExistsError, match="new version"):
        publish(tube(), tube(version="2.0"))
    session.add.assert_not_called()
    session.flush.assert_not_called()


def test_roles_never_authorize_core_coordinates_or_less_specific_routes(author):
    publish, session, _, _ = author
    with pytest.raises(PermissionError, match="core template coordinates"):
        publish(
            tube(category="actor", type="user", subtype="system", instance_prefix="GX")
        )
    with pytest.raises(ValueError, match="issuance profile"):
        publish(tube(instance_prefix="SP"))
    with pytest.raises(ValueError, match="Reserved operational"):
        publish(tube(instance_prefix="SYS"), selected=IssuanceProfile(1, "canonical"))
    session.add.assert_not_called()


def test_operator_and_runtime_authoring_share_routes_and_denials(
    versioned_issuance_config,
):
    cfg = versioned_issuance_config
    profile = profile_from_config(cfg)
    core = loader.find_tapdb_core_config_dir()
    kwargs = {"issuance_profile": profile, "core_config_dir": core}
    prepared = loader._prepare_seed_templates([tube()], **kwargs)
    scope = {
        **kwargs,
        "domain_code": cfg["domain_code"],
        "owner_repo_name": cfg["owner_repo_name"],
        "domain_registry_path": Path(cfg["domain_registry_path"]),
        "prefix_registry_path": Path(cfg["prefix_ownership_registry_path"]),
        "governance_authorization": cfg["governance_authorization"],
    }
    loader._validate_seed_ownership(prepared, **scope)
    governance = GovernanceContext.for_config(cfg, profile)
    with pytest.raises(ValueError, match="requested owner"):
        loader._validate_seed_ownership(
            prepared,
            governance=governance,
            **{**scope, "owner_repo_name": "someone-else"},
        )
    for unauthorized in ("fr", " FR", "SA", "LX", "TX"):
        with pytest.raises(ValueError, match="configured role"):
            loader._prepare_seed_templates(
                [tube(instance_prefix=unauthorized)], **kwargs
            )
    with pytest.raises(ValueError, match="exact bundled definition"):
        loader._prepare_seed_templates(
            [
                tube(
                    category="actor",
                    type="user",
                    subtype="system",
                    instance_prefix="GX",
                )
            ],
            **kwargs,
        )
