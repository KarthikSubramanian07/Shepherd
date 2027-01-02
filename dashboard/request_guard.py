"""
Who may talk to the dashboard.

The dashboard has no login: it can start goals and approve gates, and it relies on
being bound to localhost. That does not keep web pages out — any site open in a
browser on this machine (including pages the agent itself is browsing) can send
requests to localhost, and by re-pointing its own DNS name at 127.0.0.1 it can even
read the answers. So every HTTP and WebSocket request must name a host we serve and,
when a browser says which site it comes from, a site we trust.

Requests without an Origin (curl, the agent's forwarder, the Next.js proxy) pass.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
LOCAL_ORIGIN_RE = r"https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?"


def _hostname(netloc: str) -> str:
    try:
        return (urlsplit(f"//{netloc}").hostname or "").rstrip(".")
    except ValueError:
        return ""


class RequestGuard:
    def __init__(self, app, allowed_origins=(), allowed_hosts=()) -> None:
        self.app = app
        self._origins = {o.rstrip("/").lower() for o in allowed_origins}
        self._hosts = (
            _LOCAL_HOSTS
            | {_hostname(urlsplit(o).netloc) for o in allowed_origins}
            | {h.lower() for h in allowed_hosts}
        ) - {""}

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        reason = self._refusal(Headers(scope=scope), scope["path"])
        if reason is None:
            await self.app(scope, receive, send)
        elif scope["type"] == "websocket":
            await receive()   # websocket.connect; closing before accept answers 403
            await send({"type": "websocket.close", "code": 4403, "reason": reason})
        else:
            await JSONResponse({"error": reason}, status_code=403)(scope, receive, send)

    def _refusal(self, headers: Headers, path: str) -> str | None:
        if _hostname(headers.get("host", "")) not in self._hosts:
            return "unknown host (list it in DASHBOARD_ALLOWED_HOSTS)"
        origin = headers.get("origin")
        if origin is not None:
            if re.fullmatch(LOCAL_ORIGIN_RE, origin) or origin.lower() in self._origins:
                return None
            return "origin not allowed (list it in CORS_ALLOW_ORIGINS)"
        # Browsers send no Origin for plain GETs such as <img> or a link, but some
        # GETs here have side effects (/api/intent/next takes a goal off the queue).
        if path.startswith("/api/") and headers.get("sec-fetch-site") == "cross-site":
            return "cross-site request"
        return None
