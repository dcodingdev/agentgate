"""Secret redaction utilities for logs, errors, and SSE streams."""

import logging
import re

_SECRET_PATTERNS = [
    (re.compile(r"x-access-token:[^@\s]+@"), "x-access-token:[REDACTED]@"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{10,}"), "github_pat_[REDACTED]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9_]{10,}"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"(?i)(Authorization\s*:\s*Bearer\s+)[^\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{16,}"), r"\1[REDACTED]"),
]


def redact_secrets(text: str) -> str:
    """Scrub GitHub tokens and Bearer credentials from log or stream text."""
    if not text:
        return text
    scrubbed = text
    for pattern, replacement in _SECRET_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts credentials before records are emitted."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            scrubbed = redact_secrets(rendered)
            if scrubbed != rendered:
                record.msg = scrubbed
                record.args = ()
            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text)
        except Exception:
            pass
        return True
