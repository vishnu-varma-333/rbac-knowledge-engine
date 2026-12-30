"""Request ids, the body limit, the access log and the last line of defence against leaks.

Plain ASGI, and unhandled errors are answered here: Starlette's own handler re-raises them,
and the server would then log a traceback that can quote document or query text.
"""

import json
import logging
import time
import uuid
from collections.abc import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rbac_api import logs
from rbac_api.errors import MESSAGES, code_for


def error_body(request_id: str, code: str) -> dict[str, object]:
    return {"request_id": request_id, "error": {"code": code, "message": MESSAGES[code][1]}}


class RequestMiddleware:
    def __init__(self, app: ASGIApp, body_limit: Callable[[str], int]) -> None:
        self.app = app
        self.body_limit = body_limit
        """path -> the largest body accepted there."""

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # Ours, not the client's: a supplied id could forge log lines.
        request_id = uuid.uuid4().hex
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        started = time.perf_counter()
        status = 0

        async def reply(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [
                    *message.get("headers", []),
                    (b"x-request-id", request_id.encode()),
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ]
            await send(message)

        async def fail(code: str) -> None:
            state["error"] = code
            body = json.dumps(error_body(request_id, code)).encode()
            await reply(
                {
                    "type": "http.response.start",
                    "status": MESSAGES[code][0],
                    "headers": [(b"content-type", b"application/json")],
                }
            )
            await reply({"type": "http.response.body", "body": body})

        try:
            body = bytearray()
            limit = self.body_limit(scope["path"])
            more = True
            while more:
                message = await receive()
                if message["type"] != "http.request":
                    return  # the client went away
                body.extend(message.get("body", b""))
                more = message.get("more_body", False)
                if len(body) > limit:
                    await fail("PAYLOAD_TOO_LARGE")
                    return
            replayed = False

            async def replay() -> Message:
                nonlocal replayed
                if replayed:
                    return await receive()
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            await self.app(scope, replay, reply)
        except Exception as error:
            logs.event(
                "request_failed",
                logging.ERROR,
                request_id=request_id,
                error_type=type(error).__name__,
            )
            if not status:
                await fail(code_for(error))
        finally:
            logs.event(
                "request",
                request_id=request_id,
                method=scope["method"],
                # The route's template: a raw path is whatever the caller typed.
                route=getattr(scope.get("route"), "path", None),
                status=status,
                ms=round((time.perf_counter() - started) * 1000, 1),
                tenant_id=state.get("tenant_id"),
                user_id=state.get("user_id"),
                outcome=state.get("outcome"),
                error=state.get("error"),
            )
