"""Tests for the internal MCP tool server, auth middleware, and fail-closed gateway."""

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure backend/src is importable
BACKEND_SRC = str(Path(__file__).resolve().parents[1] / "src")
if BACKEND_SRC not in sys.path:
    sys.path.insert(0, BACKEND_SRC)

os.environ.setdefault("DATABASE_URL", "mock")
os.environ.setdefault("E2B_API_KEY", "test-e2b-key")
os.environ.setdefault("MCP_INTERNAL_TOKEN", "test-internal-token-1234567890abcdef")

# pyrefly: ignore[missing-import]
import pytest
# pyrefly: ignore[missing-import]
from fastapi import FastAPI
from fastapi.testclient import TestClient
# pyrefly: ignore[missing-import]
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app.config import get_settings
from app.tools.mcp_auth import MCPAuthMiddleware, MCP_HEADER
from app.tools.repo_tools_server import (
    compute_risk_score_fn,
    mcp_app,
    parse_test_output_fn,
)
from app.tools.tool_gateway import MCPToolError, call_mcp_tool, mcp_compute_risk_score, mcp_parse_test_output


# ---------------------------------------------------------------------------
# parse_test_output_fn / compute_risk_score_fn (pure functions, unchanged)
# ---------------------------------------------------------------------------

def test_parse_test_output_fn_passes():
    result = parse_test_output_fn("5 passed, 2 failed in 1.2s")
    assert result["status"] == "failed"
    assert result["passed"] == 5
    assert result["failed"] == 2


def test_parse_test_output_fn_empty():
    result = parse_test_output_fn("")
    assert result["status"] == "failed"
    assert result["errors"] == 1


def test_compute_risk_score_fn_high_risk():
    result = compute_risk_score_fn(
        files_changed=["src/auth/password.py", "src/config.py"],
        diff_lines=600,
        touches_core_logic=True,
        test_coverage_delta=-10.0,
    )
    assert result["is_high_risk"] is True
    assert result["risk_score"] >= 0.7
    assert len(result["risk_factors"]) > 0


def test_compute_risk_score_fn_low_risk():
    result = compute_risk_score_fn(
        files_changed=["src/utils/helper.py"],
        diff_lines=10,
        touches_core_logic=False,
        test_coverage_delta=0.0,
    )
    assert result["is_high_risk"] is False
    assert result["risk_score"] < 0.7


# ---------------------------------------------------------------------------
# MCP auth middleware
# ---------------------------------------------------------------------------

def _make_app():
    app = FastAPI()

    async def sse_endpoint(request):
        return PlainTextResponse("mcp-sse")

    async def other_endpoint(request):
        return PlainTextResponse("ok")

    app.router.add_route("/tools/mcp/sse", sse_endpoint, methods=["GET"])
    app.router.add_route("/other", other_endpoint, methods=["GET"])
    app.add_middleware(MCPAuthMiddleware)
    return app


def test_mcp_auth_allows_with_valid_token():
    app = _make_app()
    client = TestClient(app)
    resp = client.get(
        "/tools/mcp/sse",
        headers={MCP_HEADER: "test-internal-token-1234567890abcdef"},
    )
    assert resp.status_code == 200


def test_mcp_auth_denies_without_token():
    app = _make_app()
    client = TestClient(app)
    resp = client.get("/tools/mcp/sse")
    assert resp.status_code == 403


def test_mcp_auth_denies_with_wrong_token():
    app = _make_app()
    client = TestClient(app)
    resp = client.get("/tools/mcp/sse", headers={MCP_HEADER: "wrong-token"})
    assert resp.status_code == 403


def test_mcp_auth_allows_non_tools_paths_without_token():
    app = _make_app()
    client = TestClient(app)
    resp = client.get("/other")
    assert resp.status_code == 200


def test_mcp_auth_rejects_when_token_empty():
    """When MCP_INTERNAL_TOKEN is empty, all /tools requests are rejected."""
    from app.config import Settings

    # Temporarily override settings to have empty token
    empty_settings = Settings(env="development", mcp_internal_token="")
    app = FastAPI()

    async def sse_endpoint(request):
        return PlainTextResponse("mcp-sse")

    app.router.add_route("/tools/mcp/sse", sse_endpoint, methods=["GET"])
    app.add_middleware(MCPAuthMiddleware)

    # Patch get_settings to return empty-token settings
    with patch("app.tools.mcp_auth.get_settings", return_value=empty_settings):
        client = TestClient(app)
        resp = client.get("/tools/mcp/sse")
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# call_mcp_tool / wrappers (mocked transport)
# ---------------------------------------------------------------------------

