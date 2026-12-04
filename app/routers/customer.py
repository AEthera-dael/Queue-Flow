"""Customer page: discover branches, join a queue, track position live."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from .redirects import redirect
from sqlalchemy.orm import Session

from ..database import SessionLocal, get_db
from ..models import User
from ..services import auth as auth_service
from ..services import queue_service
from ..services.realtime import hub
from ..templating import json_for_script, templates
from .auth import require_role

router = APIRouter()


@router.get("/customer")
def customer_dashboard(request: Request, db: Session = Depends(get_db)):
    user = require_role(request, db, "customer")
    snapshot = queue_service.snapshot_customer(db, user)
    organizations = queue_service.list_organizations(db)
    joined_org_ids = [t["org"]["id"] for t in snapshot["active"]]
    return templates.TemplateResponse(
        request,
        "customer.html",
        {
            "user": user,
            "initial": json_for_script(snapshot),
            "organizations": organizations,
            "joined_org_ids": joined_org_ids,
        },
    )


@router.post("/customer/join/{org_id}")
def join_queue(org_id: int, request: Request, db: Session = Depends(get_db)):
    user = require_role(request, db, "customer")
    org = queue_service.get_org(db, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    try:
        queue_service.issue_customer_ticket(db, user, org)
    except queue_service.QueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return redirect(request, "/customer")


@router.post("/customer/cancel/{ticket_id}")
def cancel_ticket(ticket_id: int, request: Request, db: Session = Depends(get_db)):
    user = require_role(request, db, "customer")
    try:
        queue_service.cancel_ticket(db, user, ticket_id)
    except queue_service.QueueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return redirect(request, "/customer")


@router.get("/api/customer/snapshot")
def api_customer_snapshot(request: Request, db: Session = Depends(get_db)):
    user = require_role(request, db, "customer")
    return queue_service.snapshot_customer(db, user)


@router.get("/api/customer/stream")
async def customer_stream(request: Request):
    """SSE stream of this customer's queue positions and notifications."""
    db = SessionLocal()
    queue = None
    try:
        user = auth_service.session_user(request, db)
        if not user or user.role != "customer":
            raise HTTPException(status_code=401)
        uid = user.id
        queue = hub.subscribe_customer(uid)
        prime = json.dumps(queue_service.snapshot_customer(db, user), default=str)
    except Exception:
        if queue is not None:
            hub.unsubscribe_customer(uid, queue)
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
            hub.unsubscribe_customer(uid, queue)

    from fastapi.responses import StreamingResponse
    from .sse import SSE_HEADERS

    return StreamingResponse(eventgen(), headers=SSE_HEADERS)
