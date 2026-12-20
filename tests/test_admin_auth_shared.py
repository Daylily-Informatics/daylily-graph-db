from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import itsdangerous
import pytest
from fastapi import HTTPException

import admin.auth as auth
from admin.login_attempts import Attempts, PasswordChallenge


def _host_claims(**changes):
    return {
        "username": "AuthenticatedOperator",
        "email": "new@example.com",
        "role": "user",
        "actor_kind": "human",
        "actor_issuer": "host",
        "actor_subject": "subject",
        "tenant_id": None,
        "is_active": True,
        **changes,
    }


@pytest.mark.anyio
async def test_embedded_scope_does_not_revive_an_inactive_host_actor():
    actor = {
        "username": "operator",
        "actor_kind": "human",
        "tenant_id": None,
        "email": "operator@example.org",
        "actor_issuer": "host",
        "actor_subject": "operator",
        "role": "admin",
        "is_active": True,
    }
    request = SimpleNamespace(scope={"tapdb_host_user": actor})
    user = await auth.get_current_user(request)
    assert user["actor_subject"] == "operator"
    assert user["authentication_source"] == "host"
    actor["is_active"] = False
    assert await auth.get_current_user(request) is None


def test_password_change_requires_an_account_before_starting_sign_in(monkeypatch):
    monkeypatch.setattr(
        auth, "get_cognito_admin_client", lambda: pytest.fail("unexpected sign-in")
    )
    with pytest.raises(auth.AccessDenied, match="No password account"):
        auth.change_cognito_password({"email": "   "}, "current", "new")


def test_consumed_challenge_expiry_cannot_evict_a_reused_key(monkeypatch):
    clock = 100
    monkeypatch.setattr("admin.login_attempts.time", lambda: clock)
    pending = Attempts[PasswordChallenge]()
    first = PasswordChallenge("local", "one@example.org", "one", "first", 105)
    second = PasswordChallenge("local", "two@example.org", "two", "second", 110)
    pending.put("key", first)
    with pytest.raises(ValueError, match="Duplicate"):
        pending.put("key", second)
    assert pending.take("key") is first
    assert pending.take("key") is None
    pending.put("key", second)
    clock = 105
    assert pending.peek("key") is second
    clock = 110
    assert pending.take("key") is None


def _signed_bloom_cookie(
    *,
    secret: str,
    payload: dict,
) -> str:
    signer = itsdangerous.TimestampSigner(secret)
    encoded = base64.b64encode(json.dumps(payload).encode("utf-8"))
    return signer.sign(encoded).decode("utf-8")


def test_extract_bloom_user_parses_signed_cookie(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        auth,
        "_admin_settings",
        lambda: {
            "shared_host_session_secret": "secret-a",
            "shared_host_session_cookie": "session",
            "shared_host_session_max_age_seconds": 1209600,
        },
    )
    cookie = _signed_bloom_cookie(
        secret="secret-a",
        payload={
            "user_data": _host_claims(email="ADMIN@EXAMPLE.COM", role="admin")
        },
    )
    request = SimpleNamespace(cookies={"session": cookie})

    user = auth._extract_bloom_user(request)

    assert user == _host_claims(email="admin@example.com", role="admin")


def test_extract_bloom_user_invalid_cookie_returns_none(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        auth,
        "_admin_settings",
        lambda: {
            "shared_host_session_secret": "secret-a",
            "shared_host_session_cookie": "session",
            "shared_host_session_max_age_seconds": 1209600,
        },
    )
    request = SimpleNamespace(cookies={"session": "not-a-valid-cookie"})

    assert auth._extract_bloom_user(request) is None


def test_signed_cookie_cannot_substitute_an_unknown_role(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        auth,
        "_admin_settings",
        lambda: {
            "shared_host_session_secret": "secret-a",
            "shared_host_session_cookie": "session",
            "shared_host_session_max_age_seconds": 1209600,
        },
    )
    cookie = _signed_bloom_cookie(
        secret="secret-a",
        payload={"user_data": _host_claims(role="super-admin")},
    )
    request = SimpleNamespace(cookies={"session": cookie}, session={})
    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_db_config", lambda: {"client_id": "tests"}
    )
    with pytest.raises(HTTPException) as error:
        auth._resolve_shared_auth_user(request)
    assert error.value.status_code == 403


def test_resolve_shared_auth_user_reuses_existing_user(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_db_config", lambda: {"client_id": "tests"}
    )
    monkeypatch.setattr(
        auth,
        "_extract_bloom_user",
        lambda _request: _host_claims(email="admin@example.com", role="admin"),
    )
    monkeypatch.setattr(
        auth,
        "get_user_by_username",
        lambda username: {
            "uid": 42,
            "username": username,
            "role": "admin",
            "email": username,
        },
    )
    request = SimpleNamespace(
        session={
            "cognito_challenge": "NEW_PASSWORD_REQUIRED",
            "cognito_challenge_session": "challenge-token",
        }
    )

    user = auth._resolve_shared_auth_user(request)

    assert user is not None
    assert user["uid"] == 42
    assert user["username"] == "AuthenticatedOperator"
    assert user["authentication_source"] == "host"
    assert request.session == {}


