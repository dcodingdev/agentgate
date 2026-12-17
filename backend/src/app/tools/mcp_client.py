"""GitHub REST client (formerly MultiServerMCPClient) for GitHub REST and Git Data API integrations.

Note: this is a REST-based client, not a real MCP client. Real MCP tool access
for the internal risk scorer and test parser lives in ``tool_gateway.py`` and
connects to the MCP server mounted at ``/tools/mcp``.
"""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from app.tools.token_store import token_store
from app.utils.redaction import redact_secrets

logger = logging.getLogger(__name__)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _validate_repo_slug(raw_repo: str) -> str:
    """Validate and normalize a GitHub repo slug.

    Rejects anything that is not ``owner/name`` with safe characters only,
    before the value is used in any URL or shell command.
    """
    slug = _clean_repo_slug(raw_repo)
    if not slug or not _REPO_SLUG_RE.match(slug):
        raise ValueError(f"Invalid repository slug: {raw_repo!r}")
    return slug


def _clean_repo_slug(raw_repo: str) -> str:
    """Normalize a GitHub repo URL or slug into 'owner/repo'."""
    return (
        str(raw_repo or "")
        .strip()
        .removeprefix("https://github.com/")
        .removeprefix("http://github.com/")
        .removeprefix("github.com/")
        .removesuffix(".git")
        .strip("/")
    )


def _github_headers(token: Optional[str] = None) -> Dict[str, str]:
    """Build standard GitHub REST API headers."""
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "User-Agent": "AgentGate-SWE-Agent",
    }
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


