"""Low-level E2B sandbox execution wrapper: create, connect, tarball init, patch capture, run, kill."""

import base64
import logging
import re
import shlex
import uuid
from typing import Any, Dict, List, Optional, Tuple
from app.config import get_settings
from app.utils.redaction import redact_secrets

logger = logging.getLogger(__name__)

_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _validate_repo_slug(raw_repo: Optional[str]) -> Optional[str]:
    """Validate repo slug before it is used in any sandbox command."""
    if not raw_repo:
        return raw_repo
    slug = str(raw_repo).strip()
    if not _REPO_SLUG_RE.match(slug):
        raise ValueError(f"Invalid repository slug: {raw_repo!r}")
    return slug

# Maximum sandbox lifetime backstop (seconds) and maximum captured patch payload (500 KB)
SANDBOX_MAX_LIFETIME_SECONDS = 600
MAX_PATCH_BYTES = 500 * 1024

# Active sandboxes registry for reconnecting / tracking
_active_sandboxes: Dict[str, Any] = {}
_initialized_sandboxes: set[str] = set()


class E2BSandboxError(Exception):
    """Exception raised for E2B execution errors."""
    pass


def _get_e2b_sandbox_class() -> Optional[Any]:
    """Dynamically load E2B Sandbox class if installed."""
    try:
        import importlib
        mod = importlib.import_module("e2b_code_interpreter")
        return getattr(mod, "Sandbox", None)
    except Exception:
        return None


def _get_or_connect_sandbox(sandbox_id: str) -> Any:
    """Return active sandbox handle or reconnect to an existing E2B sandbox."""
    if sandbox_id in _active_sandboxes:
        return _active_sandboxes[sandbox_id]

    settings = get_settings()
    if settings.e2b_api_key and not settings.e2b_api_key.startswith("mock"):
        Sandbox = _get_e2b_sandbox_class()
        if Sandbox is not None and hasattr(Sandbox, "connect"):
            try:
                sandbox = Sandbox.connect(sandbox_id, api_key=settings.e2b_api_key)
                _active_sandboxes[sandbox_id] = sandbox
                return sandbox
            except Exception as exc:
                logger.error("Could not connect to E2B sandbox %s: %s", sandbox_id, redact_secrets(str(exc)))

    raise E2BSandboxError(f"Sandbox {sandbox_id} not found or expired.")


def write_sandbox_bytes_sync(sandbox_id: str, remote_path: str, data: bytes) -> None:
    """Write raw bytes into a file inside the E2B sandbox."""
    sandbox = _get_or_connect_sandbox(sandbox_id)
    sandbox.files.write(remote_path, data)


def read_sandbox_bytes_sync(sandbox_id: str, remote_path: str) -> bytes:
    """Read raw bytes from a file inside the E2B sandbox."""
    sandbox = _get_or_connect_sandbox(sandbox_id)
    content = sandbox.files.read(remote_path, format="bytes")
    if isinstance(content, (bytes, bytearray)):
        return bytes(content)
    return str(content).encode("utf-8")


def apply_patch_files_sync(sandbox_id: str, patch_files: Dict[str, Dict[str, Any]]) -> None:
    """Re-apply previously captured patch_files into /repo inside a fresh sandbox."""
    if not patch_files:
        return
    for rel_path, info in patch_files.items():
        clean_rel = rel_path.replace("..", "").lstrip("/")
        target = f"/repo/{clean_rel}"
        if info.get("status") == "D":
            run_command_sync(sandbox_id, f"rm -f {shlex.quote(target)}", timeout=30)
            continue
        parent_dir = clean_rel.rsplit("/", 1)[0] if "/" in clean_rel else ""
        if parent_dir:
            run_command_sync(
                sandbox_id,
                f"mkdir -p {shlex.quote('/repo/' + parent_dir)}",
                timeout=30,
            )
        raw_bytes = base64.b64decode(info["b64"])
        write_sandbox_bytes_sync(sandbox_id, target, raw_bytes)
        if info.get("mode") == "100755":
            run_command_sync(sandbox_id, f"chmod +x {shlex.quote(target)}", timeout=15)