def test_resolve_shared_auth_user_creates_missing_user(monkeypatch: pytest.MonkeyPatch):
    created = {}

    monkeypatch.setattr(
        auth,
        "_extract_bloom_user",
        lambda _request: _host_claims(),
    )
    monkeypatch.setattr(auth, "get_user_by_username", lambda _username: None)

    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_db_config", lambda: {"client_id": "tests"}
    )

    def _create(email: str, *, role: str, attribution):
        assert (attribution.actor_issuer, attribution.actor_subject) == (
            "host",
            "subject",
        )
        created["email"] = email
        created["role"] = role
        return {"uid": 77, "username": email, "email": email, "role": role}

    monkeypatch.setattr(auth, "get_or_create_user_from_email", _create)
    request = SimpleNamespace(session={})

    user = auth._resolve_shared_auth_user(request)

    assert user is not None
    assert created == {"email": "new@example.com", "role": "user"}
    assert user["uid"] == 77
    assert user["actor_issuer"] == "host" and user["actor_subject"] == "subject"
    assert request.session == {}


def test_resolve_shared_auth_user_handles_create_error(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        auth,
        "_extract_bloom_user",
        lambda _request: _host_claims(),
    )
    monkeypatch.setattr(auth, "get_user_by_username", lambda _username: None)

    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_db_config", lambda: {"client_id": "tests"}
    )

    def _raise(*_args, **_kwargs):
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(auth, "get_or_create_user_from_email", _raise)
    request = SimpleNamespace(session={})

    with pytest.raises(RuntimeError, match="db unavailable"):
        auth._resolve_shared_auth_user(request)
    assert request.session == {}


def test_shared_user_provisioning_requires_stable_actor(monkeypatch):
    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_db_config", lambda: {"client_id": "tests"}
    )
    monkeypatch.setattr(
        auth,
        "_extract_bloom_user",
        lambda request: _host_claims(actor_subject=None),
    )
    monkeypatch.setattr(auth, "get_user_by_username", lambda username: None)
    request = SimpleNamespace(session={})
    with pytest.raises(HTTPException) as error:
        auth._resolve_shared_auth_user(request)
    assert error.value.status_code == 401
    assert request.session == {}


@pytest.mark.anyio
async def test_shared_auth_is_exclusive_and_keeps_host_actor(monkeypatch):
    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_db_config", lambda: {"client_id": "tests"}
    )
    from daylily_tapdb.web.principal import authenticated_attribution

    settings = {"auth_mode": "shared_host", "shared_host_session_secret": "host-secret"}
    monkeypatch.setattr(auth, "_admin_settings", lambda: settings)
    monkeypatch.setattr(auth, "native_session_target", lambda: "same-target")
    monkeypatch.setattr(
        auth, "get_user_by_uid", lambda uid: pytest.fail("native lookup")
    )
    request = SimpleNamespace(scope={}, cookies={}, session={})
    claims = _host_claims(email="shared@example.com")

    def sign(data):
        request.cookies["session"] = _signed_bloom_cookie(
            secret="host-secret", payload=data
        )

    for payload in (None, [], {}, {"user_data": {**claims, "is_active": False}}):
        request.session.update(user_uid=12, tapdb_target="same-target", host_ui="dark")
        if payload is not None:
            sign(payload)
        assert await auth.get_current_user(request) is None
        assert request.session == {"host_ui": "dark"}

    account = {"uid": 12, "role": "admin", "email": claims["email"], "is_active": True}
    monkeypatch.setattr(auth, "get_user_by_username", lambda email: account)
    sign({"user_data": claims})
    user = await auth.get_current_user(request)
    assert user["role"] == "user" and account["role"] == "admin"
    conn = SimpleNamespace(_bundle=SimpleNamespace(cfg={"client_id": "tapdb-test"}))
    actor = authenticated_attribution(user, conn)
    assert actor.actor_issuer == "host" and actor.actor_subject == "subject"
    sign({"user_data": {**claims, "actor_subject": None}})
    with pytest.raises(HTTPException) as denied:
        await auth.get_current_user(request)
    assert denied.value.status_code == 401
    sign({"user_data": {**claims, "role": "admin"}})
    account["role"] = "user"
    assert (await auth.get_current_user(request))["role"] == "user"
    account["email"] = "other@example.com"
    assert await auth.get_current_user(request) is None
    settings["shared_host_session_secret"] = ""
    assert auth._extract_bloom_user(request) is None


@pytest.mark.anyio
async def test_shared_auth_checks_tenant_before_user_provisioning(monkeypatch):
    from uuid import uuid4

    tenant = str(uuid4())
    claims = _host_claims(email="shared@example.com", role="admin")
    monkeypatch.setattr(auth, "_admin_settings", lambda: {"auth_mode": "shared_host"})
    monkeypatch.setattr(auth, "_extract_bloom_user", lambda request: claims)
    monkeypatch.setattr(
        "daylily_tapdb.cli.db_config.get_db_config", lambda: {"tenant_id": tenant}
    )
    lookups = []
    account = {"uid": 5, "role": "admin", "email": claims["email"]}
    monkeypatch.setattr(
        auth, "get_user_by_username", lambda email: lookups.append(email) or account
    )
    request = SimpleNamespace(scope={}, session={})
    for invalid in (str(uuid4()), "", 0):
        claims["tenant_id"] = invalid
        with pytest.raises(HTTPException) as denied:
            await auth.get_current_user(request)
        assert denied.value.status_code == 403
    assert not lookups
    claims["tenant_id"] = tenant
    user = await auth.get_current_user(request)
    assert user["tenant_id"] == tenant and user["role"] == "admin"
    assert lookups == [claims["email"]]
