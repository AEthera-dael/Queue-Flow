"""Jinja2 environment shared by every page."""
from __future__ import annotations

import math
import json

from fastapi.templating import Jinja2Templates

from . import config

templates = Jinja2Templates(directory=str(config.BASE_DIR / "templates"))


def minutes_up(seconds) -> int:
    """Round seconds up to whole minutes, never below 0 (Jinja // floors at -1)."""
    return max(0, math.ceil((seconds or 0) / 60))


def json_for_script(value) -> str:
    """Serialize JSON without allowing data to terminate an inline script tag."""
    return (
        json.dumps(value, ensure_ascii=True)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


templates.env.globals["APP_NAME"] = config.APP_NAME
templates.env.globals["NOTIFY_LEAD_SECONDS"] = config.NOTIFY_LEAD_SECONDS
def asset_version(filename: str) -> str:
    """Short cache-busting stamp from the file's mtime.

    Guarantees browsers fetch fresh CSS/JS after a deploy instead of running a
    stale stylesheet against new HTML (which is what made the profile menu
    render unstyled).
    """
    path = config.BASE_DIR / "static" / filename
    try:
        return str(int(path.stat().st_mtime))
    except OSError:
        return "1"


templates.env.globals["minutes_up"] = minutes_up
templates.env.globals["FORCE_URL_SESSIONS"] = config.FORCE_URL_SESSIONS
templates.env.globals["asset_version"] = asset_version
templates.env.globals["json_for_script"] = json_for_script
