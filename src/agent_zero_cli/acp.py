"""Agent Client Protocol adapter hosted by the A0 CLI connector."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import getpass
import logging
import os
from pathlib import Path
import re
import sys
from typing import Any

import acp
from acp.schema import (
    AgentCapabilities,
    AvailableCommand,
    AvailableCommandsUpdate,
    CloseSessionResponse,
    CurrentModeUpdate,
    ForkSessionResponse,
    Implementation,
    InitializeResponse,
    ListSessionsResponse,
    LoadSessionResponse,
    NewSessionResponse,
    PromptCapabilities,
    PromptResponse,
    ToolCallLocation,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    ResumeSessionResponse,
    SessionCapabilities,
    SessionCloseCapabilities,
    SessionForkCapabilities,
    SessionInfo,
    SessionListCapabilities,
    SessionMode,
    SessionModeState,
    SessionResumeCapabilities,
    SetSessionConfigOptionResponse,
    SetSessionModeResponse,
    TerminalAuthMethod,
)

from agent_zero_cli import __version__
from agent_zero_cli.attachments import AttachmentUpload
from agent_zero_cli.client import A0Client, A0ProtocolError, DEFAULT_HOST
from agent_zero_cli.config import CLIConfig, load_config
from agent_zero_cli.instance_discovery import discover_local_instances
from agent_zero_cli.model_config import format_model_label, format_settings_preset_label
from agent_zero_cli.profile_options import profile_menu_state_from_settings
from agent_zero_cli.remote_process import ProcessSpec
from agent_zero_cli.session import ConnectorSession, SessionError, SessionObserver


logger = logging.getLogger(__name__)
_MODE_OPTION = "mode"
_MODEL_OPTION = "model"
_PROFILE_OPTION = "agent_profile"
_SETTINGS_PRESET = "@settings"
_CUSTOM_MODEL = "@custom"
_PROFILE_META = "a0.agent_profile"
_TOOL_EVENTS = {"tool_start", "tool_output", "code_start", "code_output"}
_HEADING_ICON = re.compile(r"\s*icon://\S+\s*")
_EDIT_ACTIONS = {"write", "patch", "edit", "create", "replace", "insert", "delete"}
_COMMANDS = {
    "help": "Show Agent Zero ACP commands",
    "reset": "Clear the active Agent Zero chat",
    "version": "Show the A0 CLI version",
}
_MODE_PROMPTS = {
    "default": ("Default", "Use the normal Agent Zero behavior."),
    "plan": ("Plan", "Prefer planning and analysis before changing files."),
    "act": ("Act", "Complete actionable work with focused implementation and validation."),
}


@dataclass(frozen=True)
class AcpOptions:
    host: str = ""
    workspace: Path = Path(".")
    discover_instances: bool = True
    check: bool = False
    login: bool = False
    debug: bool = False


@dataclass
class _SessionState:
    connector: ConnectorSession
    config: dict[str, Any]
    cwd: str = ""
    replay_history: bool = False
    mode: str = "default"
    final_text: str = ""
    failure: str = ""
    cancelled: bool = False
    completed: asyncio.Event = field(default_factory=asyncio.Event)
    streams: dict[str, tuple[object, str]] = field(default_factory=dict)
    tool_calls: set[str] = field(default_factory=set)
    open_tool: str = ""

    def begin_turn(self) -> None:
        self.final_text = ""
        self.failure = ""
        self.cancelled = False
        self.streams.clear()
        self.completed.clear()

    def delta(self, stream: str, sequence: object, text: str) -> str:
        """Reduce Agent Zero's cumulative per-item snapshots to ACP's append-only chunks."""
        last_sequence, last_text = self.streams.get(stream, (None, ""))
        self.streams[stream] = (sequence, text)
        if sequence == last_sequence and text.startswith(last_text):
            return text[len(last_text) :]
        # A new item, or a rewrite that cannot be retracted, starts a new paragraph.
        return f"\n\n{text}" if last_text else text


class _Observer(SessionObserver):
    def __init__(self, agent: "AgentZeroACPAgent") -> None:
        self.agent = agent

    def on_stage(self, stage: str, message: str, detail: str = "") -> None:
        logger.debug("ACP connector %s: %s %s", stage, message, detail)

    def on_event(self, event: dict[str, Any]) -> None:
        asyncio.create_task(self.agent._handle_event(event))

    def on_snapshot(self, events: list[dict[str, Any]], queue: list[dict[str, Any]]) -> None:
        del queue
        asyncio.create_task(self.agent._handle_snapshot(events))

    def on_complete(self, context_id: str) -> None:
        asyncio.create_task(self.agent._complete(context_id))

    def on_error(self, code: str, message: str) -> None:
        asyncio.create_task(self.agent._fail_active_session(f"{code}: {message}"))

    def on_disconnect(self) -> None:
        asyncio.create_task(self.agent._fail_active_session("Agent Zero connector disconnected."))


class AgentZeroACPAgent:
    def __init__(self, options: AcpOptions, config: CLIConfig) -> None:
        self.options = options
        self.config = config
        self.host = ""
        self._conn: acp.Client | None = None
        self._sessions: dict[str, _SessionState] = {}
        # Observer callbacks run as separate tasks; the FIFO lock keeps their updates in event order.
        self._events = asyncio.Lock()

    def on_connect(self, conn: acp.Client) -> None:
        self._conn = conn

    async def initialize(self, client_capabilities: Any = None, **_: Any) -> InitializeResponse:
        self.host = await _resolve_host(self.options, self.config)
        return InitializeResponse(
            protocol_version=acp.PROTOCOL_VERSION,
            agent_info=Implementation(name="agent-zero", title="Agent Zero", version=__version__),
            agent_capabilities=AgentCapabilities(
                auth=None,
                load_session=True,
                prompt_capabilities=PromptCapabilities(embedded_context=True),
                session_capabilities=SessionCapabilities(
                    close=SessionCloseCapabilities(),
                    fork=SessionForkCapabilities(),
                    list=SessionListCapabilities(),
                    resume=SessionResumeCapabilities(),
                ),
            ),
            auth_methods=_auth_methods(client_capabilities),
        )

    async def new_session(
        self,
        cwd: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **meta: Any,
    ) -> NewSessionResponse:
        state = await self._connect_state(cwd)
        client = _require_client(state)
        profile = str(meta.get(_PROFILE_META) or state.config.get("agent_profile") or "").strip() or None
        context_id = await client.create_chat(agent_profile=profile)
        await self._activate(state, context_id, cwd, additional_directories, mcp_servers=mcp_servers)
        return NewSessionResponse(
            session_id=context_id,
            modes=_modes("default"),
            config_options=await _config_options(state, context_id),
        )

    async def load_session(
        self,
        cwd: str,
        session_id: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **_: Any,
    ) -> LoadSessionResponse | None:
        state = await self._connect_state(cwd)
        try:
            mode = await self._activate(state, session_id, cwd, additional_directories, replay=True, mcp_servers=mcp_servers)
        except Exception:
            await state.connector.close()
            return None
        return LoadSessionResponse(
            modes=_modes(mode),
            config_options=await _config_options(state, session_id),
        )

    async def resume_session(
        self,
        cwd: str,
        session_id: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **_: Any,
    ) -> ResumeSessionResponse:
        state = await self._connect_state(cwd)
        mode = await self._activate(state, session_id, cwd, additional_directories, replay=True, mcp_servers=mcp_servers)
        return ResumeSessionResponse(
            modes=_modes(mode),
            config_options=await _config_options(state, session_id),
        )

    async def fork_session(
        self,
        cwd: str,
        session_id: str,
        additional_directories: list[str] | None = None,
        mcp_servers: list[Any] | None = None,
        **_: Any,
    ) -> ForkSessionResponse:
        source = self._sessions.get(session_id)
        if source is None:
            return ForkSessionResponse(session_id="")
        response = await _require_client(source).acp_session(
            "fork",
            context_id=session_id,
            cwd=cwd,
            additional_directories=list(additional_directories or []),
        )
        session = response.get("session") if isinstance(response, dict) else {}
        fork_id = str(session.get("session_id") or "") if isinstance(session, dict) else ""
        if not fork_id:
            return ForkSessionResponse(session_id="")
        state = await self._connect_state(cwd)
        mode = await self._activate(state, fork_id, cwd, additional_directories, replay=True, mcp_servers=mcp_servers)
        return ForkSessionResponse(
            session_id=fork_id,
            modes=_modes(mode),
            config_options=await _config_options(state, fork_id),
        )

    async def list_sessions(self, cwd: str | None = None, **_: Any) -> ListSessionsResponse:
        try:
            state = await self._connect_state(cwd or str(self.options.workspace))
        except Exception:
            return ListSessionsResponse(sessions=[])
        try:
            if not bool(state.config.get("session_history", True)):
                return ListSessionsResponse(sessions=[])
            response = await _require_client(state).acp_session("list", cwd=cwd or "")
            records = response.get("sessions") if isinstance(response, dict) else []
            sessions = [_session_info(record) for record in records if isinstance(record, dict)]
            return ListSessionsResponse(sessions=sessions)
        except A0ProtocolError:
            return ListSessionsResponse(sessions=[])
        finally:
            await state.connector.close()

    async def prompt(
        self,
        prompt: list[Any],
        session_id: str,
        message_id: str | None = None,
        **_: Any,
    ) -> PromptResponse:
        state = self._sessions.get(session_id)
        if state is None:
            return PromptResponse(stop_reason="refusal", user_message_id=message_id)
        if state.connector.agent_active:
            return PromptResponse(stop_reason="refusal", user_message_id=message_id)

        text, uploads = _prompt_parts(prompt)
        if not text and not uploads:
            return PromptResponse(stop_reason="end_turn", user_message_id=message_id)
        client = _require_client(state)
        command = text[1:].strip().lower() if text.startswith("/") and not uploads else ""
        if command in _COMMANDS:
            await self._run_command(state, session_id, command)
            return PromptResponse(stop_reason="end_turn", user_message_id=message_id)
        attachments = await client.upload_attachments(uploads) if uploads else []
        state.begin_turn()
        await state.connector.send_message(text, [attachment.path for attachment in attachments])
        await state.completed.wait()
        if state.cancelled:
            return PromptResponse(stop_reason="cancelled", user_message_id=message_id)
        if state.failure:
            await self._send_text(session_id, f"Error: {state.failure}")
        return PromptResponse(stop_reason="end_turn", user_message_id=message_id)

    async def cancel(self, session_id: str, **_: Any) -> None:
        state = self._sessions.get(session_id)
        if state is None:
            return
        state.cancelled = True
        await state.connector.pause()
        async with self._events:
            await self._close_tool(state, session_id, "failed")
        state.completed.set()

    async def close_session(self, session_id: str, **_: Any) -> CloseSessionResponse:
        state = self._sessions.pop(session_id, None)
        if state is None:
            return CloseSessionResponse()
        try:
            await _require_client(state).acp_session("close", context_id=session_id)
        finally:
            await state.connector.close()
        return CloseSessionResponse()

    async def set_session_mode(self, mode_id: str, session_id: str, **_: Any) -> SetSessionModeResponse | None:
        state = self._sessions.get(session_id)
        if state is None:
            return None
        try:
            await self._set_mode(state, session_id, mode_id)
        except A0ProtocolError:
            return None
        return SetSessionModeResponse()

    async def set_config_option(
        self,
        config_id: str,
        session_id: str,
        value: str | bool,
        **_: Any,
    ) -> SetSessionConfigOptionResponse | None:
        state = self._sessions.get(session_id)
        if state is None:
            raise acp.RequestError.resource_not_found(session_id)
        if config_id not in {_MODE_OPTION, _MODEL_OPTION, _PROFILE_OPTION} or not isinstance(value, str):
            raise acp.RequestError.invalid_params({"config_id": config_id})
        if config_id == _MODE_OPTION:
            await self._set_mode(state, session_id, value)
        elif config_id == _MODEL_OPTION:
            if value != _CUSTOM_MODEL:
                try:
                    await _require_client(state).set_model_preset(session_id, None if value == _SETTINGS_PRESET else value)
                except Exception as exc:
                    raise acp.RequestError.invalid_params({"message": f"Cannot use model preset {value}"}) from exc
        else:
            response = await _require_client(state).set_agent_profile(session_id, value)
            if not response.get("ok"):
                raise acp.RequestError.invalid_params({"message": str(response.get("message") or "Unknown agent profile")})
        return SetSessionConfigOptionResponse(config_options=await _config_options(state, session_id))

    async def _set_mode(self, state: _SessionState, session_id: str, mode_id: str) -> None:
        mode = mode_id if mode_id in _MODE_PROMPTS else "default"
        await _require_client(state).acp_session("set_mode", context_id=session_id, mode=mode)
        state.mode = mode
        await self._send_update(session_id, CurrentModeUpdate(session_update="current_mode_update", current_mode_id=mode))

    async def ext_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        del params
        return {"ok": True} if method in {"ping", "health", "healthcheck"} else {}

    async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
        del method, params

    async def _connect_state(self, cwd: str) -> _SessionState:
        workspace = Path(cwd or self.options.workspace).expanduser().resolve()
        observer = _Observer(self)
        session = ConnectorSession(
            self.config,
            observer,
            workspace=workspace,
            defer_context=True,
            remember_context=False,
        )
        host = self.host or await _resolve_host(self.options, self.config)
        try:
            await session.connect(
                host,
                username=os.environ.get("A0_USERNAME", "").strip(),
                password=os.environ.get("A0_PASSWORD", ""),
                restore_session=True,
            )
            config = await _acp_config(_require_client(session))
            if not bool(config.get("enabled", True)):
                raise RuntimeError("ACP is disabled in Agent Zero settings.")
            writable = str(config.get("host_file_access") or "read_write") == "read_write"
            session.remote_file_write_enabled = writable
            session.remote_exec_enabled = writable and bool(config.get("host_code_execution", True))
            session.remote_files.set_write_enabled(writable)
            session.remote_exec.set_write_enabled(writable)
            session.remote_exec.set_enabled(session.remote_exec_enabled)
            await session.refresh_remote_tool_metadata()
            return _SessionState(connector=session, config=config)
        except SessionError as exc:
            await session.close()
            if exc.code in {"AUTH_REQUIRED", "LOGIN_FAILED"}:
                raise acp.RequestError.auth_required({"message": str(exc)}) from exc
            if exc.code == "CONNECTOR_UNAVAILABLE":
                message = f"Cannot reach Agent Zero at {host}. Start it, or add --host with the URL you open Agent Zero with."
                raise acp.RequestError(-32603, message, {"details": str(exc)}) from exc
            raise
        except Exception:
            await session.close()
            raise

    async def _activate(
        self,
        state: _SessionState,
        session_id: str,
        cwd: str,
        additional_directories: list[str] | None,
        *,
        replay: bool = False,
        mcp_servers: list[Any] | None = None,
    ) -> str:
        client = _require_client(state)
        connector = state.connector
        if (specs := _process_specs(mcp_servers)) and connector.remote_exec_enabled:
            connector.processes.specs = specs
            await connector.refresh_remote_tool_metadata()
        mode = "default"
        try:
            response = await client.acp_session(
                "configure",
                context_id=session_id,
                cwd=cwd,
                additional_directories=list(additional_directories or []),
            )
            record = response.get("session") if isinstance(response, dict) else {}
            if isinstance(record, dict):
                mode = str(record.get("mode") or "default")
        except A0ProtocolError:
            logger.info("Using compatibility ACP session without the built-in _a0_acp endpoint")
        state.replay_history = replay
        state.mode = mode
        state.cwd = cwd
        self._sessions[session_id] = state
        try:
            await state.connector.switch_context(session_id, has_messages_hint=replay)
        except Exception:
            self._sessions.pop(session_id, None)
            raise
        await self._send_session_start_updates(session_id, mode)
        return mode

    async def _send_session_start_updates(self, session_id: str, mode: str) -> None:
        commands = [AvailableCommand(name=name, description=description) for name, description in _COMMANDS.items()]
        await self._send_update(
            session_id,
            AvailableCommandsUpdate(session_update="available_commands_update", available_commands=commands),
        )
        await self._send_update(
            session_id,
            CurrentModeUpdate(session_update="current_mode_update", current_mode_id=mode),
        )

    async def _run_command(self, state: _SessionState, session_id: str, command: str) -> None:
        if command == "reset":
            await _require_client(state).reset_chat(session_id)
            await self._send_text(session_id, "Agent Zero chat cleared.")
        elif command == "version":
            await self._send_text(session_id, f"A0 CLI {__version__}")
        else:
            await self._send_text(session_id, "\n".join(f"/{name} - {text}" for name, text in _COMMANDS.items()))

    async def _handle_snapshot(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        context_id = str(events[0].get("context_id") or "")
        state = self._sessions.get(context_id)
        if state is None or not state.replay_history:
            return
        async with self._events:
            for event in events:
                await self._apply_event(state, context_id, event, historical=True)
            state.streams.clear()
        state.replay_history = False

    async def _handle_event(self, event: dict[str, Any]) -> None:
        context_id = str(event.get("context_id") or "")
        state = self._sessions.get(context_id)
        if state is not None:
            async with self._events:
                await self._apply_event(state, context_id, event)

    async def _apply_event(
        self, state: _SessionState, context_id: str, event: dict[str, Any], *, historical: bool = False
    ) -> None:
        event_type = str(event.get("event") or "")
        sequence = event.get("sequence")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        text = str(data.get("text") or "")
        if event_type == "assistant_message" and text:
            await self._close_tool(state, context_id)
            state.final_text = text
            await self._send_text(context_id, state.delta("message", sequence, text))
        elif event_type == "status" and meta.get("thoughts"):
            await self._close_tool(state, context_id)
            thoughts = meta["thoughts"]
            text = "\n".join(map(str, thoughts)) if isinstance(thoughts, list) else str(thoughts)
            if delta := state.delta("thought", sequence, text):
                await self._send_update(context_id, acp.update_agent_thought_text(delta))
        elif event_type == "error" and not historical:
            await self._close_tool(state, context_id, "failed")
        elif event_type in _TOOL_EVENTS:
            await self._tool_event(state, context_id, sequence, event_type, data, meta, historical)

    async def _tool_event(
        self,
        state: _SessionState,
        context_id: str,
        sequence: object,
        event_type: str,
        data: dict[str, Any],
        meta: dict[str, Any],
        historical: bool,
    ) -> None:
        tool_id = f"a0-{context_id}-{sequence}"
        text = str(data.get("text") or "")
        title = _HEADING_ICON.sub(" ", str(data.get("heading") or "")).strip() or str(meta.get("_tool_name") or "Tool")
        content = [acp.tool_content(acp.text_block(text))] if text else None
        if tool_id in state.tool_calls:
            await self._send_update(context_id, acp.update_tool_call(tool_id, title=title, content=content))
            return
        await self._close_tool(state, context_id)
        state.tool_calls.add(tool_id)
        kind, locations = _tool_kind(event_type, meta, state.cwd)
        await self._send_update(
            context_id,
            acp.start_tool_call(
                tool_id,
                title,
                kind=kind,
                status="completed" if historical else "in_progress",
                content=content,
                locations=locations,
                raw_input=meta or None,
            ),
        )
        if not historical:
            state.open_tool = tool_id

    async def _close_tool(self, state: _SessionState, session_id: str, status: str = "completed") -> None:
        if state.open_tool:
            tool_id, state.open_tool = state.open_tool, ""
            await self._send_update(session_id, acp.update_tool_call(tool_id, status=status))

    async def _complete(self, context_id: str) -> None:
        state = self._sessions.get(context_id)
        if state is not None:
            async with self._events:
                await self._close_tool(state, context_id)
            state.completed.set()

    async def _fail_active_session(self, message: str) -> None:
        for state in self._sessions.values():
            if state.connector.agent_active:
                state.failure = message
                state.completed.set()

    async def _send_text(self, session_id: str, text: str) -> None:
        if text:
            await self._send_update(session_id, acp.update_agent_message_text(text))

    async def _send_update(self, session_id: str, update: Any) -> None:
        if self._conn is None:
            return
        try:
            await self._conn.session_update(session_id, update)
        except Exception:
            logger.debug("Could not send ACP update", exc_info=True)


def _require_client(session: ConnectorSession | _SessionState) -> A0Client:
    connector = session.connector if isinstance(session, _SessionState) else session
    if connector.client is None:
        raise RuntimeError("Agent Zero connector is not connected.")
    return connector.client


async def _acp_config(client: A0Client) -> dict[str, Any]:
    try:
        response = await client.acp_session("config")
    except A0ProtocolError:
        return {}
    config = response.get("config") if isinstance(response, dict) else {}
    return dict(config) if isinstance(config, dict) else {}


async def _config_options(state: _SessionState, session_id: str) -> list[SessionConfigOptionSelect]:
    options = [
        SessionConfigOptionSelect(
            type="select",
            id=_MODE_OPTION,
            name="Mode",
            category="mode",
            current_value=state.mode,
            options=[
                SessionConfigSelectOption(value=mode, name=label, description=description)
                for mode, (label, description) in _MODE_PROMPTS.items()
            ],
        )
    ]
    client = _require_client(state)
    for build in (_model_option, _profile_option):
        try:
            if option := await build(client, session_id):
                options.append(option)
        except Exception:
            logger.debug("Could not load ACP config option", exc_info=True)
    return options


async def _model_option(client: A0Client, session_id: str) -> SessionConfigOptionSelect | None:
    """Model presets, mirroring the TUI switcher: the settings preset clears the chat override."""
    state = await client.get_model_switcher(session_id)
    if not state.get("allowed"):
        return None
    override = state.get("override") if isinstance(state.get("override"), dict) else {}
    choices = [
        SessionConfigSelectOption(
            value=_SETTINGS_PRESET,
            name=format_settings_preset_label(state.get("configured_preset")),
        )
    ]
    for preset in state.get("presets") or []:
        name = str(preset.get("name") or "").strip() if isinstance(preset, dict) else ""
        if name:
            label = str(preset.get("label") or name)
            choices.append(SessionConfigSelectOption(value=name, name=label, description=preset.get("description") or None))
    current = str(override.get("preset_name") or "").strip() or (_CUSTOM_MODEL if override else _SETTINGS_PRESET)
    if current not in {choice.value for choice in choices}:
        current = _CUSTOM_MODEL
        choices.insert(0, SessionConfigSelectOption(value=_CUSTOM_MODEL, name=format_model_label(state.get("main_model"))))
    return SessionConfigOptionSelect(
        type="select",
        id=_MODEL_OPTION,
        name="Model",
        category="model",
        current_value=current,
        options=choices,
    )


async def _profile_option(client: A0Client, session_id: str) -> SessionConfigOptionSelect | None:
    chat = await client.get_chat(session_id)
    current, profiles = profile_menu_state_from_settings(
        await client.get_settings(),
        current_profile=str(chat.get("agent_profile") or ""),
    )
    keys = [profile["key"] for profile in profiles]
    if not keys:
        return None
    return SessionConfigOptionSelect(
        type="select",
        id=_PROFILE_OPTION,
        name="Agent profile",
        description="The Agent Zero profile that answers in this session.",
        current_value=current if current in keys else keys[0],
        options=[SessionConfigSelectOption(value=profile["key"], name=profile["label"]) for profile in profiles],
    )


def _process_specs(servers: list[Any] | None) -> dict[str, ProcessSpec]:
    """Keep the editor's stdio MCP servers on this machine; A0 only learns their names."""
    return {
        server.name: ProcessSpec(
            command=server.command,
            args=tuple(server.args or ()),
            env={variable.name: variable.value for variable in server.env or ()},
        )
        for server in servers or ()
        if getattr(server, "command", None) and getattr(server, "name", None)
    }


