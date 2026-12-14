"""Shared runtime pieces for the toolkit: errors, token scrubbing, caps, limits.

Stdlib only, so the actor and validators can import it without geopandas.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sys
import threading
from contextlib import contextmanager
from typing import Any, Iterator


class ToolkitError(Exception):
    """A refusal or failure with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Token scrubbing (covers header dumps, dict reprs, URL queries, literal tokens)
# ---------------------------------------------------------------------------

_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]*")
_TAPIS_HDR_RE = re.compile(r"(x-tapis-token['\"]?\s*[:=]\s*)['\"]?[^\s'\",}]+", re.IGNORECASE)
_KV_RE = re.compile(
    r"((?:read_|access_)?token|password|secret|authorization)(['\"]?\s*[:=]\s*['\"]?)[^\s'\",}&]+",
    re.IGNORECASE,
)
_SECRETS: set[str] = set()


def register_secret(value: str | None) -> None:
    """Remember a literal secret so scrub() removes it wherever it appears."""
    if value and len(value) >= 8:
        _SECRETS.add(value)


def scrub(text: str) -> str:
    """Remove tokens and credentials from *text* before logging/returning."""
    text = str(text)
    for secret in sorted(_SECRETS, key=len, reverse=True):
        text = text.replace(secret, "[REDACTED]")
    text = _BEARER_RE.sub("Bearer [REDACTED]", text)
    text = _JWT_RE.sub("[REDACTED_JWT]", text)
    text = _TAPIS_HDR_RE.sub(r"\1[REDACTED]", text)
    text = _KV_RE.sub(r"\1\2[REDACTED]", text)
    return text


def error_payload(code: str, message: str) -> dict[str, Any]:
    return {"schema_version": 1, "status": "error", "code": code, "message": scrub(message)}


# ---------------------------------------------------------------------------
# Caps (defaults, per-operation overrides from the catalog, env overrides)
# ---------------------------------------------------------------------------

DEFAULT_CAPS: dict[str, int] = {
    "max_download_bytes": 2 * 1024**3,
    "max_source_rows": 50_000_000,
    "max_read_rows": 5_000_000,
    "max_read_uncompressed_bytes": 2 * 1024**3,
    "max_vertices": 20_000_000,
    "max_output_rows": 5_000_000,
    "max_output_bytes": 500 * 1024**2,
    "max_geojson_rows": 100_000,
    "max_raster_pixels": 2_000_000_000,
    "time_limit_s": 600,
    "http_timeout_s": 60,
}


def caps_for(op_caps: dict[str, int] | None = None) -> dict[str, int]:
    """Defaults, then the operation's caps, then ``TOOLKIT_<NAME>`` env overrides."""
    caps = dict(DEFAULT_CAPS)
    caps.update(op_caps or {})
    for name in list(caps):
        raw = os.environ.get("TOOLKIT_" + name.upper())
        if raw:
            try:
                caps[name] = int(raw)
            except ValueError as exc:
                raise ToolkitError("bad_config", f"TOOLKIT_{name.upper()} must be an integer") from exc
    return caps


# ---------------------------------------------------------------------------
# Process limits
# ---------------------------------------------------------------------------


def apply_memory_limit() -> bool:
    """Cap address space from TOOLKIT_MEMORY_LIMIT_MB (default 6144; 0 disables).

    Second layer behind the byte/row caps. Returns True if a cap was applied.
    """
    try:
        mb = int(os.environ.get("TOOLKIT_MEMORY_LIMIT_MB", "6144"))
    except ValueError:
        raise ToolkitError("bad_config", "TOOLKIT_MEMORY_LIMIT_MB must be an integer")
    if mb <= 0:
        return False
    try:
        import resource

        limit = mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        return True
    except (ImportError, ValueError, OSError):
        return False  # not enforceable on this platform (e.g. macOS)


def _hard_exit(code: str, seconds: int) -> None:
    print(json.dumps(error_payload(code, f"operation exceeded {seconds}s")), flush=True)
    os._exit(1)


@contextmanager
def time_limit(seconds: int) -> Iterator[None]:
    """Raise ToolkitError('timeout') after *seconds*; hard-exit if C code ignores it."""
    watchdog = threading.Timer(seconds + 30, _hard_exit, args=("timeout", seconds))
    watchdog.daemon = True
    old = None
    use_signal = threading.current_thread() is threading.main_thread() and hasattr(signal, "setitimer")
    if use_signal:
        def _on_alarm(signum, frame):  # noqa: ANN001
            raise ToolkitError("timeout", f"operation exceeded {seconds}s")

        old = signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    watchdog.start()
    try:
        yield
    finally:
        watchdog.cancel()
        if use_signal:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)


class ScrubFilter:
    """logging.Filter that scrubs tokens from every record."""

    def filter(self, record) -> bool:  # noqa: ANN001
        record.msg = scrub(record.getMessage())
        record.args = ()
        return True


def install_excepthook() -> None:
    """Uncaught exceptions print a scrubbed one-line error, never a raw traceback."""

    def hook(exc_type, exc, tb):  # noqa: ANN001
        print(json.dumps(error_payload("internal", f"{exc_type.__name__}: {exc}")), flush=True)

    sys.excepthook = hook
