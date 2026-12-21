"""Curated IOWAP tools over the node-cli runner.

v1 read set (T-003): relay_status, node_list, capabilities_list, docs.
The write set (task_submit/task_result/artifact_download) lands in T-004.
T-235 adds task_list to the read set — filtered task queries on the
node-cli task-list filters of the T-268 server backend.
T-274 makes the write set error-transparent: relay rejections and
transport failures return ``{'error': {http_status, detail, raw}}``
results instead of bubbling NodeCliError (the task_result 'not found'
branch predates this and stays).
T-033 adds artifact_link to the read set — short-lived signed download
URLs for relay artifacts, minted via node-cli; error-transparent too.
Destructive surface is deliberately absent — see the project DECISIONS.md.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from iowap_client_mcp import tracking
from iowap_client_mcp.envelope import find_first_completed_stage_result
from iowap_client_mcp.nodecli import (
    NodeCliError,
    NodeCliToolError,
    parse_relay_error,
    run_node_cli,
    run_node_cli_text,
)

__all__ = [
    "ALL_TOOLS",
    "READ_TOOLS",
    "WRITE_TOOLS",
    "artifact_download",
    "artifact_link",
    "capabilities_list",
    "docs",
    "file_get",
    "file_send",
    "node_list",
    "register_read_tools",
    "register_write_tools",
    "relay_status",
    "task_list",
    "task_result",
    "task_submit",
]
READ_TOOLS = ("relay_status", "node_list", "capabilities_list", "docs", "task_list", "artifact_link")
WRITE_TOOLS = ("task_submit", "task_result", "artifact_download", "file_send", "file_get")
ALL_TOOLS = READ_TOOLS + WRITE_TOOLS

# Node IDs are uppercase alphanumeric tokens (e.g. NODE23A4, AMKJA9AE — NOT
# strict base32: digits 0-9 all occur). A node NAME passed as --owner crashes
# the relay with a 500 — validate before spawning.
_NODE_ID_RE = re.compile(r"^[A-Z0-9]{3,16}$")
_CAPABILITY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_WAIT_CAP = 90
_POLL_INTERVAL = 2.0


async def relay_status() -> dict[str, Any]:
    """Relay health: version, mode, node counts, queue depth, task counters.

    Unauthenticated probe; works while the local node daemon is down.
    An unreachable relay returns ``{"ok": false, "error": ...}`` — data,
    not a tool failure (the CLI answers an unreachable relay with its v1
    error envelope; the runner turns that into NodeCliToolError, which is
    mapped back to the data shape here).
    """
    try:
        return await run_node_cli(["server", "health"], timeout=20.0)
    except NodeCliToolError as exc:
        return {"ok": False, "error": exc.message}


async def node_list() -> dict[str, Any]:
    """Fleet overview: node IDs, names, status, capabilities, load."""
    nodes = await run_node_cli(["node", "list"], timeout=20.0)
    return {"count": len(nodes), "nodes": nodes}


def _invert_capability_nodes(nodes: list[Any]) -> dict[str, list[str]]:
    """Map capability name → list of node IDs offering it (any node, any role).

    This mirrors the node-capability inventory recipe of the operations
    skill — here it lives in code, not agent knowledge.
    """
    owners: dict[str, list[str]] = {}
    for node in nodes or []:
        node_id = node.get("node_id")
        if not node_id:
            continue
        for capability in node.get("capabilities") or []:
            name = capability.get("name")
            if name:
                owners.setdefault(name, []).append(node_id)
    return owners


async def capabilities_list() -> dict[str, Any]:
    """What the relay can do: input schemas **and** owning node IDs.

    Merges ``capabilities server`` (which already carries ``input_schema``)
    with ``node list`` (which carries per-node capabilities) — one call
    answers "what exists, who executes it, how do I call it".
    """
    caps = await run_node_cli(["capabilities", "server"], timeout=30.0)
    nodes = await run_node_cli(["node", "list"], timeout=20.0)
    owners = _invert_capability_nodes(nodes)
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cap in caps or []:
        name = cap.get("name")
        if not name or name in seen:
            continue
        seen.add(name)
        merged.append(
            {
                "name": name,
                "type": cap.get("type"),
                "description": cap.get("description"),
                "version": cap.get("version"),
                "available": cap.get("available"),
                "input_schema": cap.get("input_schema"),
                "node_ids": owners.get(name, []),
            }
        )
    return {"count": len(merged), "capabilities": merged}


async def docs(page: str | None = None) -> dict[str, Any]:
    """Live relay documentation.

    Without ``page``: the available doc pages (name, title, url, available).
    With ``page``: the page content (markdown — node-cli returns text, not
    JSON, for named pages).
    """
    if page is None:
        return {"pages": await run_node_cli(["docs"], timeout=20.0)}
    content = await run_node_cli_text(["docs", page], timeout=30.0)
    return {"page": page, "content": content.rstrip("\n")}


def _created_sort_key(row: dict[str, Any]) -> tuple[int, str]:
    """Newest-first key on ``created_at`` (ISO-8601); unparseable sinks last.

    Bucket 1 = parseable timestamp, compared as a UTC-normalized ISO string
    (lexicographic == chronological there); bucket 0 = missing/unparseable
    — under ``reverse=True`` those rows sink to the end without raising.
    """
    raw = row.get("created_at")
    value = raw if isinstance(raw, str) and raw.strip() else ""
    if value:
        parsed: datetime | None = None
        try:
            parsed = datetime.fromisoformat(value)  # py311+ parses 'Z' suffix
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return (1, parsed.astimezone(UTC).isoformat())
    return (0, value)


async def task_list(
    submitted_by: str | None = None,
    owner_node_id: str | None = None,
    status: str | None = None,
    created_since: str | None = None,
    created_until: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Query tasks with optional filters (AND-combined relay-side).

    Passthrough params: ``status`` is a comma-separated list (e.g.
    ``"failed,cancelled"``) the relay validates (unknown → 422);
    ``submitted_by`` is a node ID; ``created_since``/``created_until`` are
    ISO-8601 timestamps. A non-admin node listing tasks submitted by a
    FOREIGN node ID is rejected with HTTP 400 — both rejections surface as
    clean tool errors (no runner noise).

    ``owner_node_id`` must be a node ID from ``node_list`` — a node NAME
    breaks the relay, so it is rejected before spawning (same guard as
    ``task_submit``).

    Returns compact rows ``{"task_id", "task_name", "status", "created_at",
    "updated_at", "submitted_by", "owner_node_id"}`` — deliberately NO
    stage payloads (fetch those per task via ``task_result``). Rows are
    sorted newest-first and sliced to the first ``limit`` (default 50)
    CLIENT-side: the relay has no LIMIT parameter (T-268).
    """
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise TypeError(f"limit must be an integer, got {type(limit).__name__}")
    if limit < 1:
        raise ValueError("limit must be >= 1 — the client slices after sorting")
    if owner_node_id and not _NODE_ID_RE.match(owner_node_id):
        raise ValueError(
            f"owner_node_id {owner_node_id!r} is not a node ID — use node_list "
            "(IDs are uppercase alphanumeric tokens like NODE23A4; a node NAME breaks the relay)"
        )
    args = ["task", "list"]
    if submitted_by:
        args += ["--submitted-by", submitted_by]
    if owner_node_id:
        args += ["--owner", owner_node_id]
    if status:
        args += ["--status", status]
    if created_since:
        args += ["--since", created_since]
    if created_until:
        args += ["--until", created_until]
    try:
        payload = await run_node_cli(args, timeout=30.0)
    except NodeCliError as exc:
        if isinstance(exc, NodeCliToolError):
            parsed_error = parse_relay_error(exc.message)
            if parsed_error is None:
                if exc.http_status is None:
                    raise
                parsed_error = (exc.http_status, exc.message)
        else:
            parsed_error = parse_relay_error(str(exc))
            if parsed_error is None:  # transport/setup failure — propagate verbatim
                raise
        code, message = parsed_error
        if code == 400:
            message += (
                " — non-admin nodes may only list tasks they submitted "
                "themselves (pass the host's own submitted_by, or ask an admin)"
            )
        raise NodeCliError(f"relay rejected task list (HTTP {code}): {message}") from exc
    rows = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        rows = []
    compact = [
        {
            "task_id": row.get("task_id"),
            "task_name": row.get("task_name"),
            "status": row.get("status"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "submitted_by": row.get("submitted_by"),
            "owner_node_id": row.get("owner_node_id"),
        }
        for row in rows
        if isinstance(row, dict)
    ]
    compact.sort(key=_created_sort_key, reverse=True)
    limited = compact[:limit]
    return {"count": len(limited), "tasks": limited}


async def artifact_link(
    artifact_id: str,
    ttl_seconds: int | None = None,
    max_downloads: int | None = None,
) -> dict[str, Any]:
    """Create a short-lived single-use download URL for a relay artifact (T-033).

    The URL itself is the bearer — one GET downloads the file without an
    ``Authorization`` header, then the link is exhausted (defaults:
    900 s TTL, max 1 download; both server-clamped loud). This is a
    READ-scope tool (it writes no files and only asks the relay to mint a
    link); ``artifact_download`` remains the file-write variant. Relay
    rejections (404/422) and transport failures return
    ``{'error': {'http_status', 'detail', 'raw'}}`` instead of raising
    (T-274).
    """
    argv = ["artifact", "link", artifact_id]
    if ttl_seconds is not None:
        argv += ["--ttl-seconds", str(int(ttl_seconds))]
    if max_downloads is not None:
        argv += ["--max-downloads", str(int(max_downloads))]
    try:
        payload = await run_node_cli(argv, timeout=30.0)
    except NodeCliError as exc:
        return _relay_error_result(exc)  # T-274: no raw exception to the host
    return {
        "artifact_id": artifact_id,
        "url": payload.get("url"),
        "expires_at": payload.get("expires_at"),
        "max_downloads": payload.get("max_downloads"),
        "cli_output": payload,
    }


def register_read_tools(server: Any) -> None:
    """Attach the v1 read toolset to a MCPServer instance."""
    _t: Callable[..., Any] = server.tool
    _t(
        name="relay_status",
        description=(
            "IOWAP relay health: version, mode, database/scheduler state, "
            "nodes online/total, queue depth, task/stage counters. Unauth "
            "probe — data even when the relay is unreachable ({ok:false, ...})."
        ),
    )(relay_status)
    _t(
        name="node_list",
        description=(
            "List all IOWAP nodes: node_id (needed for --owner targets), "
            "name, status online/offline, capabilities, load, queue depth."
        ),
    )(node_list)
    _t(
        name="capabilities_list",
        description=(
            "List relay capabilities with full input_schema AND the node_ids "
            "that own each capability. Submit tasks against a capability from "
            "here: payload must match input_schema; pass one of node_ids as "
            "owner_node_id to direct the task."
        ),
    )(capabilities_list)
    _t(
        name="docs",
        description=(
            "Read the live relay documentation served by the relay. Without "
            "page: available pages. With page: that page's markdown content."
        ),
    )(docs)
    _t(
        name="task_list",
        description=(
            "Query tasks with AND-combined filters (all optional): "
            "submitted_by, owner_node_id (node ID, not name), status as csv "
            "(relay-validated, e.g. failed,cancelled), created_since/"
            "created_until (ISO-8601). Returns compact task rows (no stages "
            "— fetch those per task via task_result), sorted newest-first "
            "client-side, first limit (default 50). Relay 4xx rejections "
            "(400 non-admin foreign submitted_by, 422 unknown status) come "
            "back as clear errors."
        ),
    )(task_list)
    _t(
        name="artifact_link",
        description=(
            "Create a short-lived single-use download URL for a relay "
            "artifact; the URL itself is the bearer. Optional ttl_seconds "
            "(default 900, accepted 30..86400) and max_downloads (default 1, "
            "cap 10). Relay/transport failures return {'error': "
            "{http_status, detail, raw}} instead of raising."
        ),
    )(artifact_link)


async def _track_task(
    task_id: str | None,
    *,
    capability: str | None,
    name: str | None,
    owner: str | None,
    delegated: bool,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Best-effort merge into the shared track store (T-007: in-process).

    Same flock/store semantics as the session bridge and the desktop
    plugin backend — no external binary required. Tracking must never
    break a submit; a missing store dir degrades to ``tracked: false``.
    """
    if not task_id:
        return {"tracked": False, "reason": "submit returned no task_id"}
    return tracking.merge(  # type: ignore[return-value]
        task_id,
        capability=capability or "unknown",
        name=name,
        owner=owner,
        delegated=delegated,
        session_id=session_id,
    )


def _stage_arg(capability: str, payload: dict[str, Any]) -> str:
    if not _CAPABILITY_RE.match(capability):
        raise ValueError(
            f"invalid capability name {capability!r} (pattern: "
            "letters/digits with . _ - separators)"
        )
    return f"{capability}:{json.dumps(payload, separators=(',', ':'))}"


def _allowed_capabilities() -> set[str] | None:
    """Operator allowlist from ``IOWAP_ALLOW_CAPS`` (csv), or None = open.

    Read per call so MCP-host configuration (``--env IOWAP_ALLOW_CAPS=…``)
    applies live; unset/empty means no restriction (local-first trust model).
    """
    raw = os.environ.get("IOWAP_ALLOW_CAPS", "")
    allowed = {entry.strip() for entry in raw.split(",") if entry.strip()}
    return allowed or None


# T-274: the runner embeds the stderr tail after one of three fixed
# preambles (see nodecli.run_node_cli/_run); this recovers the tail verbatim.
_RUNNER_TAIL_RE = re.compile(
    r"^node-cli (?:produced (?:no JSON|non-JSON) output \(exit \d+\)"
    r"|exit \d+ \(.*?\)"
    r"|not found on this host \(tried pin → PATH → candidates\)"
    r"): (.*)$",
    re.DOTALL,
)


def _stderr_tail(exc: NodeCliError) -> str:
    """Peel the runner prefix off a NodeCliError to recover the stderr tail.

    The runner raises fixed preambles with the child's stderr tail attached
    after ``: ``; this recovers that tail so the error result carries what
    stderr actually said. Unmatched formats (timeout line, future runner
    variants) fall back to the full message — diagnostics, never worth
    raising over.
    """
    text = str(exc)
    match = _RUNNER_TAIL_RE.match(text)
    if match is None:
        return text
    return match.group(1).strip() or text


def _relay_error_result(exc: NodeCliError) -> dict[str, Any]:
    """Structured tool-result replacement for a NodeCliError (T-274).

    ``{'error': {'http_status': int | None, 'detail': relay message,
    'raw': stderr tail}}`` — parse_relay_error() classifies the runner's
    embedded stderr tail (parsed on the tail, not the full message, so a
    payload that itself contains ``HTTP <code>:`` text never confuses the
    classification); without an HTTP status line (transport errors, a bare
    ``HTTP 500:``) both ``detail`` and ``raw`` degrade to the tail itself.
    """
    if isinstance(exc, NodeCliToolError):
        raw = exc.message
        parsed = parse_relay_error(raw)
        if parsed is None:
            return {
                "error": {
                    "http_status": exc.http_status,
                    "detail": raw,
                    "raw": raw,
                    "code": exc.code,
                }
            }
        code, message = parsed
        return {
            "error": {
                "http_status": exc.http_status or code,
                "detail": message,
                "raw": raw,
                "code": exc.code,
            }
        }
    raw = _stderr_tail(exc)
    parsed = parse_relay_error(raw)
    if parsed is None:
        return {"error": {"http_status": None, "detail": raw, "raw": raw}}
    code, message = parsed
    return {"error": {"http_status": code, "detail": message, "raw": raw}}


async def task_submit(
    capability: str,
    payload: dict[str, Any],
    owner_node_id: str | None = None,
    wait_seconds: int = 0,
    name: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Submit a task against a capability; optionally wait for completion.

    ``payload`` must match the capability's ``input_schema`` (see
    ``capabilities_list``). ``owner_node_id`` directs the task to one node —
    it must be a node ID from ``node_list``/``capabilities_list`` (a node
    NAME would crash the relay with a 500). Owner-directed tasks are
    tracked as ``delegated``; since T-227 the relay lets the admin, the
    owner node, and the sender (submitted_by) read the task — this node
    can fetch its own owner-directed results.

    ``session_id`` records the submitting agent session id in the track
    store — the desktop plugin's task watcher uses it as the composer
    target and posts stage/final updates back into exactly that session
    (fail-closed; falls back to a notification when the session is not
    mounted). Omit it to track without a session target.

    ``wait_seconds`` (capped at 90) polls for a short while; long-running
    tasks should be polled via ``task_result`` instead. ``name`` labels
    the row on the desktop Tasks page (optional).

    Relay rejections and transport failures land in
    ``{'error': {'http_status', 'detail', 'raw'}}`` (T-274) instead of
    raising — ``detail`` carries the relay message when the stderr tail
    parses to an HTTP status, ``raw`` the tail itself. Validation errors
    (payload shape, node ID, allowlist) still raise.
    """
    if not isinstance(payload, dict):
        raise TypeError("payload must be a JSON object (dict)")
    if owner_node_id and not _NODE_ID_RE.match(owner_node_id):
        raise ValueError(
            f"owner_node_id {owner_node_id!r} is not a node ID — use node_list "
            "(IDs are uppercase alphanumeric tokens like NODE23A4; a node NAME breaks the relay)"
        )
    allowed = _allowed_capabilities()
    if allowed and capability not in allowed:
        raise ValueError(
            f"capability {capability!r} not in IOWAP_ALLOW_CAPS allowlist — "
            f"operator-set allowed capabilities: {sorted(allowed)}"
        )
    wait = max(0, min(int(wait_seconds), _WAIT_CAP))

    args = ["task", "submit", "--stage", _stage_arg(capability, payload)]
    if name:
        args += ["--name", name[:120]]
    if owner_node_id:
        args += ["--owner", owner_node_id]
    try:
        submit_payload = await run_node_cli(args, timeout=30.0)
    except NodeCliError as exc:
        return _relay_error_result(exc)  # T-274: no raw exception to the host
    task_id = submit_payload.get("task_id")

    result: dict[str, Any] = {
        "task_id": task_id,
        "status": submit_payload.get("status"),
        "owner_node_id": owner_node_id,
        "name": name,
    }
    result["tracking"] = await _track_task(
        task_id,
        capability=capability,
        name=name,
        owner=owner_node_id,
        delegated=bool(owner_node_id),
        session_id=(session_id or "").strip()[:64] or None,
    )

    if not wait or not task_id:
        return result

    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        await asyncio.sleep(_POLL_INTERVAL)
        status = await task_result(task_id)
        if status.get("status") in ("completed", "failed", "timed_out", "cancelled"):
            return {
                **result,
                "status": status.get("status"),
                "result": status.get("result"),
                "waited_seconds": round(wait - (deadline - time.monotonic()), 1),
            }
    return {
        **result,
        "status": "pending",
        "result": None,
        "waited_seconds": wait,
        "hint": "still running — poll task_result(task_id)",
    }


async def task_result(task_id: str) -> dict[str, Any]:
    """Fetch a task's state and result (first completed stage, envelope-unwrapped).

    Read scope since T-227: admin, the owner node, or the sender
    (``submitted_by``) — this node sees its own owner-directed results.
    If the CLI still reports ``not found`` (different identity, pruned
    task), that is surfaced as ``status: "not_found"`` with a hint, not
    as a tool failure. Every other NodeCliError (relay rejection,
    transport failure) becomes a ``{'error': {'http_status', 'detail',
    'raw'}}`` result instead of raising (T-274).
    """
    try:
        payload = await run_node_cli(["task", "result", task_id], timeout=30.0)
    except NodeCliError as exc:
        # v1 envelope: structured not_found code; legacy CLI: match the
        # relay-side 'not found' wording on the stderr tail (the runner's own
        # transport preamble never reaches this branch).
        if (isinstance(exc, NodeCliToolError) and exc.code == "not_found") or (
            "not found" in _stderr_tail(exc)
        ):
            return {
                "task_id": task_id,
                "status": "not_found",
                "hint": (
                    "task not readable from this node's identity — since T-227 "
                    "admin, the owner node, and the sender (submitted_by) "
                    "can read it; submit from the owning/sending node's token"
                ),
            }
        return _relay_error_result(exc)  # T-274: the remaining error paths
    task = payload.get("task") or {}
    stages = payload.get("stages") or []
    return {
        "task_id": task_id,
        "status": task.get("status"),
        "claimed_by": task.get("claimed_by"),
        "owner_node_id": task.get("owner_node_id"),
        "result": find_first_completed_stage_result(payload),
        "stages_count": len(stages),
        "stages": stages,
    }


async def artifact_download(
    artifact_id: str,
    output_path: str,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Download a task artifact to an explicit local path and verify it.

    ``output_path`` must be absolute (or is resolved against the home
    directory). This is a FILE WRITE: an existing file is refused unless
    ``overwrite: true`` is passed (the caller states the destruction
    explicitly). The node-cli writes the bytes; this tool checks the file
    afterwards so the caller does not trust the CLI message alone. A
    failed download (relay 404/5xx, transport failure) returns
    ``{'error': {'http_status', 'detail', 'raw'}}`` instead of raising
    (T-274); the local target stays untouched.
    """
    target = Path(output_path).expanduser()
    if not target.is_absolute():
        target = Path.home() / target
    if target.is_file() and not overwrite:
        raise FileExistsError(
            f"{target} exists — pass overwrite=true to replace the file explicitly"
        )
    try:
        payload = await run_node_cli(
            ["artifact", "download", artifact_id, "--output", str(target)],
            timeout=300.0,
        )
    except NodeCliError as exc:
        return _relay_error_result(exc)  # T-274: no raw exception to the host
    exists = target.is_file()
    return {
        "artifact_id": artifact_id,
        "path": str(target),
        "exists": exists,
        "bytes": target.stat().st_size if exists else None,
        "cli_output": payload,
    }


async def file_send(
    path: str,
    capability: str,
    force_mode: str | None = None,
    owner_node_id: str | None = None,
    name: str | None = None,
    priority: int = 0,
    source: str | None = None,
    backup_type: str | None = None,
    interval: int = 5,
    wait_seconds: int = 0,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Send a local file to an IOWAP capability via the CLI transfer ladder.

    Thin wrapper over ``iowap-cli --json file send``: the CLI picks the
    transfer mode (inline / artifact / bridge) from the relay's transfer
    configuration and the capability's declared ``upload_modes`` — the
    thresholds live on the relay and are never hard-coded here. Pass
    ``force_mode`` ("inline" | "artifact" | "bridge") to pin a mode
    explicitly (it must be in the capability's ``upload_modes``).

    ``capability`` is the receiving capability (see ``capabilities_list``
    for its ``input_schema``); the file field is derived by the CLI from
    that schema. ``source``/``backup_type`` apply to ``backup.create``.
    ``owner_node_id`` must be a node ID (not a name). ``wait_seconds``
    (capped at 90) polls briefly for the submitted task's completion; long
    tasks: poll ``task_result(task_id)`` afterwards. The task is merged into
    the shared tracking store (best-effort). Operator allowlist
    ``IOWAP_ALLOW_CAPS`` applies. Relay/transport failures return
    ``{'error': {http_status, detail, raw, code}}`` instead of raising.
    """
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise FileNotFoundError(f"file not found: {file_path}")
    if not _CAPABILITY_RE.match(capability):
        raise ValueError(
            f"invalid capability name {capability!r} (pattern: "
            "letters/digits with . _ - separators)"
        )
    if force_mode is not None and force_mode not in ("inline", "artifact", "bridge"):
        raise ValueError("force_mode must be one of: inline, artifact, bridge")
    if owner_node_id and not _NODE_ID_RE.match(owner_node_id):
        raise ValueError(
            f"owner_node_id {owner_node_id!r} is not a node ID — use node_list "
            "(IDs are uppercase alphanumeric tokens like NODE23A4; a node NAME breaks the relay)"
        )
    allowed = _allowed_capabilities()
    if allowed and capability not in allowed:
        raise ValueError(
            f"capability {capability!r} not in IOWAP_ALLOW_CAPS allowlist — "
            f"operator-set allowed capabilities: {sorted(allowed)}"
        )
    if backup_type is not None and backup_type not in ("full", "incremental"):
        raise ValueError("backup_type must be 'full' or 'incremental'")

    argv = ["file", "send", str(file_path), "--cap", capability]
    if force_mode:
        argv += ["--force", force_mode]
    if name:
        argv += ["--name", name[:120]]
    if priority:
        argv += ["--priority", str(int(priority))]
    if owner_node_id:
        argv += ["--owner", owner_node_id]
    if source:
        argv += ["--source", source]
    if backup_type:
        argv += ["--type", backup_type]
    if interval != 5:
        argv += ["--interval", str(int(interval))]
    try:
        payload = await run_node_cli(argv, timeout=300.0)
    except NodeCliError as exc:
        return _relay_error_result(exc)

    submit_payload = payload.get("submit") or {}
    task_id = submit_payload.get("task_id") or submit_payload.get("id")
    result: dict[str, Any] = {
        "status": payload.get("status", "sent"),
        "mode": payload.get("mode"),
        "size_bytes": payload.get("size_bytes"),
        "task_id": task_id,
        "artifact_id": payload.get("artifact_id"),
        "storage_ref": payload.get("storage_ref"),
        "owner_node_id": owner_node_id,
        "name": name,
    }
    result["tracking"] = await _track_task(
        task_id,
        capability=capability,
        name=name,
        owner=owner_node_id,
        delegated=bool(owner_node_id),
        session_id=(session_id or "").strip()[:64] or None,
    )
    wait = max(0, min(int(wait_seconds), _WAIT_CAP))
    if not wait or not task_id:
        return result
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        await asyncio.sleep(_POLL_INTERVAL)
        task_state = await task_result(task_id)
        if task_state.get("status") in ("completed", "failed", "timed_out", "cancelled"):
            return {
                **result,
                "status": task_state.get("status"),
                "result": task_state.get("result"),
                "waited_seconds": round(wait - (deadline - time.monotonic()), 1),
            }
    return {
        **result,
        "status": "pending",
        "result": None,
        "waited_seconds": wait,
        "hint": "still running — poll task_result(task_id)",
    }


async def file_get(
    ref: str,
    capability: str,
    output_path: str | None = None,
    owner_node_id: str | None = None,
    name: str | None = None,
    priority: int = 0,
    interval: int = 5,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Fetch a file through an IOWAP capability onto this host's disk.

    Thin wrapper over ``iowap-cli --json file get``: ``ref`` is the file
    reference of the serving capability (``path`` for storage.fetch,
    ``backup_id`` for backup.restore, ``channel_id`` for
    storage.download_channel — derived by the CLI from the capability's
    ``input_schema``). The CLI waits for the task result and writes the
    bytes (inline payload or bridge stream) to ``output_path``.

    This is a FILE WRITE: an existing target is refused unless
    ``overwrite: true`` is passed. Relay/transport failures return
    ``{'error': {http_status, detail, raw, code}}`` instead of raising.
    """
    if not _CAPABILITY_RE.match(capability):
        raise ValueError(
            f"invalid capability name {capability!r} (pattern: "
            "letters/digits with . _ - separators)"
        )
    if owner_node_id and not _NODE_ID_RE.match(owner_node_id):
        raise ValueError(
            f"owner_node_id {owner_node_id!r} is not a node ID — use node_list "
            "(IDs are uppercase alphanumeric tokens like NODE23A4; a node NAME breaks the relay)"
        )
    allowed = _allowed_capabilities()
    if allowed and capability not in allowed:
        raise ValueError(
            f"capability {capability!r} not in IOWAP_ALLOW_CAPS allowlist — "
            f"operator-set allowed capabilities: {sorted(allowed)}"
        )
    target: Path | None = None
    if output_path:
        target = Path(output_path).expanduser()
        if not target.is_absolute():
            target = Path.home() / target
        if target.exists() and not overwrite:
            raise FileExistsError(
                f"{target} exists — pass overwrite=true to replace the file explicitly"
            )

    argv = ["file", "get", ref, "--cap", capability]
    if target is not None:
        argv += ["--output", str(target)]
    if name:
        argv += ["--name", name[:120]]
    if priority:
        argv += ["--priority", str(int(priority))]
    if owner_node_id:
        argv += ["--owner", owner_node_id]
    if interval != 5:
        argv += ["--interval", str(int(interval))]
    try:
        payload = await run_node_cli(argv, timeout=300.0)
    except NodeCliError as exc:
        return _relay_error_result(exc)

    resolved_str = payload.get("path") or (str(target) if target else "")
    resolved = Path(resolved_str) if resolved_str else None
    exists = bool(resolved and resolved.is_file())
    return {
        "status": payload.get("status", "downloaded"),
        "mode": payload.get("mode"),
        "path": str(resolved) if resolved else None,
        "size_bytes": payload.get("size_bytes"),
        "exists": exists,
        "cli_output": payload,
    }


def register_write_tools(server: Any) -> None:
    """Attach the v1 write toolset to a MCPServer instance."""
    _t: Callable[..., Any] = server.tool
    _t(
        name="task_submit",
        description=(
            "Submit an IOWAP task: payload must match the capability's "
            "input_schema (capabilities_list); owner_node_id must be a node "
            "ID (not a name); name labels the row on the desktop Tasks page. "
            "wait_seconds<=90 polls briefly; long tasks: poll task_result "
            "afterwards. Auto-merges into the task tracking store "
            "(in-process). Operators can restrict submitable capabilities "
            "via IOWAP_ALLOW_CAPS (csv env; unset = all). Relay rejections "
            "and transport failures return {'error': {http_status, detail, "
            "raw}} instead of raising."
        ),
    )(task_submit)
    _t(
        name="task_result",
        description=(
            "Fetch task state + result (first completed stage, envelope "
            "unwrapped). Read scope: admin, owner node, or the sender "
            "(submitted_by, T-227) — this node can fetch its own "
            "owner-directed results. Unreadable tasks come back as "
            "{status: 'not_found', hint}; other relay/transport failures "
            "as {'error': {http_status, detail, raw}} instead of raising."
        ),
    )(task_result)
    _t(
        name="artifact_download",
        description=(
            "Download a task artifact to an absolute local path; refuses to "
            "overwrite an existing file unless overwrite=true. Verifies the "
            "file exists afterwards and reports its size. Failed downloads "
            "(relay 404/5xx, transport) return {'error': {http_status, "
            "detail, raw}} instead of raising; the target stays untouched."
        ),
    )(artifact_download)
    _t(
        name="file_send",
        description=(
            "Send a local file to an IOWAP capability (any size). The CLI "
            "picks the transfer mode (inline / artifact / bridge) from the "
            "relay's live transfer limits and the capability's upload_modes — "
            "no hard-coded thresholds; force_mode pins a mode explicitly. "
            "capability comes from capabilities_list; owner_node_id must be a "
            "node ID. wait_seconds<=90 polls briefly for the task result; "
            "long tasks: poll task_result(task_id). Failures return "
            "{'error': {http_status, detail, raw, code}} instead of raising."
        ),
    )(file_send)
    _t(
        name="file_get",
        description=(
            "Fetch a file through an IOWAP capability onto this host: ref is "
            "the serving capability's reference (path for storage.fetch, "
            "backup_id for backup.restore, channel_id for "
            "storage.download_channel); capability comes from "
            "capabilities_list. The CLI waits for the result and writes the "
            "bytes (inline or bridge) to output_path; an existing target is "
            "refused unless overwrite=true. Failures return {'error': "
            "{http_status, detail, raw, code}} instead of raising."
        ),
    )(file_get)
