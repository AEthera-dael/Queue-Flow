"""Tiny in-process pub/sub hub bridging plain sync code (queue service,
scheduler) to the async WebSocket layer (SSE stream, org dashboard, customer
page). Only string snapshots ever cross the asyncio boundary, so there is no
event-loop/thread hazard from background scheduler threads.

All state lives in memory: this is designed for a single application server,
which is how this reference app is deployed. Scaling to multiple workers means
swapping this file for Redis pub/sub (e.g. redis.asyncio) — every caller only
uses `publish_org` / `publish_customer`.
"""
from __future__ import annotations

import asyncio
import json
import threading
from typing import Any


class RealtimeHub:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._org_subs: dict[int, set[asyncio.Queue]] = {}
        self._customer_subs: dict[int, set[asyncio.Queue]] = {}
        self._lock = threading.Lock()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Called once from the application lifespan (inside the event loop)."""
        with self._lock:
            self._loop = loop

    # -- subscription management (async side) -----------------------------

    def subscribe_org(self, org_id: int) -> asyncio.Queue:
        return self._subscribe(self._org_subs, org_id)

    def unsubscribe_org(self, org_id: int, queue: asyncio.Queue) -> None:
        with self._lock:
            self._unsubscribe(self._org_subs, org_id, queue)

    def subscribe_customer(self, customer_id: int) -> asyncio.Queue:
        return self._subscribe(self._customer_subs, customer_id)

    def unsubscribe_customer(self, customer_id: int, queue: asyncio.Queue) -> None:
        with self._lock:
            self._unsubscribe(self._customer_subs, customer_id, queue)

    def _subscribe(self, registry: dict[int, set[asyncio.Queue]], key: int) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=32)
        with self._lock:
            registry.setdefault(key, set()).add(queue)
        return queue

    @staticmethod
    def _unsubscribe(registry, key, queue) -> None:
        subscribers = registry.get(key)
        if subscribers:
            subscribers.discard(queue)
            if not subscribers:
                registry.pop(key, None)

    # -- publishing (can be called from any thread) -----------------------

    def publish_org(self, org_id: int, payload: dict[str, Any]) -> None:
        self._publish(self._org_subs, org_id, payload)

    def publish_customer(self, customer_id: int, payload: dict[str, Any]) -> None:
        self._publish(self._customer_subs, customer_id, payload)

    def _publish(self, registry, key: int, payload: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(registry.get(key, ()))
            loop = self._loop
        if not subscribers or loop is None or loop.is_closed():
            return
        message = json.dumps(payload, default=str)
        for queue in subscribers:
            try:
                loop.call_soon_threadsafe(_offer, queue, message)
            except RuntimeError:  # loop shutting down
                return


def _offer(queue: asyncio.Queue, message: str) -> None:
    try:
        queue.put_nowait(message)
    except asyncio.QueueFull:  # slow client — drop the oldest update
        try:
            queue.get_nowait()
            queue.put_nowait(message)
        except (asyncio.QueueEmpty, asyncio.QueueFull):
            pass


hub = RealtimeHub()
