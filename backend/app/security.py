"""Protection for a local app with no login (spec Section 20a).

CORS alone only stops other websites from reading responses; a browser will still
deliver some of their requests. This refuses them before they reach a route.
"""

from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.errors import error_response

ALLOWED_ORIGIN = "http://localhost:3000"
ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1"})
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class LocalOnlyMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            host = headers.get("host", "").split(":")[0].lower()
            origin = headers.get("origin")
            refusal = None
            if host not in ALLOWED_HOSTS:
                refusal = error_response(400, "host_not_allowed", "Host not allowed")
            elif scope["method"] in MUTATING_METHODS and origin not in (None, ALLOWED_ORIGIN):
                refusal = error_response(403, "origin_not_allowed", "Origin not allowed")
            if refusal:
                await refusal(scope, receive, send)
                return
        await self.app(scope, receive, send)
