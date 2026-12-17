"""Authentication middleware for the internal MCP /tools endpoint.

Rejects any request under ``/tools`` that lacks the correct ``X-Internal-Token``
header. If ``MCP_INTERNAL_TOKEN`` is not configured (empty), all ``/tools``
requests are rejected — the endpoint is never open by default.

This is a raw ASGI middleware (not Starlette ``BaseHTTPMiddleware``) so that
streaming SSE responses from the mounted MCP app pass through untouched.
"""

import json
import logging

from app.config import get_settings

logger = logging.getLogger(__name__)

MCP_PATH_PREFIX = "/tools"
MCP_HEADER = "x-internal-token"


async def _send_forbidden(send) -> None:
    """Send a 403 JSON response directly via ASGI send."""
    body = json.dumps(
        {"detail": "Forbidden: invalid or missing MCP token"}
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 403,
            "headers": [[b"content-type", b"application/json"]],
        }
    )
    await send(
        {
            "type": "http.response.body",
            "body": body,
        }
    )


class MCPAuthMiddleware:
    """ASGI middleware that requires a secret header for /tools paths.

    Passes through to the next app unchanged for authorized requests, so
    streaming responses (SSE, messages) are not buffered or wrapped.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or not scope.get("path", "").startswith(
            MCP_PATH_PREFIX
        ):
            await self.app(scope, receive, send)
            return

        settings = get_settings()
        expected_token = settings.mcp_internal_token.strip()

        # Reject everything if no token is configured.
        if not expected_token:
            logger.warning("MCP_INTERNAL_TOKEN not configured; rejecting /tools request.")
            await _send_forbidden(send)
            return

        headers = dict(scope.get("headers", []))
        provided_token = headers.get(MCP_HEADER.encode(), b"").decode()

        if not provided_token or provided_token != expected_token:
            logger.warning("Forbidden MCP access attempt to %s", scope.get("path"))
            await _send_forbidden(send)
            return

        await self.app(scope, receive, send)
