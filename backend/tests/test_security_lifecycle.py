"""Verification tests for per-run token isolation, MCP removal, tokenless sandbox, and failure safety."""

import asyncio
import base64
import json
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# pyrefly: ignore[missing-import]
import httpx
# pyrefly: ignore[missing-import]
import pytest

# Ensure backend/src is importable and run in isolated mock DB mode
BACKEND_SRC = str(Path(__file__).resolve().parents[1] / "src")
if BACKEND_SRC not in sys.path:
    sys.path.insert(0, BACKEND_SRC)

os.environ.setdefault("DATABASE_URL", "mock")
os.environ.setdefault("E2B_API_KEY", "test-e2b-key")

from app.agents.nodes import pr_agent_node, verify_node
from app.execution import e2b_sandbox
from app.services.agent_service import AgentService
from app.tools.mcp_client import MultiServerMCPClient
from app.tools.token_store import TokenStore, token_store
from app.utils.redaction import SecretRedactingFilter, redact_secrets


def test_token_store_isolation_repr_and_clear():
    store = TokenStore()
    store.set("run_1", "github_pat_secret_one_123456")
    store.set("run_2", "ghp_secret_two_abcdef123456")

    assert store.get("run_1") == "github_pat_secret_one_123456"
    assert store.get("run_2") == "ghp_secret_two_abcdef123456"
    assert "secret" not in repr(store)
    assert "github_pat" not in repr(store)

    store.clear("run_1")
    assert store.get("run_1") is None
    assert store.get("run_2") == "ghp_secret_two_abcdef123456"


def test_unknown_mcp_server_raises_value_error():
    client = MultiServerMCPClient()
    client.connect_all_sync()

    assert "filesystem" not in client.connected_servers

    with pytest.raises(ValueError, match="Unknown tool server: 'filesystem'"):
        client.call_tool_sync("filesystem", "read_file", {"path": "README.md"})

    with pytest.raises(ValueError, match="Unknown tool server: 'filesystem'"):
        asyncio.run(client.call_tool("filesystem", "read_file", {"path": "README.md"}))


def test_concurrent_runs_use_distinct_tokens_and_clear_on_finish():
    async def _run():
        token_store.clear("run_alpha")
        token_store.clear("run_beta")

        client = MultiServerMCPClient()
        client.connect_all_sync()

        seen_auth_headers = {}

        class FakeAsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None, **kwargs):
                auth = (headers or {}).get("Authorization")
                if "run-alpha" in url:
                    seen_auth_headers["alpha"] = auth
                    await asyncio.sleep(0.02)
                elif "run-beta" in url:
                    seen_auth_headers["beta"] = auth
                req = httpx.Request("GET", url)
                return httpx.Response(200, json={"number": 1, "title": "T", "body": "B", "labels": []}, request=req)

        token_store.set("run_alpha", "github_pat_alpha_token_11111")
        token_store.set("run_beta", "ghp_beta_token_22222222222")

        with patch("httpx.AsyncClient", FakeAsyncClient):
            await asyncio.gather(
                client.call_tool("github", "get_issue", {"repo": "org/run-alpha", "issue_id": 1, "thread_id": "run_alpha"}),
                client.call_tool("github", "get_issue", {"repo": "org/run-beta", "issue_id": 1, "thread_id": "run_beta"}),
            )

        assert seen_auth_headers["alpha"] == "Bearer github_pat_alpha_token_11111"
        assert seen_auth_headers["beta"] == "Bearer ghp_beta_token_22222222222"

        token_store.clear("run_alpha")
        token_store.clear("run_beta")
        assert token_store.get("run_alpha") is None
        assert token_store.get("run_beta") is None

    asyncio.run(_run())


