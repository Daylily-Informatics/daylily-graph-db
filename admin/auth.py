"""
TAPDB Admin Authentication.

Session-based authentication with role-based access control.
"""

import json
from base64 import b64decode
from functools import wraps
from typing import Any, Callable, Optional

import itsdangerous
from daylily_auth_cognito.errors import AccessDenied, InvalidCredentials, Unavailable
from daylily_auth_cognito.runtime import VerifiedLogin
from daylily_auth_cognito.sessions import Session, SignedCookieSessions, Subject
from daylily_auth_cognito.web import Browser
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature
from starlette.concurrency import run_in_threadpool

from admin.cognito import get_cognito_admin_client
from admin.db_pool import get_db_connection
from daylily_tapdb.cli.db_config import get_admin_settings
from daylily_tapdb.target_identity import target_identity
from daylily_tapdb.user_store import (
    create_or_get,
    get_by_login_or_email,
    set_last_login,
)
from daylily_tapdb.user_store import (
    get_by_uid as get_actor_user_by_uid,
)
from daylily_tapdb.web.bridge import normalize_host_user

# Session cookie settings
SESSION_COOKIE_NAME = "__Host-tapdb-native-v4"
SESSION_MAX_AGE = 86400  # 24 hours


def native_session_target() -> str:
    """Opaque audience for a signed native session, excluding credentials."""
    from daylily_tapdb.cli.db_config import get_db_config

    cfg = get_db_config()
    return target_identity(cfg)


def _discard_native_session(request: Request) -> None:
    """Remove stale TapDB fields only when the host supplies session middleware."""
    if isinstance(request, Request) and "session" not in request.scope:
        return
    for key in (
        "tapdb_target",
        "user_uid",
        "cognito_username",
        "cognito_access_token",
        "cognito_challenge",
        "cognito_challenge_session",
        "cognito_challenge_display_name",
        "oauth_state",
        "oauth_next",
    ):
        request.session.pop(key, None)


def native_session_key(settings: dict[str, Any]) -> bytes:
    key = str(settings.get("session_secret") or "").strip().encode()
    if len(key) < 32:
        raise Unavailable(
            "Set admin.session.secret to a dedicated key of at least 32 random bytes"
        )
    return key


def native_browser(request: Request) -> Browser:
    """Bind the signed cookie to one target and refresh the actor on every request."""
    target = native_session_target()

    def authorize(session: Session) -> bool:
        identity = session.identity
        if identity.issuer != target or not identity.subject.isdecimal():
            return False
        uid = int(identity.subject)
        user = get_user_by_uid(uid)
        if not user or user.get("uid") != uid or user.get("is_active") is not True:
            return False
        request.state.tapdb_native_user = user
        return True

    return Browser(
        cookie=SESSION_COOKIE_NAME,
        sessions=SignedCookieSessions(
            signing_key=native_session_key(_admin_settings()),
            scope=target,
            lifetime=SESSION_MAX_AGE,
            absolute_lifetime=SESSION_MAX_AGE,
            authorize=authorize,
        ),
    )


def _admin_settings() -> dict[str, Any]:
    return get_admin_settings()


def _auth_disabled() -> bool:
    """Return True when TAPDB admin auth is explicitly disabled."""
    return str(_admin_settings().get("auth_mode") or "").strip().lower() == "disabled"


def _shared_auth_enabled() -> bool:
    """Return True when TAPDB admin trusts Bloom's authenticated session."""
    return (
        str(_admin_settings().get("auth_mode") or "").strip().lower() == "shared_host"
    )


def _disabled_auth_user() -> dict:
    """Return the configured identity for disabled admin authentication."""
    settings = _admin_settings()
    email = str(settings.get("disabled_user_email") or "").strip().lower()
    if not email:
        email = "tapdb-admin@localhost"

    role = str(settings.get("disabled_user_role") or "admin").strip().lower()
    if role not in {"admin", "user"}:
        role = "admin"

    return {
        "uid": 0,
        "username": email,
        "email": email,
        "display_name": "TAPDB Admin (Auth Disabled)",
        "role": role,
        "is_active": True,
        "require_password_change": False,
    }


def _bloom_session_secret() -> str:
    """Resolve the signing key used for Bloom's SessionMiddleware cookie."""
    return str(_admin_settings().get("shared_host_session_secret") or "").strip()


