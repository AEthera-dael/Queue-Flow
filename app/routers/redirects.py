"""Redirect helper that keeps the cookie-free session token attached.

When the deployment cannot use cookies (sandboxed preview iframes), the signed
session token travels in the URL as `?s=`. Every internal redirect must carry
it forward, otherwise the next page arrives unauthenticated and the user is
silently logged out — the exact failure mode this helper prevents.

`request.state.session_token` is set by `auth.session_user()` only when the
current request authenticated via the URL/header fallback (not via cookie), so
normal cookie deployments keep clean URLs.
"""
from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Request
from fastapi.responses import RedirectResponse


def redirect(request: Request, url: str, status_code: int = 303) -> RedirectResponse:
    token = getattr(request.state, "session_token", None)
    if token:
        parts = urlsplit(url)
        query = parse_qsl(parts.query, keep_blank_values=True)
        if not any(key == "s" for key, _value in query):
            query.append(("s", token))
            url = urlunsplit(parts._replace(query=urlencode(query)))
    return RedirectResponse(url, status_code=status_code)
