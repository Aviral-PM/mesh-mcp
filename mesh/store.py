"""One SQLite journal per order. Only effects constitute business state."""

import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List

Data = Dict[str, Any]
EFFECTS = ("reservation", "invoice", "shipment")


def connect(directory: Path) -> sqlite3.Connection:
    return sqlite3.connect(directory / "run.sqlite", timeout=0.5)


def initialize(db: sqlite3.Connection) -> None:
    db.executescript("""
        CREATE TABLE effects (name TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE events (seq INTEGER PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE control (phase TEXT NOT NULL);
        INSERT INTO control VALUES ('running');
    """)


def phase(db: sqlite3.Connection) -> str:
    return str(db.execute("SELECT phase FROM control").fetchone()[0])


def inventory(db: sqlite3.Connection) -> Data:
    return {
        name: json.loads(raw)
        for name, raw in db.execute("SELECT name, payload FROM effects ORDER BY rowid")
    }


def events(db: sqlite3.Connection) -> List[Data]:
    return [json.loads(row[0]) for row in db.execute("SELECT data FROM events ORDER BY seq")]


def change(db: sqlite3.Connection, name: str, payload: Data, *, undo: bool) -> Data:
    # Check the fence inside the same write transaction. Even an orphaned
    # worker cannot reapply work after the coordinator starts rolling back.
    with db:
        db.execute("BEGIN IMMEDIATE")
        if phase(db) != ("rolling_back" if undo else "running"):
            raise ValueError("run is fenced")
        if name not in EFFECTS:
            raise ValueError("unknown effect")
        if undo:
            db.execute("DELETE FROM effects WHERE name = ?", (name,))
        else:
            raw = json.dumps(payload, sort_keys=True)
            db.execute("INSERT OR IGNORE INTO effects VALUES (?, ?)", (name, raw))
            if inventory(db)[name] != payload:
                raise ValueError("different payload for existing effect")
    return {"effect": name, "present": not undo}


class Journal:
    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db
        self.start = time.monotonic()
        self.offset = int(db.execute("SELECT count(*) FROM events").fetchone()[0])

    def ms(self) -> float:
        return round((time.monotonic() - self.start) * 1000, 2)

    def log(self, event: str, *, state: str = "", **data: Any) -> Data:
        row = dict(event=event, ms=self.ms(), session=self.offset, **data)
        with self.db:
            if state:
                self.db.execute("UPDATE control SET phase = ?", (state,))
                row["state"] = state
            self.db.execute("INSERT INTO events(data) VALUES (?)", (json.dumps(row),))
        return row
