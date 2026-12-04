"""Public pages: landing/organization directory and the live queue-status board."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import models
from ..database import SessionLocal, get_db
from ..models import Organization
from ..services import auth as auth_service
from ..services import queue_service
from ..services.realtime import hub
from ..templating import json_for_script, templates
from .sse import SSE_HEADERS

router = APIRouter()


@router.get("/")
def landing(request: Request, db: Session = Depends(get_db)):
    user = auth_service.session_user(request, db)
    organizations = queue_service.list_organizations(db)
    directory = []
    for org in organizations:
        snap = queue_service.snapshot_public(db, org)
        directory.append({"org": org, "stats": snap["stats"], "next_eta_seconds": snap["next_eta_seconds"]})
    return templates.TemplateResponse(
        request,
        "landing.html",
        {"user": user, "directory": directory},
    )


@router.get("/org/{org_id}")
def public_board(org_id: int, request: Request, db: Session = Depends(get_db)):
    org = db.get(Organization, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    user = auth_service.session_user(request, db)
    snapshot = queue_service.snapshot_public(db, org)
    return templates.TemplateResponse(
        request,
        "board.html",
        {"user": user, "org": org, "initial": json_for_script(snapshot)},
    )


@router.get("/api/public/organizations")
def api_public_organizations(db: Session = Depends(get_db)):
    """Lightweight live waiting counts for every branch (used by dashboards)."""
    rows = []
    for org in queue_service.list_organizations(db):
        waiting = db.scalar(
            select(func.count(models.Ticket.id)).where(
                models.Ticket.organization_id == org.id,
                models.Ticket.status == "waiting",
            )
        )
        rows.append(
            {
                "id": org.id,
                "name": org.name,
                "branch": org.branch,
                "queue_open": org.queue_open,
                "waiting": int(waiting or 0),
            }
        )
    return rows


@router.get("/api/public/org/{org_id}/stream")
async def public_board_stream(org_id: int, request: Request):
    db = SessionLocal()
    channel = -org_id
    queue = None
    try:
        org = db.get(Organization, org_id)
        if not org:
            raise HTTPException(status_code=404, detail="Organization not found")
        queue = hub.subscribe_org(channel)
        prime = json.dumps(queue_service.snapshot_public(db, org), default=str)
    except Exception:
        if queue is not None:
            hub.unsubscribe_org(channel, queue)
        raise
    finally:
        db.close()

    async def eventgen():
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
            hub.unsubscribe_org(channel, queue)

    return StreamingResponse(eventgen(), headers=SSE_HEADERS)
