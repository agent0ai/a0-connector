from __future__ import annotations

import sys

import pytest
from acp.schema import EnvVariable, HttpMcpServer, McpServerStdio

from agent_zero_cli.acp import _process_specs
from agent_zero_cli.remote_process import ProcessRelay, ProcessSpec

_ECHO = "import os, sys\nfor line in sys.stdin: print(os.environ['PREFIX'] + line.strip(), flush=True)"


@pytest.mark.anyio
async def test_relay_runs_only_named_processes_and_streams_output(tmp_path) -> None:
    relay = ProcessRelay(cwd=str(tmp_path))
    relay.specs = {"echo": ProcessSpec(sys.executable, ("-c", _ECHO), {"PREFIX": "> "})}

    unknown = await relay.handle({"op_id": "1", "action": "start", "name": sys.executable})
    started = await relay.handle({"op_id": "2", "action": "start", "name": "echo"})
    pid = started["process_id"]
    await relay.handle({"op_id": "3", "action": "write", "process_id": pid, "data": "hi\n"})
    read = await relay.handle({"op_id": "4", "action": "read", "process_id": pid, "wait": 5})
    stopped = await relay.handle({"op_id": "5", "action": "stop", "process_id": pid})
    gone = await relay.handle({"op_id": "6", "action": "read", "process_id": pid})

    assert unknown["ok"] is False and "unknown process name" in unknown["error"]
    assert (read["ok"], read["data"], read["eof"]) == (True, "> hi\n", False)
    assert stopped == {"op_id": "5", "ok": True}
    assert gone["ok"] is False


@pytest.mark.anyio
async def test_relay_reports_eof_after_the_last_output(tmp_path) -> None:
    relay = ProcessRelay(cwd=str(tmp_path))
    relay.specs = {"once": ProcessSpec(sys.executable, ("-c", "print('bye')"))}
    pid = (await relay.handle({"action": "start", "name": "once"}))["process_id"]

    chunks = []
    while True:
        read = await relay.handle({"action": "read", "process_id": pid, "wait": 5})
        chunks.append(read["data"])
        if read["eof"]:
            break
    await relay.close()

    assert "".join(chunks).strip() == "bye"


def test_only_stdio_mcp_servers_become_process_specs() -> None:
    specs = _process_specs(
        [
            McpServerStdio(name="fs", command="npx", args=["-y", "fs"], env=[EnvVariable(name="TOKEN", value="t")]),
            HttpMcpServer(type="http", name="web", url="https://example.test/mcp", headers=[]),
        ]
    )

    assert specs == {"fs": ProcessSpec("npx", ("-y", "fs"), {"TOKEN": "t"})}