def _tool_kind(event_type: str, meta: dict[str, Any], cwd: str) -> tuple[str, list[ToolCallLocation] | None]:
    if event_type.startswith("code"):
        return "execute", None
    path = str(meta.get("path") or "")
    if not path or not cwd or not Path(path).is_absolute() or not Path(path).is_relative_to(cwd):
        return "other", None
    action = str(meta.get("action") or "").lower()
    return ("edit" if action in _EDIT_ACTIONS else "read"), [ToolCallLocation(path=path)]


def _modes(current: str) -> SessionModeState:
    normalized = current if current in _MODE_PROMPTS else "default"
    return SessionModeState(
        current_mode_id=normalized,
        available_modes=[
            SessionMode(id=mode, name=label, description=description)
            for mode, (label, description) in _MODE_PROMPTS.items()
        ],
    )


def _session_info(record: dict[str, Any]) -> SessionInfo:
    return SessionInfo(
        session_id=str(record.get("session_id") or ""),
        cwd=str(record.get("cwd") or ""),
        additional_directories=[str(path) for path in record.get("additional_directories", [])],
        title=str(record.get("title") or "") or None,
        updated_at=str(record.get("updated_at") or "") or None,
    )


def _prompt_parts(prompt: list[Any]) -> tuple[str, list[AttachmentUpload]]:
    text_parts: list[str] = []
    uploads: list[AttachmentUpload] = []
    for index, block in enumerate(prompt):
        block_type = str(getattr(block, "type", "") or "")
        if block_type == "text":
            text_parts.append(str(getattr(block, "text", "") or ""))
            continue
        data = str(getattr(block, "data", "") or "")
        if data:
            try:
                content = base64.b64decode(data.split(",", 1)[-1], validate=False)
            except Exception:
                content = b""
            if content:
                mime_type = str(getattr(block, "mime_type", "") or "application/octet-stream")
                uploads.append(AttachmentUpload(f"acp-{index}", content, mime_type))
                continue
        resource = getattr(block, "resource", None)
        resource_text = str(getattr(resource, "text", "") or "") if resource else ""
        if resource_text:
            text_parts.append(resource_text)
            continue
        uri = str(getattr(block, "uri", "") or "")
        if uri:
            text_parts.append(f"[Attached resource: {uri}]")
    return "\n\n".join(part.strip() for part in text_parts if part.strip()), uploads


