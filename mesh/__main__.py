import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from .store import connect, events, inventory, phase
from .workflow import SCENARIOS, recover, run


def main() -> int:
    parser = argparse.ArgumentParser(prog="python3 -m mesh")
    sub = parser.add_subparsers(dest="action", required=True)
    order = sub.add_parser("run", help="create a fresh local order")
    order.add_argument("directory", type=Path)
    order.add_argument("--case", choices=SCENARIOS, default="healthy")
    order.add_argument("--items", nargs="+", choices=("book", "pen"), default=["pen", "book"])
    for name in ("trace", "status", "recover"):
        sub.add_parser(name).add_argument("directory", type=Path)
    opts = parser.parse_args()
    if opts.action == "run":
        result = run(opts.directory, opts.items, SCENARIOS[opts.case])
    elif opts.action == "recover":
        result = recover(opts.directory)
    else:
        if not (opts.directory / "run.sqlite").is_file():
            parser.error("missing run")
        with closing(connect(opts.directory)) as db:
            if opts.action == "trace":
                for row in events(db):
                    print(json.dumps(row))
                return 0
            db.execute("BEGIN")
            print(json.dumps({"state": phase(db), "effects": inventory(db)}))
            return 0
    print(json.dumps(result))
    if result["state"] == "incomplete":
        return 3
    return 2 if opts.action == "run" and result["state"] == "rolled_back" else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error) as exc:
        sys.exit(f"mesh: {exc}")
