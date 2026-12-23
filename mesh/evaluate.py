"""Run fresh CLI processes and check the durable outcome before reporting any row."""

import argparse
import json
import platform
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import List
from unittest import TestCase

from .store import Data
from .workflow import SCENARIOS

# Independent oracle for the default two-item order.
ORDER = {
    "reservation": {"items": ["pen", "book"]},
    "invoice": {"cents": 1450},
    "shipment": {"items": ["pen", "book"], "cents": 1450},
}
EXPECTED = {
    # state, compensation order, (role, final failure), retry reasons
    "healthy": ("completed", [], [], []),
    "hang": ("degraded", [], [("catalog", "timeout")], ["timeout"]),
    "garbage": ("degraded", [], [("catalog", "malformed_json")], []),
    "death": (
        "rolled_back",
        ["shipment", "invoice", "reservation"],
        [("dispatch", "eof")],
        ["eof"],
    ),
    "rollback": (
        "incomplete",
        ["reservation"],
        [("dispatch", "rejected"), ("recovery", "rejected")],
        [],
    ),
    "conflict": ("rolled_back", ["reservation"], [], []),
    "invalid": ("degraded", [], [("catalog", "invalid_output")], []),
    "lost_reply": ("completed", [], [], ["eof"]),
    "no_price": (
        "rolled_back",
        ["reservation"],
        [("catalog", "malformed_json"), ("mirror", "invalid_output")],
        [],
    ),
}
CHECK = TestCase()


def verify(case: str, result: Data, rows: List[Data], effects: Data) -> None:
    state, undone, failures, retries = EXPECTED[case]

    def select(event: str) -> List[Data]:
        return [r for r in rows if r["event"] == event]

    CHECK.assertEqual(rows[-1], result)
    CHECK.assertEqual(result["state"], state)
    CHECK.assertEqual(result["undone"], undone)
    CHECK.assertEqual([r["effect"] for r in select("undone")], undone)
    CHECK.assertEqual([(r["role"], r["reason"]) for r in select("gave_up")], failures)
    CHECK.assertEqual([r["reason"] for r in select("retry")], retries)
    CHECK.assertEqual([r["pid"] for r in select("call")], [r["pid"] for r in select("exit")])
    CHECK.assertTrue(all(r["attempt"] <= 2 for r in select("attempt")))
    expected_open = sorted(role for role, reason in failures if reason != "rejected")
    CHECK.assertEqual(result["open"], expected_open)
    CHECK.assertEqual(sorted(r["role"] for r in select("opened")), expected_open)
    left = {"invoice": {"cents": 1450}} if case == "rollback" else {}
    CHECK.assertEqual(result["left"], left)
    CHECK.assertEqual(effects, ORDER if state in ("completed", "degraded") else left)
    if state in ("completed", "degraded"):
        CHECK.assertEqual(result["committed"], ORDER)
    if state == "degraded":
        CHECK.assertEqual(
            [(r["role"], r["arguments"]) for r in select("skipped")],
            [("catalog", {"sku": "book"})],
        )
        CHECK.assertEqual(
            [r["quotes"] for r in select("price")], [{"mirror": 250}, {"mirror": 1200}]
        )
    if case == "hang":
        CHECK.assertEqual(
            [r["code"] for r in select("exit") if r["role"] == "catalog"], [-9, -9]
        )
    if case == "garbage":
        CHECK.assertEqual(select("failed")[0]["detail"], "this is not JSON\n")
    if case in ("death", "lost_reply"):
        CHECK.assertEqual(
            [r["code"] for r in select("exit") if r["role"] == "dispatch"],
            [17, 17] if case == "death" else [17, 0],
        )
    if case == "death":
        CHECK.assertEqual(select("reconcile")[0]["effects"], ORDER)
    if case == "rollback":
        CHECK.assertEqual(select("undo_failed")[0]["effect"], "invoice")
        CHECK.assertEqual(
            select("undo_failed")[0]["detail"]["content"][0]["text"], "invoice locked"
        )
    if case == "conflict":
        CHECK.assertEqual(result["reason"], "conflict")
        CHECK.assertEqual(
            select("abort")[0]["detail"],
            {"sku": "pen", "quotes": {"catalog": 250, "mirror": 251}},
        )
    if case == "no_price":
        CHECK.assertEqual(result["reason"], "no_price")


