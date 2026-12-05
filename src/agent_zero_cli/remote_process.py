"""Relay stdio processes that an editor registered by name to Agent Zero.

Agent Zero can only start processes it knows by name; command lines and
environment stay on this machine. Output is pulled with long-polling reads so
the relay reuses the request/response exec channel.
"""
from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import shutil
import uuid
from dataclasses import dataclass, field
from typing import Any

_CHUNK_BYTES = 64 * 1024
_MAX_READ_WAIT = 25.0
_MAX_PROCESSES = 32
_STOP_GRACE = 2.0


@dataclass(frozen=True)
class ProcessSpec:
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)


class _Process:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self.process = process
        self.buffer = ""
        self.eof = False
        self.ready = asyncio.Event()
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        assert self.process.stdout is not None
        try:
            while chunk := await self.process.stdout.read(_CHUNK_BYTES):
                self.buffer += decoder.decode(chunk)
                self.ready.set()
        finally:
            self.buffer += decoder.decode(b"", final=True)
            self.eof = True
            self.ready.set()

    async def take(self, wait: float) -> tuple[str, bool]:
        if not self.buffer and not self.eof:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.ready.wait(), wait)
        data, self.buffer = self.buffer, ""
        if not self.eof:
            self.ready.clear()
        return data, self.eof

    async def write(self, data: str) -> None:
        stdin = self.process.stdin
        if stdin is None or stdin.is_closing():
            raise OSError("process input is closed")
        stdin.write(data.encode("utf-8"))
        await stdin.drain()

    async def stop(self) -> None:
        if self.process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                self.process.terminate()
            try:
                await asyncio.wait_for(self.process.wait(), _STOP_GRACE)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    self.process.kill()
                await self.process.wait()
        self.reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.reader


class ProcessRelay:
    def __init__(self, *, cwd: str) -> None:
        self.cwd = cwd
        self.specs: dict[str, ProcessSpec] = {}
        self._processes: dict[str, _Process] = {}

    def names(self) -> list[str]:
        return sorted(self.specs)

    async def handle(self, data: dict[str, Any]) -> dict[str, Any]:
        op_id = str(data.get("op_id", ""))
        action = str(data.get("action", ""))
        try:
            if action == "start":
                result: dict[str, Any] = {"process_id": await self._start(str(data.get("name", "")))}
            elif action == "write":
                await self._get(data).write(str(data.get("data", "")))
                result = {}
            elif action == "read":
                wait = min(max(float(data.get("wait", _MAX_READ_WAIT)), 0.0), _MAX_READ_WAIT)
                text, eof = await self._get(data).take(wait)
                result = {"data": text, "eof": eof}
            elif action == "stop":
                process = self._processes.pop(str(data.get("process_id", "")), None)
                if process is not None:
                    await process.stop()
                result = {}
            else:
                raise ValueError("action must be one of: start, write, read, stop")
        except (OSError, ValueError) as exc:
            return {"op_id": op_id, "ok": False, "error": str(exc)}
        return {"op_id": op_id, "ok": True, **result}

    async def close(self) -> None:
        processes, self._processes = list(self._processes.values()), {}
        for process in processes:
            with contextlib.suppress(Exception):
                await process.stop()

    def _get(self, data: dict[str, Any]) -> _Process:
        process = self._processes.get(str(data.get("process_id", "")))
        if process is None:
            raise ValueError("unknown process")
        return process

    async def _start(self, name: str) -> str:
        spec = self.specs.get(name)
        if spec is None:
            raise ValueError(f"unknown process name: {name!r}")
        if len(self._processes) >= _MAX_PROCESSES:
            raise OSError("too many relayed processes")
        process = await asyncio.create_subprocess_exec(
            shutil.which(spec.command) or spec.command,
            *spec.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={**os.environ, **spec.env},
            cwd=self.cwd,
        )
        process_id = uuid.uuid4().hex
        self._processes[process_id] = _Process(process)
        return process_id