def test_checkpoint_and_execute_graph_excludes_token_and_clears_store():
    async def _run():
        service = AgentService()
        saved_checkpoints = []

        class FakeGraph:
            async def astream(self, state_input, config=None, stream_mode=None):
                saved_checkpoints.append(json.dumps(state_input, default=str))
                yield {"guardrail": {"status": "paused_hitl", "messages": []}}

            async def aget_state(self, config):
                return SimpleNamespace(next=("hitl",), values={"status": "paused_hitl", "risk_score": 0.85})

        with (
            patch("app.services.agent_service.get_graph", return_value=FakeGraph()),
            patch("app.services.agent_service.save_run_metadata", AsyncMock()),
            patch("app.services.agent_service.get_run_metadata", AsyncMock(return_value=SimpleNamespace(status="running", risk_score=0.0, pr_url=None, error_message=None))),
        ):
            thread_id = await service.start_run(
                issue_url="https://github.com/org/repo/issues/1",
                repo="org/repo",
                github_token="github_pat_supersecret_token_999",
            )
            assert token_store.get(thread_id) == "github_pat_supersecret_token_999"
            await service.active_tasks[thread_id]

        # Token must be cleared after graph pauses/stops AND never stored in checkpoint input
        assert token_store.get(thread_id) is None
        assert all("github_pat_" not in c for c in saved_checkpoints)

    asyncio.run(_run())


def test_sandbox_receives_no_tokens_and_kills_before_hitl():
    async def _run():
        e2b_sandbox._active_sandboxes.clear()
        e2b_sandbox._initialized_sandboxes.clear()

        commands_executed = []
        written_files = {}
        killed_flag = {"killed": False}

        class FakeFiles:
            def write(self, path, data):
                written_files[path] = data

            def read(self, path, format="bytes"):
                if path == "/repo/scripts/run.sh":
                    return b"#!/bin/sh\necho ok\n"
                return b"def fixed():\n    return True\n"

        class FakeCommands:
            def run(self, cmd, timeout=120):
                commands_executed.append(cmd)
                if "git diff --cached --raw" in cmd:
                    stdout = (
                        ":100644 100644 0000000 1111111 M\tsrc/app.py\n"
                        ":000000 100755 0000000 2222222 A\tscripts/run.sh\n"
                        ":100644 000000 3333333 0000000 D\told.py\n"
                    )
                    return SimpleNamespace(exit_code=0, stdout=stdout, stderr="")
                if "git diff --cached --no-renames" in cmd:
                    return SimpleNamespace(exit_code=0, stdout="--- a/src/app.py\n+++ b/src/app.py\n", stderr="")
                return SimpleNamespace(exit_code=0, stdout="", stderr="")

        fake_sbx = SimpleNamespace(
            sandbox_id="sbx_test_123",
            files=FakeFiles(),
            commands=FakeCommands(),
            kill=lambda: killed_flag.__setitem__("killed", True),
        )

        class FakeSandboxCls:
            @staticmethod
            def create(**kwargs):
                assert kwargs.get("timeout") == e2b_sandbox.SANDBOX_MAX_LIFETIME_SECONDS
                return fake_sbx

        with patch.object(e2b_sandbox, "_get_e2b_sandbox_class", return_value=FakeSandboxCls):
            sid = await e2b_sandbox.create_sandbox(
                repo="org/repo",
                tarball_bytes=b"fake-tar-gz-bytes",
            )
            assert sid == "sbx_test_123"
            assert "/tmp/repo.tar.gz" in written_files

            # Assert zero tokens entered any sandbox command
            for cmd in commands_executed:
                assert "github_pat_" not in cmd
                assert "ghp_" not in cmd
                assert "x-access-token" not in cmd

            # Run verify_node passing -> captures patch_files & immediately kills sandbox
            with patch(
                "app.agents.nodes.run_tests",
                SimpleNamespace(invoke=lambda args: {"status": "passed", "summary": "1 passed"}),
            ), patch(
                "app.agents.nodes.mcp_parse_test_output",
                AsyncMock(return_value={
                    "status": "passed",
                    "passed": 1,
                    "failed": 0,
                    "errors": 0,
                    "summary": "1 passed",
                }),
            ):
                result = await verify_node(
                    {
                        "sandbox_id": sid,
                        "test_attempts": 1,
                        "max_test_attempts": 3,
                    }
                )

        assert killed_flag["killed"] is True
        assert result["sandbox_id"] is None
        assert result["patch_files"]["src/app.py"]["status"] == "M"
        assert result["patch_files"]["scripts/run.sh"]["mode"] == "100755"
        assert result["patch_files"]["old.py"] == {"status": "D", "mode": "100644"}
        assert "src/app.py" in result["files_changed"]

    asyncio.run(_run())


