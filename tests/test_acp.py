from __future__ import annotations

import base64
from typing import Any

import acp
import pytest
from acp.schema import AuthCapabilities, ClientCapabilities

from agent_zero_cli import acp as acp_mod
from agent_zero_cli.acp import AcpOptions, AgentZeroACPAgent, _SessionState, _login_for_acp, _prompt_parts
from agent_zero_cli.config import CLIConfig


class _Text:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class _Binary:
    type = "image"
    mime_type = "image/png"

    def __init__(self, data: str) -> None:
        self.data = data


def test_acp_prompt_translation() -> None:
    text, uploads = _prompt_parts(
        [_Text("  inspect this  "), _Binary(base64.b64encode(b"png").decode())]
    )

    assert text == "inspect this"
    assert [(upload.filename, upload.content, upload.mime_type) for upload in uploads] == [
        ("acp-1", b"png", "image/png")
    ]


@pytest.mark.anyio
async def test_acp_initialize_returns_schema_valid_close_capabilities() -> None:
    response = await AgentZeroACPAgent(AcpOptions(host="http://agent.test"), CLIConfig()).initialize()

    assert response.protocol_version == acp.PROTOCOL_VERSION
    assert response.agent_capabilities.auth is None
    assert response.agent_capabilities.session_capabilities.close is not None
    assert response.auth_methods == []


@pytest.mark.anyio
async def test_acp_initialize_advertises_terminal_login_only_when_supported() -> None:
    response = await AgentZeroACPAgent(AcpOptions(host="http://agent.test"), CLIConfig()).initialize(
        client_capabilities=ClientCapabilities(auth=AuthCapabilities(terminal=True))
    )

    assert len(response.auth_methods) == 1
    method = response.auth_methods[0]
    assert method.id == "a0-web-login"
    assert method.type == "terminal"
    assert method.args == ["acp", "--login"]


class _LoginClient:
    auth_required = True
    restored = False
    session_valid = False
    login_result = True
    instances: list["_LoginClient"] = []

    def __init__(self, host: str) -> None:
        self.host = host
        self.login_calls: list[tuple[str, str]] = []
        self.persisted_hosts: list[str] = []
        self.cleared_hosts: list[str] = []
        self.disconnected = False
        self.__class__.instances.append(self)

    async def fetch_capabilities(self) -> dict[str, bool]:
        return {"auth_required": self.auth_required}

    def restore_session(self, host: str) -> bool:
        assert host == self.host
        return self.restored

    async def verify_session(self) -> bool:
        return self.session_valid

    def clear_persisted_session(self, host: str) -> None:
        self.cleared_hosts.append(host)

    async def login(self, username: str, password: str) -> bool:
        self.login_calls.append((username, password))
        return self.login_result

    def persist_session(self, host: str) -> None:
        self.persisted_hosts.append(host)

    async def disconnect(self, **_: object) -> None:
        self.disconnected = True


