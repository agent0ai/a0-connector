from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_zero_cli import remote_exec
from agent_zero_cli.remote_exec import LocalShellSession, RemoteExecManager


pytestmark = pytest.mark.anyio


class FakeShellSession:
    awaiting_marker = False
    exit_code = None

    def __init__(self, *, cwd: str | None = None) -> None:
        self.cwd = cwd
        self.commands: list[str] = []
        self.inputs: list[str] = []
        self.is_alive = True
        self.command_completed = False
        self._full_output = ""
        self._partial_output = ""

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        self.is_alive = False

    async def send_command(self, command: str) -> None:
        self.commands.append(command)
        if command == "ansi":
            self._full_output = "\x1b[31mhello\x1b[0m\r\n"
            self._partial_output = self._full_output
            self.command_completed = True
            return

        if command == "osc":
            self._full_output = "\x1b]8;;https://example.test\x07link\x1b]8;;\x07\r\n"
            self._partial_output = self._full_output
            self.command_completed = True
            return

        if command == "large":
            self.exit_code = 9
            self._full_output = "prefix\n" + "x" * (remote_exec.EXEC_OUTPUT_MAX_BYTES + 4096)
            self._partial_output = self._full_output
            self.command_completed = True
            return

        if "A0_PY_CODE" in command:
            self._full_output = "42\r\n"
            self._partial_output = self._full_output
            self.command_completed = True
            return

        if "A0_NODE_CODE" in command:
            self._full_output = "node ok\r\n"
            self._partial_output = self._full_output
            self.command_completed = True
            return

        if command == "ask":
            self._full_output = "Continue? "
            self._partial_output = self._full_output
            self.command_completed = False
            return

        if command == "silent":
            self._full_output = ""
            self._partial_output = ""
            self.command_completed = False
            return

        self._full_output = f"ran:{command}\r\n"
        self._partial_output = self._full_output
        self.command_completed = True

    async def send_input(self, text: str) -> None:
        self.inputs.append(text)
        self._full_output = f"input:{text}\r\n"
        self._partial_output = self._full_output
        self.command_completed = True

    async def reset_output(self) -> None:
        self._full_output = ""
        self._partial_output = ""

    async def read_output(
        self,
        *,
        timeout: float = 0,
        reset_full_output: bool = False,
    ) -> tuple[str, str | None]:
        del timeout, reset_full_output
        partial = self._partial_output or None
        self._partial_output = ""
        return self._full_output, partial


@pytest.fixture
def created_shells(monkeypatch: pytest.MonkeyPatch) -> list[FakeShellSession]:
    shells: list[FakeShellSession] = []

    def _create_shell_session(self: RemoteExecManager) -> FakeShellSession:
        shell = FakeShellSession(cwd=self.cwd)
        shells.append(shell)
        return shell

    monkeypatch.setattr(RemoteExecManager, "_create_shell_session", _create_shell_session)
    return shells


