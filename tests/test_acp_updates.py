from __future__ import annotations

import asyncio
from typing import Any

import pytest

from agent_zero_cli.acp import AcpOptions, AgentZeroACPAgent, _SessionState
from agent_zero_cli.config import CLIConfig


class _Conn:
    def __init__(self) -> None:
        self.updates: list[Any] = []

    async def session_update(self, session_id: str, update: Any) -> None:
        self.updates.append(update)


class _Client:
    def __init__(self) -> None:
        self.resets: list[str] = []

    async def reset_chat(self, context_id: str) -> dict[str, Any]:
        self.resets.append(context_id)
        return {"ok": True}


class _Connector:
    agent_active = False

    def __init__(self) -> None:
        self.client = _Client()
        self.sent: list[str] = []

    async def send_message(self, text: str, attachments: list[str]) -> None:
        self.sent.append(text)


def _agent(cwd: str = "/work") -> tuple[AgentZeroACPAgent, _SessionState, _Conn]:
    agent = AgentZeroACPAgent(AcpOptions(host="http://agent.test"), CLIConfig())
    state = _SessionState(connector=_Connector(), config={}, cwd=cwd)
    agent._sessions["ctx"] = state
    agent._conn = _Conn()
    return agent, state, agent._conn


def _event(sequence: int, event: str, text: str = "", heading: str = "", **meta: Any) -> dict[str, Any]:
    data: dict[str, Any] = {"text": text, "heading": heading}
    if meta:
        data["meta"] = meta
    return {"context_id": "ctx", "sequence": sequence, "event": event, "data": data}


def _kinds(conn: _Conn) -> list[tuple[str, Any]]:
    out = []
    for update in conn.updates:
        kind = update.session_update
        if kind in {"agent_message_chunk", "agent_thought_chunk"}:
            out.append((kind, update.content.text))
        else:
            out.append((kind, update.status))
    return out


@pytest.mark.anyio
async def test_thoughts_tools_and_answer_follow_the_log() -> None:
    agent, _, conn = _agent()

    for event in [
        _event(1, "status", heading="A0: plan", thoughts=["read the file"]),
        _event(1, "status", heading="A0: plan", thoughts=["read the file", "then patch it"]),
        _event(2, "tool_start", heading="icon://edit Editing main.py", action="patch", path="/work/main.py"),
        _event(2, "tool_start", text="patched", heading="icon://edit Editing main.py", action="patch", path="/work/main.py"),
        _event(3, "code_start", heading="icon://terminal pytest", code="pytest"),
        _event(3, "code_start", text="ok", heading="pytest icon://done_all", code="pytest"),
        _event(4, "assistant_message", text="Done."),
    ]:
        await agent._handle_event(event)
    await agent._complete("ctx")

    assert _kinds(conn) == [
        ("agent_thought_chunk", "read the file"),
        ("agent_thought_chunk", "\nthen patch it"),
        ("tool_call", "in_progress"),
        ("tool_call_update", None),
        ("tool_call_update", "completed"),
        ("tool_call", "in_progress"),
        ("tool_call_update", None),
        ("tool_call_update", "completed"),
        ("agent_message_chunk", "Done."),
    ]
    edit, run = conn.updates[2], conn.updates[5]
    assert (edit.title, edit.kind, [location.path for location in edit.locations]) == (
        "Editing main.py",
        "edit",
        ["/work/main.py"],
    )
    assert conn.updates[3].content[0].content.text == "patched"
    assert (run.kind, run.locations) == ("execute", None)
    assert (run.title, conn.updates[6].title) == ("pytest", "pytest")


@pytest.mark.anyio
async def test_paths_outside_the_workspace_are_not_locations() -> None:
    agent, _, conn = _agent()

    await agent._handle_event(_event(1, "tool_start", heading="Reading", action="read", path="/a0/usr/notes.md"))

    assert (conn.updates[0].kind, conn.updates[0].locations) == ("other", None)


@pytest.mark.anyio
async def test_errors_and_cancel_fail_the_open_tool() -> None:
    agent, state, conn = _agent()

    await agent._handle_event(_event(1, "code_start", heading="build"))
    await agent._handle_event(_event(2, "error", text="boom"))
    await agent._handle_event(_event(3, "code_start", heading="retry"))
    state.connector.pause = lambda: asyncio.sleep(0)
    await agent.cancel("ctx")

    assert [status for kind, status in _kinds(conn) if kind == "tool_call_update"] == ["failed", "failed"]
    assert state.completed.is_set()


@pytest.mark.anyio
async def test_history_replays_tools_as_completed() -> None:
    agent, state, conn = _agent()
    state.replay_history = True

    await agent._handle_snapshot([_event(1, "tool_start", text="ok", heading="Search"), _event(2, "assistant_message", text="Hi")])

    assert _kinds(conn) == [("tool_call", "completed"), ("agent_message_chunk", "Hi")]
    assert state.open_tool == "" and state.replay_history is False


@pytest.mark.anyio
async def test_slash_commands_run_locally() -> None:
    agent, state, conn = _agent()

    class _Prompt:
        type = "text"

        def __init__(self, text: str) -> None:
            self.text = text

    reset = await agent.prompt([_Prompt("/reset")], "ctx")
    await agent.prompt([_Prompt("/version")], "ctx")

    assert reset.stop_reason == "end_turn"
    assert state.connector.client.resets == ["ctx"]
    assert state.connector.sent == []
    assert conn.updates[-1].content.text.startswith("A0 CLI ")