def measure(case: str, directory: Path) -> Data:
    start = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "mesh", "run", str(directory), "--case", case],
        capture_output=True,
        text=True,
        timeout=20,
    )
    wall = round((time.monotonic() - start) * 1000, 2)
    expected_exit = {"rolled_back": 2, "incomplete": 3}.get(EXPECTED[case][0], 0)
    CHECK.assertEqual(proc.returncode, expected_exit, proc.stderr or proc.stdout)
    result = json.loads(proc.stdout)
    with closing(
        sqlite3.connect((directory / "run.sqlite").resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT data FROM events ORDER BY seq")]
        effects = {k: json.loads(v) for k, v in db.execute("SELECT name,payload FROM effects")}
        CHECK.assertEqual(
            db.execute("SELECT phase FROM control").fetchone()[0], result["state"]
        )
        CHECK.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
    verify(case, result, rows, effects)
    record: Data = {
        "case": case,
        "wall_ms": wall,
        "exit": proc.returncode,
        "effects": effects,
        "trace": rows,
    }
    if result["state"] == "incomplete":
        # Keep the failure snapshot intact. Time a separate repair session.
        repair = subprocess.run(
            [sys.executable, "-B", "-m", "mesh", "recover", str(directory)],
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        repaired = json.loads(repair.stdout)
        CHECK.assertEqual(repaired["state"], "rolled_back")
        CHECK.assertEqual(repaired["undone"], ["invoice"])
        with closing(sqlite3.connect(directory / "run.sqlite")) as db:
            CHECK.assertEqual(db.execute("SELECT count(*) FROM effects").fetchone()[0], 0)
            record["recovery"] = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT data FROM events WHERE seq > ? ORDER BY seq", (len(rows),)
                )
            ]
        CHECK.assertEqual(record["recovery"][-1], repaired)
    return record


def report(records: List[Data], stamp: str) -> str:
    lines = [
        "# MeshMCP measurements",
        "",
        f"{stamp} UTC, Python {platform.python_version()}, {platform.system()} {platform.machine()}.",
        "One fresh CLI run per row. Each run has a 20 s watchdog.",
        "Give-up times start at order processing and include earlier steps, retries and worker shutdown. Wall time includes CLI startup, rollback and exit.",
        "Dependency time starts at its first attempt. A dash means no give-up, retry, undo or residue.",
        "",
        "| Case | End state | Give-up or conflict at (ms) | Dependency time (ms) | Wall (ms) | Retries | Undone in order | Left incomplete |",
        "|---|---|---|---|---:|---|---|---|",
    ]
    for record in records:
        trace = record["trace"]
        end = trace[-1]
        stops = [
            f"{r.get('role', 'conflict')} {r['ms']:.2f}"
            for r in trace
            if r["event"] == "gave_up" or (r["event"] == "abort" and r["reason"] == "conflict")
        ]
        durations = [
            f"{r['role']} {r['elapsed_ms']:.2f}" for r in trace if r["event"] == "gave_up"
        ]
        retries = [f"{r['role']} ({r['reason']})" for r in trace if r["event"] == "retry"]
        left = json.dumps(end["left"]) if end["left"] else "-"
        lines.append(
            f"| {record['case']} | {end['state']} | {', '.join(stops) or '-'} | {', '.join(durations) or '-'} | {record['wall_ms']:.2f} | {', '.join(retries) or '-'} | {', '.join(end['undone']) or '-'} | {left} |"
        )
    repair = next(r["recovery"][-1] for r in records if r["case"] == "rollback")
    lines.append("")
    lines.append(
        f"After measurement, a separate recovery run cleared the 1,450-cent invoice in {repair['ms']:.2f} ms. A new database read found zero remaining effects."
    )
    lines.extend(
        [
            "",
            "[Raw traces and independently read effects](runs.jsonl) include per-dependency elapsed_ms in gave_up events. Each line contains one full run.",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", type=Path, help="write a new evidence directory")
    options = parser.parse_args()
    CHECK.assertEqual(set(SCENARIOS), set(EXPECTED))
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    # Retain failed runs for diagnosis. Decline to print a table on any mismatch.
    root = Path(".mesh")
    root.mkdir(exist_ok=True, mode=0o700)
    batch = Path(tempfile.mkdtemp(dir=root, prefix="eval-"))
    print(f"Run journals in {batch}", file=sys.stderr)
    records = [measure(case, batch / case) for case in EXPECTED]
    table = report(records, stamp)
    output = options.export or batch
    if options.export:
        output.mkdir(parents=True, exist_ok=False)
    (output / "runs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    (output / "RESULTS.md").write_text(table)
    print(table)


if __name__ == "__main__":
    main()
