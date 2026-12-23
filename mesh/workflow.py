"""Order workflow, reconciliation and recovery."""

import fcntl
import sqlite3
from contextlib import closing, contextmanager
from functools import partial
from pathlib import Path
from typing import Dict, Iterator, List, Optional

from .client import Failure, Mesh
from .store import EFFECTS, Data, Journal, connect, initialize, inventory, phase

SCENARIOS = {
    "healthy": {},
    "hang": {"catalog": "hang"},
    "garbage": {"catalog": "garbage"},
    "death": {"dispatch": "die"},
    "rollback": {"dispatch": "reject", "recovery": "refuse"},
    "conflict": {"mirror": "conflict"},
    "invalid": {"catalog": "invalid"},
    "lost_reply": {"dispatch": "drop_once"},
    "no_price": {"catalog": "garbage", "mirror": "invalid"},
}


@contextmanager
def exclusive(directory: Path) -> Iterator[sqlite3.Connection]:
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(connect(directory)) as db:
            yield db


def price(mesh: Mesh, sku: str, unavailable: List[str]) -> int:
    def valid(data: Data) -> bool:
        return (
            data.get("sku") == sku
            and type(data.get("cents")) is int
            and 0 < data["cents"] <= 1000000
        )

    quotes: Dict[str, int] = {}
    for role in ("catalog", "mirror"):
        try:
            quotes[role] = mesh.call(role, {"sku": sku}, valid)["cents"]
        except Failure as exc:
            if role not in unavailable:
                unavailable.append(role)
            mesh.journal.log("unavailable", role=role, sku=sku, reason=exc.reason)
    if not quotes:
        raise Failure("no_price", sku)
    if len(set(quotes.values())) > 1:
        raise Failure("conflict", {"sku": sku, "quotes": quotes})
    mesh.journal.log("price", sku=sku, quotes=quotes)
    return next(iter(quotes.values()))


def apply(mesh: Mesh, role: str, name: str, payload: Data) -> None:
    mesh.call(role, payload, lambda d: d.get("effect") == name and d.get("present") is True)
    if inventory(mesh.journal.db).get(name) != payload:
        raise Failure("write_unverified", name)
    mesh.journal.log("verified", effect=name)


def rollback(mesh: Mesh, reason: str, detail: object = None) -> Data:
    journal = mesh.journal
    journal.log("abort", state="rolling_back", reason=reason, detail=detail)
    # Read committed writes, including any whose acknowledgements were lost.
    before = inventory(journal.db)
    journal.log("reconcile", effects=before)
    undone: List[str] = []

    def removed(effect: str, data: Data) -> bool:
        return data.get("effect") == effect and data.get("present") is False

    for name in reversed(before):
        try:
            mesh.call(
                "recovery",
                {"effect": name},
                partial(removed, name),
            )
        except Failure as exc:
            journal.log("undo_failed", effect=name, reason=exc.reason, detail=exc.detail)
        if name not in inventory(journal.db):
            journal.log("undone", effect=name)
            undone.append(name)
        else:
            journal.log("retained", effect=name, payload=before[name])
    left = inventory(journal.db)
    return journal.log(
        "end",
        state="incomplete" if left else "rolled_back",
        reason=reason,
        undone=undone,
        left=left,
        open=sorted(mesh.open),
    )


def run(directory: Path, items: List[str], faults: Optional[Dict[str, str]] = None) -> Data:
    if not 1 <= len(items) <= 16 or any(s not in ("pen", "book") for s in items):
        raise ValueError("choose 1 to 16 items from pen and book")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    with exclusive(directory) as db:
        initialize(db)
        journal = Journal(db)
        mesh = Mesh(directory, journal, faults)
        journal.log("start", items=items, faults=mesh.faults)
        try:
            apply(mesh, "stock", "reservation", {"items": items})
            unavailable: List[str] = []
            total = sum(price(mesh, sku, unavailable) for sku in items)
            apply(mesh, "billing", "invoice", {"cents": total})
            apply(mesh, "dispatch", "shipment", {"items": items, "cents": total})
            committed = inventory(db)
            if tuple(committed) != EFFECTS:
                raise Failure("inconsistent_order", committed)
        except Failure as exc:
            return rollback(mesh, exc.reason, exc.detail)
        except BaseException as exc:
            rollback(mesh, type(exc).__name__)
            raise
        return journal.log(
            "end",
            state="degraded" if unavailable else "completed",
            unavailable=unavailable,
            committed=committed,
            open=sorted(mesh.open),
            undone=[],
            left={},
        )


def recover(directory: Path) -> Data:
    if not (directory / "run.sqlite").is_file():
        raise ValueError("missing run")
    with exclusive(directory) as db:
        if phase(db) not in ("running", "rolling_back", "incomplete"):
            raise ValueError("terminal run needs no recovery")
        return rollback(Mesh(directory, Journal(db)), "manual_recovery")
