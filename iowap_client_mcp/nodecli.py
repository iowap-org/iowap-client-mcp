"""node-cli subprocess runner — the ONLY relay access path of this toolkit.

Mirrors the contract of the existing node-cli consumers
(`iowap-hermes-integration/dashboard/plugin_api.py`, node-cli resolution
contract test suite) plus the T-005b envelope handling of the node side:

- Binary resolution: ``~/.relay/node.yaml`` top-level ``node_cli_path`` pin
  (node-cli self-stamps it, iowap-node 2.3.20 / T-226) → ``PATH`` → known
  install locations. Column-0 keys only — an indented ``node_cli_path``
  inside a capability block must never win.
- Invocation: ``<cli> --json <args>`` with ``--json`` as global flag BEFORE
  the subcommand, cwd = HOME (never an iowap checkout — a local ``nodes/``
  directory shadows the installed package).
- Exit semantics: exit codes 0 and 1 both count as "ran" when stdout is
  parseable JSON (e.g. ``server health`` exits 1 with ``{"ok": false, ...}``
  on an unreachable relay — the payload decides, not the exit code).

This module never touches tokens or speaks HTTP to the relay; node-cli owns
auth, refresh and error handling.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Any

__all__ = [
    "NodeCliError",
    "NodeCliTimeoutError",
    "find_node_cli",
    "parse_relay_error",
    "resolve_node_cli",
    "run_node_cli",
    "run_node_cli_text",
]

_PIN_RE = re.compile(r"^node_cli_path:(.*)$", re.MULTILINE)
_HTTP_ERROR_RE = re.compile(r"HTTP (\d{3}): (.+)")


class NodeCliError(RuntimeError):
    """node-cli could not be run or produced unusable output."""


class NodeCliTimeoutError(NodeCliError):
    """node-cli did not finish within the timeout; the process was killed."""


class NodeCliToolError(NodeCliError):
    """node-cli answered with the structured v1 error envelope.

    Carries the contract error code, message and optional HTTP status so
    tools can build structured results without parsing stderr text.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int | None = None,
        hint: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.hint = hint
        self.exit_code = exit_code


# Schema version of the iowap-cli --json envelope ({"v", "ok", "data"|"error"}).
ENVELOPE_VERSION = 1


def unwrap_envelope(payload: Any, exit_code: int | None = None) -> Any:
    """Return the data payload of a v1 JSON envelope; pass legacy output through.

    Output from pre-envelope CLI wheels (raw payload dicts/lists without the
    ``v``/``ok`` keys) is returned unchanged, so the runner works against old
    and new node-cli installs. A v1 error envelope raises
    ``NodeCliToolError`` with the contract error code and HTTP status.
    """
    if (
        isinstance(payload, dict)
        and payload.get("v") == ENVELOPE_VERSION
        and "ok" in payload
        and ("data" in payload or "error" in payload)
    ):
        if payload.get("ok") is True:
            return payload.get("data")
        error = payload.get("error")
        if not isinstance(error, dict):
            error = {"code": "unknown_error", "message": str(error)}
        raise NodeCliToolError(
            str(error.get("code") or "unknown_error"),
            str(error.get("message") or "node-cli reported an error"),
            http_status=error.get("http_status"),
            hint=error.get("hint"),
            exit_code=exit_code,
        )
    return payload


def _candidates(home: Path) -> tuple[str, ...]:
    """Known install locations probed at call time (mirrors plugin_api).

    T-250 shim sunset (0.1.7): only the three ``iowap-cli`` locations are
    probed — the legacy ``node-cli`` console script is gone from every
    post-sunset iowap-node install, so probing its paths is dead code.
    """
    return (
        str(home / ".hermes/hermes-agent/venv/bin/iowap-cli"),
        str(home / ".local/bin/iowap-cli"),
        "/usr/local/bin/iowap-cli",
    )


def _node_yaml_cli_pin(home: Path) -> str | None:
    """Top-level ``node_cli_path`` from ``<home>/.relay/node.yaml`` (read-only).

    Only a column-0 key counts (indented keys inside capability blocks never
    match); a missing/stale pin returns None and the chain falls through.
    """
    try:
        raw = (home / ".relay" / "node.yaml").read_text(encoding="utf-8")
    except OSError:
        return None
    match = _PIN_RE.search(raw)
    if not match:
        return None
    value = match.group(1).strip().strip("'\"")
    return value or None


