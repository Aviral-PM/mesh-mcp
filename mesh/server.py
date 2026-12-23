"""Run one local tool as a stdio MCP server. Faults occur in the child."""

import argparse
import json
import os
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Dict, Optional

from .store import Data, change, connect, inventory

VERSION = "2025-06-18"
TOOLS = {
    "stock": "reserve",
    "catalog": "quote",
    "mirror": "quote",
    "billing": "issue",
    "dispatch": "ship",
    "recovery": "undo",
}
FIELDS: Dict[str, Data] = {
    "reserve": {"items": {"type": "array", "items": {"type": "string"}}},
    "quote": {"sku": {"type": "string"}},
    "issue": {"cents": {"type": "integer"}},
    "ship": {
        "items": {"type": "array", "items": {"type": "string"}},
        "cents": {"type": "integer"},
    },
    "undo": {"effect": {"type": "string"}},
}
PRICES = {"pen": 250, "book": 1200}
MIRROR = {"book": 1200, "pen": 250}


def execute(directory: Path, role: str, args: Data, fault: str) -> Data:
    if role in ("catalog", "mirror"):
        sku = args["sku"]
        if fault == "hang":
            parent = os.getppid()
            while os.getppid() == parent:
                time.sleep(0.05)
            sys.exit(1)
        if fault == "garbage":
            print("this is not JSON", flush=True)
            sys.exit(0)
        cents = (PRICES if role == "catalog" else MIRROR)[sku]
        if fault == "conflict":
            cents += 1
        return {"sku": sku, "cents": "free" if fault == "invalid" else cents}

    with closing(connect(directory)) as db:
        if role == "recovery":
            if fault == "refuse" and args["effect"] == "invoice":
                raise ValueError("invoice locked")
            return change(db, args["effect"], {}, undo=True)
        name = {"stock": "reservation", "billing": "invoice", "dispatch": "shipment"}[role]
        before = inventory(db)
        if role == "dispatch":
            if fault == "reject":
                raise ValueError("dispatch unavailable")
            if (
                before["reservation"]["items"] != args["items"]
                or before["invoice"]["cents"] != args["cents"]
            ):
                raise ValueError("order mismatch")
        result = change(db, name, args, undo=False)
        if fault == "die" or (fault == "drop_once" and name not in before):
            os._exit(17)  # committed, no reply
        return result


def reply(
    request_id: object, result: Optional[Data] = None, *, code: int = 0, message: str = ""
) -> None:
    response: Data = {"jsonrpc": "2.0", "id": request_id}
    if code:
        response["error"] = {"code": code, "message": message}
    else:
        response["result"] = result
    print(json.dumps(response), flush=True)


def serve(directory: Path, role: str, fault: str = "") -> None:
    name = TOOLS[role]
    schema = {
        "type": "object",
        "properties": FIELDS[name],
        "required": list(FIELDS[name]),
        "additionalProperties": False,
    }
    initialized = ready = False
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            reply(None, code=-32700, message="parse error")
            continue
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            reply(None, code=-32600, message="invalid request")
            continue
        method = request.get("method")
        if "id" not in request:
            if method == "notifications/initialized" and initialized:
                ready = True
            continue
        rid = request["id"]
        if method == "initialize":
            initialized = True
            reply(
                rid,
                {
                    "protocolVersion": VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": role, "version": "1.0"},
                },
            )
        elif method == "ping":
            reply(rid, {})
        elif not ready:
            reply(rid, code=-32600, message="initialize first")
        elif method == "tools/list":
            reply(
                rid,
                {
                    "tools": [
                        {"name": name, "description": f"{role} {name}", "inputSchema": schema}
                    ]
                },
            )
        elif method == "tools/call":
            params = request.get("params")
            args = params.get("arguments") if isinstance(params, dict) else None
            if (
                not isinstance(params, dict)
                or not isinstance(args, dict)
                or params.get("name") != name
                or args.keys() != FIELDS[name].keys()
            ):
                reply(rid, code=-32602, message="invalid tool or arguments")
                continue
            if (
                (
                    "items" in args
                    and (
                        not isinstance(args["items"], list)
                        or not 1 <= len(args["items"]) <= 16
                        or any(item not in ("pen", "book") for item in args["items"])
                    )
                )
                or ("cents" in args and (type(args["cents"]) is not int or args["cents"] <= 0))
                or any(
                    key in args and not isinstance(args[key], str) for key in ("sku", "effect")
                )
            ):
                reply(rid, code=-32602, message="invalid argument type or value")
                continue
            try:
                data = execute(directory, role, args, fault)
                reply(
                    rid,
                    {
                        "content": [{"type": "text", "text": json.dumps(data)}],
                        "structuredContent": data,
                        "isError": False,
                    },
                )
            except (KeyError, TypeError, ValueError) as exc:
                reply(rid, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
        else:
            reply(rid, code=-32601, message="unknown method")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("role", choices=TOOLS)
    parser.add_argument("fault", nargs="?", default="")
    opts = parser.parse_args()
    serve(opts.directory, opts.role, opts.fault)
