from __future__ import annotations

from typing import Any

import acp
import pytest

from agent_zero_cli.acp import AcpOptions, AgentZeroACPAgent, _SessionState
from agent_zero_cli.config import CLIConfig


class _Core:
    def __init__(self) -> None:
        self.profile = "agent0"
        self.created_with: list[str | None] = []
        self.calls: list[tuple[str, Any]] = []

    async def create_chat(self, *, agent_profile: str | None = None) -> str:
        self.created_with.append(agent_profile)
        if agent_profile:
            self.profile = agent_profile
        return "ctx-1"

    async def acp_session(self, action: str, **payload: Any) -> dict[str, Any]:
        self.calls.append((action, payload))
        return {"ok": True, "session": {"mode": payload.get("mode", "default")}}

    async def get_chat(self, context_id: str) -> dict[str, Any]:
        return {"agent_profile": self.profile}

    async def get_settings(self) -> dict[str, Any]:
        return {
            "settings": {"agent_profile": "agent0"},
            "additional": {
                "agent_subdirs": [
                    {"key": "agent0", "label": "Agent 0"},
                    {"key": "researcher", "label": "Researcher"},
                ]
            },
        }

    async def set_agent_profile(self, context_id: str, profile: str) -> dict[str, Any]:
        if profile not in {"agent0", "researcher"}:
            return {"ok": False, "message": f"Unknown profile: {profile}"}
        self.profile = profile
        return {"ok": True, "agent_profile": profile}


class _Connector:
    def __init__(self, core: _Core) -> None:
        self.client = core

    async def switch_context(self, context_id: str, **_: Any) -> None:
        return None


def _agent(core: _Core) -> AgentZeroACPAgent:
    agent = AgentZeroACPAgent(AcpOptions(host="http://agent.test"), CLIConfig())

    async def connect_state(cwd: str) -> _SessionState:
        return _SessionState(connector=_Connector(core), config={})

    agent._connect_state = connect_state  # type: ignore[method-assign]
    return agent


def _values(options: list[Any]) -> dict[str, str]:
    return {option.id: option.current_value for option in options}


@pytest.mark.anyio
async def test_new_session_honours_profile_meta_and_reports_config_options() -> None:
    core = _Core()

    response = await _agent(core).new_session(cwd="/work", **{"a0.agent_profile": "researcher"})

    assert core.created_with == ["researcher"]
    assert _values(response.config_options) == {"mode": "default", "agent_profile": "researcher"}
    assert response.config_options[0].category == "mode"
    assert [option.value for option in response.config_options[1].options] == ["agent0", "researcher"]


@pytest.mark.anyio
async def test_set_config_option_switches_profile_and_mode() -> None:
    core = _Core()
    agent = _agent(core)
    await agent.new_session(cwd="/work")

    profile = await agent.set_config_option(config_id="agent_profile", session_id="ctx-1", value="researcher")
    mode = await agent.set_config_option(config_id="mode", session_id="ctx-1", value="plan")

    assert _values(profile.config_options)["agent_profile"] == "researcher"
    assert _values(mode.config_options) == {"mode": "plan", "agent_profile": "researcher"}
    assert ("set_mode", {"context_id": "ctx-1", "mode": "plan"}) in core.calls


@pytest.mark.anyio
async def test_set_config_option_rejects_unknown_ids_and_profiles() -> None:
    agent = _agent(_Core())
    await agent.new_session(cwd="/work")

    for config_id, value in [("temperature", "hot"), ("agent_profile", "ghost")]:
        with pytest.raises(acp.RequestError) as error:
            await agent.set_config_option(config_id=config_id, session_id="ctx-1", value=value)
        assert error.value.code == -32602