class GitHubRestClient:
    """Manages GitHub REST/Git Data API tool dispatch using per-run tokens."""

    def __init__(self) -> None:
        self.connected_servers: Dict[str, Any] = {}
        self.tools_cache: Dict[str, List[Dict[str, Any]]] = {}

    def connect_all_sync(self) -> None:
        """Initialize configured tool server metadata synchronously."""
        logger.info("Initializing GitHubRestClient (GitHub REST integration)...")
        self.connected_servers["github"] = {
            "status": "connected",
            "type": "github",
            "capabilities": ["issues", "pull_requests", "commits", "tarball"],
        }

    async def connect_all(self) -> None:
        """Initialize configured tool server metadata."""
        self.connect_all_sync()

    def disconnect_all_sync(self) -> None:
        """Close all registered tool server entries synchronously."""
        logger.info("Closing GitHubRestClient connections...")
        self.connected_servers.clear()
        self.tools_cache.clear()

    async def disconnect_all(self) -> None:
        """Close all registered tool server entries."""
        self.disconnect_all_sync()

    def _resolve_token(self, arguments: Dict[str, Any]) -> Optional[str]:
        """Resolve GitHub token strictly from explicit arg or per-thread token store."""
        explicit = arguments.get("github_token")
        if explicit and str(explicit).strip():
            return str(explicit).strip()
        thread_id = arguments.get("thread_id")
        if thread_id:
            return token_store.get(str(thread_id))
        return None

    async def download_repo_tarball(
        self,
        repo: str,
        thread_id: Optional[str] = None,
        token: Optional[str] = None,
        ref: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """Download repository tarball from GitHub using backend-only credentials."""
        # pyrefly: ignore[missing-import]
        import httpx

        clean_repo = _validate_repo_slug(repo)

        active_token = (token.strip() if token else None) or token_store.get(thread_id)
        headers = _github_headers(active_token)

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                target_ref = ref
                if not target_ref:
                    repo_resp = await client.get(
                        f"https://api.github.com/repos/{clean_repo}",
                        headers=headers,
                    )
                    repo_resp.raise_for_status()
                    target_ref = repo_resp.json().get("default_branch", "main")

                tar_resp = await client.get(
                    f"https://api.github.com/repos/{clean_repo}/tarball/{target_ref}",
                    headers=headers,
                    follow_redirects=True,
                )
                tar_resp.raise_for_status()
                return tar_resp.content, target_ref
        except Exception as exc:
            safe_err = redact_secrets(str(exc))
            raise RuntimeError(f"Failed to download repository '{clean_repo}': {safe_err}") from exc

    async def push_patch_and_create_pr(
        self,
        repo: str,
        branch: str,
        title: str,
        body: str,
        patch_files: Dict[str, Dict[str, Any]],
        thread_id: Optional[str] = None,
        token: Optional[str] = None,
        base: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create blobs, tree, commit, ref, and PR purely via GitHub Git Data API."""
        # pyrefly: ignore[missing-import]
        import httpx

        clean_repo = _validate_repo_slug(repo)

        active_token = (token.strip() if token else None) or token_store.get(thread_id)
        if not active_token:
            raise RuntimeError("GitHub access token is required to commit changes and open a Pull Request.")

        if not patch_files:
            raise RuntimeError("No modified files captured in patch_files; refusing to create an empty Pull Request.")

        headers = _github_headers(active_token)

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                base_branch = base
                if not base_branch:
                    repo_resp = await client.get(
                        f"https://api.github.com/repos/{clean_repo}",
                        headers=headers,
                    )
                    repo_resp.raise_for_status()
                    base_branch = repo_resp.json().get("default_branch", "main")

                # 1. Base ref & tree SHA
                ref_resp = await client.get(
                    f"https://api.github.com/repos/{clean_repo}/git/ref/heads/{base_branch}",
                    headers=headers,
                )
                ref_resp.raise_for_status()
                base_sha = ref_resp.json()["object"]["sha"]

                base_commit_resp = await client.get(
                    f"https://api.github.com/repos/{clean_repo}/git/commits/{base_sha}",
                    headers=headers,
                )
                base_commit_resp.raise_for_status()
                tree_sha = base_commit_resp.json()["tree"]["sha"]

                # 2. Create blobs for modified/added files and build tree entries
                entries: List[Dict[str, Any]] = []
                for path, file_info in patch_files.items():
                    mode = file_info.get("mode", "100644")
                    if file_info.get("status") == "D":
                        entries.append(
                            {
                                "path": path,
                                "mode": mode,
                                "type": "blob",
                                "sha": None,
                            }
                        )
                    else:
                        blob_resp = await client.post(
                            f"https://api.github.com/repos/{clean_repo}/git/blobs",
                            headers=headers,
                            json={"content": file_info["b64"], "encoding": "base64"},
                        )
                        blob_resp.raise_for_status()
                        blob_sha = blob_resp.json()["sha"]
                        entries.append(
                            {
                                "path": path,
                                "mode": mode,
                                "type": "blob",
                                "sha": blob_sha,
                            }
                        )

                # 3. Create tree, commit, branch ref, and Pull Request
                tree_resp = await client.post(
                    f"https://api.github.com/repos/{clean_repo}/git/trees",
                    headers=headers,
                    json={"base_tree": tree_sha, "tree": entries},
                )
                tree_resp.raise_for_status()
                new_tree_sha = tree_resp.json()["sha"]

                commit_resp = await client.post(
                    f"https://api.github.com/repos/{clean_repo}/git/commits",
                    headers=headers,
                    json={
                        "message": title,
                        "tree": new_tree_sha,
                        "parents": [base_sha],
                    },
                )
                commit_resp.raise_for_status()
                commit_sha = commit_resp.json()["sha"]

                create_ref_resp = await client.post(
                    f"https://api.github.com/repos/{clean_repo}/git/refs",
                    headers=headers,
                    json={"ref": f"refs/heads/{branch}", "sha": commit_sha},
                )
                create_ref_resp.raise_for_status()

                pr_resp = await client.post(
                    f"https://api.github.com/repos/{clean_repo}/pulls",
                    headers=headers,
                    json={
                        "title": title,
                        "head": branch,
                        "base": base_branch,
                        "body": body,
                    },
                )
                pr_resp.raise_for_status()
                pr_data = pr_resp.json()
                return {
                    "pr_url": pr_data["html_url"],
                    "status": "created",
                    "pr_number": pr_data.get("number"),
                    "branch": branch,
                }
        except Exception as exc:
            safe_err = redact_secrets(str(exc))
            raise RuntimeError(f"GitHub PR creation failed for '{clean_repo}': {safe_err}") from exc

    def call_tool_sync(
        self, server_name: str, tool_name: str, arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Dispatch a tool invocation synchronously."""
        if server_name != "github" or server_name not in self.connected_servers:
            raise ValueError(f"Unknown tool server: {server_name!r}")

        logger.info(
            "Calling MCP tool sync [%s:%s] with args: %s",
            server_name,
            tool_name,
            list(arguments.keys()),
        )

        # pyrefly: ignore[missing-import]
        import httpx

        clean_repo = _clean_repo_slug(arguments.get("repo", ""))
        token = self._resolve_token(arguments)
        headers = _github_headers(token)

        if tool_name == "get_issue":
            issue_id = arguments.get("issue_id", 1)
            try:
                with httpx.Client(timeout=15.0) as client:
                    resp = client.get(
                        f"https://api.github.com/repos/{clean_repo}/issues/{issue_id}",
                        headers=headers,
                    )
                    if resp.status_code == 401 and token:
                        resp = client.get(
                            f"https://api.github.com/repos/{clean_repo}/issues/{issue_id}",
                            headers=_github_headers(None),
                        )
                    resp.raise_for_status()
                    data = resp.json()
                    return {
                        "issue_id": data.get("number", issue_id),
                        "title": data.get("title", ""),
                        "body": data.get("body", ""),
                        "labels": [
                            lbl.get("name")
                            for lbl in data.get("labels", [])
                            if isinstance(lbl, dict)
                        ],
                    }
            except Exception as exc:
                safe_err = redact_secrets(str(exc))
                if arguments.get("issue_title"):
                    logger.warning(
                        "GitHub get_issue failed (%s); using user-provided issue context.",
                        safe_err,
                    )
                    return {
                        "issue_id": issue_id,
                        "title": arguments.get("issue_title", ""),
                        "body": arguments.get("issue_description", ""),
                        "labels": [],
                    }
                raise RuntimeError(f"Failed to fetch GitHub issue #{issue_id} from '{clean_repo}': {safe_err}") from exc

        if tool_name == "create_pull_request":
            if not token:
                raise RuntimeError("GitHub access token is required to create a Pull Request.")
            title = arguments.get("title", "SWE Automated Bugfix")
            head = arguments.get("head") or arguments.get("head_branch")
            body = arguments.get("body", "Automated PR created by AgentGate")
            base = arguments.get("base", "")
            if not head:
                raise ValueError("head branch is required to create a Pull Request.")

            try:
                with httpx.Client(timeout=15.0) as client:
                    if not base:
                        repo_resp = client.get(
                            f"https://api.github.com/repos/{clean_repo}",
                            headers=headers,
                        )
                        repo_resp.raise_for_status()
                        base = repo_resp.json().get("default_branch", "main")

                    pr_resp = client.post(
                        f"https://api.github.com/repos/{clean_repo}/pulls",
                        headers=headers,
                        json={"title": title, "head": head, "base": base, "body": body},
                    )
                    pr_resp.raise_for_status()
                    data = pr_resp.json()
                    return {
                        "pr_url": data["html_url"],
                        "status": "created",
                        "pr_number": data.get("number"),
                    }
            except Exception as exc:
                safe_err = redact_secrets(str(exc))
                raise RuntimeError(f"GitHub create_pull_request failed for '{clean_repo}': {safe_err}") from exc

        raise ValueError(f"Unknown tool {tool_name!r} for server {server_name!r}")

    async def call_tool(
        self, server_name: str, tool_name: str, arguments: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Dispatch a tool invocation asynchronously."""
        if server_name != "github" or server_name not in self.connected_servers:
            raise ValueError(f"Unknown tool server: {server_name!r}")

        logger.info(
            "Calling MCP tool [%s:%s] with args: %s",
            server_name,
            tool_name,
            list(arguments.keys()),
        )

        # pyrefly: ignore[missing-import]
        import httpx

        clean_repo = _clean_repo_slug(arguments.get("repo", ""))
        token = self._resolve_token(arguments)
        headers = _github_headers(token)

        if tool_name == "get_issue":
            issue_id = arguments.get("issue_id", 1)
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.get(
                        f"https://api.github.com/repos/{clean_repo}/issues/{issue_id}",
                        headers=headers,
                    )
                    if resp.status_code == 401 and token:
                        resp = await client.get(
                            f"https://api.github.com/repos/{clean_repo}/issues/{issue_id}",
                            headers=_github_headers(None),
                        )
                    resp.raise_for_status()
                    data = resp.json()
                    return {
                        "issue_id": data.get("number", issue_id),
                        "title": data.get("title", ""),
                        "body": data.get("body", ""),
                        "labels": [
                            lbl.get("name")
                            for lbl in data.get("labels", [])
                            if isinstance(lbl, dict)
                        ],
                    }
            except Exception as exc:
                safe_err = redact_secrets(str(exc))
                if arguments.get("issue_title"):
                    logger.warning(
                        "GitHub get_issue failed (%s); using user-provided issue context.",
                        safe_err,
                    )
                    return {
                        "issue_id": issue_id,
                        "title": arguments.get("issue_title", ""),
                        "body": arguments.get("issue_description", ""),
                        "labels": [],
                    }
                raise RuntimeError(f"Failed to fetch GitHub issue #{issue_id} from '{clean_repo}': {safe_err}") from exc

        if tool_name == "create_pull_request":
            if not token:
                raise RuntimeError("GitHub access token is required to create a Pull Request.")
            title = arguments.get("title", "Fix issue")
            head = arguments.get("head") or arguments.get("head_branch")
            body = arguments.get("body", "")
            base = arguments.get("base", "")
            if not head:
                raise ValueError("head branch is required to create a Pull Request.")

            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    if not base:
                        repo_resp = await client.get(
                            f"https://api.github.com/repos/{clean_repo}",
                            headers=headers,
                        )
                        repo_resp.raise_for_status()
                        base = repo_resp.json().get("default_branch", "main")

                    pr_resp = await client.post(
                        f"https://api.github.com/repos/{clean_repo}/pulls",
                        headers=headers,
                        json={"title": title, "head": head, "base": base, "body": body},
                    )
                    pr_resp.raise_for_status()
                    data = pr_resp.json()
                    return {
                        "pr_url": data["html_url"],
                        "status": "created",
                        "pr_number": data.get("number"),
                    }
            except Exception as exc:
                safe_err = redact_secrets(str(exc))
                raise RuntimeError(f"GitHub create_pull_request failed for '{clean_repo}': {safe_err}") from exc

        raise ValueError(f"Unknown tool {tool_name!r} for server {server_name!r}")


_mcp_client: Optional[GitHubRestClient] = None


async def init_mcp_client() -> GitHubRestClient:
    """Initialize global GitHub REST client singleton."""
    global _mcp_client
    if _mcp_client is None:
        _mcp_client = GitHubRestClient()
        await _mcp_client.connect_all()
    return _mcp_client


def get_mcp_client() -> GitHubRestClient:
    """Retrieve active GitHub REST client singleton."""
    global _mcp_client
    if _mcp_client is None:
        _mcp_client = GitHubRestClient()
        _mcp_client.connect_all_sync()
    return _mcp_client


async def close_mcp_client() -> None:
    """Shutdown GitHub REST client connections."""
    global _mcp_client
    if _mcp_client is not None:
        await _mcp_client.disconnect_all()
        _mcp_client = None


# Backward-compatible alias: the old name referred to this REST client, not a real MCP client.
MultiServerMCPClient = GitHubRestClient