class FakeSession:
    """Fake ClientSession that simulates MCP call_tool behavior."""

    def __init__(self, should_fail=False, should_timeout=False, return_value=None, is_error=False):
        self.should_fail = should_fail
        self.should_timeout = should_timeout
        self.return_value = return_value or {}
        self.is_error = is_error
        self.called_tools = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def initialize(self):
        return None

    async def call_tool(self, name, arguments):
        self.called_tools.append((name, arguments))
        if self.should_timeout:
            raise asyncio.TimeoutError("simulated timeout")
        if self.should_fail:
            raise RuntimeError("simated MCP failure")
        return SimpleNamespace(
            structured_content=self.return_value,
            is_error=self.is_error,
        )


class FakeSSEContext:
    """Fake sse_client context manager."""

    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return (self.session, self.session)  # read, write streams

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
async def test_call_mcp_tool_success():
    session = FakeSession(return_value={"risk_score": 0.4, "is_high_risk": False, "risk_factors": []})
    with patch("app.tools.tool_gateway.sse_client", return_value=FakeSSEContext(session)), \
         patch("app.tools.tool_gateway.ClientSession") as mock_cs:
        mock_cs.return_value.__aenter__.return_value = session
        result = await call_mcp_tool("compute_risk_score", {"files_changed": [], "diff_lines": 10})
    assert result["risk_score"] == 0.4
    assert session.called_tools[0][0] == "compute_risk_score"


@pytest.mark.asyncio
async def test_call_mcp_tool_timeout_raises():
    session = FakeSession(should_timeout=True)
    with patch("app.tools.tool_gateway.sse_client", return_value=FakeSSEContext(session)), \
         patch("app.tools.tool_gateway.ClientSession") as mock_cs:
        mock_cs.return_value.__aenter__.return_value = session
        with pytest.raises(MCPToolError, match="timed out"):
            await call_mcp_tool("compute_risk_score", {"files_changed": [], "diff_lines": 10})


@pytest.mark.asyncio
async def test_call_mcp_tool_failure_raises():
    session = FakeSession(should_fail=True)
    with patch("app.tools.tool_gateway.sse_client", return_value=FakeSSEContext(session)), \
         patch("app.tools.tool_gateway.ClientSession") as mock_cs:
        mock_cs.return_value.__aenter__.return_value = session
        with pytest.raises(MCPToolError, match="failed"):
            await call_mcp_tool("compute_risk_score", {"files_changed": [], "diff_lines": 10})


# ---------------------------------------------------------------------------
# Fail-closed wrappers
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_compute_risk_score_success():
    with patch("app.tools.tool_gateway.call_mcp_tool", AsyncMock(return_value={
        "risk_score": 0.3, "is_high_risk": False, "risk_factors": []
    })):
        result = await mcp_compute_risk_score(files_changed=["src/utils.py"], diff_lines=10)
    assert result["risk_score"] == 0.3
    assert result["is_high_risk"] is False


@pytest.mark.asyncio
async def test_mcp_compute_risk_score_fail_closed():
    with patch("app.tools.tool_gateway.call_mcp_tool", AsyncMock(side_effect=MCPToolError("down"))):
        result = await mcp_compute_risk_score(files_changed=["src/utils.py"], diff_lines=10)
    # Fail-closed: maximum risk
    assert result["risk_score"] == 1.0
    assert result["is_high_risk"] is True
    assert "unavailable" in " ".join(result["risk_factors"]).lower()


@pytest.mark.asyncio
async def test_mcp_parse_test_output_success():
    with patch("app.tools.tool_gateway.call_mcp_tool", AsyncMock(return_value={
        "status": "passed", "passed": 3, "failed": 0, "errors": 0, "summary": "3 passed", "failures": []
    })):
        result = await mcp_parse_test_output("3 passed in 0.5s")
    assert result["status"] == "passed"
    assert result["passed"] == 3


@pytest.mark.asyncio
async def test_mcp_parse_test_output_fail_closed():
    with patch("app.tools.tool_gateway.call_mcp_tool", AsyncMock(side_effect=MCPToolError("down"))):
        result = await mcp_parse_test_output("some output")
    # Fail-closed: "tests not passed"
    assert result["summary"] == "tests not passed"
    assert result["status"] == "failed"
    assert result["passed"] == 0


