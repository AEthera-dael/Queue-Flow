"""Notification delivery.

The default adapter ("console") simulates an SMS/email: it prints to the
server log. Every notification row is stored regardless of channel, and the
customer's page always shows the in-app inbox — so the whole demo works
without any third-party credentials.

Adding a real channel is a two-step change:
  1. Write an adapter class with a `send(self, *, to: str, message: str)` method
     (Twilio SMS, SMTP email, FCM push...).
  2. Return it from `get_channel()` for a new NOTIFICATION_CHANNEL value.
No other module needs to change: everything else calls
`notifications.send_five_minute(...)` / `.send_called(...)`.
"""
from __future__ import annotations

import logging
from typing import Protocol

from sqlalchemy.orm import Session

from .. import config, models
from . import realtime

logger = logging.getLogger("queueflow.notifications")


class DeliveryAdapter(Protocol):
    def send(self, *, to: str, message: str) -> None: ...


class ConsoleAdapter:
    """Simulated SMS — prints to the server log and always succeeds."""

    def send(self, *, to: str, message: str) -> None:
        logger.info("SIMULATED SMS -> %s | %s", to, message)


def get_channel() -> DeliveryAdapter:
    # if config.NOTIFICATION_CHANNEL == "twilio":
    #     return TwilioSmsAdapter(account_sid=..., auth_token=..., from_=...)
    return ConsoleAdapter()


# --- Message templates (edit freely) --------------------------------------

def ticket_queue_label(ticket: models.Ticket, org: models.Organization) -> str:
    prefix = "".join(ch for ch in org.name.upper() if ch.isalpha())[:1] or "Q"
    return f"{prefix}-{ticket.number:03d}"


def _called_text(ticket: models.Ticket, org: models.Organization) -> str:
    counter = (
        f" Please proceed to counter {ticket.number % max(org.counters_open, 1) + 1}."
        if org.counters_open > 1
        else " Please proceed to the service counter."
    )
    return (
        f"QueueFlow: number {ticket_queue_label(ticket, org)}, it is your turn at "
        f"{org.name} ({org.branch or 'main branch'})!{counter}"
    )


# --- Persist + deliver ----------------------------------------------------

def _dispatch(
    db: Session,
    *,
    ticket: models.Ticket,
    org: models.Organization,
    kind: str,
    message: str,
) -> models.Notification:
    recipient = ticket.customer
    to = (recipient.phone or recipient.email) if recipient else (ticket.walkin_name or "walk-in")
    channel = config.NOTIFICATION_CHANNEL
    try:
        get_channel().send(to=to, message=message)
    except Exception:  # delivery failure must never break queue operations
        logger.exception("notification delivery failed (channel=%s)", channel)

    notification = models.Notification(
        ticket_id=ticket.id,
        organization_id=org.id,
        customer_id=ticket.customer_id,
        kind=kind,
        channel=channel,
        message=message,
    )
    db.add(notification)
    return notification


def _publish_to_customer(ticket: models.Ticket, org: models.Organization, kind: str, message: str) -> None:
    if ticket.customer_id:
        realtime.hub.publish_customer(
            ticket.customer_id,
            {
                "type": "notification",
                "kind": kind,
                "message": message,
                "organization": org.name,
            },
        )


def send_five_minute(
    db: Session, ticket: models.Ticket, org: models.Organization, position: int
) -> models.Notification:
    ticket.notified_at = models.utcnow()
    message = (
        f"QueueFlow: your number {ticket_queue_label(ticket, org)} is coming up in "
        f"about 5 minutes at {org.name} ({org.branch or 'main branch'}). "
        f"You are number {position} in line. Please head back to the service point."
    )
    notification = _dispatch(db, ticket=ticket, org=org, kind="five_minute", message=message)
    _publish_to_customer(ticket, org, "five_minute", message)
    return notification


def send_called(
    db: Session, ticket: models.Ticket, org: models.Organization
) -> models.Notification:
    message = _called_text(ticket, org)
    notification = _dispatch(db, ticket=ticket, org=org, kind="called", message=message)
    _publish_to_customer(ticket, org, "called", message)
    return notification
