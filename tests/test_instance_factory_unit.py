import uuid
from types import SimpleNamespace

import pytest


class _FakeSession:
    def __init__(self):
        self.added = []
        self.flushed = 0

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        self.flushed += 1


def test_materialize_actions_skips_missing_action_templates():
    from daylily_tapdb.factory.instance import materialize_actions

    sess = _FakeSession()
    tmpl = SimpleNamespace(
        json_addl={
            "action_imports": {
                "a": "action/core/create-note/1.0",
                "b": "action/core/missing/1.0",
            }
        }
    )

    action_tmpl = SimpleNamespace(
        uid=uuid.uuid4(),
        euid="stored action label",
        type="core",
        json_addl={
            "action_definition": {
                "arguments": {"amount": 4},
                "action_template_uid": "untrusted",
                "action_template_euid": "untrusted",
                "action_template_code": "untrusted",
            }
        },
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            if template_code.endswith("missing/1.0"):
                return None
            return action_tmpl

    groups = materialize_actions(sess, tmpl, TM(), domain_code="T")

    assert "core_actions" in groups
    assert "a" in groups["core_actions"]
    assert "b" not in groups["core_actions"]
    action = groups["core_actions"]["a"]
    assert action["action_template_euid"] == action_tmpl.euid
    assert action["action_template_uid"] == action_tmpl.uid
    assert action["action_template_code"] == "action/core/create-note/1.0"
    action["arguments"]["amount"] = 0
    assert action_tmpl.json_addl["action_definition"]["arguments"]["amount"] == 4


def test_materialize_actions_skips_templates_without_action_definition(caplog):
    from daylily_tapdb.factory.instance import materialize_actions

    caplog.set_level("WARNING")

    sess = _FakeSession()
    tmpl = SimpleNamespace(json_addl={"action_imports": {"a": "action/core/x/1.0"}})

    action_tmpl = SimpleNamespace(
        uid=uuid.uuid4(),
        euid="XX1",
        type="core",
        json_addl={"action_template": {"foo": "bar"}},
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            return action_tmpl

    groups = materialize_actions(sess, tmpl, TM(), domain_code="T")

    assert groups == {}
    assert any(
        "missing non-empty action_definition" in r.message for r in caplog.records
    )


def test_materialize_actions_requires_domain_code():
    from daylily_tapdb.factory.instance import materialize_actions

    tmpl = SimpleNamespace(json_addl={"action_imports": {}})

    with pytest.raises(ValueError, match="domain_code is required"):
        materialize_actions(_FakeSession(), tmpl, SimpleNamespace())


def test_create_instance_errors_depth_cycle_and_missing_template():
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()

    class TMNone:
        def get_template(self, session, template_code, **kwargs):
            return None

    f = InstanceFactory(TMNone(), domain_code="T")

    with pytest.raises(ValueError, match="Maximum instantiation depth"):
        f.create_instance(sess, "a/b/c/1.0", "n", _depth=f.MAX_INSTANTIATION_DEPTH + 1)

    with pytest.raises(ValueError, match="Cycle detected"):
        f.create_instance(sess, "a/b/c/1.0/", "n", _visited={"a/b/c/1.0"})

    with pytest.raises(ValueError, match="Template not found"):
        f.create_instance(sess, "a/b/c/1.0", "n")


def test_create_instance_builds_json_addl_and_merges_properties():
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()
    t_uuid = uuid.uuid4()

    tmpl = SimpleNamespace(
        uid=t_uuid,
        is_singleton=False,
        instance_polymorphic_identity=None,
        polymorphic_discriminator="generic_template",
        category="generic",
        type="generic",
        subtype="generic",
        version="1.0",
        json_addl={"properties": {"a": 1}, "action_imports": {}},
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            return tmpl

    f = InstanceFactory(TM(), domain_code="T")
    inst = f.create_instance(
        sess,
        template_code="actor/user/system/1.0",
        name="x",
        properties={"b": 2},
        create_children=False,
    )

    assert inst.name == "x"
    assert inst.template_uid == t_uuid
    assert inst.json_addl["properties"] == {"a": 1, "b": 2}
    assert "action_groups" in inst.json_addl
    assert sess.flushed >= 1


def test_create_instance_sets_tenant_id_column_and_json_when_provided():
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()
    t_uuid = uuid.uuid4()
    tenant_id = uuid.uuid4()

    tmpl = SimpleNamespace(
        uid=t_uuid,
        is_singleton=False,
        instance_polymorphic_identity=None,
        polymorphic_discriminator="generic_template",
        category="generic",
        type="generic",
        subtype="generic",
        version="1.0",
        json_addl={"properties": {}, "action_imports": {}},
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            return tmpl

    f = InstanceFactory(TM(), domain_code="T")
    inst = f.create_instance(
        sess,
        template_code="actor/user/system/1.0",
        name="x",
        properties={},
        create_children=False,
        tenant_id=tenant_id,
    )

    assert inst.tenant_id == tenant_id
    assert "tenant_id" not in inst.json_addl["properties"]


def test_create_instance_system_user_normalizes_login_identifier_and_top_level_keys():
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()
    t_uuid = uuid.uuid4()
    tmpl = SimpleNamespace(
        uid=t_uuid,
        is_singleton=False,
        instance_polymorphic_identity=None,
        polymorphic_discriminator="actor_template",
        category="actor",
        type="user",
        subtype="system",
        version="1.0",
        json_addl={
            "properties": {
                "login_identifier": "",
                "email": "",
                "display_name": "",
                "role": "user",
                "is_active": True,
                "require_password_change": False,
                "password_hash": None,
                "last_login_dt": None,
                "cognito_username": "",
            },
            "action_imports": {},
        },
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            return tmpl

    f = InstanceFactory(TM(), domain_code="T")
    inst = f.create_instance(
        sess,
        template_code="actor/user/system/1.0",
        name="",
        properties={"email": "John@Example.com"},
        create_children=False,
    )

    assert inst.json_addl["login_identifier"] == "john@example.com"
    assert inst.json_addl["properties"]["login_identifier"] == "john@example.com"
    assert inst.json_addl["email"] == "john@example.com"
    assert inst.json_addl["properties"]["email"] == "john@example.com"


def test_create_instance_system_user_requires_non_empty_login_identifier():
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()
    tmpl = SimpleNamespace(
        uid=uuid.uuid4(),
        is_singleton=False,
        instance_polymorphic_identity=None,
        polymorphic_discriminator="actor_template",
        category="actor",
        type="user",
        subtype="system",
        version="1.0",
        json_addl={
            "properties": {
                "login_identifier": "",
                "email": "",
                "display_name": "",
                "role": "user",
                "is_active": True,
                "require_password_change": False,
                "password_hash": None,
                "last_login_dt": None,
                "cognito_username": "",
            },
            "action_imports": {},
        },
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            return tmpl

    f = InstanceFactory(TM(), domain_code="T")
    with pytest.raises(
        ValueError, match="system_user requires a non-empty login_identifier"
    ):
        f.create_instance(
            sess,
            template_code="actor/user/system/1.0",
            name="",
            create_children=False,
        )


def test_create_instance_system_user_rejects_invalid_role_and_parses_flags():
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()
    tmpl = SimpleNamespace(
        uid=uuid.uuid4(),
        is_singleton=False,
        instance_polymorphic_identity=None,
        polymorphic_discriminator="actor_template",
        category="actor",
        type="user",
        subtype="system",
        version="1.0",
        json_addl={
            "properties": {
                "login_identifier": "USER@EXAMPLE.COM",
                "role": "admin",
                "is_active": "off",
                "require_password_change": "yes",
            },
            "action_imports": {},
        },
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            return tmpl

    f = InstanceFactory(TM(), domain_code="T")
    inst = f.create_instance(
        sess,
        template_code="actor/user/system/1.0",
        name="",
        create_children=False,
    )
    assert inst.json_addl["role"] == "admin"
    assert inst.json_addl["is_active"] is False
    assert inst.json_addl["require_password_change"] is True

    tmpl.json_addl["properties"]["role"] = "owner"
    with pytest.raises(ValueError, match="role must be"):
        f.create_instance(
            sess,
            template_code="actor/user/system/1.0",
            name="",
            create_children=False,
        )


def test_create_instance_invalid_instantiation_layouts_raises_value_error():
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()
    tmpl = SimpleNamespace(
        uid=uuid.uuid4(),
        is_singleton=False,
        instance_polymorphic_identity=None,
        polymorphic_discriminator="generic_template",
        category="generic",
        type="generic",
        subtype="generic",
        version="1.0",
        # invalid: count must be >= 1
        json_addl={
            "properties": {},
            "instantiation_layouts": [
                {
                    "relationship_type": "contains",
                    "child_templates": [{"template_code": "a/b/c/1.0", "count": 0}],
                }
            ],
        },
    )

    class TM:
        def get_template(self, session, template_code, **kwargs):
            return tmpl

    f = InstanceFactory(TM(), domain_code="T")
    with pytest.raises(ValueError, match="Invalid instantiation_layouts"):
        f.create_instance(
            sess, "generic/generic/generic/1.0", "x", create_children=True
        )


def test_create_children_handles_string_and_object_child_templates_and_creates_lineages(
    monkeypatch,
):
    from daylily_tapdb.factory.instance import InstanceFactory
    from daylily_tapdb.models.lineage import generic_instance_lineage

    sess = _FakeSession()

    parent = SimpleNamespace(
        uid=uuid.uuid4(),
        euid="GX1",
        name="parent",
        polymorphic_discriminator="generic_instance",
    )

    tmpl = SimpleNamespace(
        json_addl={
            "instantiation_layouts": [
                {
                    "relationship_type": "contains",
                    "name_pattern": "{parent_name}_{child_subtype}_{index}",
                    "child_templates": [
                        "generic/generic/child1/1.0",
                        {
                            "template_code": "generic/generic/child2/1.0",
                            "count": 2,
                            "name_pattern": "{parent_euid}:{child_subtype}:{index}",
                        },
                    ],
                }
            ]
        }
    )

    created = []

    def fake_create_instance(*, session, template_code, name, **kwargs):
        created.append((template_code, name))
        return SimpleNamespace(
            uid=uuid.uuid4(),
            euid=f"GX_child_{len(created)}",
            polymorphic_discriminator="generic_instance",
        )

    f = InstanceFactory(
        template_manager=SimpleNamespace(get_template=lambda *a, **k: None),
        domain_code="T",
    )
    monkeypatch.setattr(
        f,
        "_resolve_template_code_pattern",
        lambda session, template_code: f"{template_code}/",
    )
    monkeypatch.setattr(f, "_create_instance", fake_create_instance)

    f._create_children(sess, parent=parent, template=tmpl, depth=0, visited=set())

    assert len(created) == 3
    assert created[0][0] == "generic/generic/child1/1.0/"
    assert created[0][1] == "parent_child1_1"
    assert created[1][1] == "GX1:child2:1"
    assert created[2][1] == "GX1:child2:2"

    lineages = [o for o in sess.added if isinstance(o, generic_instance_lineage)]
    assert len(lineages) == 3


def test_create_children_supports_96_well_plate_layout():
    from daylily_tapdb.factory.instance import InstanceFactory
    from daylily_tapdb.models.lineage import generic_instance_lineage

    sess = _FakeSession()
    parent = SimpleNamespace(
        uid=uuid.uuid4(),
        euid="parent-row",
        name="codex evidence plate",
        polymorphic_discriminator="generic_instance",
    )
    tmpl = SimpleNamespace(
        json_addl={
            "instantiation_layouts": [
                {
                    "relationship_type": "contains",
                    "name_pattern": "{parent_name}_well_{index}",
                    "child_templates": [
                        {"template_code": "WEL/container/well/1.0", "count": 96}
                    ],
                }
            ]
        }
    )
    from unittest.mock import Mock, call

    from daylily_tapdb.models.instance import generic_instance

    child_template = SimpleNamespace(
        uid=uuid.uuid4(),
        is_singleton=False,
        instance_polymorphic_identity=None,
        polymorphic_discriminator="generic_template",
        category="WEL",
        type="container",
        subtype="well",
        version="1.0",
        json_addl={
            "properties": {},
            "action_imports": {"note": "action/core/create-note/1.0"},
        },
    )
    action_template = SimpleNamespace(
        uid=uuid.uuid4(),
        euid="stored action label",
        type="core",
        json_addl={"action_definition": {"arguments": {"amount": 4}}},
    )
    transaction = object()
    sess.get_transaction = lambda: transaction
    sess.get_nested_transaction = lambda: None
    sess.info = {"tapdb.issuance_owner": "fixture-owner"}
    manager = Mock()
    manager.get_template.side_effect = [child_template, action_template] * 2
    factory = InstanceFactory(template_manager=manager, domain_code="Z")
    factory._create_children(sess, parent=parent, template=tmpl, depth=0, visited=set())

    expected = [
        call(sess, "WEL/container/well/1.0", domain_code="Z"),
        call(sess, "action/core/create-note/1.0", domain_code="Z"),
    ]
    assert manager.get_template.call_args_list == expected
    created = [item for item in sess.added if isinstance(item, generic_instance)]
    assert len(created) == 96
    assert created[0].name == "codex evidence plate_well_1"
    assert created[-1].name == "codex evidence plate_well_96"
    assert all(item.template_uid == child_template.uid for item in created)
    first = created[0].json_addl["action_groups"]["core_actions"]["note"]
    second = created[1].json_addl["action_groups"]["core_actions"]["note"]
    first["arguments"]["amount"] = 0
    first["executed_datetime"].append("completed")
    assert second["arguments"] == {"amount": 4}
    assert second["executed_datetime"] == []
    assert all(isinstance(item, generic_instance_lineage) for item in sess.added[1::2])
    assert len(sess.added) == 192

    # A later sibling group must resolve in its own scope.
    factory._create_children(sess, parent=parent, template=tmpl, depth=0, visited=set())
    assert manager.get_template.call_args_list == expected * 2


def test_create_children_uses_override_name_and_json_payload(monkeypatch):
    from daylily_tapdb.factory.instance import InstanceFactory

    sess = _FakeSession()
    parent = SimpleNamespace(
        uid=uuid.uuid4(),
        euid="Z-PAT-1Q",
        name="parent",
        tenant_id=uuid.uuid4(),
        polymorphic_discriminator="generic_instance",
    )
    tmpl = SimpleNamespace(
        json_addl={
            "instantiation_layouts": [
                {
                    "relationship_type": "contains",
                    "child_templates": [
                        {
                            "template_code": "container/tube/1.5ml-eppi/1.0",
                            "json_addl": {
                                "properties": {
                                    "name": "named from override",
                                    "volume": "1.5ml",
                                }
                            },
                        }
                    ],
                }
            ]
        }
    )
    child_obj = SimpleNamespace(
        uid=uuid.uuid4(),
        euid="Z-TUB-1Q",
        polymorphic_discriminator="generic_instance",
        json_addl={"properties": {"existing": True}},
    )
    calls = []

    def fake_create_instance(*, session, template_code, name, tenant_id, **kwargs):
        del session, kwargs
        calls.append((template_code, name, tenant_id))
        return child_obj

    factory = InstanceFactory(
        template_manager=SimpleNamespace(get_template=lambda *a, **k: None),
        domain_code="Z",
    )
    monkeypatch.setattr(factory, "_create_instance", fake_create_instance)

    factory._create_children(sess, parent=parent, template=tmpl, depth=0, visited=set())

    assert calls == [
        ("container/tube/1.5ml-eppi/1.0/", "named from override", parent.tenant_id)
    ]
    assert child_obj.json_addl == {
        "properties": {"name": "named from override", "volume": "1.5ml"}
    }
    assert sess.flushed >= 2


def test_resolve_template_code_pattern_handles_wildcards_and_errors():
    from daylily_tapdb.factory.instance import InstanceFactory

    class Q:
        def __init__(self, matches):
            self.matches = matches

        def filter(self, *conds):
            del conds
            return self

        def limit(self, count):
            assert count == 2
            self.matches = self.matches[:count]
            return self

        def all(self):
            return self.matches

    class Sess:
        def __init__(self, matches):
            self.matches = matches

        def query(self, model):
            del model
            return Q(self.matches)

    match = SimpleNamespace(
        category="container",
        type="tube",
        subtype="1.5ml-eppi",
        version="1.0",
    )
    factory = InstanceFactory(SimpleNamespace(), domain_code="Z")
    assert (
        factory._resolve_template_code_pattern(Sess([match]), "container/*/*/1.0")
        == "container/tube/1.5ml-eppi/1.0/"
    )
    assert (
        factory._resolve_template_code_pattern(
            Sess([]), "container/tube/1.5ml-eppi/1.0"
        )
        == "container/tube/1.5ml-eppi/1.0/"
    )

    no_domain = InstanceFactory(SimpleNamespace(), domain_code=None)
    with pytest.raises(ValueError, match="domain_code is required"):
        no_domain._resolve_template_code_pattern(Sess([]), "container/*/*/1.0")
    with pytest.raises(ValueError, match="exactly one"):
        factory._resolve_template_code_pattern(Sess([]), "container/*/*/1.0")
    with pytest.raises(ValueError, match="multiple matches"):
        factory._resolve_template_code_pattern(Sess([match] * 3), "*/tube/1.5ml-eppi/*")
    with pytest.raises(ValueError, match="Invalid child template pattern"):
        factory._resolve_template_code_pattern(Sess([]), "container/*/1.0")


@pytest.mark.parametrize("tenant", [False, True])
@pytest.mark.parametrize(
    "outcome", ["created", "concurrent", "existing", "retired", "invisible"]
)
def test_singleton_claim_preserves_lifetime_identity(monkeypatch, tenant, outcome):
    from unittest.mock import MagicMock

    from sqlalchemy.dialects.postgresql import dialect

    from daylily_tapdb.factory import InstanceFactory, SingletonRetiredError

    tenant_id = uuid.uuid4() if tenant else None
    session = MagicMock()
    session.get_bind.return_value.dialect.name = "postgresql"
    manager = MagicMock()
    manager.get_template.return_value = SimpleNamespace(
        uid=42,
        is_singleton=True,
        category="generic",
        type="generic",
        subtype="generic",
        version="1.0",
        json_addl={},
        instance_polymorphic_identity=None,
        polymorphic_discriminator="generic_template",
    )
    factory = InstanceFactory(manager, domain_code="T")
    children = MagicMock()
    monkeypatch.setattr(factory, "_create_children", children)
    row = SimpleNamespace(uid=58, is_deleted=outcome == "retired")
    results = (
        [row]
        if outcome in {"existing", "retired"}
        else [
            None,
            row.uid if outcome == "created" else None,
            None if outcome == "invisible" else row,
        ]
    )
    session.execute.return_value.scalar_one_or_none.side_effect = results

    def claim():
        return factory.get_or_create_singleton_instance(
            session, "generic/generic/generic/1.0/", "singleton", tenant_id=tenant_id
        )

    if outcome == "invisible":
        with pytest.raises(RuntimeError, match="not visible in this transaction"):
            claim()
    elif outcome == "retired":
        with pytest.raises(SingletonRetiredError) as exc:
            claim()
        assert exc.value.instance is row
    else:
        assert claim() is row
    if outcome in {"concurrent", "created", "invisible"}:
        insert = str(
            session.execute.call_args_list[1].args[0].compile(dialect=dialect())
        )
        assert "ON CONFLICT (domain_code, issuer_app_code, template_uid" in insert
        assert ("tenant_id IS NOT NULL" if tenant else "tenant_id IS NULL") in insert
        assert "DO NOTHING" in insert
    else:
        assert session.execute.call_count == 1
    assert children.call_count == (1 if outcome == "created" else 0)
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_singleton_requires_a_singleton_template(missing):
    from unittest.mock import MagicMock

    from daylily_tapdb.factory import InstanceFactory

    manager = MagicMock()
    manager.get_template.return_value = (
        None if missing else SimpleNamespace(is_singleton=False)
    )
    factory = InstanceFactory(manager, domain_code="T")
    with pytest.raises(ValueError, match="not found" if missing else "not singleton"):
        factory.get_or_create_singleton_instance(MagicMock(), "a/b/c/1.0", "n")


@pytest.mark.parametrize("winner_visible", [False, True])
def test_global_identity_replay_after_concurrent_insert_preserves_transaction(
    winner_visible,
):
    from unittest.mock import MagicMock

    from daylily_tapdb.factory.instance import (
        IdentityClaimOutcome,
        IdentityScope,
        InstanceFactory,
    )

    session = MagicMock()
    session.get_bind.return_value.dialect.name = "postgresql"
    manager = MagicMock()
    manager.get_template.return_value = SimpleNamespace(
        uid=73,
        category="generic",
        type="container",
        subtype="rack",
        version="1.0",
        is_singleton=False,
        instance_polymorphic_identity="generic_instance",
        json_addl={},
    )
    winner = SimpleNamespace(uid=91)
    session.execute.return_value.scalar_one_or_none.side_effect = [
        None,
        None,
        winner if winner_visible else None,
    ]
    factory = InstanceFactory(manager, domain_code="T")

    def claim():
        return factory.claim_instance_by_identity(
            session,
            template_code="generic/container/rack/1.0",
            identity_key="inventory:rack",
            name="Rack",
            scope=IdentityScope.GLOBAL,
        )

    if winner_visible:
        result = claim()
        assert result.outcome is IdentityClaimOutcome.EXISTING
        assert result.instance is winner
    else:
        with pytest.raises(RuntimeError, match="winner disappeared"):
            claim()
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


def test_unresolved_discriminator_is_rejected_before_any_instance_is_added():
    from daylily_tapdb.factory import InstanceFactory

    template = SimpleNamespace(
        category="generic",
        type="container",
        subtype="rack",
        version="1.0",
        instance_polymorphic_identity="unmapped_instance",
        json_addl={},
    )
    manager = SimpleNamespace(get_template=lambda *_a, **_kw: template)
    session = _FakeSession()
    with pytest.raises(
        ValueError, match="Unknown native instance polymorphic identity"
    ):
        InstanceFactory(manager, domain_code="T").create_instance(
            session, "generic/container/rack/1.0/", "Rack"
        )
    assert not session.added


def test_child_template_resolution_cannot_cross_nested_transaction_or_owner():
    from unittest.mock import Mock

    from daylily_tapdb.factory import InstanceFactory

    manager = Mock()
    session = _FakeSession()
    scope = {"transaction": object(), "nested": None}
    session.get_transaction = lambda: scope["transaction"]
    session.get_nested_transaction = lambda: scope["nested"]
    session.info = {"tapdb.issuance_owner": "owner-one"}
    rows = [
        SimpleNamespace(
            uid=uid,
            category="generic",
            type="container",
            subtype="well",
            version="1.0",
            is_singleton=False,
            instance_polymorphic_identity="generic_instance",
            json_addl={},
        )
        for uid in range(1, 6)
    ]
    manager.get_template.side_effect = rows
    factory = InstanceFactory(manager, domain_code="Z")
    siblings = {}

    def child():
        return factory._create_instance(
            session=session,
            name="Well",
            template_code="generic/container/well/1.0",
            create_children=False,
            _depth=1,
            _visited=set(),
            tenant_id=None,
            sibling_templates=siblings,
        ).template_uid

    assert child() == child() == 1
    scope["nested"] = object()
    assert child() == 2
    session.info["tapdb.issuance_owner"] = "owner-two"
    assert child() == 3
    scope.update(transaction=None, nested=None)
    assert child() == 4
    assert child() == 5