@pytest.mark.asyncio
async def test_mcp_compute_risk_score_equals_direct_function():
    """Gateway result matches the direct function result when the MCP call succeeds."""
    expected = compute_risk_score_fn(
        files_changed=["src/auth/password.py"],
        diff_lines=200,
        touches_core_logic=True,
        test_coverage_delta=-2.0,
    )
    with patch("app.tools.tool_gateway.call_mcp_tool", AsyncMock(return_value=expected)):
        result = await mcp_compute_risk_score(
            files_changed=["src/auth/password.py"],
            diff_lines=200,
            touches_core_logic=True,
            test_coverage_delta=-2.0,
        )
    assert result == expected


@pytest.mark.asyncio
async def test_mcp_parse_test_output_equals_direct_function():
    """Gateway result matches the direct function result when the MCP call succeeds."""
    expected = parse_test_output_fn("10 passed, 1 failed in 2.0s")
    with patch("app.tools.tool_gateway.call_mcp_tool", AsyncMock(return_value=expected)):
        result = await mcp_parse_test_output("10 passed, 1 failed in 2.0s")
    assert result == expected


# ---------------------------------------------------------------------------
# Documented audit gaps (known behavior, tracked as separate fixes)
# ---------------------------------------------------------------------------

def test_compute_risk_score_small_auth_change_below_threshold():
    """Audit gap: a small change to an auth file scores 0.65, below the 0.7 HITL threshold.

    This is a known scoring gap — a small (50-line) change to src/auth/password.py
    with core-logic flag still lands at 0.65, which does NOT trigger human review.
    Tracked as a separate fix; this test documents the current behavior so it is
    not accidentally "fixed" by a refactor.
    """
    result = compute_risk_score_fn(
        files_changed=["src/auth/password.py"],
        diff_lines=50,
        touches_core_logic=True,
        test_coverage_delta=0.0,
    )
    assert result["risk_score"] == 0.65
    assert result["is_high_risk"] is False


# ---------------------------------------------------------------------------
# verify_node / route_after_verify: "tests not passed" consumes retries, ends at HITL
# ---------------------------------------------------------------------------

def test_route_after_verify_tests_not_passed_at_max_attempts_routes_hitl():
    """Repeated MCP test-parser failures consume retries and end at human review."""
    from app.agents.routing import route_after_verify

    state = {
        "test_results": {"status": "failed", "summary": "tests not passed"},
        "test_attempts": 3,
        "max_test_attempts": 3,
    }
    assert route_after_verify(state) == "hitl"


def test_route_after_verify_tests_not_passed_under_max_routes_supervisor():
    """Under max attempts, 'tests not passed' goes back to supervisor (retry loop)."""
    from app.agents.routing import route_after_verify

    state = {
        "test_results": {"status": "failed", "summary": "tests not passed"},
        "test_attempts": 1,
        "max_test_attempts": 3,
    }
    assert route_after_verify(state) == "supervisor"


@pytest.mark.asyncio
async def test_mcp_compute_risk_score_timeout_fail_closed():
    """Wrapper fails closed to high risk when call_mcp_tool raises MCPToolError (e.g. timeout)."""
    with patch(
        "app.tools.tool_gateway.call_mcp_tool",
        AsyncMock(side_effect=MCPToolError("timed out")),
    ):
        result = await mcp_compute_risk_score(files_changed=["src/utils.py"], diff_lines=10)
    assert result["risk_score"] == 1.0
    assert result["is_high_risk"] is True
    assert "unavailable" in " ".join(result["risk_factors"]).lower()


@pytest.mark.asyncio
async def test_mcp_parse_test_output_timeout_fail_closed():
    """Wrapper fails closed to 'tests not passed' when call_mcp_tool raises MCPToolError."""
    with patch(
        "app.tools.tool_gateway.call_mcp_tool",
        AsyncMock(side_effect=MCPToolError("timed out")),
    ):
        result = await mcp_parse_test_output("some output")
    assert result["summary"] == "tests not passed"
    assert result["status"] == "failed"
    assert result["passed"] == 0