def find_node_cli(home: Path | None = None) -> str | None:
    """Locate node-cli: node.yaml pin → PATH → known install locations."""
    home = Path.home() if home is None else Path(home)
    pin = _node_yaml_cli_pin(home)
    if pin:
        candidate = Path(pin).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("iowap-cli")
    if found:
        return found
    for candidate in _candidates(home):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def resolve_node_cli(home: Path | None = None) -> str:
    found = find_node_cli(home)
    if found:
        return found
    return "iowap-cli"  # let the spawn fail with a clear FileNotFoundError


async def run_node_cli_text(
    args: list[str],
    timeout: float = 90.0,
    ok: tuple[int, ...] = (0, 1),
    home: Path | None = None,
) -> str:
    """Run ``node-cli [--json] <args>`` raw — for commands whose output is
    human content (e.g. ``docs <page>`` returns markdown, not JSON)."""
    home_dir = Path.home() if home is None else Path(home)
    stdout, _rc, _stderr = await _run(args, timeout=timeout, ok=ok, home=home_dir)
    return stdout


async def run_node_cli(
    args: list[str],
    timeout: float = 90.0,
    ok: tuple[int, ...] = (0, 1),
    home: Path | None = None,
) -> dict[str, Any]:
    """Run ``node-cli --json <args>`` and return the parsed JSON payload.

    Raises:
        NodeCliError: binary missing, exit code outside ``ok`` without
            parseable JSON, or non-JSON stdout (stderr tail is attached).
        NodeCliTimeoutError: the CLI did not finish within ``timeout``.
    """
    home_dir = Path.home() if home is None else Path(home)
    stdout, rc, stderr = await _run(
        ["--json", *args], timeout=timeout, ok=ok, home=home_dir
    )
    stderr_tail = stderr.strip()[:300]
    if not stdout.strip():
        raise NodeCliError(
            f"node-cli produced no JSON output (exit {rc}): "
            f"{stderr_tail or ' '.join(args)}"
        )
    try:
        payload = _parse(stdout)
    except ValueError as exc:
        raise NodeCliError(
            f"node-cli produced non-JSON output (exit {rc}): "
            f"{stderr_tail or stdout.strip()[:300]}"
        ) from exc
    return unwrap_envelope(payload, exit_code=rc)


def parse_relay_error(text: str) -> tuple[int, str] | None:
    """Extract ``(http_code, relay_message)`` from a node-cli failure line.

    node-cli renders relay rejections on stderr as
    ``task list failed: HTTP 422: Unknown task status: fail. ...`` and the
    runner attaches that line as the stderr tail of ``NodeCliError``. This
    is the tool-side pendant of the relay's own ``_parse_relay_error``: it
    splits status code and human message so tools can raise understandable
    errors instead of raw runner noise. Returns None when ``text`` carries
    no HTTP status line (transport/setup failures stay unclassified).
    """
    match = _HTTP_ERROR_RE.search(text)
    if not match:
        return None
    return int(match.group(1)), match.group(2).strip()


async def _run(
    args: list[str],
    timeout: float,
    ok: tuple[int, ...],
    home: Path,
) -> tuple[str, int, str]:
    """Spawn node-cli with ``args`` as-is; return (stdout, rc, stderr) or raise."""
    home = Path.home() if home is None else Path(home)  # never str(None) as cwd
    cmd = [resolve_node_cli(home), *args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(home),  # never an iowap checkout (nodes/ shadow pitfall)
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise NodeCliError(
            f"node-cli not found on this host (tried pin → PATH → candidates): {exc}"
        ) from exc

    try:
        body, errb = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:  # py313+: asyncio.TimeoutError is an alias of builtin
        proc.kill()
        await proc.wait()
        raise NodeCliTimeoutError(
            f"node-cli {' '.join(args)} timed out after {timeout}s"
        ) from None

    stdout = body.decode("utf-8", "replace")
    stderr = errb.decode("utf-8", "replace")
    detail = (stderr or stdout).strip()

    if proc.returncode not in ok:
        raise NodeCliError(
            f"node-cli exit {proc.returncode} ({' '.join(args)}): {detail[:300]}"
        )
    return stdout, proc.returncode, stderr


def _parse(raw: str) -> Any:
    import json

    return json.loads(raw.strip())