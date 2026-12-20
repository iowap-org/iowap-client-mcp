"""Tests for the file transfer MCP tools (file_send / file_get) and the
v1 JSON envelope unwrap in the node-cli runner."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from iowap_client_mcp import nodecli, tools
from iowap_client_mcp.nodecli import NodeCliToolError, unwrap_envelope
from iowap_client_mcp.tools import file_get, file_send


# ---------------------------------------------------------------------------
# unwrap_envelope
# ---------------------------------------------------------------------------


def test_unwrap_envelope_returns_data_on_ok():
    env = {"v": 1, "ok": True, "data": [{"node_id": "NODE23A4"}]}
    assert unwrap_envelope(env) == [{"node_id": "NODE23A4"}]


def test_unwrap_envelope_raises_structured_error_on_failure():
    env = {
        "v": 1,
        "ok": False,
        "error": {"code": "not_found", "message": "Task x: not found"},
    }
    with pytest.raises(NodeCliToolError) as exc:
        unwrap_envelope(env, exit_code=1)
    assert exc.value.code == "not_found"
    assert exc.value.message == "Task x: not found"
    assert exc.value.exit_code == 1


def test_unwrap_envelope_carries_http_status_and_hint():
    env = {
        "v": 1,
        "ok": False,
        "error": {
            "code": "relay_error",
            "message": "submit failed: HTTP 422: nope",
            "http_status": 422,
            "hint": "try again",
        },
    }
    with pytest.raises(NodeCliToolError) as exc:
        unwrap_envelope(env)
    assert exc.value.http_status == 422
    assert exc.value.hint == "try again"


def test_unwrap_envelope_passes_legacy_payloads_through():
    legacy = {"task_id": "task_1", "status": "pending"}
    assert unwrap_envelope(legacy) is legacy
    assert unwrap_envelope([1, 2]) == [1, 2]


# ---------------------------------------------------------------------------
# validation guards (no subprocess may fire)
# ---------------------------------------------------------------------------


def test_send_missing_file_raises_before_spawn(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        tools, "run_node_cli", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    with pytest.raises(FileNotFoundError):
        asyncio.run(file_send(str(tmp_path / "nope.bin"), "storage.store"))


def test_send_rejects_invalid_force_mode(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    monkeypatch.setattr(
        tools, "run_node_cli", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    with pytest.raises(ValueError, match="force_mode"):
        asyncio.run(file_send(str(f), "storage.store", force_mode="carrier-pigeon"))


def test_send_rejects_node_name_as_owner(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    monkeypatch.setattr(
        tools, "run_node_cli", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    with pytest.raises(ValueError, match="node ID"):
        asyncio.run(file_send(str(f), "storage.store", owner_node_id="felix-m4-v4"))


def test_send_allowlist_denies(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    monkeypatch.setenv("IOWAP_ALLOW_CAPS", "chat.ai")
    monkeypatch.setattr(
        tools, "run_node_cli", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    with pytest.raises(ValueError, match="IOWAP_ALLOW_CAPS"):
        asyncio.run(file_send(str(f), "storage.store"))


def test_get_refuses_existing_target_without_overwrite(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "out.bin"
    target.write_bytes(b"old")
    monkeypatch.setattr(
        tools, "run_node_cli", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    with pytest.raises(FileExistsError):
        asyncio.run(file_get("some/ref", "storage.fetch", output_path=str(target)))


# ---------------------------------------------------------------------------
# file_send
# ---------------------------------------------------------------------------


def test_send_maps_cli_arguments_and_result(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "report.pdf"
    f.write_bytes(b"%PDF")
    captured: dict = {}

    async def _fake(args, **kwargs):
        captured["args"] = args
        captured["timeout"] = kwargs.get("timeout")
        return {
            "status": "sent",
            "mode": "artifact",
            "size_bytes": 4,
            "submit": {"task_id": "task_ABC", "status": "pending"},
            "artifact_id": "art_1",
        }

    async def _track(task_id, **kwargs):
        captured["track"] = (task_id, kwargs)
        return {"tracked": True}

    monkeypatch.setattr(tools, "run_node_cli", _fake)
    monkeypatch.setattr(tools, "_track_task", _track)

    result = asyncio.run(
        file_send(
            str(f),
            "storage.store",
            force_mode="artifact",
            owner_node_id="NODE23A4",
            name="report",
            priority=3,
            interval=7,
        )
    )

    assert captured["args"] == [
        "file", "send", str(f), "--cap", "storage.store",
        "--force", "artifact", "--name", "report", "--priority", "3",
        "--owner", "NODE23A4", "--interval", "7",
    ]
    assert result["status"] == "sent"
    assert result["mode"] == "artifact"
    assert result["task_id"] == "task_ABC"
    assert result["artifact_id"] == "art_1"
    assert result["tracking"] == {"tracked": True}
    assert captured["track"][0] == "task_ABC"


def test_send_auto_mode_needs_no_force_flag(tmp_path: Path, monkeypatch) -> None:
    """Default: the CLI chooses the mode (no --force on the command line)."""
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")
    captured: list = []

    async def _fake(args, **kwargs):
        captured.append(args)
        return {"status": "sent", "mode": "inline", "size_bytes": 1,
                "submit": {"task_id": "task_1", "status": "pending"}}

    async def _track(task_id, **kwargs):
        return {"tracked": False}

    monkeypatch.setattr(tools, "run_node_cli", _fake)
    monkeypatch.setattr(tools, "_track_task", _track)
    result = asyncio.run(file_send(str(f), "storage.store"))
    assert "--force" not in captured[0]
    assert result["mode"] == "inline"


def test_send_waits_for_task_result_when_asked(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")

    async def _fake(args, **kwargs):
        return {"status": "sent", "mode": "inline", "size_bytes": 1,
                "submit": {"task_id": "task_1", "status": "pending"}}

    async def _track(task_id, **kwargs):
        return {"tracked": False}

    async def _task_result(task_id):
        return {"task_id": task_id, "status": "completed", "result": {"ok": True}}

    async def _sleep(_s):
        return None

    monkeypatch.setattr(tools, "run_node_cli", _fake)
    monkeypatch.setattr(tools, "_track_task", _track)
    monkeypatch.setattr(tools, "task_result", _task_result)
    monkeypatch.setattr(tools.asyncio, "sleep", _sleep)

    result = asyncio.run(file_send(str(f), "storage.store", wait_seconds=5))
    assert result["status"] == "completed"
    assert result["result"] == {"ok": True}


def test_send_error_envelope_becomes_error_result(tmp_path: Path, monkeypatch) -> None:
    f = tmp_path / "a.bin"
    f.write_bytes(b"x")

    async def _boom(args, **kwargs):
        raise NodeCliToolError(
            "relay_error",
            "submit failed: HTTP 422: payload invalid",
            http_status=422,
        )

    monkeypatch.setattr(tools, "run_node_cli", _boom)
    result = asyncio.run(file_send(str(f), "storage.store"))
    assert result["error"]["http_status"] == 422
    assert result["error"]["detail"] == "payload invalid"
    assert result["error"]["code"] == "relay_error"


# ---------------------------------------------------------------------------
# file_get
# ---------------------------------------------------------------------------


def test_get_maps_cli_arguments_and_result(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "out.bin"
    captured: dict = {}

    async def _fake(args, **kwargs):
        captured["args"] = args
        target.write_bytes(b"12345")
        return {"status": "downloaded", "mode": "bridge",
                "path": str(target), "size_bytes": 5}

    monkeypatch.setattr(tools, "run_node_cli", _fake)
    result = asyncio.run(
        file_get("chan_1", "storage.download_channel", output_path=str(target))
    )
    assert captured["args"] == [
        "file", "get", "chan_1", "--cap", "storage.download_channel",
        "--output", str(target),
    ]
    assert result["status"] == "downloaded"
    assert result["mode"] == "bridge"
    assert result["path"] == str(target)
    assert result["exists"] is True
    assert result["size_bytes"] == 5


def test_get_overwrite_allows_existing_target(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "out.bin"
    target.write_bytes(b"old")

    async def _fake(args, **kwargs):
        target.write_bytes(b"new")
        return {"status": "downloaded", "mode": "inline",
                "path": str(target), "size_bytes": 3}

    monkeypatch.setattr(tools, "run_node_cli", _fake)
    result = asyncio.run(
        file_get("ref", "storage.fetch", output_path=str(target), overwrite=True)
    )
    assert result["exists"] is True
    assert target.read_bytes() == b"new"


# ---------------------------------------------------------------------------
# runner integration: fake CLI emitting the v1 envelope
# ---------------------------------------------------------------------------


def test_runner_unwraps_v1_envelope_end_to_end(tmp_path: Path, monkeypatch) -> None:
    exe = tmp_path / "bin" / "iowap-cli"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text(
        "#!/bin/sh\n"
        "printf '%s' '{\"v\":1,\"ok\":true,\"data\":{\"status\":\"sent\",\"mode\":\"inline\"}}'\n",
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | 0o111)
    monkeypatch.setattr(nodecli, "resolve_node_cli", lambda home=None: str(exe))
    payload = asyncio.run(nodecli.run_node_cli(["file", "send", "x", "--cap", "c"],
                                               home=tmp_path))
    assert payload == {"status": "sent", "mode": "inline"}


def test_runner_raises_tool_error_from_v1_error_envelope(tmp_path: Path, monkeypatch) -> None:
    exe = tmp_path / "bin" / "iowap-cli"
    exe.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(
        {"v": 1, "ok": False,
         "error": {"code": "not_found", "message": "Task task_X: not found"}}
    )
    exe.write_text(f"#!/bin/sh\nprintf '%s' '{body}'\nexit 1\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | 0o111)
    monkeypatch.setattr(nodecli, "resolve_node_cli", lambda home=None: str(exe))
    with pytest.raises(NodeCliToolError) as exc:
        asyncio.run(nodecli.run_node_cli(["task", "result", "task_X"], ok=(0, 1),
                                         home=tmp_path))
    assert exc.value.code == "not_found"