def _bloom_session_cookie_name() -> str:
    return str(_admin_settings().get("shared_host_session_cookie") or "session").strip()


def _bloom_session_max_age() -> int:
    raw = str(
        _admin_settings().get("shared_host_session_max_age_seconds") or ""
    ).strip()
    if raw.isdigit():
        return int(raw)
    return 14 * 24 * 60 * 60


def _extract_bloom_user(request: Request) -> Optional[dict]:
    """Decode Bloom's signed session cookie and extract user identity."""
    cookie_name = _bloom_session_cookie_name()
    raw_cookie = request.cookies.get(cookie_name)
    if not raw_cookie:
        return None

    secret = _bloom_session_secret()
    if not secret:
        return None
    signer = itsdangerous.TimestampSigner(secret)
    try:
        payload = signer.unsign(
            raw_cookie.encode("utf-8"), max_age=_bloom_session_max_age()
        )
        data = json.loads(b64decode(payload))
    except (BadSignature, ValueError, json.JSONDecodeError):
        return None
    except Exception:
        return None

    if not isinstance(data, dict):
        return None
    user_data = data.get("user_data")
    if not isinstance(user_data, dict) or user_data.get("is_active", True) is not True:
        return None

    email = user_data.get("email")
    if not isinstance(email, str) or not email.strip():
        return None

    role = str(user_data.get("role") or "user").strip().lower()
    if role not in {"admin", "user"}:
        role = "user"

    return {
        "email": email.strip().lower(),
        "role": role,
        "actor_issuer": user_data.get("actor_issuer"),
        "actor_subject": user_data.get("actor_subject"),
        "tenant_id": user_data.get("tenant_id"),
        "require_password_change": bool(user_data.get("require_password_change")),
    }


def _resolve_shared_auth_user(request: Request) -> Optional[dict]:
    """Project the signed shared identity for this request only."""
    from daylily_tapdb.cli.db_config import get_db_config

    _discard_native_session(request)
    bloom_user = _extract_bloom_user(request)
    if not bloom_user:
        return None

    tenant = bloom_user.get("tenant_id")
    if tenant is not None:
        cfg = get_db_config()
        allowed = (cfg.get("tenant_id"), *cfg.get("additional_tenant_ids", ()))
        if not isinstance(tenant, str) or not tenant or tenant not in allowed:
            raise HTTPException(403, "tapdb_gui_tenant_denied")

    email = bloom_user["email"]
    user = get_user_by_username(email)
    if not user:
        from uuid import uuid4

        from daylily_tapdb.security_context import Attribution

        if not bloom_user.get("actor_issuer") or not bloom_user.get("actor_subject"):
            raise HTTPException(
                503,
                "Shared host must supply stable actor_issuer and actor_subject for TapDB 11 user provisioning",
            )
        user = get_or_create_user_from_email(
            email,
            role=bloom_user["role"],
            attribution=Attribution(
                "human",
                bloom_user["actor_issuer"],
                bloom_user["actor_subject"],
                get_db_config()["client_id"],
                str(uuid4()),
                str(uuid4()),
            ),
        )

    # A local account can restrict the signed role, never promote it. Keep
    # host attribution explicit even when the local account has a native UID.
    if (
        user.get("is_active", True) is not True
        or (user.get("email") or "").lower() != email
    ):
        return None
    return {
        **user,
        "authentication_source": "host",
        "actor_issuer": bloom_user.get("actor_issuer"),
        "actor_subject": bloom_user.get("actor_subject"),
        "tenant_id": tenant,
        "role": "admin" if user["role"] == bloom_user["role"] == "admin" else "user",
        "require_password_change": bool(
            user.get("require_password_change")
            or bloom_user.get("require_password_change")
        ),
    }


def _tapdb_base_path(request: Request) -> str:
    raw = request.scope.get("root_path") or ""
    if not isinstance(raw, str):
        return ""
    return raw.rstrip("/")


def _tapdb_url(request: Request, path: str) -> str:
    base = _tapdb_base_path(request)
    if not path:
        return base or ""
    if not path.startswith("/"):
        path = f"/{path}"
    return f"{base}{path}"


def get_db():
    """Get a DB connection using the active explicit TapDB target."""
    return get_db_connection()