def init_sandbox_repo_sync(
    sandbox_id: str,
    repo: Optional[str] = None,
    tarball_bytes: Optional[bytes] = None,
    patch_files: Optional[Dict[str, Dict[str, Any]]] = None,
) -> None:
    """Initialize /repo workspace from backend-downloaded tarball without any tokens."""
    repo = _validate_repo_slug(repo)
    if sandbox_id in _initialized_sandboxes:
        return

    logger.info("Setting up tokenless /repo workspace in sandbox [%s]...", sandbox_id)
    setup_dir_cmd = (
        "(sudo mkdir -p /repo && sudo chown -R $(id -u):$(id -g) /repo 2>/dev/null) || "
        "(mkdir -p /home/user/repo && (sudo ln -sf /home/user/repo /repo 2>/dev/null || true))"
    )
    res = run_command_sync(sandbox_id, setup_dir_cmd, timeout=30)
    if res["exit_code"] != 0:
        raise E2BSandboxError(f"Failed to prepare /repo directory in sandbox: {res['stderr']}")

    if tarball_bytes:
        write_sandbox_bytes_sync(sandbox_id, "/tmp/repo.tar.gz", tarball_bytes)
        extract_res = run_command_sync(
            sandbox_id,
            "tar -xzf /tmp/repo.tar.gz --strip-components=1 -C /repo && rm -f /tmp/repo.tar.gz",
            timeout=90,
        )
        if extract_res["exit_code"] != 0:
            raise E2BSandboxError(f"Failed to extract repository tarball in sandbox: {extract_res['stderr']}")

    baseline_cmd = (
        "cd /repo && "
        "if [ ! -f 'README.md' ]; then echo '# " + shlex.quote(repo or "Repository") + "' > README.md; fi && "
        "git init -q && "
        "git config user.name 'AgentGate' && "
        "git config user.email 'agent@agentgate.dev' && "
        "mkdir -p .git/info && "
        "printf '.pytest_cache/\\n__pycache__/\\n*/__pycache__/\\n*.pyc\\n' >> .git/info/exclude && "
        "git add -A && "
        "git commit -q -m 'baseline' --allow-empty"
    )
    baseline_res = run_command_sync(sandbox_id, baseline_cmd, timeout=60)
    if baseline_res["exit_code"] != 0:
        raise E2BSandboxError(f"Failed to create baseline commit in sandbox: {baseline_res['stderr']}")

    if patch_files:
        apply_patch_files_sync(sandbox_id, patch_files)

    _initialized_sandboxes.add(sandbox_id)


async def create_sandbox(
    template: Optional[str] = None,
    repo: Optional[str] = None,
    tarball_bytes: Optional[bytes] = None,
    patch_files: Optional[Dict[str, Dict[str, Any]]] = None,
    timeout: int = SANDBOX_MAX_LIFETIME_SECONDS,
) -> str:
    """Create a real E2B sandbox with bounded lifetime and populate /repo without any credentials."""
    settings = get_settings()
    template_name = template or settings.e2b_template

    if not settings.e2b_api_key or settings.e2b_api_key.startswith("mock"):
        raise E2BSandboxError("E2B_API_KEY is not configured; cannot provision isolated sandbox.")

    Sandbox = _get_e2b_sandbox_class()
    if Sandbox is None:
        raise E2BSandboxError("e2b_code_interpreter package is not available.")

    try:
        if hasattr(Sandbox, "create"):
            sandbox = Sandbox.create(
                template=template_name,
                api_key=settings.e2b_api_key,
                timeout=timeout,
            )
        else:
            sandbox = Sandbox(api_key=settings.e2b_api_key)
        sandbox_id = getattr(
            sandbox,
            "sandbox_id",
            getattr(sandbox, "id", f"sbx_{uuid.uuid4().hex[:12]}"),
        )
        _active_sandboxes[sandbox_id] = sandbox
        logger.info(
            "Created E2B sandbox %s (template=%s, timeout=%ss)",
            sandbox_id,
            template_name,
            timeout,
        )
        init_sandbox_repo_sync(
            sandbox_id,
            repo=repo,
            tarball_bytes=tarball_bytes,
            patch_files=patch_files,
        )
        return sandbox_id
    except E2BSandboxError:
        raise
    except Exception as exc:
        safe_err = redact_secrets(str(exc))
        raise E2BSandboxError(f"Failed to provision E2B sandbox: {safe_err}") from exc


async def reconnect_sandbox(sandbox_id: str) -> Optional[Any]:
    """Reconnect to an existing E2B sandbox by ID."""
    try:
        return _get_or_connect_sandbox(sandbox_id)
    except E2BSandboxError:
        return None