@pytest.mark.anyio
async def test_acp_login_reuses_verified_saved_session(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _LoginClient.instances = []
    _LoginClient.restored = True
    _LoginClient.session_valid = True
    monkeypatch.setattr(acp_mod, "A0Client", _LoginClient)

    exit_code = await _login_for_acp(AcpOptions(host="http://agent.test"), CLIConfig())

    client = _LoginClient.instances[0]
    assert exit_code == 0
    assert client.login_calls == []
    assert client.persisted_hosts == []
    assert client.disconnected is True
    assert "already authenticated" in capsys.readouterr().out


@pytest.mark.anyio
async def test_acp_login_persists_only_verified_session(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _LoginClient.instances = []
    _LoginClient.restored = False
    _LoginClient.session_valid = False
    _LoginClient.login_result = True
    monkeypatch.setattr(acp_mod, "A0Client", _LoginClient)
    monkeypatch.setenv("A0_USERNAME", "agent-zero-user")
    monkeypatch.setenv("A0_PASSWORD", "ephemeral-password")

    exit_code = await _login_for_acp(AcpOptions(host="http://agent.test"), CLIConfig())

    client = _LoginClient.instances[0]
    assert exit_code == 0
    assert client.login_calls == [("agent-zero-user", "ephemeral-password")]
    assert client.cleared_hosts == ["http://agent.test"]
    assert client.persisted_hosts == ["http://agent.test"]
    assert client.disconnected is True
    assert "login succeeded" in capsys.readouterr().out


@pytest.mark.anyio
async def test_acp_login_does_not_persist_failed_credentials(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _LoginClient.instances = []
    _LoginClient.restored = False
    _LoginClient.session_valid = False
    _LoginClient.login_result = False
    monkeypatch.setattr(acp_mod, "A0Client", _LoginClient)
    monkeypatch.setenv("A0_USERNAME", "agent-zero-user")
    monkeypatch.setenv("A0_PASSWORD", "wrong-password")

    exit_code = await _login_for_acp(AcpOptions(host="http://agent.test"), CLIConfig())

    client = _LoginClient.instances[0]
    assert exit_code == 1
    assert client.persisted_hosts == []
    assert client.disconnected is True
    assert "login failed" in capsys.readouterr().err


class _ProtectedSession:
    def __init__(self, *_: object, **__: object) -> None:
        self.closed = False

    async def connect(self, *_: object, **__: object) -> None:
        from agent_zero_cli.session import SessionError

        raise SessionError("AUTH_REQUIRED", "auth required", stage="login")

    async def close(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_acp_protected_host_reports_auth_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acp_mod, "ConnectorSession", _ProtectedSession)
    agent = AgentZeroACPAgent(AcpOptions(host="http://agent.test"), CLIConfig())

    with pytest.raises(acp.RequestError) as error:
        await agent.new_session(cwd="/tmp")

    assert error.value.code == -32000


class _UnreachableSession(_ProtectedSession):
    async def connect(self, *_: object, **__: object) -> None:
        from agent_zero_cli.session import SessionError

        raise SessionError("CONNECTOR_UNAVAILABLE", "All connection attempts failed", stage="capabilities")


@pytest.mark.anyio
async def test_acp_unreachable_host_names_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(acp_mod, "ConnectorSession", _UnreachableSession)
    agent = AgentZeroACPAgent(AcpOptions(host="http://localhost:5080"), CLIConfig())

    with pytest.raises(acp.RequestError) as error:
        await agent.new_session(cwd="/tmp")

    assert "Cannot reach Agent Zero at http://localhost:5080" in str(error.value)




class _StubConnector:
    agent_active = False


class _RecordingConn:
    def __init__(self) -> None:
        self.chunks: list[str] = []

    async def session_update(self, session_id: str, update: Any) -> None:
        self.chunks.append(update.content.text)


@pytest.mark.anyio
async def test_acp_assistant_message_streams_only_deltas() -> None:
    """Cumulative assistant_message snapshots must reduce to append-only deltas."""
    agent = AgentZeroACPAgent(AcpOptions(host="http://agent.test"), CLIConfig())
    state = _SessionState(connector=_StubConnector(), config={})
    agent._sessions["ctx-1"] = state
    conn = _RecordingConn()
    agent._conn = conn

    snapshots = ["Hello", "Hello, w", "Hello, world", "Hello, world!"]
    for text in snapshots:
        await agent._handle_event({"context_id": "ctx-1", "event": "assistant_message", "data": {"text": text}})

    assert conn.chunks == ["Hello", ", w", "orld", "!"]
    # concatenated streamed deltas equal the final text exactly
    assert "".join(conn.chunks) == snapshots[-1]
    assert state.final_text == snapshots[-1]

    # a new turn resets the delta cursor
    state.begin_turn()
    assert state.streams == {}


@pytest.mark.anyio
async def test_acp_assistant_message_separates_items_and_rewrites() -> None:
    """New log items and in-place rewrites start a new paragraph instead of gluing copies."""
    agent = AgentZeroACPAgent(AcpOptions(host="http://agent.test"), CLIConfig())
    state = _SessionState(connector=_StubConnector(), config={})
    agent._sessions["ctx-2"] = state
    conn = _RecordingConn()
    agent._conn = conn

    for sequence, text in [(1, "Checking"), (1, "Checking files"), (2, "Done"), (2, "Redone")]:
        await agent._handle_event(
            {"context_id": "ctx-2", "sequence": sequence, "event": "assistant_message", "data": {"text": text}}
        )

    assert conn.chunks == ["Checking", " files", "\n\nDone", "\n\nRedone"]
