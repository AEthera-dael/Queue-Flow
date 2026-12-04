"""Central configuration.

Every setting can be overridden with an environment variable (see .env.example).
Most settings have development defaults; a private `SECRET_KEY` is required.
"""
from __future__ import annotations

import os
from pathlib import Path

try:  # optional convenience: load a .env file if python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:  # pragma: no cover
    pass

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent

APP_NAME = "QueueFlow"

# --- Security -------------------------------------------------------------
SECRET_KEY = os.getenv("SECRET_KEY", "")
if len(SECRET_KEY) < 32 or SECRET_KEY == "local-dev-change-this-before-deploying":
    raise RuntimeError(
        "Set SECRET_KEY to a random value of at least 32 characters before starting QueueFlow."
    )
SESSION_COOKIE = "queueflow_session"
CSRF_COOKIE = "queueflow_csrf"
SESSION_MAX_AGE_SECONDS = int(os.getenv("SESSION_MAX_AGE_SECONDS", str(60 * 60 * 24 * 7)))
if SESSION_MAX_AGE_SECONDS <= 0:
    raise RuntimeError("SESSION_MAX_AGE_SECONDS must be greater than zero.")

# --- Session cookie policy ------------------------------------------------
# Hosted preview sandboxes serve the app over HTTPS inside a cross-site
# iframe. Browsers drop SameSite=Lax cookies there, which silently logs the
# user straight back out after sign-in. In that environment the cookie must be
# SameSite=None; Secure. On plain http://localhost a Secure cookie is refused,
# so we fall back to Lax.
def _is_hosted_https_environment() -> bool:
    if os.getenv("SECURE_COOKIES", "").lower() in ("1", "true", "yes"):
        return True
    # The platform proxies each preview port over HTTPS and injects PORT.
    return bool(os.getenv("PORT")) and os.getenv("ALLOW_INSECURE_COOKIES", "") != "1"


HOSTED_HTTPS = _is_hosted_https_environment()

SECURE_COOKIES = HOSTED_HTTPS or os.getenv("SECURE_COOKIES", "").lower() in ("1", "true", "yes")
# Leave empty to auto-pick: "none" (paired with Secure) on hosted HTTPS,
# "lax" for local HTTP development.
SESSION_SAMESITE = os.getenv("SESSION_SAMESITE", "none" if HOSTED_HTTPS else "lax")
if SESSION_SAMESITE.lower() not in ("lax", "strict", "none"):
    raise RuntimeError("SESSION_SAMESITE must be 'lax', 'strict', or 'none'.")
if SESSION_SAMESITE.lower() == "none" and not SECURE_COOKIES:
    raise RuntimeError("SESSION_SAMESITE='none' requires SECURE_COOKIES=true.")

# --- Database -------------------------------------------------------------
DATABASE_URL = os.getenv("DATABASE_URL", f"sqlite:///{PROJECT_DIR / 'queueflow.db'}")

# --- Notification / scheduler tuning -------------------------------------
# Lead time for the "your turn is coming up" alert. 300 seconds = 5 minutes.
NOTIFY_LEAD_SECONDS = int(os.getenv("NOTIFY_LEAD_SECONDS", "300"))
if NOTIFY_LEAD_SECONDS < 0:
    raise RuntimeError("NOTIFY_LEAD_SECONDS cannot be negative.")
# How often the background scheduler re-checks every org's queue.
SCHEDULER_INTERVAL_SECONDS = int(os.getenv("SCHEDULER_INTERVAL_SECONDS", "10"))
if SCHEDULER_INTERVAL_SECONDS <= 0:
    raise RuntimeError("SCHEDULER_INTERVAL_SECONDS must be greater than zero.")
# Delivery channel for the alert. "console" = simulated SMS printed to the
# server log; an in-app notification is always stored either way.
NOTIFICATION_CHANNEL = os.getenv("NOTIFICATION_CHANNEL", "console")

# True when session cookies are liable to be blocked by the browser context
# (plain HTTP, or a cross-site iframe without Secure cookies). Used to tell
# "wrong password" apart from "your browser refused the session cookie".
SERVING_INSECURE = not SECURE_COOKIES

# Fully sandboxed preview frames (sandbox="allow-scripts", opaque origin)
# refuse *all* cookies, no matter the SameSite/Secure flags. In that case the
# app carries the signed session token in the URL (?s=...) and the client shim
# keeps it on links, forms, redirects and live streams. Enabled automatically
# on hosted previews; set FORCE_URL_SESSIONS=false to opt out, or =true to
# force it anywhere (e.g. testing a cookie-less browser locally).
_force_env = os.getenv("FORCE_URL_SESSIONS", "").lower()
FORCE_URL_SESSIONS = _force_env in ("1", "true", "yes") or (_force_env == "" and HOSTED_HTTPS)
ALLOW_OPAQUE_ORIGIN_AUTH = os.getenv("ALLOW_OPAQUE_ORIGIN_AUTH", "").lower() in (
    "1",
    "true",
    "yes",
)
