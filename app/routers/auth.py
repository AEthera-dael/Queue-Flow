"""Sign-in / sign-up / sign-out and the shared role guards."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..database import get_db
from ..main_errors import LoginRequiredError
from ..models import User
from ..services import auth as auth_service
from ..templating import templates
from .redirects import redirect

router = APIRouter()


# --- Guards (reused by every role router) ---------------------------------

def current_user(request: Request, db: Session = Depends(get_db)) -> User | None:
    return auth_service.session_user(request, db)


def require_role(request: Request, db: Session, role: str) -> User:
    """Return the signed-in user if they hold `role`, else redirect via LoginRequiredError.

    If the visitor has just signed in (a form POST was sent) but the session
    cookie did not come back, that is a blocked-cookie problem, not a wrong
    password — show an explanation instead of silently looping to /login.
    """
    user = auth_service.session_user(request, db)
    if not user or user.role != role:
        if request.method == "POST" and config.SERVING_INSECURE and not config.FORCE_URL_SESSIONS:
            raise LoginRequiredError("/session-help")
        raise LoginRequiredError(auth_service.home_for(user))
    return user


# --- Pages ----------------------------------------------------------------

@router.get("/login")
def login_page(request: Request, db: Session = Depends(get_db), next: str = ""):
    user = auth_service.session_user(request, db)
    if user:
        return redirect(request, auth_service.home_for(user))
    return templates.TemplateResponse(
        request, "login.html", {"error": None, "next": next, "mode": "login"}
    )


@router.get("/register")
def register_page(request: Request, db: Session = Depends(get_db)):
    user = auth_service.session_user(request, db)
    if user:
        return redirect(request, auth_service.home_for(user))
    return templates.TemplateResponse(
        request, "register.html", {"error": None, "mode": "register"}
    )


def _landing_url(user: User, requested_next: str, token: str) -> str:
    """Where to send the user after a successful sign-in.

    Normally a plain page URL — the session cookie carries the identity.
    If the deployment likely blocks cookies (SECURE_COOKIES off suggests a
    local HTTP test, but the browser could also refuse cookies inside an
    embedded frame), we cannot know synchronously. So we always return the
    plain URL *and* let the page's own safety net (session-help) catch the
    rare case where the cookie was refused. The URL-token path is opt-in via
    `?s=` on requests, which the client shim propagates once entered.
    """
    target = auth_service.safe_local_url(requested_next, auth_service.home_for(user))
    if token_needed(requested_next):
        return auth_service.session_url(target, token)
    return target


def token_needed(requested_next: str) -> bool:
    """True when the operator explicitly forces URL-token sessions."""
    return config.FORCE_URL_SESSIONS


@router.post("/login")
def login_submit(
    request: Request,
    db: Session = Depends(get_db),
    email: str = Form(...),
    password: str = Form(...),
    next: str = Form(""),
    s: str = Form(""),
):
    email_clean = email.strip().lower()
    user = db.scalar(select(User).where(User.email == email_clean))
    if not user or not auth_service.verify_password(password, user.password_hash):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "error": "Incorrect email or password. Emails are not case-sensitive.",
                "email": email.strip(),
                "next": next,
                "mode": "login",
            },
            status_code=400,
        )
    response = redirect(request, auth_service.home_for(user))
    token = auth_service.start_session(response, user)
    target = auth_service.safe_local_url(next, auth_service.home_for(user))
    if config.FORCE_URL_SESSIONS:
        target = auth_service.session_url(target, token)
    response.headers["location"] = target
    return response


@router.post("/register")
def register_submit(
    request: Request,
    db: Session = Depends(get_db),
    name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(""),
    password: str = Form(...),
    s: str = Form(""),
):
    email_clean = email.strip().lower()
    validation_error = auth_service.validate_identity(name, email_clean, phone)
    if validation_error:
        return templates.TemplateResponse(
            request,
            "register.html",
            {"error": validation_error, "form": {"name": name.strip(), "email": email_clean, "phone": phone.strip()}, "mode": "register"},
            status_code=400,
        )
    if db.scalar(select(User).where(User.email == email_clean)):
        return templates.TemplateResponse(
            request,
            "register.html",
            {
                "error": f"An account for {email_clean} already exists. "
                         "Try signing in instead — or use a different email.",
                "form": {"name": name.strip(), "email": email_clean, "phone": phone.strip()},
                "mode": "register",
            },
            status_code=400,
        )
    if len(password) < 6:
        return templates.TemplateResponse(
            request,
            "register.html",
            {
                "error": "Password must be at least 6 characters.",
                "form": {"name": name.strip(), "email": email_clean, "phone": phone.strip()},
                "mode": "register",
            },
            status_code=400,
        )
    if len(password) > auth_service.MAX_PASSWORD_LENGTH:
        return templates.TemplateResponse(
            request,
            "register.html",
            {
                "error": f"Password must be {auth_service.MAX_PASSWORD_LENGTH} characters or fewer.",
                "form": {"name": name.strip(), "email": email_clean, "phone": phone.strip()},
                "mode": "register",
            },
            status_code=400,
        )
    user = User(
        name=name.strip(),
        email=email_clean,
        phone=phone.strip() or None,
        password_hash=auth_service.hash_password(password),
        role="customer",
    )
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return templates.TemplateResponse(
            request,
            "register.html",
            {
                "error": f"An account for {email_clean} already exists. "
                         "Try signing in instead — or use a different email.",
                "form": {"name": name.strip(), "email": email_clean, "phone": phone.strip()},
                "mode": "register",
            },
            status_code=400,
        )
    target = "/customer"
    response = redirect(request, target)
    token = auth_service.start_session(response, user)
    if config.FORCE_URL_SESSIONS:
        response.headers["location"] = auth_service.session_url(target, token)
    return response


@router.get("/session-help")
def session_help(request: Request, db: Session = Depends(get_db)):
    """Shown when a sign-in POST succeeded but the browser withheld the session cookie."""
    user = auth_service.session_user(request, db)
    if user:
        return redirect(request, auth_service.home_for(user))
    return templates.TemplateResponse(
        request,
        "session_help.html",
        {"error": None, "mode": "help"},
    )


@router.post("/logout")
def logout(request: Request):
    # Send the user straight to the sign-in form, not the public landing page.
    # Deliberately no token on this redirect: logging out must drop the session.
    from fastapi.responses import RedirectResponse

    response = RedirectResponse("/login", status_code=303)
    auth_service.end_session(response)
    return response