# ---------------------------------------------------------------------------
# reviewer_node / verify_node integration (mocked wrappers)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reviewer_node_uses_mcp_wrapper_high_risk_routes_hitl():
    from app.agents.nodes import reviewer_node

    with patch("app.agents.nodes.mcp_compute_risk_score", AsyncMock(return_value={
        "risk_score": 0.85,
        "is_high_risk": True,
        "risk_factors": ["Modifies sensitive files: src/auth/password.py"],
    })):
        state = {
            "files_changed": ["src/auth/password.py"],
            "patch_diff": "--- a/src/auth/password.py\n+++ b/src/auth/password.py\n",
        }
        result = await reviewer_node(state)

    assert result["risk_score"] == 0.85
    assert result["hitl_required"] is True
    assert "src/auth/password.py" in " ".join(result["risk_reasons"])


@pytest.mark.asyncio
async def test_reviewer_node_mcp_failure_fail_closed_to_hitl():
    """When the MCP risk wrapper fails closed (max risk), reviewer_node routes to HITL."""
    from app.agents.nodes import reviewer_node

    with patch("app.agents.nodes.mcp_compute_risk_score", AsyncMock(return_value={
        "risk_score": 1.0,
        "is_high_risk": True,
        "risk_factors": ["MCP risk tool unavailable — failing closed to high risk"],
    })):
        state = {
            "files_changed": ["src/utils.py"],
            "patch_diff": "--- a/src/utils.py\n+++ b/src/utils.py\n",
        }
        result = await reviewer_node(state)

    # Fail-closed: risk_score 1.0 >= threshold -> hitl_required True
    assert result["risk_score"] == 1.0
    assert result["hitl_required"] is True


@pytest.mark.asyncio
async def test_verify_node_uses_mcp_wrapper_parse_test_output():
    from app.agents.nodes import verify_node

    fake_run_tests = SimpleNamespace(
        invoke=lambda args: {
            "status": "passed",
            "raw_output": "5 passed in 0.5s",
            "exit_code": 0,
        }
    )
    with patch("app.agents.nodes.mcp_parse_test_output", AsyncMock(return_value={
        "status": "passed", "passed": 5, "failed": 0, "errors": 0, "summary": "5 passed", "failures": []
    })), \
         patch("app.agents.nodes.capture_sandbox_patch", AsyncMock(return_value=({}, "", []))), \
         patch("app.agents.nodes.kill_sandbox", AsyncMock()), \
         patch("app.agents.nodes.run_tests", fake_run_tests):
        state = {
            "sandbox_id": "sbx_test",
            "test_attempts": 1,
            "max_test_attempts": 3,
        }
        result = await verify_node(state)

    assert result["test_results"]["status"] == "passed"


@pytest.mark.asyncio
async def test_verify_node_mcp_failure_fail_closed_to_failed():
    """When the MCP test parser fails closed, verify_node records failed status."""
    from app.agents.nodes import verify_node

    fake_run_tests = SimpleNamespace(
        invoke=lambda args: {
            "status": "passed",
            "raw_output": "5 passed in 0.5s",
            "exit_code": 0,
        }
    )
    with patch("app.agents.nodes.mcp_parse_test_output", AsyncMock(return_value={
        "status": "failed",
        "passed": 0,
        "failed": 0,
        "errors": 1,
        "summary": "tests not passed",
        "failures": ["MCP test tool unavailable — tests not passed"],
    })), \
         patch("app.agents.nodes.capture_sandbox_patch", AsyncMock(return_value=({}, "", []))), \
         patch("app.agents.nodes.kill_sandbox", AsyncMock()), \
         patch("app.agents.nodes.run_tests", fake_run_tests):
        state = {
            "sandbox_id": "sbx_test",
            "test_attempts": 1,
            "max_test_attempts": 3,
        }
        result = await verify_node(state)

    # Fail-closed: "tests not passed" -> status failed
    assert result["test_results"]["status"] == "failed"


# ---------------------------------------------------------------------------
# Config production check
# ---------------------------------------------------------------------------

def test_config_requires_mcp_token_in_production():
    from app.config import Settings

    # Non-production with no token: OK
    s = Settings(env="development", mcp_internal_token="")
    assert s.mcp_internal_token == ""

    # Production with no token: should raise
    with pytest.raises(ValueError, match="MCP_INTERNAL_TOKEN"):
        Settings(env="production", mcp_internal_token="")

    # Production with token: OK (also needs allowed_repos)
    s = Settings(
        env="production",
        mcp_internal_token="some-secret-token-at-least-32-chars-long",
        allowed_repos="owner/repo",
    )
    assert s.mcp_internal_token == "some-secret-token-at-least-32-chars-long"
    assert s.allowed_repos == ["owner/repo"]