def get_user_by_username(
    username: str, *, include_inactive: bool = False
) -> Optional[dict]:
    """Fetch user from database by username or email."""
    with get_db() as conn:
        # Best-effort attribution for audit triggers.
        conn.app_username = username
        with conn.session_scope() as session:
            user = get_by_login_or_email(
                session, username, include_inactive=include_inactive
            )
        if user:
            return user.to_session_user()
    return None


def get_or_create_user_from_email(
    email: str,
    *,
    display_name: Optional[str] = None,
    role: str = "user",
    attribution=None,
) -> dict:
    """Ensure an actor-backed TAPDB user row exists for a Cognito identity email."""
    normalized = (email or "").strip().lower()
    if not normalized:
        raise ValueError("email is required")
    if role not in ("admin", "user"):
        raise ValueError(f"invalid role: {role}")

    if attribution is None:
        raise ValueError(
            "TapDB 11 identity provisioning requires verified initiator attribution"
        )
    with get_db() as conn:
        conn.app_username = normalized
        conn.attribution = attribution
        with conn.session_scope(commit=True) as session:
            user, _ = create_or_get(
                session,
                login_identifier=normalized,
                email=normalized,
                display_name=display_name,
                role=role,
                is_active=True,
                require_password_change=False,
                password_hash=None,
                cognito_username=normalized,
            )
        if not user.is_active:
            raise RuntimeError(f"TAPDB user {normalized} is inactive")
        return user.to_session_user()


def get_user_by_uid(user_uid: int | str) -> Optional[dict]:
    """Fetch user from database by integer primary key."""
    with get_db() as conn:
        conn.app_username = "system"
        with conn.session_scope() as session:
            user = get_actor_user_by_uid(session, user_uid, include_inactive=False)
        if user:
            return user.to_session_user()
    return None


def verified_email(evidence: VerifiedLogin, expected: str | None = None) -> str:
    """A local login or display alias is never an assertion of mailbox ownership."""
    if evidence.access is None:
        raise AccessDenied("Cognito access evidence is required")
    identity = evidence.identity
    email = identity.claims.get("email")
    if identity.claims.get("email_verified") is not True or not isinstance(email, str):
        raise AccessDenied("A verified email address is required")
    email = email.strip().lower()
    if not email or "@" not in email or (expected is not None and email != expected):
        raise AccessDenied("Verified account does not match login")
    return email


def _signup_parameters(auth, email: str) -> dict[str, str]:
    normalized = email.strip().lower()
    if not normalized:
        raise ValueError("Email is required")
    auth.validate_email_domain(normalized)
    params = {"Username": normalized, "ClientId": auth.require_app_client_id()}
    if auth.app_client_secret:
        params["SecretHash"] = auth.compute_secret_hash(normalized)
    return params


def create_cognito_user_account(
    email: str, password: str, *, display_name: Optional[str] = None
) -> bool:
    """Self-signup follows pool verification policy. It grants no TapDB access."""
    auth = get_cognito_admin_client()
    params = _signup_parameters(auth, email)
    attrs = [{"Name": "email", "Value": params["Username"]}]
    if display_name:
        attrs.append({"Name": "name", "Value": display_name.strip()})
    result = auth.cognito.sign_up(**params, Password=password, UserAttributes=attrs)
    return result["UserConfirmed"] is True


def confirm_cognito_user_account(email: str, confirmation_code: str) -> None:
    auth = get_cognito_admin_client()
    auth.cognito.confirm_sign_up(
        **_signup_parameters(auth, email), ConfirmationCode=confirmation_code
    )


def change_cognito_password(
    user: dict[str, Any], current_password: str, new_password: str
) -> None:
    """Reauthenticate the signed-in actor. Consume the grant within this call."""
    from daylily_auth_cognito.admin.passwords import PasswordFlow, change_password
    from daylily_auth_cognito.browser import (
        AcceptedIdentity,
        AccessCredentials,
        CredentialHandler,
    )

    email = str(user.get("email") or "").strip().lower()
    if not email:
        raise AccessDenied("No password account")
    admin = get_cognito_admin_client()
    grants: dict[str, str] = {}

    def resolve(evidence: VerifiedLogin) -> Subject:
        verified_email(evidence, expected=email)
        return Subject(native_session_target(), str(user["uid"]))

    def remember(
        reference: str,
        evidence: VerifiedLogin,
        subject: Subject,
        credentials: AccessCredentials,
    ) -> None:
        grants[reference] = credentials.access_token

    def discard(reference: str) -> None:
        grants.pop(reference, None)

    def apply_change(reference: str | None) -> None:
        if reference is None:
            raise InvalidCredentials("A verified access grant is required")
        change_password(
            admin,
            access_token=grants.pop(reference),
            old_password=current_password,
            new_password=new_password,
        )

    # No provider credential enters the signed session. The writer consumes
    # the access-only grant immediately, including when the provider rejects it.
    flow = PasswordFlow(
        admin=admin,
        resolve=resolve,
        credential_handler=CredentialHandler(
            mode="access", save=remember, discard=discard
        ),
    )
    result = flow.authenticate(email=email, password=current_password)
    if not isinstance(result, AcceptedIdentity):
        raise InvalidCredentials("Complete password authentication first")
    result.issue(apply_change)


