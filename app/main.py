"""QueueFlow — multi-tenant queue management for banks and service organizations.

Run with:  uvicorn app.main:app --reload
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .database import init_db
from .main_errors import LoginRequiredError
from .routers import admin, auth, customer, organization, profile, public
from .services.realtime import hub
from .services.scheduler import scheduler
from .services import auth as auth_service

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    hub.bind_loop(asyncio.get_running_loop())
    scheduler.start()
    try:
        yield
    finally:
        scheduler.stop()


app = FastAPI(title=config.APP_NAME, lifespan=lifespan)

app.mount(
    "/static",
    StaticFiles(directory=str(config.BASE_DIR / "static")),
    name="static",
)

app.include_router(auth.router)
app.include_router(public.router)
app.include_router(customer.router)
app.include_router(organization.router)
app.include_router(profile.router)
app.include_router(admin.router)


@app.middleware("http")
async def protect_authenticated_posts(request: Request, call_next):
    """Reject cross-site form posts for authenticated and anonymous sessions."""
    anonymous_csrf = request.cookies.get(config.CSRF_COOKIE)
    if not anonymous_csrf:
        anonymous_csrf = secrets.token_urlsafe(32)
    request.state.csrf_token = anonymous_csrf

    if request.method == "POST":
        token = (
            request.cookies.get(config.SESSION_COOKIE)
            or request.query_params.get("s")
            or request.headers.get("x-session-token")
        )
        expected = auth_service.csrf_token(token) if token else None
        auth_form_post = request.url.path in ("/login", "/register")
        if auth_form_post and expected is None:
            expected = request.cookies.get(config.CSRF_COOKIE)
            if expected is None:
                origin = request.headers.get("origin") or request.headers.get("referer")
                try:
                    origin_host = (
                        urlsplit(origin).netloc.lower()
                        if origin and origin != "null"
                        else ""
                    )
                except ValueError:
                    origin_host = ""
                request_host = request.headers.get("host", "").lower()
                opaque_preview_origin = (
                    origin == "null"
                    and config.FORCE_URL_SESSIONS
                    and config.ALLOW_OPAQUE_ORIGIN_AUTH
                )
                if origin_host != request_host and not opaque_preview_origin:
                    return JSONResponse(
                        {"detail": "CSRF token missing or invalid."}, status_code=403
                    )
        if expected is not None:
            body = await request.body()
            form = await request.form()
            supplied = form.get("csrf_token") or request.headers.get("x-csrf-token")
            if (
                not expected
                or not isinstance(supplied, str)
                or not hmac.compare_digest(expected, supplied)
            ):
                return JSONResponse({"detail": "CSRF token missing or invalid."}, status_code=403)
            async def replay_body():
                return {"type": "http.request", "body": body, "more_body": False}

            request._receive = replay_body

    response = await call_next(request)
    if not request.cookies.get(config.CSRF_COOKIE):
        response.set_cookie(
            config.CSRF_COOKIE,
            anonymous_csrf,
            max_age=config.SESSION_MAX_AGE_SECONDS,
            httponly=True,
            samesite=config.SESSION_SAMESITE.lower(),
            secure=config.SECURE_COOKIES,
        )
    return response


@app.middleware("http")
async def no_stale_html(request: Request, call_next):
    """Never let a browser run cached HTML against newer CSS/JS."""
    response = await call_next(request)
    if not request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store, must-revalidate")
    return response


@app.exception_handler(LoginRequiredError)
async def login_required_handler(request: Request, exc: LoginRequiredError):
    """Redirect to the right home page, keeping a URL-carried session alive."""
    target = exc.target
    token = getattr(request.state, "session_token", None)
    if token and "s=" not in target:
        target = f"{target}{'&' if '?' in target else '?'}s={token}"
    return RedirectResponse(target, status_code=303)


@app.get("/health")
def health():
    return {"ok": True, "app": config.APP_NAME}
