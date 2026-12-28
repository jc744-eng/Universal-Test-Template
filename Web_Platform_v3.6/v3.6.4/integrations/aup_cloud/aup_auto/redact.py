"""Token redaction helpers.

The JupyterHub API token is only ever read from ``AUP_API_TOKEN`` and is only
placed in the ``Authorization`` HTTP header (or the WebSocket handshake
header).  As a defence-in-depth measure every string that leaves the process
(state files, reports, logs, error envelopes, CLI output) is passed through a
:class:`SecretRedactor`.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

_REDACTED = "[REDACTED]"
_AUTH_HEADER_RE = re.compile(r"(?i)(authorization\s*[:=]\s*)(token|bearer)\s+\S+")
_QUERY_TOKEN_RE = re.compile(r"(?i)([?&](?:token|access_token)=)[^&\s]+")
_HEADER_TOKEN_RE = re.compile(r"(?i)((?:^|[\s,;])(?:token|bearer)\s+)[A-Za-z0-9._~+/=-]{6,}")


class SecretRedactor:
    """Replace a known secret and common token-shaped patterns in text."""

    def __init__(self, token: str | None = None) -> None:
        self._needles: list[str] = []
        if token:
            candidates = {
                token,
                quote(token, safe=""),
            }
            self._needles = sorted(
                (c for c in candidates if c and len(c) >= 4),
                key=len,
                reverse=True,
            )

    def __call__(self, value: Any) -> Any:
        return self.redact(value)

    def _redact_str(self, text: str) -> str:
        out = text
        for needle in self._needles:
            if needle in out:
                out = out.replace(needle, _REDACTED)
        out = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)} {_REDACTED}", out)
        out = _QUERY_TOKEN_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", out)
        out = _HEADER_TOKEN_RE.sub(lambda m: f"{m.group(1)}{_REDACTED}", out)
        return out

    def redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._redact_str(value)
        if isinstance(value, bytes):
            return self._redact_str(value.decode("utf-8", "replace"))
        if isinstance(value, dict):
            return {
                (self._redact_str(k) if isinstance(k, str) else k): self.redact(v)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.redact(v) for v in value]
        if isinstance(value, set):
            return {self.redact(v) for v in value}
        return value


def redact_text(text: str, token: str | None = None) -> str:
    return SecretRedactor(token).redact(text)
