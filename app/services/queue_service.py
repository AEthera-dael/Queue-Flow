"""Queue domain logic shared by the HTTP routers, the scheduler and tests.

Every organization owns exactly one live queue. A ticket moves through:
    waiting -> called -> served | no_show
waiting/called are "active"; served/no_show/cancelled are terminal.
"""
from __future__ import annotations

from datetime import datetime, time as dtime
from functools import wraps
from threading import RLock

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from .. import config, models
from . import notifications, realtime


class QueueError(Exception):
    """A business-rule violation, safe to show to the end user."""


ACTIVE = ("waiting", "called")
_queue_mutation_lock = RLock()


def _serialize_queue_mutation(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with _queue_mutation_lock:
            return function(*args, **kwargs)

    return wrapped


# --- Lookups --------------------------------------------------------------

def get_org(db: Session, org_id: int) -> models.Organization | None:
    return db.get(models.Organization, org_id)


def list_organizations(db: Session) -> list[models.Organization]:
    return list(db.scalars(select(models.Organization).order_by(models.Organization.name)))


def label_for(ticket: models.Ticket, org: models.Organization) -> str:
    return notifications.ticket_queue_label(ticket, org)


def _today_start_utc() -> datetime:
    return datetime.combine(models.utcnow().date(), dtime.min)


# --- Positions & estimates ------------------------------------------------

def position_in_queue(db: Session, org: models.Organization, ticket: models.Ticket) -> int | None:
    """1-based place among waiting tickets, or None if the ticket is not waiting."""
    if ticket.status != "waiting":
        return None
    ahead = db.scalar(
        select(func.count(models.Ticket.id)).where(
            models.Ticket.organization_id == org.id,
            models.Ticket.status == "waiting",
            models.Ticket.number < ticket.number,
        )
    )
    return int(ahead or 0) + 1


def estimated_wait_seconds(org: models.Organization, position: int | None) -> int:
    """Rough ETA: (people ahead) x avg service minutes / open counters."""
    if not position or position <= 0:
        return 0
    per_customer = max((org.avg_service_minutes or 1) * 60 / max(org.counters_open or 1, 1), 30)
    return int(round((position - 1) * per_customer))


def should_notify(org: models.Organization, position: int | None) -> bool:
    """The five-minute rule: alert when the *current* ETA drops to the lead time.

    This is evaluated against live queue state, never against a fixed delay
    from join time — a customer who jumps the line (fewer people ahead, more
    counters open) gets alerted sooner, and a stalled queue delays the alert.
    """
    if position is None:
        return False
    return estimated_wait_seconds(org, position) <= config.NOTIFY_LEAD_SECONDS


def _ticket_person_name(ticket: models.Ticket) -> str:
    if ticket.customer:
        return ticket.customer.name
    if ticket.walkin_name:
        return f"{ticket.walkin_name} (walk-in)"
    return "Walk-in"


# --- Actions --------------------------------------------------------------

def _next_number(db: Session, org: models.Organization) -> int:
    current = db.scalar(
        select(func.max(models.Ticket.number)).where(
            models.Ticket.organization_id == org.id
        )
    )
    return int(current or 0) + 1


@_serialize_queue_mutation
def issue_customer_ticket(
    db: Session, customer: models.User, org: models.Organization
) -> models.Ticket:
    if not org.queue_open:
        raise QueueError(f"{org.name} has closed its queue for now. Please check back later.")
    existing = db.scalar(
        select(models.Ticket).where(
            models.Ticket.organization_id == org.id,
            models.Ticket.customer_id == customer.id,
            models.Ticket.status.in_(ACTIVE),
        )
    )
    if existing:
        raise QueueError(
            f"You already hold number {label_for(existing, org)} at {org.name}. "
            "You can cancel it from your dashboard first."
        )

    ticket = models.Ticket(
        organization_id=org.id,
        customer_id=customer.id,
        number=_next_number(db, org),
        status="waiting",
        created_by="customer",
    )
    db.add(ticket)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise QueueError("This queue number could not be issued. Please try again.")
    sweep_notifications(db, org)  # in case the new number is already inside the alert window
    db.commit()
    publish_org(db, org)
    publish_customer(db, customer.id)
    return ticket


@_serialize_queue_mutation
def issue_walkin_ticket(db: Session, org: models.Organization, name: str | None) -> models.Ticket:
    if not org.queue_open:
        raise QueueError("The queue is closed. Reopen it before issuing numbers.")
    walkin_name = (name or "").strip()
    if len(walkin_name) > 80:
        raise QueueError("Walk-in names must be 80 characters or fewer.")
    ticket = models.Ticket(
        organization_id=org.id,
        walkin_name=walkin_name or None,
        number=_next_number(db, org),
        status="waiting",
        created_by="staff",
    )
    db.add(ticket)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise QueueError("This queue number could not be issued. Please try again.")
    sweep_notifications(db, org)
    db.commit()
    publish_org(db, org)
    return ticket


@_serialize_queue_mutation
def call_next(db: Session, org: models.Organization) -> models.Ticket | None:
    """Call the lowest waiting number, notifying that customer it is their turn."""
    if not org.queue_open:
        raise QueueError("Reopen the queue before calling the next customer.")
    db.flush()
    serving = db.scalar(
        select(func.count(models.Ticket.id)).where(
            models.Ticket.organization_id == org.id,
            models.Ticket.status == "called",
        )
    )
    if int(serving or 0) >= max(org.counters_open or 1, 1):
        raise QueueError("All open counters are currently serving a customer.")
    ticket = db.scalars(
        select(models.Ticket)
        .where(models.Ticket.organization_id == org.id, models.Ticket.status == "waiting")
        .order_by(models.Ticket.number)
        .limit(1)
    ).first()
    if ticket is None:
        return None
    ticket.status = "called"
    ticket.called_at = models.utcnow()
    db.flush()  # make the status change visible to the sweep below
    notifications.send_called(db, ticket, org)
    sweep_notifications(db, org)  # line moved: someone else may now be in the alert zone
    db.commit()
    publish_org(db, org)
    if ticket.customer_id:
        publish_customer(db, ticket.customer_id)
    return ticket


@_serialize_queue_mutation
def complete_called(db: Session, org: models.Organization, ticket_id: int) -> models.Ticket:
    ticket = _org_ticket(db, org, ticket_id)
    if ticket.status != "called":
        raise QueueError("Only a called ticket can be marked served.")
    ticket.status = "served"
    ticket.completed_at = models.utcnow()
    db.flush()
    # Line moved forward: alert whoever just entered the five-minute window.
    sweep_notifications(db, org)
    db.commit()
    publish_org(db, org)
    if ticket.customer_id:
        publish_customer(db, ticket.customer_id)
    return ticket


@_serialize_queue_mutation
def mark_no_show(db: Session, org: models.Organization, ticket_id: int) -> models.Ticket:
    ticket = _org_ticket(db, org, ticket_id)
    if ticket.status != "called":
        raise QueueError("Only a called ticket can be marked as a no-show.")
    ticket.status = "no_show"
    ticket.completed_at = models.utcnow()
    db.flush()
    sweep_notifications(db, org)
    db.commit()
    publish_org(db, org)
    if ticket.customer_id:
        publish_customer(db, ticket.customer_id)
    return ticket


@_serialize_queue_mutation
def cancel_ticket(db: Session, customer: models.User, ticket_id: int) -> models.Ticket:
    ticket = db.get(models.Ticket, ticket_id)
    if not ticket or ticket.customer_id != customer.id:
        raise QueueError("Ticket not found.")
    if ticket.status not in ACTIVE:
        raise QueueError("This ticket is already closed.")
    org = ticket.organization
    ticket.status = "cancelled"
    ticket.completed_at = models.utcnow()
    db.flush()
    # The line just got shorter: whoever is now inside the five-minute window
    # should be alerted without waiting for the next staff action.
    sweep_notifications(db, org)
    db.commit()
    publish_org(db, org)
    publish_customer(db, customer.id)
    return ticket


@_serialize_queue_mutation
def advance_line(db: Session, org: models.Organization) -> dict:
    """One-step line advance: finish everyone currently called, then call the next."""
    if not org.queue_open:
        raise QueueError("The queue is closed.")
    called = list(
        db.scalars(
            select(models.Ticket).where(
                models.Ticket.organization_id == org.id,
                models.Ticket.status == "called",
            )
        )
    )
    for ticket in called:
        ticket.status = "served"
        ticket.completed_at = models.utcnow()
    next_ticket = call_next(db, org)  # commits when there is a waiting ticket
    if next_ticket is None:
        db.flush()
        sweep_notifications(db, org)
        db.commit()
        publish_org(db, org)
    for ticket in called:
        if ticket.customer_id:
            publish_customer(db, ticket.customer_id)
    return {"served": [label_for(t, org) for t in called], "called": label_for(next_ticket, org) if next_ticket else None}


def _org_ticket(db: Session, org: models.Organization, ticket_id: int) -> models.Ticket:
    ticket = db.get(models.Ticket, ticket_id)
    if not ticket or ticket.organization_id != org.id:
        # Same error for missing and foreign tickets: an org must not be able
        # to probe other tenants' ticket ids.
        raise QueueError("Ticket not found in this queue.")
    return ticket


# --- Notifications sweep --------------------------------------------------

@_serialize_queue_mutation
def sweep_notifications(db: Session, org: models.Organization) -> int:
    """Send five-minute alerts for waiting tickets whose live ETA entered the window.

    Called after every queue mutation and periodically by the background
    scheduler (so it also works when nothing is happening on the server).
    Idempotent: a ticket is alerted at most once (notified_at is set).
    """
    db.flush()  # ensure pending status changes (e.g. a just-called ticket) are visible
    waiting = list(
        db.scalars(
            select(models.Ticket)
            .options(joinedload(models.Ticket.customer))
            .where(
                models.Ticket.organization_id == org.id,
                models.Ticket.status == "waiting",
            )
            .order_by(models.Ticket.number)
        )
    )
    sent = 0
    for index, ticket in enumerate(waiting, start=1):
        if ticket.notified_at is not None:
            continue
        position = index
        if should_notify(org, position):
            notified_at = models.utcnow()
            claimed = db.execute(
                update(models.Ticket)
                .where(
                    models.Ticket.id == ticket.id,
                    models.Ticket.status == "waiting",
                    models.Ticket.notified_at.is_(None),
                )
                .values(notified_at=notified_at)
                .execution_options(synchronize_session=False)
            )
            if claimed.rowcount != 1:
                continue
            ticket.notified_at = notified_at
            notifications.send_five_minute(db, ticket, org, position)
            sent += 1
    if sent:
        db.commit()
        publish_org(db, org)
    return sent


# --- Snapshots (shared by API, WebSocket/SSE and page templates) ----------

def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def snapshot_org(db: Session, org: models.Organization) -> dict:
    """Everything the org dashboard (and public board) needs, in one payload."""
    called = list(
        db.scalars(
            select(models.Ticket)
            .options(joinedload(models.Ticket.customer))
            .where(
                models.Ticket.organization_id == org.id,
                models.Ticket.status == "called",
            )
            .order_by(models.Ticket.called_at)
        )
    )
    waiting = list(
        db.scalars(
            select(models.Ticket)
            .options(joinedload(models.Ticket.customer))
            .where(
                models.Ticket.organization_id == org.id,
                models.Ticket.status == "waiting",
            )
            .order_by(models.Ticket.number)
        )
    )
    served_today = db.scalar(
        select(func.count(models.Ticket.id)).where(
            models.Ticket.organization_id == org.id,
            models.Ticket.status == "served",
            models.Ticket.completed_at >= _today_start_utc(),
        )
    )
    no_shows_today = db.scalar(
        select(func.count(models.Ticket.id)).where(
            models.Ticket.organization_id == org.id,
            models.Ticket.status == "no_show",
            models.Ticket.completed_at >= _today_start_utc(),
        )
    )
    notified_today = db.scalar(
        select(func.count(models.Notification.id)).where(
            models.Notification.organization_id == org.id,
            models.Notification.sent_at >= _today_start_utc(),
        )
    )
    return {
        "type": "org_update",
        "server_time": _iso(models.utcnow()),
        "org": {
            "id": org.id,
            "name": org.name,
            "branch": org.branch,
            "category": org.category,
            "queue_open": org.queue_open,
            "avg_service_minutes": org.avg_service_minutes,
            "counters_open": org.counters_open,
        },
        "stats": {
            "waiting": len(waiting),
            "serving": len(called),
            "served_today": int(served_today or 0),
            "no_shows_today": int(no_shows_today or 0),
            "notifications_today": int(notified_today or 0),
        },
        "now_serving": [
            {
                "id": t.id,
                "label": label_for(t, org),
                "person": _ticket_person_name(t),
                "called_at": _iso(t.called_at),
            }
            for t in called
        ],
        "waiting": [
            {
                "id": t.id,
                "label": label_for(t, org),
                "position": index,
                "person": _ticket_person_name(t),
                "wait_seconds": estimated_wait_seconds(org, index),
                "notified": t.notified_at is not None,
                "joined_at": _iso(t.joined_at),
            }
            for index, t in enumerate(waiting, start=1)
        ],
    }


def snapshot_public(db: Session, org: models.Organization) -> dict:
    """Privacy-trimmed board for the public queue-status page (no names)."""
    data = snapshot_org(db, org)
    return {
        "type": "org_update",
        "server_time": data["server_time"],
        "org": {
            "id": org.id,
            "name": org.name,
            "branch": org.branch,
            "category": org.category,
            "queue_open": org.queue_open,
        },
        "stats": {
            "waiting": data["stats"]["waiting"],
            "serving": data["stats"]["serving"],
        },
        "now_serving": [t["label"] for t in data["now_serving"]],
        "waiting_labels": [t["label"] for t in data["waiting"]],
        "next_eta_seconds": data["waiting"][0]["wait_seconds"] if data["waiting"] else 0,
    }


def snapshot_customer(db: Session, customer: models.User) -> dict:
    """Everything the signed-in customer's page needs."""
    active = list(
        db.scalars(
            select(models.Ticket)
            .options(joinedload(models.Ticket.organization))
            .where(
                models.Ticket.customer_id == customer.id,
                models.Ticket.status.in_(ACTIVE),
            )
            .order_by(models.Ticket.number)
        )
    )
    history = list(
        db.scalars(
            select(models.Ticket)
            .options(joinedload(models.Ticket.organization))
            .where(
                models.Ticket.customer_id == customer.id,
                models.Ticket.status.notin_(ACTIVE),
            )
            .order_by(models.Ticket.id.desc())
            .limit(10)
        )
    )
    alerts = list(
        db.scalars(
            select(models.Notification)
            .options(joinedload(models.Notification.organization))
            .where(models.Notification.customer_id == customer.id)
            .order_by(models.Notification.sent_at.desc())
            .limit(8)
        )
    )

    active_payload = []
    for ticket in active:
        org = ticket.organization
        position = position_in_queue(db, org, ticket)
        active_payload.append(
            {
                "id": ticket.id,
                "label": label_for(ticket, org),
                "status": ticket.status,
                "position": position,
                "wait_seconds": estimated_wait_seconds(org, position),
                "notified": ticket.notified_at is not None,
                "joined_at": _iso(ticket.joined_at),
                "org": {
                    "id": org.id,
                    "name": org.name,
                    "branch": org.branch,
                    "address": org.address,
                    "counters_open": org.counters_open,
                },
            }
        )

    return {
        "type": "customer_update",
        "server_time": _iso(models.utcnow()),
        "active": active_payload,
        "history": [
            {
                "id": t.id,
                "label": label_for(t, t.organization),
                "status": t.status,
                "org": t.organization.name,
                "branch": t.organization.branch,
                "ended_at": _iso(t.completed_at or t.joined_at),
            }
            for t in history
        ],
        "notifications": [
            {
                "id": n.id,
                "kind": n.kind,
                "message": n.message,
                "org": n.organization.name,
                "sent_at": _iso(n.sent_at),
            }
            for n in alerts
        ],
    }


# --- Realtime fan-out helpers --------------------------------------------

def publish_org(db: Session, org: models.Organization) -> None:
    realtime.hub.publish_org(org.id, snapshot_org(db, org))
    realtime.hub.publish_org(-org.id, snapshot_public(db, org))  # negative id = public board channel
    # Any change to this queue moves *every* waiting customer's position, not
    # just the one who was called — push each affected customer a fresh snapshot.
    waiting_customer_ids = db.scalars(
        select(models.Ticket.customer_id).where(
            models.Ticket.organization_id == org.id,
            models.Ticket.status.in_(ACTIVE),
            models.Ticket.customer_id.isnot(None),
        )
    ).all()
    for customer_id in set(waiting_customer_ids):
        publish_customer(db, customer_id)


def publish_customer(db: Session, customer_id: int) -> None:
    customer = db.get(models.User, customer_id)
    if customer:
        realtime.hub.publish_customer(customer_id, snapshot_customer(db, customer))
