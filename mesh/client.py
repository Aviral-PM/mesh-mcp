"""Bounded stdio sessions and per-run circuit breakers for local MCP tools."""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Any, Callable, Dict, Optional, Set

from .server import TOOLS, VERSION
from .store import Data, Journal

STARTUP_SECONDS = 1.0
CALL_SECONDS = 0.20
BACKOFF_SECONDS = 0.025
ATTEMPTS = 2
MAX_LINE = 65536


class Failure(Exception):
    """A classified dependency failure, including the response when available."""

    def __init__(self, reason: str, detail: object = None):
        self.reason = reason
        self.detail = detail
        super().__init__(reason)


def send(stream: IO[bytes], method: str, params: Data, rid: int = 0) -> None:
    obj: Data = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid:
        obj["id"] = rid
    line = (json.dumps(obj) + "\n").encode()
    # All bundled requests fit in a single atomic pipe write.
    if len(line) > os.fpathconf(stream.fileno(), "PC_PIPE_BUF"):
        raise Failure("request_too_large")
    if os.write(stream.fileno(), line) != len(line):
        raise Failure("short_write")


def receive(stream: IO[bytes], rid: int, deadline: float) -> Data:
    raw = bytearray()
    while not raw.endswith(b"\n"):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([stream], [], [], remaining)[0]:
            raise Failure("timeout")
        part = os.read(stream.fileno(), 4096)
        if not part:
            raise Failure("eof", raw[:256].decode(errors="replace"))
        raw.extend(part)
        if len(raw) > MAX_LINE:
            raise Failure("oversize")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Failure("malformed_json", raw[:256].decode(errors="replace")) from None
    if (
        not isinstance(obj, dict)
        or obj.get("jsonrpc") != "2.0"
        or type(obj.get("id")) is not int
        or obj["id"] != rid
    ):
        raise Failure("bad_envelope", obj)
    if "error" in obj:
        raise Failure("rpc_error", obj["error"])
    if not isinstance(obj.get("result"), dict):
        raise Failure("bad_envelope", obj)
    result: Data = obj["result"]
    return result


def invoke(
    directory: Path, role: str, fault: str, arguments: Data, record: Callable[..., Data]
) -> Data:
    cmd = [
        sys.executable,
        "-B",
        "-S",
        "-m",
        "mesh.server",
        str(directory.resolve()),
        role,
        fault,
    ]
    deadline = time.monotonic() + STARTUP_SECONDS
    with subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={"PATH": os.defpath},
        cwd=Path(__file__).resolve().parent.parent,
    ) as child:
        assert child.stdin and child.stdout
        os.set_blocking(child.stdin.fileno(), False)
        try:
            send(
                child.stdin,
                "initialize",
                {
                    "protocolVersion": VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "MeshMCP", "version": "1.0"},
                },
                1,
            )
            hello = receive(child.stdout, 1, deadline)
            caps = hello.get("capabilities")
            if (
                hello.get("protocolVersion") != VERSION
                or not isinstance(caps, dict)
                or not isinstance(caps.get("tools"), dict)
            ):
                raise Failure("incompatible", hello)
            send(child.stdin, "notifications/initialized", {})
            send(child.stdin, "tools/list", {}, 2)
            listing = receive(child.stdout, 2, deadline)
            tools = listing.get("tools")
            if not isinstance(tools, list) or not any(
                isinstance(t, dict) and t.get("name") == TOOLS[role] for t in tools
            ):
                raise Failure("missing_tool", listing)
            record("call", pid=child.pid, protocol=VERSION, arguments=arguments)
            send(child.stdin, "tools/call", {"name": TOOLS[role], "arguments": arguments}, 3)
            response = receive(child.stdout, 3, time.monotonic() + CALL_SECONDS)
            if response.get("isError") is True:
                raise Failure("rejected", response)
            data = response.get("structuredContent")
            if (
                response.get("isError", False) is not False
                or not isinstance(data, dict)
                or not isinstance(response.get("content"), list)
            ):
                raise Failure("bad_result", response)
            return data
        finally:
            child.stdin.close()
            try:
                child.wait(timeout=0.05)
            except subprocess.TimeoutExpired:
                child.kill()
            child.wait()
            record("exit", pid=child.pid, code=child.returncode)


class Mesh:
    def __init__(
        self, directory: Path, journal: Journal, faults: Optional[Dict[str, str]] = None
    ):
        self.directory = directory
        self.journal = journal
        self.faults = faults or {}
        self.open: Set[str] = set()

    def call(self, role: str, arguments: Data, validate: Callable[[Data], bool]) -> Data:
        context: Data = {"role": role, "tool": TOOLS[role]}

        def record(event: str, **extra: Any) -> Data:
            return self.journal.log(event, **context, **extra)

        if role in self.open:
            record("skipped", reason="circuit_open", arguments=arguments)
            raise Failure("circuit_open")
        start = time.monotonic()
        for attempt in range(1, ATTEMPTS + 1):
            context["attempt"] = attempt
            record("attempt", arguments=arguments)
            try:
                data = invoke(
                    self.directory, role, self.faults.get(role, ""), arguments, record
                )
                if not validate(data):
                    raise Failure("invalid_output", data)
            except OSError as exc:
                failure = Failure("transport", str(exc))
            except Failure as exc:
                failure = exc
            else:
                record("returned", result=data)
                return data

            record("failed", reason=failure.reason, detail=failure.detail)
            if failure.reason in {"timeout", "transport", "eof"} and attempt < ATTEMPTS:
                record("retry", reason=failure.reason, backoff_ms=BACKOFF_SECONDS * 1000)
                time.sleep(BACKOFF_SECONDS)
                continue
            if failure.reason != "rejected":
                self.open.add(role)
                record("opened", reason=failure.reason)
            record(
                "gave_up",
                reason=failure.reason,
                elapsed_ms=round((time.monotonic() - start) * 1000, 2),
            )
            raise failure
        raise AssertionError("no attempts configured")
