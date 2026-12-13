"""
TAPDB Admin Authentication.

Session-based authentication with role-based access control.
"""

import json
from base64 import b64decode
from functools import wraps
from typing import Any, Callable, Optional

import itsdangerous
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from itsdangerous import BadSignature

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
SESSION_COOKIE_NAME = "tapdb_session"
SESSION_MAX_AGE = 86400  # 24 hours


def native_session_target() -> str:
    """Opaque audience for a signed native session, excluding credentials."""
    from daylily_tapdb.cli.db_config import get_db_config

    cfg = get_db_config()
    return target_identity(cfg)


def _discard_native_session(request: Request) -> None:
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


def native_session_matches(request: Request) -> bool:
    """A local user UID or pending challenge has meaning only on its issuer."""
    target = request.session.get("tapdb_target")
    if target and target == native_session_target():
        return True
    _discard_native_session(request)
    return False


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


def get_user_by_username(username: str) -> Optional[dict]:
    """Fetch user from database by username or email."""
    with get_db() as conn:
        # Best-effort attribution for audit triggers.
        conn.app_username = username
        with conn.session_scope() as session:
            user = get_by_login_or_email(session, username, include_inactive=False)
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


def authenticate_with_cognito(username_or_email: str, password: str) -> dict:
    """Authenticate against Cognito using daylily-auth-cognito."""
    from daylily_auth_cognito.admin.passwords import authenticate

    return authenticate(
        get_cognito_admin_client(), email=username_or_email, password=password
    )


def create_cognito_user_account(
    email: str,
    password: str,
    *,
    display_name: Optional[str] = None,
) -> None:
    """Create a Cognito user with a permanent password."""
    normalized = (email or "").strip().lower()
    if not normalized:
        raise ValueError("Email is required")

    from daylily_auth_cognito.admin.passwords import set_user_password
    from daylily_auth_cognito.admin.users import create_user

    auth = get_cognito_admin_client()
    attrs = []
    if display_name:
        attrs.append({"Name": "name", "Value": display_name.strip()})

    try:
        create_user(
            auth,
            email=normalized,
            temporary_password=password,
            email_verified=True,
            suppress_message=True,
            extra_attributes=attrs,
        )
        set_user_password(auth, email=normalized, password=password, permanent=True)
    except auth.cognito.exceptions.UsernameExistsException:
        raise ValueError("Account already exists")
    except auth.cognito.exceptions.InvalidPasswordException:
        raise ValueError("Password does not meet Cognito policy requirements")
    except Exception as e:
        raise RuntimeError(f"Failed to create Cognito account: {e}") from e


def respond_to_new_password_challenge(
    username_or_email: str, new_password: str, challenge_session: str
) -> dict:
    """Complete Cognito NEW_PASSWORD_REQUIRED challenge."""
    from daylily_auth_cognito.admin.passwords import (
        respond_to_new_password_challenge as respond,
    )

    return respond(
        get_cognito_admin_client(),
        email=username_or_email,
        new_password=new_password,
        session=challenge_session,
    )


def change_cognito_password(
    access_token: str, current_password: str, new_password: str
) -> None:
    """Change password for an authenticated Cognito user."""
    from daylily_auth_cognito.admin.passwords import change_password

    change_password(
        get_cognito_admin_client(),
        access_token=access_token,
        old_password=current_password,
        new_password=new_password,
    )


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

    user_uid = request.session.get("user_uid")
    if not user_uid or not native_session_matches(request):
        return None
    user = get_user_by_uid(user_uid)
    if not user:
        return None

    # Challenge state is tracked in session for Cognito login flows.
    if request.session.get("cognito_challenge") == "NEW_PASSWORD_REQUIRED":
        user["require_password_change"] = True
    return user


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
