"""Tests for TemplateManager.

These are unit tests with fake Session/Query objects to exercise caching and
input validation paths without a database.
"""

from dataclasses import dataclass

import pytest


@dataclass
class _FakeTemplate:
    uid: str
    euid: str
    is_deleted: bool
    category: str = "generic"
    type: str = "generic"
    subtype: str = "generic"
    version: str = "1.0"


class _FakeQuery:
    def __init__(self, first_result=None, all_result=None):
        self._first_result = first_result
        self._all_result = all_result or []
        self.filters = []

    def filter(self, *args, **kwargs):
        self.filters.append((args, kwargs))
        return self

    def populate_existing(self):
        return self

    def one_or_none(self):
        return self._first_result

    def all(self):
        return list(self._all_result)


class _FakeSession:
    def __init__(self, get_map=None, query_first=None, query_all=None):
        self._get_map = get_map or {}
        self._query_first = query_first
        self._query_all = query_all or []
        self.query_called = 0
        self.last_query = None

    def get(self, _cls, uid):
        return self._get_map.get(uid)

    def query(self, _cls):
        self.query_called += 1
        q = _FakeQuery(first_result=self._query_first, all_result=self._query_all)
        self.last_query = q
        return q


def test_get_template_invalid_code_warns_and_returns_none(caplog):
    from daylily_tapdb.templates.manager import TemplateManager

    tm = TemplateManager()
    sess = _FakeSession()

    got = tm.get_template(sess, "bad/format", domain_code="T")
    assert got is None
    assert any("Invalid template code format" in r.message for r in caplog.records)


@pytest.mark.parametrize("by_code", [True, False])
def test_reused_manager_never_selects_an_unrelated_local_uid(by_code):
    from daylily_tapdb.templates.manager import TemplateManager

    manager = TemplateManager()
    first = _FakeTemplate(uid="local-one", euid="stored-key", is_deleted=False)
    other = _FakeTemplate(uid="local-one", euid="another-key", is_deleted=False)
    expected = _FakeTemplate(uid="local-two", euid="stored-key", is_deleted=False)
    source = _FakeSession(query_first=first)
    destination = _FakeSession(get_map={first.uid: other}, query_first=expected)
    lookup = manager.get_template if by_code else manager.get_template_by_euid
    selector = "generic/generic/generic/1.0/" if by_code else first.euid
    assert lookup(source, selector, domain_code="T") is first
    assert lookup(destination, selector, domain_code="T") is expected
    filters = [
        str(clause)
        for clauses, _ in destination.last_query.filters
        for clause in clauses
    ]
    assert any(
        "issuer_app_code" in item and "tapdb_current_owner_repo_name" in item
        for item in filters
    )
    assert any("is_deleted" in item for item in filters)
    if by_code:
        for field in ("category", "type", "subtype", "version"):
            assert any("." + field in item for item in filters)
    else:
        assert any(".euid" in item for item in filters)
    destination._query_first = None
    assert lookup(destination, selector, domain_code="T") is None


@pytest.mark.parametrize("domain", [None, "", "  "])
def test_get_template_missing_domain_raises(domain):
    from daylily_tapdb.templates.manager import TemplateManager

    tm = TemplateManager()

    with pytest.raises(ValueError, match="domain_code is required"):
        tm.get_template(_FakeSession(), "actor/user/system/1.0/", domain_code=domain)


@pytest.mark.parametrize("include_deleted", [True, False])
def test_list_templates_applies_filters_and_returns_all(include_deleted):
    from daylily_tapdb.templates.manager import TemplateManager

    tm = TemplateManager()
    t1 = _FakeTemplate(
        uid="u1", euid="active", is_deleted=False, category="a", type="t"
    )
    t2 = _FakeTemplate(
        uid="u2", euid="retired", is_deleted=True, category="a", type="t"
    )
    rows = [t1, t2] if include_deleted else [t1]
    sess = _FakeSession(query_all=rows)
    got = tm.list_templates(
        sess, category="a", type_="t", include_deleted=include_deleted, domain_code="T"
    )
    assert got == rows
    conditions = " ".join(
        str(clause) for clauses, _ in sess.last_query.filters for clause in clauses
    )
    assert (".is_deleted IS false" in conditions) is not include_deleted
    for field in ("category", "type", "domain_code", "issuer_app_code"):
        assert "." + field in conditions


def test_template_code_from_template_formats_code():
    from daylily_tapdb.templates.manager import TemplateManager

    tm = TemplateManager()
    tmpl = _FakeTemplate(
        uid="u9",
        euid="GT9",
        is_deleted=False,
        category="c",
        type="t",
        subtype="s",
        version="1.2",
    )
    assert tm.template_code_from_template(tmpl) == "c/t/s/1.2/"
