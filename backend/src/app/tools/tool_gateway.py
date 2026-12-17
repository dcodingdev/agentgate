"""Client gateway for the internal MCP tools (risk scorer + test parser).

Connects to the MCP server at ``http://127.0.0.1:$PORT/tools/mcp`` over SSE,
sends the ``X-Internal-Token`` secret header, calls a named tool, and returns
the parsed JSON result with a 5-second timeout.

Every error, timeout, or error result raises :class:`MCPToolError`. Two
fail-closed wrappers are provided:

* :func:`mcp_compute_risk_score` — on failure returns score 1.0, high risk,
  with a reason saying the risk tool was unavailable.
* :func:`mcp_parse_test_output` — on failure returns a result whose summary is
  "tests not passed".
"""

import asyncio
import json
import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

# pyrefly: ignore[missing-import]
from mcp.client.sse import sse_client
# pyrefly: ignore[missing-import]
from mcp import ClientSession

from app.config import get_settings

MCP_SSE_PATH = "/sse"
DEFAULT_TIMEOUT = 5.0


class MCPToolError(RuntimeError):
    """Raised when an internal MCP tool call fails, times out, or returns an error."""


def _mcp_base_url() -> str:
    """Build the MCP server base URL from the PORT environment variable."""
    port = os.getenv("PORT", "8000")
    return f"http://127.0.0.1:{port}/tools/mcp"


def _extract_json(result: Any) -> Dict[str, Any]:
    """Extract a structured dict from an MCP CallToolResult.

    MCP 2.x wraps ``structured_content`` in ``{"result": {...}}``. Prefers
    unwrapping that, then falls back to parsing the first text content block
    as JSON. Raises MCPToolError if no usable JSON can be extracted.
    """
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        inner = structured.get("result", structured)
        if isinstance(inner, dict):
            return inner

    content = getattr(result, "content", None)
    if content:
        for item in content:
            text = getattr(item, "text", None)
            if text:
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                except (json.JSONDecodeError, TypeError):
                    pass

    is_error = getattr(result, "is_error", False)
    if is_error:
        raise MCPToolError(f"MCP tool returned an error: {result!r}")

    raise MCPToolError(f"MCP tool returned no usable JSON result: {result!r}")


async def call_mcp_tool(tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """Connect to the MCP server, call a named tool, and return the parsed JSON.

    A new SSE session is opened for each call. The secret header
    ``X-Internal-Token`` is sent. The call has a 5-second timeout.

    Raises :class:`MCPToolError` on connection failure, timeout, or any
    non-JSON/error result.
    """
    settings = get_settings()
    token = settings.mcp_internal_token.strip()
    headers = {"X-Internal-Token": token} if token else {}
    sse_url = f"{_mcp_base_url()}{MCP_SSE_PATH}"

    try:
        async with sse_client(sse_url, headers=headers) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                result = await asyncio.wait_for(
                    session.call_tool(tool_name, arguments),
                    timeout=DEFAULT_TIMEOUT,
                )
                return _extract_json(result)
    except asyncio.TimeoutError as exc:
        raise MCPToolError(
            f"MCP tool {tool_name!r} timed out after {DEFAULT_TIMEOUT}s"
        ) from exc
    except MCPToolError:
        raise
    except Exception as exc:
        raise MCPToolError(f"MCP tool {tool_name!r} failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Fail-closed wrappers — use the same result keys as the underlying functions.
# ---------------------------------------------------------------------------

async def mcp_compute_risk_score(
    files_changed: List[str],
    diff_lines: int,
    touches_core_logic: bool = False,
    test_coverage_delta: float = 0.0,
) -> Dict[str, Any]:
    """Compute risk score via MCP.

    Same keys as :func:`compute_risk_score_fn`: ``risk_score``, ``is_high_risk``,
    ``risk_factors``. On failure, returns score 1.0 (high risk) with a reason
    saying the risk tool was unavailable — fail-closed to human approval.
    """
    try:
        return await call_mcp_tool(
            "compute_risk_score",
            {
                "files_changed": files_changed,
                "diff_lines": diff_lines,
                "touches_core_logic": touches_core_logic,
                "test_coverage_delta": test_coverage_delta,
            },
        )
    except MCPToolError:
        logger.warning("compute_risk_score MCP call failed; failing closed to high risk.")
        return {
            "risk_score": 1.0,
            "is_high_risk": True,
            "risk_factors": [
                "MCP risk tool unavailable — failing closed to high risk"
            ],
        }


async def mcp_parse_test_output(raw_output: str) -> Dict[str, Any]:
    """Parse test suite output via MCP.

    Same keys as :func:`parse_test_output_fn`: ``status``, ``passed``,
    ``failed``, ``errors``, ``summary``, ``failures``. On failure, returns a
    result whose ``summary`` is "tests not passed" — fail-closed so the run is
    routed to human approval.
    """
    try:
        return await call_mcp_tool(
            "parse_test_output",
            {"raw_output": raw_output},
        )
    except MCPToolError:
        logger.warning("parse_test_output MCP call failed; failing closed to 'tests not passed'.")
        return {
            "status": "failed",
            "passed": 0,
            "failed": 0,
            "errors": 1,
            "summary": "tests not passed",
            "failures": ["MCP test tool unavailable — tests not passed"],
        }
