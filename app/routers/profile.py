"""Profile & account settings for every signed-in user.

Deliberately role-agnostic: a customer edits their contact details (which the
five-minute alerts go to), org staff theirs. Organizations' operational
settings (service time, counters) stay on the Queue desk page, where they
belong — this page is about *people*.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..database import get_db
from ..models import Notification, Ticket, User, utcnow
from ..services import auth as auth_service
from ..templating import templates
from .redirects import redirect

router = APIRouter()

ROLE_LABEL = {
    "customer": "Customer",
    "org_admin": "Organization staff",
    "platform_admin": "Administrator",
}


def _current(request: Request, db: Session) -> User:
    user = auth_service.session_user(request, db)
    if not user:
        from ..main_errors import LoginRequiredError

        raise LoginRequiredError("/login")
    return user


def _profile_context(db: Session, user: User, **extra) -> dict:
    """Everything the profile page shows, including role-specific activity."""
    tickets = (
        db.scalars(
            select(Ticket)
            .where(Ticket.customer_id == user.id)
            .order_by(Ticket.id.desc())
            .limit(50)
        ).all()
        if user.role == "customer"
        else []
    )
    notifications_sent = db.scalar(
        select(Notification.id).where(Notification.customer_id == user.id).limit(1)
    )
    notifications_count = (
        len(
            db.scalars(
                select(Notification.id).where(Notification.customer_id == user.id)
            ).all()
        )
        if user.role == "customer"
        else 0
    )
    return {
        "user": user,
        "role_label": ROLE_LABEL.get(user.role, user.role),
        "organization": user.organization,
        "tickets_total": len(tickets),
        "tickets_served": sum(1 for t in tickets if t.status == "served"),
        "alerts_received": notifications_count,
        "recent_tickets": tickets[:8],
        **extra,
    }


@router.get("/profile")
def profile_page(request: Request, db: Session = Depends(get_db)):
    user = _current(request, db)
    return templates.TemplateResponse(
        request, "profile.html", _profile_context(db, user, saved=None, error=None)
    )


@router.post("/profile")
def update_profile(
    request: Request,
    db: Session = Depends(get_db),
    name: str = Form(...),
    email: str = Form(...),
    phone: str = Form(""),
):
    user = _current(request, db)
    name_clean = name.strip()
    email_clean = email.strip().lower()
    phone_clean = phone.strip() or None

    validation_error = auth_service.validate_identity(name_clean, email_clean, phone_clean or "")
    if validation_error:
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(db, user, error=validation_error, saved=None),
            status_code=400,
        )

    if len(name_clean) < 2:
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(
                db, user, error="Please enter your full name.", saved=None
            ),
            status_code=400,
        )

    # The email is the sign-in identity: it must stay unique.
    clash = db.scalar(
        select(User).where(User.email == email_clean, User.id != user.id)
    )
    if clash:
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(
                db,
                user,
                error=f"{email_clean} is already used by another account. "
                      "Pick a different email address.",
                saved=None,
            ),
            status_code=400,
        )

    user.name = name_clean
    user.email = email_clean
    user.phone = phone_clean
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(
                db,
                user,
                error=f"{email_clean} is already used by another account. "
                      "Pick a different email address.",
                saved=None,
            ),
            status_code=400,
        )
    return redirect(request, "/profile?saved=details")


@router.post("/profile/password")
def change_password(
    request: Request,
    db: Session = Depends(get_db),
    current_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = _current(request, db)

    if not auth_service.verify_password(current_password, user.password_hash):
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(
                db, user, error="Your current password is incorrect.", saved=None
            ),
            status_code=400,
        )
    if len(new_password) < 6:
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(
                db,
                user,
                error="The new password must be at least 6 characters.",
                saved=None,
            ),
            status_code=400,
        )
    if len(new_password) > auth_service.MAX_PASSWORD_LENGTH:
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(
                db,
                user,
                error=f"The new password must be {auth_service.MAX_PASSWORD_LENGTH} characters or fewer.",
                saved=None,
            ),
            status_code=400,
        )
    if new_password != confirm_password:
        return templates.TemplateResponse(
            request,
            "profile.html",
            _profile_context(
                db, user, error="The new passwords do not match.", saved=None
            ),
            status_code=400,
        )

    user.password_hash = auth_service.hash_password(new_password)
    db.commit()
    response = redirect(request, "/profile?saved=password")
    token = auth_service.start_session(response, user)
    if config.FORCE_URL_SESSIONS:
        response.headers["location"] = auth_service.session_url(
            "/profile?saved=password", token
        )
    return response