async def capture_sandbox_patch(
    sandbox_id: str,
    max_bytes: int = MAX_PATCH_BYTES,
) -> Tuple[Dict[str, Dict[str, Any]], str, List[str]]:
    """Stage all changes in /repo and extract file contents (bytes -> base64) and unified diff."""
    stage_res = run_command_sync(sandbox_id, "cd /repo && git add -A", timeout=30)
    if stage_res["exit_code"] != 0:
        raise E2BSandboxError(f"Failed to stage sandbox changes: {stage_res['stderr']}")

    raw_res = run_command_sync(
        sandbox_id,
        "cd /repo && git diff --cached --raw --no-renames",
        timeout=30,
    )
    if raw_res["exit_code"] != 0:
        raise E2BSandboxError(f"Failed to inspect changed files in sandbox: {raw_res['stderr']}")

    diff_res = run_command_sync(
        sandbox_id,
        "cd /repo && git diff --cached --no-renames",
        timeout=30,
    )
    patch_diff = diff_res.get("stdout") or ""

    patch_files: Dict[str, Dict[str, Any]] = {}
    files_changed: List[str] = []
    total_bytes = 0

    for line in (raw_res.get("stdout") or "").splitlines():
        line = line.strip()
        if not line.startswith(":") or "\t" not in line:
            continue
        meta_part, rel_path = line.split("\t", 1)
        meta_tokens = meta_part[1:].split()
        if len(meta_tokens) < 5:
            continue
        old_mode, new_mode, _old_sha, _new_sha, status = meta_tokens[:5]
        status_code = status[:1]
        files_changed.append(rel_path)

        if status_code == "D":
            patch_files[rel_path] = {
                "status": "D",
                "mode": old_mode if old_mode != "000000" else "100644",
            }
        else:
            raw_bytes = read_sandbox_bytes_sync(sandbox_id, f"/repo/{rel_path}")
            total_bytes += len(raw_bytes)
            if total_bytes > max_bytes:
                raise E2BSandboxError(
                    f"Captured patch size ({total_bytes} bytes) exceeds maximum allowed limit ({max_bytes} bytes)."
                )
            patch_files[rel_path] = {
                "status": status_code,
                "mode": new_mode if new_mode != "000000" else "100644",
                "b64": base64.b64encode(raw_bytes).decode("ascii"),
            }

    return patch_files, patch_diff, files_changed


def run_command_sync(sandbox_id: str, command: str, timeout: int = 120) -> Dict[str, Any]:
    """Execute shell command inside the target sandbox synchronously."""
    logger.info("Executing in sandbox [%s]: %s", sandbox_id, redact_secrets(command))
    sandbox = _get_or_connect_sandbox(sandbox_id)

    try:
        result = sandbox.commands.run(command, timeout=timeout)
        return {
            "exit_code": result.exit_code,
            "stdout": redact_secrets(result.stdout or ""),
            "stderr": redact_secrets(result.stderr or ""),
            "error": None,
        }
    except Exception as exc:
        exit_code = getattr(exc, "exit_code", 1)
        stdout = redact_secrets(getattr(exc, "stdout", "") or "")
        stderr = redact_secrets(getattr(exc, "stderr", "") or str(exc))
        logger.info(
            "Sandbox command [%s] exited with code %s: %s",
            redact_secrets(command[:60]),
            exit_code,
            redact_secrets(str(exc)),
        )
        return {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "error": redact_secrets(str(exc)),
        }


async def run_command(sandbox_id: str, command: str, timeout: int = 120) -> Dict[str, Any]:
    """Execute shell command inside the target sandbox."""
    return run_command_sync(sandbox_id, command, timeout=timeout)


async def kill_sandbox(sandbox_id: Optional[str]) -> bool:
    """Terminate and clean up sandbox resources."""
    if not sandbox_id:
        return False
    logger.info("Terminating sandbox %s", sandbox_id)
    _initialized_sandboxes.discard(sandbox_id)

    sandbox = _active_sandboxes.pop(sandbox_id, None)
    if sandbox is None:
        sandbox = await reconnect_sandbox(sandbox_id)
        _active_sandboxes.pop(sandbox_id, None)

    if sandbox is not None:
        try:
            sandbox.kill()
            return True
        except Exception as exc:
            logger.error("Error terminating E2B sandbox %s: %s", sandbox_id, redact_secrets(str(exc)))
            return False

    return False
