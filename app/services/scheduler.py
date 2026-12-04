"""Background scheduler that enforces the five-minute notification rule.

A daemon thread re-scans every organization's queue on a fixed interval
(SCHEDULER_INTERVAL_SECONDS, default 10s) and calls
`queue_service.sweep_notifications`, which checks each waiting ticket's
*current* estimated wait. This is what makes the alert robust when nothing
else happens on the server — e.g. the queue is closed, staff are not clicking,
but the last customers' ETA has entered the five-minute window.

The sweep is idempotent (Ticket.notified_at), so running it from HTTP handlers
and from this loop concurrently is safe.
"""
from __future__ import annotations

import logging
import threading
import time

from .. import config
from ..database import SessionLocal
from . import queue_service

logger = logging.getLogger("queueflow.scheduler")


class NotificationScheduler:
    def __init__(self, interval: int | None = None) -> None:
        self.interval = interval or config.SCHEDULER_INTERVAL_SECONDS
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_run_iso: str | None = None
        self.last_sent = 0

    # -- lifecycle --------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="queueflow-scheduler", daemon=True
        )
        self._thread.start()
        logger.info("notification scheduler started (every %ss)", self.interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    # -- work -------------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            self.tick()

    def tick(self) -> int:
        """One sweep pass across all organizations. Returns alerts sent."""
        db = SessionLocal()
        sent = 0
        try:
            for org in queue_service.list_organizations(db):
                try:
                    sent += queue_service.sweep_notifications(db, org)
                except Exception:  # keep one org's failure from stalling the rest
                    db.rollback()
                    logger.exception("sweep failed for org %s", org.id)
            from ..models import utcnow

            self.last_run_iso = utcnow().isoformat() + "Z"
            self.last_sent = sent
        finally:
            db.close()
        return sent


scheduler = NotificationScheduler()
