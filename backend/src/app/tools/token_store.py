"""Thread-safe in-memory per-run GitHub token store."""

import threading
from typing import Dict, Optional


class TokenStore:
    """Ephemeral in-memory mapping from run thread_id to GitHub PAT.

    Tokens are stored only in process memory during active execution/resumption
    and explicitly cleared in finally blocks so they never persist in database
    checkpoints or collide across concurrent runs.
    """

    def __init__(self) -> None:
        self._tokens: Dict[str, str] = {}
        self._lock = threading.Lock()

    def set(self, thread_id: str, token: Optional[str]) -> None:
        """Associate a non-empty GitHub token with a specific run thread_id."""
        if not thread_id or not token or not token.strip():
            return
        with self._lock:
            self._tokens[thread_id] = token.strip()

    def get(self, thread_id: Optional[str]) -> Optional[str]:
        """Retrieve the token bound to a specific run thread_id, if present."""
        if not thread_id:
            return None
        with self._lock:
            return self._tokens.get(thread_id)

    def clear(self, thread_id: Optional[str]) -> None:
        """Remove any token stored for the given thread_id."""
        if not thread_id:
            return
        with self._lock:
            self._tokens.pop(thread_id, None)

    def __repr__(self) -> str:
        """Never expose stored token values in repr or logs."""
        with self._lock:
            return f"TokenStore({len(self._tokens)} entries)"


token_store = TokenStore()
