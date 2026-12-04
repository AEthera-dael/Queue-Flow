"""Administrator page: read-only monitoring across the whole platform."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from .redirects import redirect
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Notification, Organization, Ticket, User, utcnow
from ..services import queue_service
from ..services.scheduler import scheduler
from ..templating import templates
from .auth import require_role

router = APIRouter()


def _platform_stats(db: Session) -> dict:
    today = utcnow().date()
    day_start = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    issued_today = db.scalar(
        select(func.count(Ticket.id)).where(Ticket.joined_at >= day_start)
    )
    return {
        "organizations": db.scalar(select(func.count(Organization.id))),
        "organizations_open": db.scalar(
            select(func.count(Organization.id)).where(Organization.queue_open.is_(True))
        ),
        "customers": db.scalar(
            select(func.count(User.id)).where(User.role == "customer")
        ),
        "staff": db.scalar(
            select(func.count(User.id)).where(User.role.in_(("org_admin", "platform_admin")))
        ),
        "waiting_now": db.scalar(
            select(func.count(Ticket.id)).where(Ticket.status == "waiting")
        ),
        "serving_now": db.scalar(
            select(func.count(Ticket.id)).where(Ticket.status == "called")
        ),
        "issued_today": issued_today or 0,
        "served_today": db.scalar(
            select(func.count(Ticket.id)).where(
                Ticket.status == "served", Ticket.completed_at >= day_start
            )
        ),
        "no_shows_today": db.scalar(
            select(func.count(Ticket.id)).where(
                Ticket.status == "no_show", Ticket.completed_at >= day_start
            )
        ),
        "notifications_today": db.scalar(
            select(func.count(Notification.id)).where(Notification.sent_at >= day_start)
        ),
        "five_minute_today": db.scalar(
            select(func.count(Notification.id)).where(
                Notification.sent_at >= day_start, Notification.kind == "five_minute"
            )
        ),
        "called_today": db.scalar(
            select(func.count(Notification.id)).where(
                Notification.sent_at >= day_start, Notification.kind == "called"
            )
        ),
        "scheduler_interval": scheduler.interval,
        "scheduler_last_run": scheduler.last_run_iso,
    }


@router.get("/admin")
def admin_dashboard(request: Request, db: Session = Depends(get_db)):
    require_role(request, db, "platform_admin")
    orgs = queue_service.list_organizations(db)
    rows = []
    for org in orgs:
        snap = queue_service.snapshot_org(db, org)
        notified_in_queue = sum(1 for t in snap["waiting"] if t["notified"])
        rows.append(
            {
                "org": org,
                "waiting": snap["stats"]["waiting"],
                "serving": snap["stats"]["serving"],
                "served_today": snap["stats"]["served_today"],
                "no_shows_today": snap["stats"]["no_shows_today"],
                "notifications_today": snap["stats"]["notifications_today"],
                "alerted_in_queue": notified_in_queue,
                "next_eta_seconds": snap["waiting"][0]["wait_seconds"] if snap["waiting"] else 0,
            }
        )
    recent_notifications = list(
        db.scalars(
            select(Notification)
            .order_by(Notification.sent_at.desc())
            .limit(25)
        )
    )
    recent_tickets = list(
        db.scalars(select(Ticket).order_by(Ticket.id.desc()).limit(25))
    )
    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "user": require_role(request, db, "platform_admin"),
            "stats": _platform_stats(db),
            "rows": rows,
            "recent_notifications": recent_notifications,
            "recent_tickets": recent_tickets,
        },
    )


@router.get("/api/admin/stats")
def api_admin_stats(request: Request, db: Session = Depends(get_db)):
    require_role(request, db, "platform_admin")
    stats = _platform_stats(db)
    rows = []
    for org in queue_service.list_organizations(db):
        snap = queue_service.snapshot_org(db, org)
        rows.append(
            {
                "id": org.id,
                "name": org.name,
                "branch": org.branch,
                "queue_open": org.queue_open,
                "waiting": snap["stats"]["waiting"],
                "serving": snap["stats"]["serving"],
                "served_today": snap["stats"]["served_today"],
                "notifications_today": snap["stats"]["notifications_today"],
                "next_eta_seconds": snap["waiting"][0]["wait_seconds"] if snap["waiting"] else 0,
            }
        )
    return {"stats": stats, "organizations": rows}


@router.post("/admin/run-sweep")
def run_sweep_now(request: Request, db: Session = Depends(get_db)):
    """Manual trigger for the notification sweep (useful for demos/testing)."""
    require_role(request, db, "platform_admin")
    scheduler.tick()
    return redirect(request, "/admin")
