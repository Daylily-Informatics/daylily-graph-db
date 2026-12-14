"""Native login for the standalone GUI. Host authentication stays with the host."""

from __future__ import annotations

import secrets
from time import time
from typing import Any
from urllib.parse import unquote
from uuid import uuid4

from daylily_auth_cognito.admin.passwords import Challenge, PasswordFlow
from daylily_auth_cognito.browser import AcceptedIdentity, Cognito, Login, Transaction
from daylily_auth_cognito.errors import AccessDenied, InvalidCredentials, Unavailable
from daylily_auth_cognito.runtime import VerifiedLogin
from daylily_auth_cognito.sessions import Subject
from daylily_auth_cognito.web import Browser
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from jinja2 import Environment

from admin import auth as native_auth
from admin.auth import (
    change_cognito_password,
    confirm_cognito_user_account,
    create_cognito_user_account,
    get_current_user,
    get_or_create_user_from_email,
    get_user_by_username,
    update_last_login,
    verified_email,
)
from admin.cognito import (
    get_cognito_admin_client,
    get_cognito_token_verifier,
    resolve_tapdb_pool_config,
)
from admin.login_attempts import Attempts, PasswordChallenge
from daylily_tapdb.cli.db_config import get_db_config
from daylily_tapdb.security_context import Attribution

_CHALLENGE_COOKIE = "__Host-tapdb-password-v4"
_ATTEMPT_SECONDS = 300


def _gui_url(request: Request, path: str) -> str:
    base = str(request.scope.get("root_path") or "").rstrip("/")
    return base + "/" + path.lstrip("/")


def _safe_next_path(request: Request, value: str) -> str:
    raw = value.strip()
    decoded = unquote(raw)
    if (
        not raw.startswith("/")
        or decoded.startswith("//")
        or "\\" in decoded
        or any(ord(c) < 32 or ord(c) == 127 for c in decoded)
    ):
        return _gui_url(request, "/")
    base = str(request.scope.get("root_path") or "").rstrip("/")
    if base and raw != base and not raw.startswith(f"{base}/"):
        return _gui_url(request, raw)
    return raw


async def _form(request: Request) -> dict[str, str]:
    form = await request.form()
    return {str(key): str(value) for key, value in form.items()}


def _browser(request: Request) -> Browser:
    try:
        return native_auth.native_browser(request)
    except Unavailable:
        raise HTTPException(
            503,
            "Set admin.session.secret to a dedicated key of at least 32 random bytes",
        ) from None


def _resolve(evidence: VerifiedLogin, *, expected_email: str | None = None) -> Subject:
    """Map only the verified address to an active local actor, never a claim role."""
    email = verified_email(evidence, expected=expected_email)
    identity = evidence.identity
    # An inactive alias must block enrollment under its email address.
    user = get_user_by_username(email, include_inactive=True)
    if user is None:
        name = identity.claims.get("name")
        user = get_or_create_user_from_email(
            email,
            display_name=name.strip() if isinstance(name, str) else None,
            role="user",
            attribution=Attribution(
                "human",
                identity.issuer,
                identity.subject,
                get_db_config()["client_id"],
                str(uuid4()),
                str(uuid4()),
            ),
        )
    if (
        user.get("is_active") is not True
        or str(user.get("email") or "").strip().lower() != email
        or type(user.get("uid")) is not int
        or user["uid"] <= 0
    ):
        raise AccessDenied("No active TapDB actor")
    return Subject(native_auth.native_session_target(), str(user["uid"]))


def _password_flow(email: str) -> PasswordFlow:
    return PasswordFlow(
        admin=get_cognito_admin_client(),
        resolve=lambda evidence: _resolve(evidence, expected_email=email),
    )


def _oauth(transactions: Attempts[Transaction]) -> Login:
    pool = resolve_tapdb_pool_config()
    return Login(
        name=native_auth.native_session_target(),
        provider=Cognito(
            verifier=get_cognito_token_verifier(),
            domain=pool.domain,
            client_secret=pool.app_client_secret or None,
            identity_provider="Google",
        ),
        callback_url=pool.callback_url,
        transactions=transactions,
        lifetime=_ATTEMPT_SECONDS,
        scopes=("openid", "email", "profile"),
        resolve=_resolve,
    )


