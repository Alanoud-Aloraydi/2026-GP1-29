"""HTTP transport protections: bounded request bodies and browser security headers."""

from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})


class RequestBodyLimit:
    """Bound request bodies, including chunked uploads."""

    def __init__(self, app: ASGIApp, max_bytes: int = 65536) -> None:
        """Bind the downstream application and a positive byte limit."""
        if max_bytes < 1:
            raise ValueError("Request body limit must be positive.")
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Reject oversized bodies before application handlers run."""
        if scope["type"] != "http" or scope["method"] not in BODY_METHODS:
            await self.app(scope, receive, send)
            return
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_bytes:
                await JSONResponse({"detail": "Request body is too large."}, status_code=413)(
                    scope, receive, send
                )
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        replayed = False

        async def replay() -> Message:
            """Deliver the bounded request body to downstream handlers once."""
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, replay, send)


def install_security_headers(app: FastAPI, secure_cookie: bool) -> None:
    """Apply browser isolation and transport headers to every response."""

    @app.middleware("http")
    async def security_headers(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """Apply browser isolation and configured HTTPS transport policy."""
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        if request.url.path not in {"/docs", "/redoc", "/docs/oauth2-redirect"}:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self'; "
                "style-src 'self'; img-src 'self' data:; "
                "connect-src 'self'; frame-ancestors 'none'; "
                "object-src 'none'; base-uri 'self'; "
                "form-action 'self'"
            )
        # Pages and the modules they import carry no version in every URL,
        # so the browser must revalidate them rather than guess a lifetime.
        # Responses that set their own policy, such as no-store, keep it.
        response.headers.setdefault("Cache-Control", "no-cache")
        if secure_cookie:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response