def test_patch_capture_rejects_oversized_patch():
    async def _run():
        e2b_sandbox._active_sandboxes.clear()

        class BigFiles:
            def read(self, path, format="bytes"):
                return b"x" * (600 * 1024)

        class BigCommands:
            def run(self, cmd, timeout=120):
                if "git diff --cached --raw" in cmd:
                    return SimpleNamespace(exit_code=0, stdout=":100644 100644 0 1 A\thuge.bin\n", stderr="")
                return SimpleNamespace(exit_code=0, stdout="", stderr="")

        e2b_sandbox._active_sandboxes["sbx_big"] = SimpleNamespace(
            files=BigFiles(),
            commands=BigCommands(),
            kill=lambda: None,
        )

        with pytest.raises(e2b_sandbox.E2BSandboxError, match="exceeds maximum allowed limit"):
            await e2b_sandbox.capture_sandbox_patch("sbx_big")

        e2b_sandbox._active_sandboxes.clear()

    asyncio.run(_run())


def test_git_data_api_pr_push_and_422_failure_opens_no_pr():
    async def _run():
        client = MultiServerMCPClient()
        client.connect_all_sync()
        token_store.set("run_pr_test", "github_pat_pr_test_token")

        posted_urls = []

        class FailingCommitClient:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None, **kwargs):
                req = httpx.Request("GET", url)
                if url.endswith("/git/ref/heads/main"):
                    return httpx.Response(200, json={"object": {"sha": "base_sha_1"}}, request=req)
                if url.endswith("/git/commits/base_sha_1"):
                    return httpx.Response(200, json={"tree": {"sha": "tree_sha_1"}}, request=req)
                return httpx.Response(200, json={"default_branch": "main"}, request=req)

            async def post(self, url, headers=None, json=None, **kwargs):
                posted_urls.append(url)
                req = httpx.Request("POST", url)
                if url.endswith("/git/blobs"):
                    return httpx.Response(201, json={"sha": "blob_sha_1"}, request=req)
                if url.endswith("/git/trees"):
                    return httpx.Response(201, json={"sha": "new_tree_sha"}, request=req)
                if url.endswith("/git/commits"):
                    return httpx.Response(422, json={"message": "Invalid tree"}, request=req)
                return httpx.Response(201, json={}, request=req)

        patch_files = {
            "app.py": {
                "status": "M",
                "mode": "100644",
                "b64": base64.b64encode(b"print('ok')").decode("ascii"),
            }
        }

        try:
            with patch("httpx.AsyncClient", FailingCommitClient):
                with pytest.raises(RuntimeError, match="GitHub PR creation failed"):
                    await client.push_patch_and_create_pr(
                        repo="org/repo",
                        branch="agentgate-fix-issue-1-abc123",
                        title="Fix #1",
                        body="Body",
                        patch_files=patch_files,
                        thread_id="run_pr_test",
                        base="main",
                    )

            # Must have aborted at /git/commits without creating ref or PR
            assert not any(u.endswith("/git/refs") or u.endswith("/pulls") for u in posted_urls)
        finally:
            token_store.clear("run_pr_test")

    asyncio.run(_run())


def test_secret_redaction_in_strings_and_logs():
    raw = (
        "git push https://x-access-token:github_pat_1234567890ABCD@github.com/o/r.git "
        "and ghp_ABCDEF1234567890 with Bearer my_secret_bearer_token_12345"
    )
    scrubbed = redact_secrets(raw)
    assert "github_pat_1234567890ABCD" not in scrubbed
    assert "ghp_ABCDEF1234567890" not in scrubbed
    assert "my_secret_bearer_token_12345" not in scrubbed
    assert "x-access-token:[REDACTED]@" in scrubbed

    rec = logging.LogRecord("test", logging.INFO, "", 0, "token=%s", ("ghp_secretToken99999",), None)
    assert SecretRedactingFilter().filter(rec) is True
    assert "ghp_secretToken99999" not in rec.getMessage()
