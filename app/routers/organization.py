"""Organization page: staff issue tickets, call the next customer, advance the line.

Access control: an org_admin can only ever act on their own organization —
the org id is taken from the signed-in user, never from the URL/body.
"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from .redirects import redirect
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import SessionLocal, get_db
from ..models import Notification, Organization, Ticket, User
from ..services import auth as auth_service
from ..services import queue_service
from ..services.realtime import hub
from ..templating import json_for_script, templates
from .auth import require_role
from .sse import SSE_HEADERS

router = APIRouter()


def _org_for(request: Request, db: Session) -> tuple[User, Organization]:
    user = require_role(request, db, "org_admin")
    org = db.get(Organization, user.organization_id) if user.organization_id else None
    if org is None:
        from ..main_errors import LoginRequiredError

        raise LoginRequiredError("/login")
    return user, org


@router.get("/org")
def org_dashboard(request: Request, db: Session = Depends(get_db)):
    user, org = _org_for(request, db)
    snapshot = queue_service.snapshot_org(db, org)
    recent_notifications = list(
        db.scalars(
            select(Notification)
            .where(Notification.organization_id == org.id)
            .order_by(Notification.sent_at.desc())
            .limit(12)
        )
    )
    recent_tickets = list(
        db.scalars(
            select(Ticket)
            .where(Ticket.organization_id == org.id, Ticket.status.notin_(("waiting", "called")))
            .order_by(Ticket.id.desc())
            .limit(12)
        )
    )
    return templates.TemplateResponse(
        request,
        "org.html",
        {
            "user": user,
            "org": org,
            "initial": json_for_script(snapshot),
            "recent_notifications": recent_notifications,
            "recent_tickets": recent_tickets,
            "label_for": lambda t: queue_service.label_for(t, org),
        },
    )


@router.post("/org/call-next")
def call_next(request: Request, db: Session = Depends(get_db)):
    _user, org = _org_for(request, db)
    try:
        queue_service.call_next(db, org)
    except queue_service.QueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return redirect(request, "/org")


@router.post("/org/advance")
def advance_line(request: Request, db: Session = Depends(get_db)):
    _user, org = _org_for(request, db)
    try:
        queue_service.advance_line(db, org)
    except queue_service.QueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return redirect(request, "/org")


@router.post("/org/tickets/{ticket_id}/serve")
def serve_ticket(ticket_id: int, request: Request, db: Session = Depends(get_db)):
    _user, org = _org_for(request, db)
    try:
        queue_service.complete_called(db, org, ticket_id)
    except queue_service.QueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return redirect(request, "/org")


@router.post("/org/tickets/{ticket_id}/no-show")
def no_show_ticket(ticket_id: int, request: Request, db: Session = Depends(get_db)):
    _user, org = _org_for(request, db)
    try:
        queue_service.mark_no_show(db, org, ticket_id)
    except queue_service.QueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return redirect(request, "/org")


@router.post("/org/walk-in")
def issue_walkin(
    request: Request,
    db: Session = Depends(get_db),
    name: str = Form(""),
):
    _user, org = _org_for(request, db)
    try:
        queue_service.issue_walkin_ticket(db, org, name)
    except queue_service.QueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return redirect(request, "/org")


@router.post("/org/settings")
def update_settings(
    request: Request,
    db: Session = Depends(get_db),
    avg_service_minutes: int = Form(...),
    counters_open: int = Form(...),
    queue_open: str = Form("off"),
):
    _user, org = _org_for(request, db)
    org.avg_service_minutes = max(1, min(avg_service_minutes, 60))
    org.counters_open = max(1, min(counters_open, 20))
    org.queue_open = queue_open == "on"
    db.commit()
    queue_service.sweep_notifications(db, org)  # settings change alters ETAs
    queue_service.publish_org(db, org)
    return redirect(request, "/org")


@router.get("/api/org/snapshot")
def api_org_snapshot(request: Request, db: Session = Depends(get_db)):
    _user, org = _org_for(request, db)
    return queue_service.snapshot_org(db, org)


@router.get("/api/org/stream")
async def org_stream(request: Request):
    """Live org queue state (staff view)."""
    from fastapi.responses import StreamingResponse

    db = SessionLocal()
    queue = None
    try:
        user = auth_service.session_user(request, db)
        if not user or user.role != "org_admin" or not user.organization_id:
            from fastapi import HTTPException

            raise HTTPException(status_code=401)
        org = db.get(Organization, user.organization_id)
        if org is None:
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Organization not found")
        org_id = org.id
        queue = hub.subscribe_org(org_id)
        prime = json.dumps(queue_service.snapshot_org(db, org), default=str)
    except Exception:
        if queue is not None:
            hub.unsubscribe_org(org_id, queue)
        raise
    finally:
        db.close()

    async def eventgen():
        import asyncio

        try:
            yield "retry: 3000\n\n"
            yield f"data: {prime}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=20)
                except (asyncio.TimeoutError, TimeoutError):
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {message}\n\n"
        finally:
            hub.unsubscribe_org(org_id, queue)

    return StreamingResponse(eventgen(), headers=SSE_HEADERS)
