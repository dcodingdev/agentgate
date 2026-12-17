"""Tests for Settings configuration: NoDecode parsing of cors_origins and allowed_repos."""

import os
import sys
from pathlib import Path
from unittest.mock import patch

# Ensure backend/src is importable
BACKEND_SRC = str(Path(__file__).resolve().parents[1] / "src")
if BACKEND_SRC not in sys.path:
    sys.path.insert(0, BACKEND_SRC)

os.environ.setdefault("DATABASE_URL", "mock")
os.environ.setdefault("E2B_API_KEY", "test-e2b-key")

# pyrefly: ignore[missing-import]
import pytest
from pydantic import ValidationError

from app.config import Settings


# ---------------------------------------------------------------------------
# cors_origins parsing
# ---------------------------------------------------------------------------

def test_cors_origins_comma_string():
    """Comma-separated string parses to a list; trailing slashes stripped; non-https dropped."""
    s = Settings(
        env="development",
        cors_origins="https://agentgate-ten.vercel.app, http://localhost:3000, ftp://bad.com",
    )
    assert s.cors_origins == ["https://agentgate-ten.vercel.app", "http://localhost:3000"]


def test_cors_origins_json_list():
    """JSON array string parses to a list."""
    s = Settings(
        env="development",
        cors_origins='["https://a.com", "https://b.com"]',
    )
    assert s.cors_origins == ["https://a.com", "https://b.com"]


def test_cors_origins_empty_string():
    """Empty string returns an empty list and never crashes."""
    s = Settings(env="development", cors_origins="")
    assert s.cors_origins == []


def test_cors_origins_single_value():
    """Single value (no commas) returns a one-item list."""
    s = Settings(env="development", cors_origins="https://agentgate-ten.vercel.app")
    assert s.cors_origins == ["https://agentgate-ten.vercel.app"]


def test_cors_origins_trailing_slash():
    """Trailing slash is stripped from each entry."""
    s = Settings(env="development", cors_origins="https://a.com/, https://b.com/")
    assert s.cors_origins == ["https://a.com", "https://b.com"]


def test_cors_origins_drops_non_https():
    """Entries not starting with https:// or http://localhost are dropped."""
    s = Settings(
        env="development",
        cors_origins="ftp://bad.com, https://good.com, ws://evil.com, http://localhost:3000",
    )
    assert s.cors_origins == ["https://good.com", "http://localhost:3000"]


# ---------------------------------------------------------------------------
# allowed_repos parsing
# ---------------------------------------------------------------------------

def test_allowed_repos_comma_string():
    """Comma-separated string parses to a list; entries lowercased; shape validated."""
    s = Settings(
        env="development",
        allowed_repos="OWNER/Repo1, owner/repo2",
    )
    assert s.allowed_repos == ["owner/repo1", "owner/repo2"]


def test_allowed_repos_json_list():
    """JSON array string parses to a list."""
    s = Settings(
        env="development",
        allowed_repos='["owner/repo1", "owner/repo2"]',
    )
    assert s.allowed_repos == ["owner/repo1", "owner/repo2"]


def test_allowed_repos_empty_string():
    """Empty string returns an empty list and never crashes."""
    s = Settings(env="development", allowed_repos="")
    assert s.allowed_repos == []


def test_allowed_repos_single_value():
    """Single value returns a one-item list."""
    s = Settings(env="development", allowed_repos="owner/repo")
    assert s.allowed_repos == ["owner/repo"]


def test_allowed_repos_trailing_slash():
    """Trailing slash is stripped; entries lowercased and shape-checked."""
    s = Settings(env="development", allowed_repos="OWNER/Repo1/, owner/Repo2/")
    assert s.allowed_repos == ["owner/repo1", "owner/repo2"]


def test_allowed_repos_drops_bad_shape():
    """Entries that are not owner/name shape are dropped."""
    s = Settings(
        env="development",
        allowed_repos="owner/repo, invalid, also/bad/more, /nouser, norepo/",
    )
    assert s.allowed_repos == ["owner/repo"]


def test_allowed_repos_wildcard_preserved():
    """The wildcard '*' is preserved so guardrail allows all repos."""
    s = Settings(env="development", allowed_repos='["*"]')
    assert s.allowed_repos == ["*"]


# ---------------------------------------------------------------------------
# Production guards
# ---------------------------------------------------------------------------

def test_production_requires_allowed_repos():
    """Production refuses to start when allowed_repos is empty."""
    with pytest.raises(ValidationError, match="ALLOWED_REPOS must be set"):
        Settings(env="production", allowed_repos="")


def test_production_requires_mcp_token():
    """Production refuses to start when mcp_internal_token is empty."""
    with pytest.raises(ValidationError, match="MCP_INTERNAL_TOKEN must be set"):
        Settings(env="production", mcp_internal_token="")


def test_production_ok_with_both_set():
    """Production starts fine when both required settings are provided."""
    s = Settings(
        env="production",
        mcp_internal_token="test-token-1234567890abcdef",
        allowed_repos="owner/repo",
    )
    assert s.env == "production"
    assert s.allowed_repos == ["owner/repo"]