def _manager(tmp_path: Path, *, enabled: bool = True) -> RemoteExecManager:
    return RemoteExecManager(cwd=str(tmp_path), enabled=enabled, poll_interval=0.01)


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")
async def test_exit_status_is_per_command_and_survives_shell_exit(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        for runtime, code, status in (
            ("terminal", "echo 'unfinished", 2),
            ("terminal", "false", 1),
            ("terminal", "printf 'user@host:/tmp$'", 0),
            ("python", "raise SystemExit(23)", 23),
            ("terminal", "exit 17", 17),
            ("terminal", "true", 0),
        ):
            reply = await manager.handle_exec_op({"runtime": runtime, "code": code})
            assert reply["ok"] and reply["result"]["exit_code"] == status
            assert not reply["result"]["running"]
            if code.startswith("printf"):
                assert reply["result"]["output"] == "user@host:/tmp$"
    finally:
        await manager.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell commands")
async def test_prompt_like_output_stays_busy_and_poll_returns_late_status(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    manager.set_exec_config({"prompt_patterns": [r"fake\$"], "dialog_patterns": [r"fake\$"]})
    try:
        await manager.execute_terminal(session=0, command="false")
        started = await manager.handle_exec_op({
            "runtime": "terminal", "code": "printf 'fake$'; read answer; exit 42",
            "timeouts": {"dialog_timeout": 0},
        })
        assert started["result"]["running"] and "exit_code" not in started["result"]
        busy = await manager.execute_terminal(session=0, command="echo unexpected")
        assert busy["running"] and "exit_code" not in busy
        shell = manager._sessions[("", 0)].shell
        await shell.send_input("yes")
        await asyncio.wait_for(shell.process.wait(), 5)
        result = await manager.collect_output(session=0)
        assert result["exit_code"] == 42 and result["output"] == "fake$"
    finally:
        await manager.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
async def test_ctrl_c_interrupts_host_and_allows_next_command(tmp_path: Path) -> None:
    manager = _manager(tmp_path)
    try:
        started = await manager.handle_exec_op({
            "runtime": "terminal", "code": "echo started; sleep 30; echo unreachable",
            "timeouts": {"between_output_timeout": 0},
        })
        assert started["result"]["running"]
        reply = await asyncio.wait_for(manager.execute_terminal(
            session=0, command="\x03", allow_running=True,
        ), 5)
        assert reply["exit_code"] == 130 and "unreachable" not in reply["output"]
        assert (await manager.execute_terminal(session=0, command="echo ready"))["output"] == "ready"
    finally:
        await manager.close()


async def test_reader_handles_split_unicode_and_status(monkeypatch: pytest.MonkeyPatch) -> None:
    shell = LocalShellSession()
    pattern, wrapped = shell._wrap_command("true")
    shell._marker_pattern = pattern
    marker = re.search(r"__A0_DONE__[0-9a-f]+__", wrapped)[0]
    stream = asyncio.StreamReader()
    monkeypatch.setattr(remote_exec.locale, "getpreferredencoding", lambda _: "utf-8")

    shell.process = SimpleNamespace(stdout=stream)
    reader = asyncio.create_task(shell._reader_loop())
    stream.feed_data(b"price \xe2")
    assert (await shell.read_output(timeout=1))[0] == "price "
    stream.feed_data(b"\x82\xac\n" + marker.encode() + b":1")
    assert (await shell.read_output(timeout=1))[0] == "price €"
    assert not shell.command_completed
    stream.feed_data(b"27\n")
    stream.feed_eof()
    await reader
    assert shell.command_completed and shell.exit_code == 127
    assert (await shell.read_output())[0] == "price €"


async def test_chat_sessions_isolate_commands_input_output_and_reset(
    tmp_path: Path, created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)
    async def call(context, runtime, **args):
        result = await manager.handle_exec_op({
            "context_id": context, "session": 0, "runtime": runtime, **args,
        })
        assert result["ok"], result
        return result["result"]

    try:
        # The legacy namespace and two chats may all independently use session 0.
        await asyncio.gather(*(call(context, "terminal", code="ask", timeouts={"dialog_timeout": 0})
                               for context in (None, "chat-a", "chat-b")))
        assert len(created_shells) == 3
        assert (await call("chat-a", "terminal", code="answer-a", allow_running=True))["output"] == "input:answer-a"
        assert created_shells[0].inputs == created_shells[2].inputs == []
        assert (await call("chat-b", "output", timeouts={"first_output_timeout": 0}))["output"] == "Continue?"
        await call("chat-a", "reset")
        assert not created_shells[1].is_alive
        assert created_shells[0].is_alive and created_shells[2].is_alive
        assert (await call("chat-b", "terminal", code="answer-b", allow_running=True))["output"] == "input:answer-b"
        assert (await call(None, "terminal", code="legacy", allow_running=True))["output"] == "input:legacy"
        await call("chat-a", "python", code="print(42)")
        await call("chat-b", "nodejs", code="console.log('node ok')")
        assert "A0_PY_CODE" in created_shells[3].commands[-1]
        assert "A0_NODE_CODE" in created_shells[2].commands[-1]
    finally:
        await manager.close()
    assert all(not shell.is_alive for shell in created_shells)


@pytest.mark.parametrize("context", [False, 7, [], {}, "x" * 257])
async def test_remote_exec_rejects_invalid_context_before_creating_shell(
    tmp_path: Path, created_shells: list[FakeShellSession], context,
) -> None:
    manager = _manager(tmp_path)
    result = await manager.handle_exec_op({"runtime": "terminal", "code": "ansi", "context_id": context})
    assert not result["ok"]
    assert "context_id" in result["error"]
    assert not created_shells


@pytest.mark.parametrize(
    "size",
    [
        0,
        1,
        remote_exec.EXEC_OUTPUT_MAX_BYTES - 1,
        remote_exec.EXEC_OUTPUT_MAX_BYTES,
        remote_exec.EXEC_OUTPUT_MAX_BYTES + 1,
    ],
)
def test_exec_output_boundary_matrix(tmp_path: Path, size: int) -> None:
    manager = _manager(tmp_path)
    output = "x" * size

    result = manager._bound_exec_output({"output": output}, session=7)

    if size <= remote_exec.EXEC_OUTPUT_MAX_BYTES:
        assert result == {"output": output}
        assert list(tmp_path.glob("a0-exec-output-*.log")) == []
    else:
        output_file = Path(result["output_file"])
        assert result["output_truncated"] is True
        assert len(result["output"].encode("utf-8")) <= remote_exec.EXEC_OUTPUT_MAX_BYTES
        assert result["output_total_bytes"] == size
        assert result["output_sha256"] == hashlib.sha256(output.encode()).hexdigest()
        assert output_file.read_text(encoding="utf-8") == output


def test_default_timeout_config_matches_core_code_execution(tmp_path: Path) -> None:
    manager = _manager(tmp_path)

    assert manager._exec_config.code_exec_timeouts == {
        "first_output_timeout": 30,
        "between_output_timeout": 15,
        "max_exec_timeout": 240,
        "dialog_timeout": 5,
    }
    assert manager._exec_config.output_timeouts == {
        "first_output_timeout": 120,
        "between_output_timeout": 60,
        "max_exec_timeout": 600,
        "dialog_timeout": 5,
    }


async def test_remote_exec_uses_connector_local_runtime_without_core_checkout(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)

    result = await manager.handle_exec_op(
        {
            "op_id": "exec-terminal",
            "runtime": "terminal",
            "session": 0,
            "code": "ansi",
        }
    )

    assert result["ok"] is True
    assert result["result"]["output"] == "hello"
    assert result["result"]["running"] is False
    assert created_shells[0].commands == ["ansi"]

    await manager.close()


async def test_remote_exec_streams_output_to_the_listener(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)
    seen: list[tuple[str, bool]] = []

    async def listener(output: str, append: bool) -> None:
        seen.append((output, append))

    request = {"op_id": "exec-stream", "runtime": "terminal", "session": 0, "code": "ansi"}
    result = await manager.handle_exec_op(request, listener)

    assert seen == [("hello", True)] and result["result"]["output"] == "hello"

    await manager.close()


async def test_stream_listener_can_finish_after_the_shell(tmp_path: Path, created_shells) -> None:
    manager = _manager(tmp_path)

    async def listener(output: str, append: bool) -> None:
        if output == "Continue?":
            await created_shells[0].send_input("done")

    result = await manager.handle_exec_op({"runtime": "terminal", "code": "ask"}, listener)
    assert result["result"]["output"] == "input:done"
    await manager.close()


async def test_remote_exec_strips_osc_terminal_sequences(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)

    result = await manager.handle_exec_op(
        {
            "op_id": "exec-osc",
            "runtime": "terminal",
            "session": 0,
            "code": "osc",
        }
    )

    assert result["ok"] is True
    assert result["result"]["output"] == "link"
    assert created_shells[0].commands == ["osc"]

    await manager.close()


async def test_remote_exec_spills_oversized_output_and_returns_bounded_tail(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)

    result = await manager.handle_exec_op(
        {
            "op_id": "exec-large",
            "runtime": "terminal",
            "session": 7,
            "code": "large",
        }
    )

    assert result["ok"] is True
    output = result["result"]["output"]
    output_path = Path(result["result"]["output_file"])
    assert result["result"]["exit_code"] == 9
    full_output = created_shells[0]._full_output
    assert len(output.encode("utf-8")) <= remote_exec.EXEC_OUTPUT_MAX_BYTES
    assert output.startswith("[Output truncated to the final bytes. Full output: ")
    assert output.endswith("x" * 1024)
    assert result["result"]["output_truncated"] is True
    assert result["result"]["output_total_bytes"] == len(full_output.encode("utf-8"))
    assert result["result"]["output_sha256"] == hashlib.sha256(
        full_output.encode("utf-8")
    ).hexdigest()
    assert output_path.parent == tmp_path
    assert output_path.read_text(encoding="utf-8") == full_output
    assert list(tmp_path.glob(".*.partial-*")) == []

    await manager.close()


def test_windows_shell_prefers_pwsh_when_available(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands = {
        "pwsh.exe": r"C:\Program Files\PowerShell\7\pwsh.exe",
        "powershell.exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    }
    monkeypatch.setattr(remote_exec.os, "name", "nt")
    monkeypatch.setattr(remote_exec.shutil, "which", lambda name: commands.get(name))

    command = LocalShellSession(cwd=None)._shell_command()

    assert command[0] == commands["pwsh.exe"]


async def test_exec_op_payload_timeouts_override_connector_defaults(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)

    result = await manager.handle_exec_op(
        {
            "op_id": "exec-timeout",
            "runtime": "terminal",
            "session": 0,
            "code": "silent",
            "timeouts": {
                "first_output_timeout": 0,
                "between_output_timeout": 1,
                "max_exec_timeout": 5,
                "dialog_timeout": 0,
            },
        }
    )

    assert result["ok"] is True
    assert result["result"]["running"] is True
    assert "after 0 seconds with no output" in result["result"]["message"]
    assert created_shells[0].commands == ["silent"]

    await manager.close()


async def test_terminal_python_and_nodejs_runtimes_are_supported(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)

    terminal_result = await manager.handle_exec_op(
        {
            "op_id": "exec-terminal",
            "runtime": "terminal",
            "session": 0,
            "code": "ansi",
        }
    )
    python_result = await manager.handle_exec_op(
        {
            "op_id": "exec-python",
            "runtime": "python",
            "session": 1,
            "code": "print(42)",
        }
    )
    node_result = await manager.handle_exec_op(
        {
            "op_id": "exec-node",
            "runtime": "nodejs",
            "session": 2,
            "code": "console.log('ok')",
        }
    )

    assert terminal_result["ok"] is True
    assert terminal_result["result"]["output"] == "hello"

    assert python_result["ok"] is True
    assert python_result["result"]["output"] == "42"
    assert "A0_PY_CODE" in created_shells[1].commands[0]
    assert sys.executable in created_shells[1].commands[0]

    assert node_result["ok"] is True
    assert node_result["result"]["output"] == "node ok"
    assert "A0_NODE_CODE" in created_shells[2].commands[0]

    await manager.close()


async def test_terminal_input_sends_keystrokes_into_running_session(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)
    manager.set_exec_config(
        {
            "version": 1,
            "code_exec_timeouts": {
                "first_output_timeout": 0,
                "between_output_timeout": 1,
                "max_exec_timeout": 5,
                "dialog_timeout": 0,
            },
            "output_timeouts": {
                "first_output_timeout": 0,
                "between_output_timeout": 1,
                "max_exec_timeout": 5,
                "dialog_timeout": 0,
            },
            "dialog_patterns": [r"\?\s*$"],
        }
    )

    running_result = await manager.handle_exec_op(
        {
            "op_id": "exec-ask",
            "runtime": "terminal",
            "session": 0,
            "code": "ask",
        }
    )
    input_result = await manager.handle_exec_op(
        {
            "op_id": "exec-input",
            "runtime": "terminal",
            "allow_running": True,
            "session": 0,
            "code": "y",
        }
    )

    assert running_result["ok"] is True
    assert running_result["result"]["running"] is True
    assert "Potential dialog detected" in running_result["result"]["message"]

    assert input_result["ok"] is True
    assert input_result["result"]["output"] == "input:y"
    assert input_result["result"]["running"] is False
    assert created_shells[0].inputs == ["y"]

    await manager.close()


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX shell quoting")
@pytest.mark.parametrize("reply", ["hello", ""])
async def test_terminal_input_reaches_real_process_without_shell_bookkeeping(tmp_path: Path, reply: str) -> None:
    manager = _manager(tmp_path)
    manager.set_exec_config({
        "version": 1,
        "code_exec_timeouts": {
            "first_output_timeout": 1, "between_output_timeout": 1,
            "max_exec_timeout": 5, "dialog_timeout": 0,
        },
        "dialog_patterns": [r"\?\s*$"],
    })
    workdir = tmp_path / "child"
    workdir.mkdir()
    code = 'print("REPLY=" + repr(input("Continue? ")), flush=True)'
    command = f"cd child\n{shlex.quote(sys.executable)} -u -c {shlex.quote(code)} # trailing comment"
    try:
        started = await manager.handle_exec_op({"runtime": "terminal", "code": command})
        assert started["ok"] and started["result"]["running"]
        assert started["result"]["output"] == "Continue?"
        answered = await manager.handle_exec_op({"runtime": "terminal", "code": reply, "allow_running": True})
        assert answered["ok"] and not answered["result"]["running"]
        assert answered["result"]["exit_code"] == 0
        assert answered["result"]["output"] == f"REPLY={reply!r}"
        next_command = await manager.handle_exec_op({"runtime": "terminal", "code": "pwd"})
        assert next_command["ok"] and next_command["result"]["output"] == str(workdir)
        idle_input = await manager.handle_exec_op({"runtime": "terminal", "code": "printf idle", "allow_running": True})
        assert idle_input["ok"] and idle_input["result"]["output"] == "idle"
    finally:
        await manager.close()


async def test_removed_input_runtime_has_no_alias(tmp_path: Path, created_shells: list[FakeShellSession]) -> None:
    manager = _manager(tmp_path)
    result = await manager.handle_exec_op({"runtime": "input", "keyboard": "yes"})
    assert not result["ok"]
    assert "runtime must be one of" in result["error"]
    assert created_shells == []


async def test_terminal_runtime_reset_true_closes_running_session_and_runs_replacement(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
) -> None:
    manager = _manager(tmp_path)
    manager.set_exec_config(
        {
            "version": 1,
            "code_exec_timeouts": {
                "first_output_timeout": 0,
                "between_output_timeout": 1,
                "max_exec_timeout": 5,
                "dialog_timeout": 0,
            },
            "output_timeouts": {
                "first_output_timeout": 0,
                "between_output_timeout": 1,
                "max_exec_timeout": 5,
                "dialog_timeout": 0,
            },
            "dialog_patterns": [r"\?\s*$"],
        }
    )

    running_result = await manager.handle_exec_op(
        {
            "op_id": "exec-ask",
            "runtime": "terminal",
            "session": 0,
            "code": "ask",
        }
    )
    replacement_result = await manager.handle_exec_op(
        {
            "op_id": "exec-reset-run",
            "runtime": "terminal",
            "session": 0,
            "code": "ansi",
            "reset": True,
        }
    )

    assert running_result["ok"] is True
    assert running_result["result"]["running"] is True
    assert len(created_shells) == 2
    assert created_shells[0].is_alive is False
    assert created_shells[0].commands == ["ask"]
    assert created_shells[1].commands == ["ansi"]
    assert replacement_result["ok"] is True
    assert replacement_result["result"]["output"] == "hello"
    assert replacement_result["result"]["running"] is False

    await manager.close()


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX shell quoting")
async def test_shell_close_terminates_child_process_that_keeps_stdout_open(
    tmp_path: Path,
) -> None:
    shell = LocalShellSession(cwd=str(tmp_path))
    sleeper = "import time; print('ready', flush=True); time.sleep(30)"

    await shell.connect()
    await shell.send_command(f"{shlex.quote(sys.executable)} -c {shlex.quote(sleeper)}")
    output, _ = await shell.read_output(timeout=2)

    assert "ready" in output
    await asyncio.wait_for(shell.close(), timeout=5)


@pytest.mark.parametrize("allow_running", [False, True])
async def test_mutating_exec_runtimes_are_blocked_when_local_access_is_read_only(
    tmp_path: Path,
    created_shells: list[FakeShellSession],
    allow_running: bool,
) -> None:
    manager = RemoteExecManager(
        cwd=str(tmp_path),
        enabled=True,
        allow_writes=False,
        poll_interval=0.01,
    )

    result = await manager.handle_exec_op(
        {
            "op_id": "exec-read-only",
            "runtime": "terminal",
            "allow_running": allow_running,
            "session": 0,
            "code": "ansi",
        }
    )

    assert result["ok"] is False
    assert "Press F3 to switch to Read&Write" in result["error"]
    assert created_shells == []

    await manager.close()
