"""End-to-end tests for QueueFlow.

Run:  python -m unittest test_app -v

Covers the requirements that are easy to regress:
  * role separation (customer / org admin / platform admin)
  * tenant isolation (an org can only touch its own tickets)
  * queue number issuance and double-join protection
  * the five-minute alert being position-driven, not a fixed delay
  * alert idempotency (never sent twice, never to an already-called ticket)
"""
from __future__ import annotations

import os
import re
import unittest

os.environ["DATABASE_URL"] = "sqlite:///./test_queueflow.db"
os.environ["SECRET_KEY"] = "unit-test-secret-key-at-least-32-chars"

from app.database import Base, SessionLocal, engine, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Notification, Organization, Ticket, User  # noqa: E402
from app.services import queue_service  # noqa: E402
from app.services.auth import hash_password  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class BaseCase(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        init_db()
        self.db = SessionLocal()

    def tearDown(self):
        self.db.close()

    def make_org(self, name="Test Bank", minutes=6, counters=1):
        org = Organization(
            name=name, category="Bank", branch="Main",
            avg_service_minutes=minutes, counters_open=counters,
        )
        self.db.add(org)
        self.db.commit()
        return org

    def make_customer(self, name="Cust"):
        user = User(
            name=name, email=f"{name.lower().replace(' ', '')}@x.com",
            phone="+10000000000", password_hash=hash_password("pw123456"), role="customer",
        )
        self.db.add(user)
        self.db.commit()
        return user


class QueueLogicTests(BaseCase):
    def test_issue_number_increments(self):
        org = self.make_org()
        a, b = self.make_customer("A"), self.make_customer("B")
        t1 = queue_service.issue_customer_ticket(self.db, a, org)
        t2 = queue_service.issue_customer_ticket(self.db, b, org)
        self.assertEqual(t1.number, 1)
        self.assertEqual(t2.number, 2)

    def test_double_join_blocked(self):
        org = self.make_org()
        a = self.make_customer("A")
        queue_service.issue_customer_ticket(self.db, a, org)
        with self.assertRaises(queue_service.QueueError):
            queue_service.issue_customer_ticket(self.db, a, org)

    def test_closed_queue_rejects_join(self):
        org = self.make_org()
        org.queue_open = False
        self.db.commit()
        a = self.make_customer("A")
        with self.assertRaises(queue_service.QueueError):
            queue_service.issue_customer_ticket(self.db, a, org)

    def test_call_next_respects_open_counter_capacity(self):
        org = self.make_org(counters=1)
        first, second = self.make_customer("A"), self.make_customer("B")
        queue_service.issue_customer_ticket(self.db, first, org)
        queue_service.issue_customer_ticket(self.db, second, org)
        queue_service.call_next(self.db, org)

        with self.assertRaises(queue_service.QueueError):
            queue_service.call_next(self.db, org)

    def test_advance_line_serves_and_calls(self):
        org = self.make_org()
        a, b = self.make_customer("A"), self.make_customer("B")
        queue_service.issue_customer_ticket(self.db, a, org)
        queue_service.issue_customer_ticket(self.db, b, org)
        # Nothing is called yet: advance should call the head of line, #1.
        result = queue_service.advance_line(self.db, org)
        self.assertEqual(result["called"], "T-001")
        # Second advance: #1 is served, #2 is called.
        result = queue_service.advance_line(self.db, org)
        self.assertEqual(result["served"], ["T-001"])
        self.assertEqual(result["called"], "T-002")
        statuses = {
            t.number: t.status
            for t in self.db.query(Ticket).filter_by(organization_id=org.id)
        }
        self.assertEqual(statuses, {1: "served", 2: "called"})

    def test_advance_line_commits_called_ticket_when_no_one_waits(self):
        org = self.make_org()
        customer = self.make_customer("A")
        ticket = queue_service.issue_customer_ticket(self.db, customer, org)
        queue_service.call_next(self.db, org)

        result = queue_service.advance_line(self.db, org)

        self.assertEqual(result["served"], ["T-001"])
        self.db.expire_all()
        self.assertEqual(self.db.get(Ticket, ticket.id).status, "served")

    def test_walkin_name_over_column_limit_is_rejected(self):
        org = self.make_org()
        with self.assertRaises(queue_service.QueueError):
            queue_service.issue_walkin_ticket(self.db, org, "x" * 81)

    def test_org_cannot_touch_foreign_ticket(self):
        org1, org2 = self.make_org("Bank One"), self.make_org("Bank Two")
        a = self.make_customer("A")
        ticket = queue_service.issue_customer_ticket(self.db, a, org1)
        with self.assertRaises(queue_service.QueueError):
            queue_service.mark_no_show(self.db, org2, ticket.id)


class NotificationTests(BaseCase):
    def test_alert_is_position_driven(self):
        """6 min/place, 1 counter => only the head of line is within 5 min."""
        org = self.make_org(minutes=6, counters=1)
        first = queue_service.issue_customer_ticket(self.db, self.make_customer("A"), org)
        second = queue_service.issue_customer_ticket(self.db, self.make_customer("B"), org)
        third = queue_service.issue_customer_ticket(self.db, self.make_customer("C"), org)

        self.db.expire_all()
        first, second, third = (
            self.db.get(Ticket, t.id) for t in (first, second, third)
        )
        self.assertIsNotNone(first.notified_at, "head of line should be alerted")
        self.assertIsNone(second.notified_at, "position 2 is 6 minutes away — wait")
        self.assertIsNone(third.notified_at)

        # Serve the head: the next customer's ETA drops into the window.
        queue_service.call_next(self.db, org)
        queue_service.complete_called(self.db, org, first.id)
        self.db.expire_all()
        second = self.db.get(Ticket, second.id)
        self.assertIsNotNone(second.notified_at, "alert fires when position advances")

    def test_alert_reacts_to_extra_counters(self):
        """Opening a second counter halves every ETA and should alert more people."""
        org = self.make_org(minutes=6, counters=1)
        for name in ("A", "B", "C"):
            queue_service.issue_customer_ticket(self.db, self.make_customer(name), org)
        notified_before = (
            self.db.query(Ticket)
            .filter(Ticket.organization_id == org.id, Ticket.notified_at.isnot(None))
            .count()
        )
        org.counters_open = 2
        self.db.commit()
        queue_service.sweep_notifications(self.db, org)
        notified_after = (
            self.db.query(Ticket)
            .filter(Ticket.organization_id == org.id, Ticket.notified_at.isnot(None))
            .count()
        )
        self.assertGreater(notified_after, notified_before)

    def test_alert_is_idempotent(self):
        org = self.make_org(minutes=1, counters=1)
        a = self.make_customer("A")
        t = queue_service.issue_customer_ticket(self.db, a, org)
        for _ in range(5):
            queue_service.sweep_notifications(self.db, org)
        count = (
            self.db.query(Notification)
            .filter_by(ticket_id=t.id, kind="five_minute")
            .count()
        )
        self.assertEqual(count, 1)

    def test_called_ticket_never_gets_five_minute_alert(self):
        """Regression: the sweep used to see stale 'waiting' status after call_next.

        With 6 min/place, only the head of line sits inside the 5-minute window.
        B is at position 2 and has never been alerted. When A is served and B is
        called in one action, B must receive exactly one "called" alert — not a
        spurious five-minute alert from a sweep that still saw B as "waiting".
        """
        org = self.make_org(minutes=6, counters=1)
        cust = self.make_customer("A")

        # An un-alerted head-of-line ticket (state a ticket can be in briefly
        # when it reaches the front between two sweeps). Inserted directly so
        # no sweep runs in between — this is exactly what call_next used to see
        # as still "waiting" when its own sweep ran before flushing.
        ticket = Ticket(
            organization_id=org.id,
            customer_id=cust.id,
            number=1,
            status="waiting",
        )
        self.db.add(ticket)
        self.db.commit()
        self.assertIsNone(ticket.notified_at)

        queue_service.call_next(self.db, org)

        kinds = sorted(
            n.kind
            for n in self.db.query(Notification).filter_by(ticket_id=ticket.id)
        )
        self.assertEqual(kinds, ["called"], "the called ticket must not also get a 5-min alert")


class RoleAccessTests(BaseCase):
    def test_registration_form_survives_csrf_middleware(self):
        with TestClient(app) as client:
            page = client.get("/register")
            token = re.search(
                r'name="csrf_token" value="([^"]+)"',
                page.text,
            )
            self.assertIsNotNone(token)

            response = client.post(
                "/register",
                data={
                    "csrf_token": token.group(1),
                    "name": "Test Customer",
                    "email": "new-customer@example.com",
                    "password": "valid-password",
                    "phone": "",
                },
                follow_redirects=False,
            )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            self.db.query(User).filter_by(email="new-customer@example.com").count(),
            1,
        )

    def test_role_home_redirects(self):
        from app.services.auth import home_for

        self.assertEqual(home_for(None), "/login")
        self.assertEqual(
            home_for(User(role="customer", name="x", email="x@x", password_hash="x")), "/customer"
        )
        self.assertEqual(
            home_for(User(role="org_admin", name="x", email="x@x", password_hash="x")), "/org"
        )
        self.assertEqual(
            home_for(User(role="platform_admin", name="x", email="x@x", password_hash="x")),
            "/admin",
        )

    def test_post_login_redirect_rejects_external_hosts(self):
        from app.services.auth import safe_local_url, session_url

        self.assertEqual(safe_local_url("/customer?tab=active", "/"), "/customer?tab=active")
        self.assertEqual(safe_local_url("//evil.example/path", "/customer"), "/customer")
        self.assertEqual(safe_local_url("https://evil.example/", "/customer"), "/customer")
        self.assertEqual(session_url("/customer?s=old&tab=active", "new"), "/customer?tab=active&s=new")

    def test_password_verification_rejects_unknown_hash_algorithm(self):
        from app.services.auth import verify_password

        self.assertFalse(verify_password("password", "unknown$200000$salt$" + "0" * 64))
        self.assertFalse(verify_password("x" * 1025, "pbkdf2_sha256$200000$salt$" + "0" * 64))

    def test_anonymous_session_lookup_initializes_template_state(self):
        from starlette.requests import Request
        from app.services.auth import session_user

        request = Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/",
                "raw_path": b"/",
                "query_string": b"",
                "headers": [],
                "server": ("test", 80),
                "client": ("test", 1),
            }
        )
        self.assertIsNone(session_user(request, self.db))
        self.assertIsNone(request.state.session_token)
        self.assertIsNone(request.state.csrf_token)

    def test_inline_json_cannot_close_script_element(self):
        from app.templating import json_for_script

        result = json_for_script({"name": "</script><script>alert(1)</script>"})
        self.assertNotIn("</script>", result.lower())

    def test_password_change_invalidates_existing_session_tokens(self):
        from starlette.requests import Request
        from app.services.auth import session_token, session_user

        user = self.make_customer("A")
        token = session_token(user)
        scope = {
            "type": "http",
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/",
            "raw_path": b"/",
            "query_string": f"s={token}".encode(),
            "headers": [],
            "server": ("test", 80),
            "client": ("test", 1),
        }
        self.assertEqual(session_user(Request(scope), self.db).id, user.id)
        user.password_hash = hash_password("new-password")
        self.db.commit()
        self.assertIsNone(session_user(Request(scope), self.db))


if __name__ == "__main__":
    unittest.main(verbosity=2)
