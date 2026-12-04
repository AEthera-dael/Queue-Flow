"""Data model for the multi-tenant queue platform.

Roles:
  * customer        — joins queues, receives alerts
  * org_admin       — staff of exactly one organization (branch); sees only its queue
  * platform_admin  — oversees every organization

Tenancy: each Organization is one branch/location and owns exactly one live
queue. Every queue ticket and notification carries organization_id, and all
organization-scoped queries filter on the signed-in staff member's org.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    """Naive UTC timestamp (portable across SQLite/Postgres)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


TICKET_STATUSES = ("waiting", "called", "served", "no_show", "cancelled")
ACTIVE_STATUSES = ("waiting", "called")


class Organization(Base):
    """A participating branch — one tenant, one live queue."""

    __tablename__ = "organizations"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(160))
    category: Mapped[str] = mapped_column(String(60), default="Other")
    branch: Mapped[str] = mapped_column(String(120), default="")
    address: Mapped[str | None] = mapped_column(String(255))
    queue_open: Mapped[bool] = mapped_column(default=True)
    # Used to estimate waits: average minutes to serve one customer...
    avg_service_minutes: Mapped[int] = mapped_column(Integer, default=4)
    # ...divided by how many counters are open in parallel.
    counters_open: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    staff: Mapped[list["User"]] = relationship(back_populates="organization")
    tickets: Mapped[list["Ticket"]] = relationship(back_populates="organization")


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    phone: Mapped[str | None] = mapped_column(String(40))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(20), default="customer", index=True)
    organization_id: Mapped[int | None] = mapped_column(
        ForeignKey("organizations.id"), index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    organization: Mapped[Organization | None] = relationship(back_populates="staff")
    tickets: Mapped[list["Ticket"]] = relationship(back_populates="customer")


class Ticket(Base):
    """A queue number issued at one organization."""

    __tablename__ = "tickets"
    __table_args__ = (
        Index("ix_tickets_org_status", "organization_id", "status"),
        Index("uq_tickets_org_number", "organization_id", "number", unique=True),
        Index(
            "uq_tickets_active_customer",
            "organization_id",
            "customer_id",
            unique=True,
            sqlite_where=text("customer_id IS NOT NULL AND status IN ('waiting', 'called')"),
            postgresql_where=text("customer_id IS NOT NULL AND status IN ('waiting', 'called')"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    # Null for walk-ins issued directly by branch staff.
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    walkin_name: Mapped[str | None] = mapped_column(String(80))

    number: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(20), default="waiting", index=True)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    called_at: Mapped[datetime | None] = mapped_column(DateTime)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_by: Mapped[str] = mapped_column(String(40), default="customer")

    organization: Mapped[Organization] = relationship(back_populates="tickets")
    customer: Mapped[User | None] = relationship(back_populates="tickets")
    notifications: Mapped[list["Notification"]] = relationship(back_populates="ticket")


class Notification(Base):
    """An alert sent about a ticket ("five_minute" or "called")."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id"), index=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    customer_id: Mapped[int | None] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # five_minute | called
    channel: Mapped[str] = mapped_column(String(20), default="console")
    message: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    ticket: Mapped[Ticket] = relationship(back_populates="notifications")
    organization: Mapped[Organization] = relationship()
    customer: Mapped[User | None] = relationship()
