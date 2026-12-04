"""Shared Server-Sent Events plumbing for the live customer/org views.

SSE (rather than WebSockets) keeps the realtime layer to standard-library
code and rides the same cookie session as the rendered pages.
"""
SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
    "Content-Type": "text/event-stream",
}
