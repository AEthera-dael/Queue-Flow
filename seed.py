"""Create demo data: organizations, staff, customers, live queues, alerts.

Usage:
    python seed.py            # wipes the local database and reseeds
"""
from __future__ import annotations

from app.database import Base, SessionLocal, engine
from app.models import Notification, Organization, Ticket, User
from app.services import queue_service
from app.services.auth import hash_password

CUSTOMER_PASSWORD = "password123"
STAFF_PASSWORD = "password123"
ADMIN_PASSWORD = "admin1234"


def reset_database() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    print("• database reset")


def main() -> None:
    reset_database()
    db = SessionLocal()
    try:
        orgs = [
            Organization(
                name="First Trust Bank",
                category="Bank",
                branch="Kano City Branch",
                address="12 Zoo Road, Kano",
                avg_service_minutes=6,
                counters_open=1,
            ),
            Organization(
                name="Unity Microfinance",
                category="Microfinance",
                branch="Sabon Gari Branch",
                address="8 France Road, Kano",
                avg_service_minutes=6,
                counters_open=1,
            ),
            Organization(
                name="National Health Clinic",
                category="Healthcare",
                branch="Nassarawa Branch",
                address="5 Hospital Road, Kano",
                avg_service_minutes=8,
                counters_open=2,
            ),
        ]
        db.add_all(orgs)
        db.flush()

        staff = [
            User(
                name="Sonic Karachi",
                email="sonic.karachi@example.com",
                phone="+2348000000101",
                password_hash=hash_password(STAFF_PASSWORD),
                role="org_admin",
                organization_id=orgs[0].id,
            ),
            User(
                name="Halima Yusuf",
                email="halima.unity@example.com",
                phone="+2348000000102",
                password_hash=hash_password(STAFF_PASSWORD),
                role="org_admin",
                organization_id=orgs[1].id,
            ),
            User(
                name="Dr. Musa Bello",
                email="musa.clinic@example.com",
                phone="+2348000000103",
                password_hash=hash_password(STAFF_PASSWORD),
                role="org_admin",
                organization_id=orgs[2].id,
            ),
        ]
        customers = [
            User(
                name="Amina Suleiman",
                email="amina@example.com",
                phone="+2348000000001",
                password_hash=hash_password(CUSTOMER_PASSWORD),
                role="customer",
            ),
            User(
                name="Ibrahim Lawal",
                email="ibrahim@example.com",
                phone="+2348000000002",
                password_hash=hash_password(CUSTOMER_PASSWORD),
                role="customer",
            ),
            User(
                name="Grace Okafor",
                email="grace@example.com",
                phone="+2348000000003",
                password_hash=hash_password(CUSTOMER_PASSWORD),
                role="customer",
            ),
            User(
                name="Nura Ahmed",
                email="nura@example.com",
                phone="+2348000000004",
                password_hash=hash_password(CUSTOMER_PASSWORD),
                role="customer",
            ),
        ]
        admin = User(
            name="Platform Administrator",
            email="admin@queueflow.app",
            phone=None,
            password_hash=hash_password(ADMIN_PASSWORD),
            role="platform_admin",
        )
        db.add_all(staff + customers + [admin])
        db.commit()

        # --- Build a live scene on First Trust Bank ------------------------
        bank = orgs[0]  # 6 min/customer ÷ 1 counter = 6 min per place
        # Four customers waiting => the head of the line is inside the
        # five-minute window and is alerted by the sweep immediately; the
        # others will be alerted as the line advances.
        queue_service.issue_customer_ticket(db, customers[1], bank)  # Ibrahim  -> position 1
        queue_service.issue_customer_ticket(db, customers[0], bank)  # Amina    -> position 2
        queue_service.issue_walkin_ticket(db, bank, "Walk-in — Mrs. Bello")  # position 3
        queue_service.issue_customer_ticket(db, customers[2], bank)  # Grace    -> position 4

        # Serve the head of the line so somebody is "now serving" too.
        first = queue_service.call_next(db, bank)
        if first:
            queue_service.complete_called(db, bank, first.id)
        queue_service.call_next(db, bank)  # Ibrahim is now being served

        # --- Second organization: short line ------------------------------
        unity = orgs[1]
        queue_service.issue_customer_ticket(db, customers[3], unity)
        queue_service.issue_walkin_ticket(db, unity, "Walk-in — Aliyu")

        # --- Third organization: empty queue -----------------------------
        orgs[2].counters_open = 2

        db.commit()

        ticket_count = db.query(Ticket).count()
        notif_count = db.query(Notification).count()
        notified = db.query(Ticket).filter(Ticket.notified_at.isnot(None)).count()
        print(f"• {len(orgs)} organizations, {len(customers)} customers, 3 staff, 1 admin")
        print(f"• {ticket_count} queue numbers issued, {notif_count} notifications, {notified} tickets already alerted")
        print()
        print("Demo sign-ins (password in brackets):")
        print(f"  Customer     amina@example.com        [{CUSTOMER_PASSWORD}]")
        print(f"  Organization sonic.karachi@example.com [{STAFF_PASSWORD}]  (First Trust Bank)")
        print(f"  Administrator admin@queueflow.app     [{ADMIN_PASSWORD}]")
        print()
        print("Run:  uvicorn app.main:app --reload")
    finally:
        db.close()


if __name__ == "__main__":
    main()