def update_last_login(user_uid: int | str) -> None:
    """Update user's last login timestamp."""
    with get_db() as conn:
        conn.app_username = "system"
        from daylily_tapdb.gui.integrity import authenticated_attribution

        user = get_user_by_uid(user_uid)
        if user is None:
            raise ValueError("login actor does not exist")
        conn.attribution = authenticated_attribution(user, conn)
        with conn.session_scope(commit=True) as session:
            set_last_login(session, user_uid)


async def get_current_user(request: Request) -> Optional[dict]:
    """Get current user from session."""
    if request.scope.get("tapdb_host_user") is not None:
        host_user = normalize_host_user(request.scope["tapdb_host_user"])
        return host_user if host_user and host_user["is_active"] else None

    if _auth_disabled():
        return _disabled_auth_user()

    if _shared_auth_enabled():
        return _resolve_shared_auth_user(request)

    if not request.cookies.get(SESSION_COOKIE_NAME):
        return None
    try:
        await run_in_threadpool(native_browser(request).current, request)
    except (InvalidCredentials, AccessDenied):
        return None
    except Unavailable:
        raise HTTPException(503, "Session authorization unavailable") from None
    return request.state.tapdb_native_user


def require_auth(func: Callable) -> Callable:
    """Decorator: require any authenticated user.

    Redirects to login if not authenticated.
    Redirects to password change if required.
    Injects user into request.state.user
    """

    @wraps(func)
    async def wrapper(request: Request, *args: Any, **kwargs: Any) -> Any:
        user = await get_current_user(request)
        if not user:
            return RedirectResponse(_tapdb_url(request, "/login"), status_code=302)

        # Check if password change required (except for change-password route itself)
        if (
            user.get("require_password_change")
            and request.scope.get("path") != "/change-password"
        ):
            return RedirectResponse(
                _tapdb_url(request, "/change-password"), status_code=302
            )

        request.state.user = user
        return await func(request, *args, **kwargs)

    return wrapper


def require_admin(func: Callable) -> Callable:
    """Decorator: require admin role.

    Returns 403 if not admin.
    """

    @wraps(func)
    async def wrapper(request: Request, *args: Any, **kwargs: Any) -> Any:
        user = await get_current_user(request)
        if not user:
            return RedirectResponse(_tapdb_url(request, "/login"), status_code=302)

        if user.get("require_password_change"):
            return RedirectResponse(
                _tapdb_url(request, "/change-password"), status_code=302
            )

        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="Admin access required")

        request.state.user = user
        return await func(request, *args, **kwargs)

    return wrapper


# Permission definitions for role-based access
PERMISSIONS = {
    "user": {
        "can_view_templates": True,
        "can_view_instances": True,
        "can_view_lineages": True,
        "can_view_graph": True,
        "can_create_instance": False,
        "can_create_lineage": False,
        "can_delete_object": False,
        "can_manage_users": False,
        # Backups can be restored over live data; never a non-admin capability.
        "can_manage_backups": False,
    },
    "admin": {
        "can_view_templates": True,
        "can_view_instances": True,
        "can_view_lineages": True,
        "can_view_graph": True,
        "can_create_instance": True,
        "can_create_lineage": True,
        "can_delete_object": True,
        "can_manage_users": True,
        "can_manage_backups": True,
    },
}


def get_user_permissions(user: Optional[dict]) -> dict:
    """Get permissions for a user based on their role."""
    if not user:
        return {}
    role = user.get("role", "user")
    return PERMISSIONS.get(role, PERMISSIONS["user"])