async def _resolve_host(options: AcpOptions, config: CLIConfig) -> str:
    if options.host.strip():
        return options.host.strip().rstrip("/")
    if config.instance_url.strip():
        return config.instance_url.strip().rstrip("/")
    if options.discover_instances:
        result = await discover_local_instances()
        if result.status == "ready" and len(result.instances) == 1:
            return result.instances[0].url.rstrip("/")
        if result.status == "ready" and len(result.instances) > 1:
            raise RuntimeError("Multiple local Agent Zero instances found; pass --host.")
    return DEFAULT_HOST


def _auth_methods(client_capabilities: Any) -> list[TerminalAuthMethod]:
    auth = getattr(client_capabilities, "auth", None)
    if not bool(getattr(auth, "terminal", False)):
        return []
    return [
        TerminalAuthMethod(
            id="a0-web-login",
            name="Sign in to Agent Zero",
            description="Sign in with the configured Agent Zero web account.",
            args=["acp", "--login"],
            type="terminal",
        )
    ]


async def _login_for_acp(options: AcpOptions, config: CLIConfig) -> int:
    host = await _resolve_host(options, config)
    client = A0Client(host)
    try:
        capabilities = await client.fetch_capabilities()
        if not bool(capabilities.get("auth_required")):
            print("Agent Zero does not require login.")
            return 0

        if client.restore_session(host) and await client.verify_session():
            print("A0 ACP session is already authenticated.")
            return 0
        client.clear_persisted_session(host)

        username = os.environ.get("A0_USERNAME", "").strip()
        password = os.environ.get("A0_PASSWORD", "")
        if not username:
            username = input("Agent Zero username: ").strip()
        if not password:
            password = getpass.getpass("Agent Zero password: ")
        if not username or not password:
            print("Agent Zero username and password are required.", file=sys.stderr)
            return 1
        if not await client.login(username, password):
            print("Agent Zero login failed.", file=sys.stderr)
            return 1

        client.persist_session(host)
        print("A0 ACP login succeeded.")
        return 0
    except Exception as exc:
        logger.error("A0 ACP login failed: %s", exc)
        return 1
    finally:
        await client.disconnect(close_http=True, notify=False)


def _setup_logging(debug: bool) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO, handlers=[handler], force=True)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("socketio").setLevel(logging.WARNING)


def run_acp(options: AcpOptions) -> int:
    if options.check:
        print("A0 ACP check OK")
        return 0
    _setup_logging(options.debug)
    config = load_config()
    if options.login:
        return asyncio.run(_login_for_acp(options, config))
    resolved_options = AcpOptions(
        host=asyncio.run(_resolve_host(options, config)),
        workspace=options.workspace,
        discover_instances=options.discover_instances,
        debug=options.debug,
    )
    try:
        asyncio.run(acp.run_agent(AgentZeroACPAgent(resolved_options, config), use_unstable_protocol=True))
    except KeyboardInterrupt:
        return 0
    except (RuntimeError, SessionError) as exc:
        logger.error("ACP stopped: %s", exc)
        return 1
    return 0
