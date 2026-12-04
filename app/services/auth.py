"""Password hashing and cookie-session helpers."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Request
from itsdangerous import BadSignature, BadTimeSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import config
from ..models import Organization, User

_serializer = URLSafeTimedSerializer(config.SECRET_KEY, salt="queueflow-session")
_PBKDF2_ROUNDS = 200_000
MAX_PASSWORD_LENGTH = 1024


# --- Passwords ------------------------------------------------------------

def hash_password(password: str) -> str:
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Password must be {MAX_PASSWORD_LENGTH} characters or fewer.")
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), salt.encode(), _PBKDF2_ROUNDS
    ).hex()
    return f"pbkdf2_sha256${_PBKDF2_ROUNDS}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    if len(password) > MAX_PASSWORD_LENGTH:
        return False
    try:
        algo, rounds, salt, digest = stored.split("$")
        if algo != "pbkdf2_sha256" or not re.fullmatch(r"[0-9a-f]{64}", digest):
            return False
        rounds_int = int(rounds)
        if rounds_int < 1 or rounds_int > 10_000_000:
            return False
        candidate = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), salt.encode(), rounds_int
        ).hex()
        return hmac.compare_digest(candidate, digest)
    except (ValueError, AttributeError, OverflowError):
        return False


EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def validate_identity(name: str, email: str, phone: str = "") -> str | None:
    """Return a user-safe validation error, or None if the identity is valid."""
    if len(name.strip()) < 2:
        return "Please enter your full name."
    if len(name.strip()) > 120:
        return "Name must be 120 characters or fewer."
    if not EMAIL_RE.match(email.strip().lower()) or len(email.strip()) > 255:
        return "Please enter a valid email address."
    if len(phone.strip()) > 40:
        return "Phone number must be 40 characters or fewer."
    return None


# --- Sessions -------------------------------------------------------------

def _cookie_settings() -> tuple[str, bool]:
    """Pick SameSite/Secure values that survive the current deployment.

    * Hosted behind HTTPS inside an embedded preview iframe: the app is a
      cross-site context, so the browser drops SameSite=Lax cookies. Modern
      session cookies must be `SameSite=None; Secure` there.
    * Plain `http://localhost` development: `Secure` cookies are rejected by
      browsers on plain HTTP, so fall back to `Lax` (same-site navigation).
    """
    if config.SESSION_SAMESITE:
        mode = config.SESSION_SAMESITE.lower()
    else:
        mode = "none" if config.SECURE_COOKIES else "lax"
    secure = config.SECURE_COOKIES or mode == "none"
    return mode, secure


def start_session(response, user: User) -> str:
    """Set the session cookie and return the token (also used for the URL fallback)."""
    token = session_token(user)
    samesite, secure = _cookie_settings()
    response.set_cookie(
        config.SESSION_COOKIE,
        token,
        max_age=config.SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite=samesite,
        secure=secure,
    )
    return token


def end_session(response) -> None:
    samesite, secure = _cookie_settings()
    response.delete_cookie(
        config.SESSION_COOKIE,
        httponly=True,
        samesite=samesite,
        secure=secure,
    )


def session_token(user: User) -> str:
    """Signed bearer token for the user's session (same payload as the cookie)."""
    auth_version = hmac.new(
        config.SECRET_KEY.encode(), user.password_hash.encode(), hashlib.sha256
    ).hexdigest()
    return _serializer.dumps(
        {"uid": user.id, "csrf": secrets.token_urlsafe(32), "authv": auth_version}
    )


def csrf_token(token: str) -> str | None:
    """Return a valid session's CSRF token without requiring a database lookup."""
    try:
        data = _serializer.loads(token, max_age=config.SESSION_MAX_AGE_SECONDS)
    except BadSignature:
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("csrf")
    return value if isinstance(value, str) else None


def safe_local_url(value: str, fallback: str) -> str:
    """Accept only same-origin absolute paths for post-login redirects."""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return fallback
    if (
        not value.startswith("/")
        or value.startswith("//")
        or "\\" in value
        or parsed.scheme
        or parsed.netloc
        or any(ord(char) < 32 for char in value)
    ):
        return fallback
    return value


def session_url(url: str, token: str) -> str:
    """Replace any existing URL session parameter with this signed token."""
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "s"]
    query.append(("s", token))
    return urlunsplit(parts._replace(query=urlencode(query)))


def session_user(request: Request, db: Session) -> User | None:
    """Resolve the signed-in user from the cookie, with a cookie-free fallback.

    Some embedding contexts (sandboxed iframes / preview frames) refuse
    cookies outright. There the browser never sends our cookie back, so we
    also accept the same signed token from `?s=` (query string) or an
    `X-Session-Token` header. Pages rendered this way expose the token to
    app.js, which appends it to links, forms and live streams.
    """
    request.state.session_token = None
    if not hasattr(request.state, "csrf_token"):
        request.state.csrf_token = None
    token = request.cookies.get(config.SESSION_COOKIE)
    via_cookie = bool(token)
    if not token:
        token = request.query_params.get("s") or request.headers.get("x-session-token")
    if not token:
        return None
    try:
        data = _serializer.loads(token, max_age=config.SESSION_MAX_AGE_SECONDS)
    except (BadSignature, BadTimeSignature):
        return None
    if not isinstance(data, dict):
        return None
    user_id = data.get("uid")
    if type(user_id) is not int:
        return None
    user = db.get(User, user_id)
    if user is not None:
        expected_auth_version = hmac.new(
            config.SECRET_KEY.encode(), user.password_hash.encode(), hashlib.sha256
        ).hexdigest()
        auth_version = data.get("authv")
        if not isinstance(auth_version, str) or not hmac.compare_digest(
            auth_version, expected_auth_version
        ):
            return None
        csrf = data.get("csrf")
        if not isinstance(csrf, str):
            return None
        request.state.csrf_token = csrf
        # Expose the token to templates so the cookie-free navigation shim in
        # app.js can keep links/forms/streams logged in. In normal cookie mode
        # this is None (clean URLs); in URL-session mode we always carry it,
        # whether this particular request used the cookie or not.
        if via_cookie and config.FORCE_URL_SESSIONS:
            request.state.session_token = token
        else:
            request.state.session_token = None if via_cookie else token
    return user


def user_organization(user: User | None, db: Session) -> Organization | None:
    if not user or user.role != "org_admin" or not user.organization_id:
        return None
    return db.get(Organization, user.organization_id)


def home_for(user: User | None) -> str:
    if not user:
        return "/login"
    return {
        "customer": "/customer",
        "org_admin": "/org",
        "platform_admin": "/admin",
    }.get(user.role, "/")


def is_staff(user: User | None) -> bool:
    return bool(user and user.role in ("org_admin", "platform_admin"))
