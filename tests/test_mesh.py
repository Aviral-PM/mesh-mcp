import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from mesh.client import Failure, receive
from mesh.store import change, connect, events, inventory, phase
from mesh.workflow import recover, run


class Runs(unittest.TestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "order"

    def test_custom_order_and_no_reuse(self) -> None:
        items = ["book", "book", "pen"]
        result = run(self.path, items)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["committed"]["shipment"], {"cents": 2650, "items": items})
        with self.assertRaises(FileExistsError):
            run(self.path, ["pen"])
        with self.assertRaises(ValueError):
            recover(self.path)
        with closing(connect(self.path)) as db:
            self.assertEqual(inventory(db), result["committed"])
            self.assertEqual(phase(db), "completed")

    def test_invalid_input_never_creates_order(self) -> None:
        for items in ([], ["book"] * 17, ["typo"]):
            with self.assertRaises(ValueError):
                run(self.path, items)
            self.assertFalse(self.path.exists())

    def test_interrupted_coordinator_and_late_writer(self) -> None:
        cmd = [sys.executable, "-B", "-m", "mesh", "run", str(self.path), "--case", "hang"]
        with subprocess.Popen(cmd, stdout=subprocess.DEVNULL) as proc:
            try:
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if (self.path / "run.sqlite").is_file():
                        with closing(connect(self.path)) as db:
                            if db.execute(
                                "SELECT 1 FROM sqlite_master WHERE name='effects'"
                            ).fetchone() and inventory(db):
                                break
                    time.sleep(0.005)
                else:
                    self.fail("reservation never committed")
                with self.assertRaises(BlockingIOError):
                    recover(self.path)
            finally:
                proc.kill()
                proc.wait(timeout=3)
        with closing(connect(self.path)) as db:
            self.assertEqual(phase(db), "running")
            self.assertEqual(inventory(db), {"reservation": {"items": ["pen", "book"]}})
            repaired = recover(self.path)
            self.assertEqual(repaired["undone"], ["reservation"])
            self.assertEqual(repaired["state"], "rolled_back")
            with self.assertRaisesRegex(ValueError, "fenced"):
                change(db, "invoice", {"cents": 1450}, undo=False)
            self.assertEqual(inventory(db), {})
            self.assertEqual(events(db)[-1], repaired)

    def test_rollback_reconciles_unacknowledged_first_write(self) -> None:
        result = run(self.path, ["pen"], {"stock": "die"})
        self.assertEqual(result["state"], "rolled_back")
        self.assertEqual(result["undone"], ["reservation"])
        with closing(connect(self.path)) as db:
            self.assertEqual(inventory(db), {})
            self.assertEqual(
                [r["reason"] for r in events(db) if r["event"] == "retry"], ["eof"]
            )


class Protocol(unittest.TestCase):
    def test_partial_line_does_not_defeat_deadline(self) -> None:
        read, write = os.pipe()
        with os.fdopen(read, "rb") as stream, os.fdopen(write, "wb", buffering=0) as sink:
            sink.write(b'{"jsonrpc":')
            with self.assertRaisesRegex(Failure, "timeout"):
                receive(stream, 3, time.monotonic() + 0.03)

    def test_wrong_id_is_not_a_reply(self) -> None:
        read, write = os.pipe()
        with os.fdopen(read, "rb") as stream, os.fdopen(write, "wb", buffering=0) as sink:
            sink.write(b'{"jsonrpc":"2.0","id":4,"result":{}}\n')
            with self.assertRaisesRegex(Failure, "bad_envelope"):
                receive(stream, 3, time.monotonic() + 0.1)

    def test_negotiation_discovery_and_invalid_arguments(self) -> None:
        messages: list[dict[str, object]] = [
            {"id": 1, "method": "tools/list"},
            {
                "id": 2,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
            {"method": "notifications/initialized"},
            {"id": 3, "method": "tools/list"},
            {
                "id": 4,
                "method": "tools/call",
                "params": {"name": "quote", "arguments": {"sku": 4}},
            },
            {
                "id": 5,
                "method": "tools/call",
                "params": {"name": "quote", "arguments": {"sku": "pen"}},
            },
        ]
        result = subprocess.run(
            [sys.executable, "-B", "-m", "mesh.server", ".", "catalog"],
            input="".join(json.dumps(dict(msg, jsonrpc="2.0")) + "\n" for msg in messages),
            text=True,
            capture_output=True,
            timeout=3,
            check=True,
        )
        replies = [json.loads(row) for row in result.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5])
        self.assertEqual(replies[0]["error"]["code"], -32600)
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(replies[2]["result"]["tools"][0]["name"], "quote")
        self.assertEqual(replies[3]["error"]["code"], -32602)
        self.assertEqual(
            replies[4]["result"]["structuredContent"], {"sku": "pen", "cents": 250}
        )