def create_tapdb_gui_auth_router(*, templates: Environment) -> APIRouter:
    """Build a standalone native router and its one-use, per-app login stores."""
    router = APIRouter()
    transactions = Attempts[Transaction]()
    challenges = Attempts[PasswordChallenge]()

    def render(request: Request, template: str, **context: Any) -> HTMLResponse:
        return HTMLResponse(
            templates.get_template(template).render(request=request, **context),
            headers={"Cache-Control": "no-store"},
        )

    def clear_challenge(request: Request, response: RedirectResponse) -> None:
        key = request.cookies.get(_CHALLENGE_COOKIE)
        if key:
            challenges.take(key)
            response.delete_cookie(_CHALLENGE_COOKIE, secure=True, httponly=True)

    def authenticated(request: Request, response: RedirectResponse) -> RedirectResponse:
        # Both password and hosted login authorize the current local actor.
        user = request.state.tapdb_native_user
        update_last_login(user["uid"])
        clear_challenge(request, response)
        if user.get("require_password_change"):
            response.headers["location"] = _gui_url(request, "/change-password")
        return response

    def establish(request: Request, browser: Browser, result: AcceptedIdentity):
        response = RedirectResponse(_gui_url(request, "/"), status_code=302)
        browser.establish_login(request, response, result)
        return authenticated(request, response)

    def begin_challenge(
        request: Request, browser: Browser, result: Challenge, email: str
    ) -> RedirectResponse:
        if result.name != "NEW_PASSWORD_REQUIRED" or not result.session.strip():
            raise InvalidCredentials("Unsupported or incomplete challenge")
        response = RedirectResponse(
            _gui_url(request, "/change-password"), status_code=302
        )
        browser.logout(request, response)
        clear_challenge(request, response)
        key = secrets.token_urlsafe(32)
        challenges.put(
            key,
            PasswordChallenge(
                native_auth.native_session_target(),
                email,
                result.parameters.get("USER_ID_FOR_SRP", email),
                result.session,
                int(time()) + _ATTEMPT_SECONDS,
            ),
        )
        response.set_cookie(
            _CHALLENGE_COOKIE,
            key,
            max_age=_ATTEMPT_SECONDS,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return response

    @router.get("/auth/login")
    async def oauth_login(request: Request, next: str = Query("")):
        if await get_current_user(request):
            return RedirectResponse(_gui_url(request, "/"), status_code=302)
        browser = _browser(request)
        try:
            return browser.start(
                _oauth(transactions), return_path=_safe_next_path(request, next)
            )
        except Exception:
            return render(request, "login.html", error="OAuth login is unavailable")

    @router.get("/auth/callback")
    def oauth_callback(request: Request):
        browser = _browser(request)
        try:
            if "error" in request.query_params:
                raise InvalidCredentials("Provider denied sign-in")
            response = browser.finish(request, _oauth(transactions))
            return authenticated(request, response)
        except Exception:
            return render(
                request, "login.html", error="OAuth login failed. Sign in again."
            )

    @router.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request):
        user = await get_current_user(request)
        if user:
            path = "/change-password" if user.get("require_password_change") else "/"
            return RedirectResponse(_gui_url(request, path), status_code=302)
        return render(request, "login.html")

    @router.post("/login", response_class=HTMLResponse)
    def login_submit(request: Request, form: dict = Depends(_form)):
        browser = _browser(request)
        try:
            identity = form.get("username", "").strip()
            password = form.get("password", "")
            if not identity or not password:
                raise InvalidCredentials("Missing credentials")
            user = get_user_by_username(identity)
            email = str((user.get("email") if user else identity) or "").strip().lower()
            if not email:
                raise InvalidCredentials("Missing email")
            result = _password_flow(email).authenticate(email=email, password=password)
            if isinstance(result, Challenge):
                return begin_challenge(request, browser, result, email)
            return establish(request, browser, result)
        except Exception:
            return render(request, "login.html", error="Invalid username or password")

    @router.get("/signup", response_class=HTMLResponse)
    async def signup_page(request: Request):
        if await get_current_user(request):
            return RedirectResponse(_gui_url(request, "/"), status_code=302)
        return render(request, "signup.html")

    @router.post("/signup", response_class=HTMLResponse)
    def signup_submit(request: Request, form: dict = Depends(_form)):
        email = form.get("email", "").strip().lower()
        password = form.get("password", "")
        if not email or "@" not in email:
            return render(request, "signup.html", error="Valid email is required")
        if "confirmation_code" in form:
            try:
                confirm_cognito_user_account(email, form["confirmation_code"].strip())
            except Exception:
                return render(
                    request,
                    "signup.html",
                    confirmation_email=email,
                    error="Account confirmation failed",
                )
            return RedirectResponse(_gui_url(request, "/login"), status_code=302)
        if len(password) < 8:
            return render(
                request, "signup.html", error="Password must be at least 8 characters"
            )
        if password != form.get("confirm_password"):
            return render(request, "signup.html", error="Passwords do not match")
        try:
            confirmed = create_cognito_user_account(
                email,
                password,
                display_name=form.get("display_name", "").strip() or None,
            )
        except Exception:
            return render(request, "signup.html", error="Account creation failed")
        if not confirmed:
            return render(request, "signup.html", confirmation_email=email)
        return RedirectResponse(_gui_url(request, "/login"), status_code=302)

    @router.get("/logout")
    def logout(request: Request):
        response = RedirectResponse(_gui_url(request, "/login"), status_code=302)
        _browser(request).logout(request, response)
        clear_challenge(request, response)
        return response

    async def password_context(request: Request):
        key = request.cookies.get(_CHALLENGE_COOKIE)
        if key:
            pending = challenges.peek(key)
            if pending is None or pending.target != native_auth.native_session_target():
                challenges.take(key)
                return None, None
            return {"username": pending.email, "require_password_change": True}, key
        return await get_current_user(request), None

    def password_form(request, user, key, *, error=None, success=None):
        return render(
            request,
            "change_password.html",
            user=user,
            required=bool(user.get("require_password_change")),
            challenge_required=key is not None,
            error=error,
            success=success,
        )

    @router.get("/change-password", response_class=HTMLResponse)
    def change_password_page(request: Request, context=Depends(password_context)):
        user, key = context
        if not user:
            return RedirectResponse(_gui_url(request, "/login"), status_code=302)
        return password_form(request, user, key)

    @router.post("/change-password", response_class=HTMLResponse)
    def change_password_submit(
        request: Request, context=Depends(password_context), form: dict = Depends(_form)
    ):
        user, key = context
        if not user:
            return RedirectResponse(_gui_url(request, "/login"), status_code=302)
        new = form.get("new_password", "")
        current = form.get("current_password", "")
        if len(new) < 8:
            return password_form(
                request, user, key, error="New password must be at least 8 characters"
            )
        if new != form.get("confirm_password"):
            return password_form(request, user, key, error="New passwords do not match")
        if key is not None:
            browser = _browser(request)
            pending = challenges.take(key)
            try:
                if (
                    pending is None
                    or pending.target != native_auth.native_session_target()
                ):
                    raise InvalidCredentials("Challenge no longer valid")
                result = _password_flow(
                    pending.email
                ).respond_to_new_password_challenge(
                    username=pending.username, new_password=new, session=pending.session
                )
                if not isinstance(result, AcceptedIdentity):
                    raise InvalidCredentials("Challenge was not completed")
                return establish(request, browser, result)
            except Exception:
                return render(
                    request,
                    "login.html",
                    error="Password update failed. Sign in again.",
                )
        if not current:
            return password_form(
                request, user, key, error="Current password is required"
            )
        try:
            change_cognito_password(user, current, new)
        except Exception:
            return password_form(request, user, key, error="Password update failed")
        return password_form(
            request, user, key, success="Password changed successfully"
        )

    return router


__all__ = ["create_tapdb_gui_auth_router"]
