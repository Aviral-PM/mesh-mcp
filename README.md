# MeshMCP

[![Tests and evaluations](https://github.com/Aviral-PM/mesh-mcp/actions/workflows/evals.yml/badge.svg?branch=main)](https://github.com/Aviral-PM/mesh-mcp/actions/workflows/evals.yml)

What happens when an agent fails halfway through an order? In [nine local fault scenarios](evidence/RESULTS.md), one failed rollback left a simulated invoice behind. A separate recovery cleared it in 97.51 ms. That timing is one observation, not a latency guarantee.

MeshMCP runs a local order through six MCP server roles. The order reserves stock, checks prices with two sources, issues an invoice and records a shipment. A separate recovery tool reverses writes. All business effects are local SQLite records. No accounts, credentials, network calls or packages are needed to run it.

## Run an order

Use Python 3.9+ on macOS or Linux from the repository root. Each order needs a fresh directory.

```sh
python3 -m mesh run .mesh/order-1 --items pen book
python3 -m mesh status .mesh/order-1
python3 -m mesh trace .mesh/order-1
```

The default order is a 250-cent pen and a 1,200-cent book. Try a failure with a new directory.

```sh
python3 -m mesh run .mesh/order-2 --case rollback
python3 -m mesh status .mesh/order-2
python3 -m mesh recover .mesh/order-2
python3 -m mesh trace .mesh/order-2
```

The first command in this second example deliberately exits 3. Recovery starts a new session without the injected failure and keeps the original trace.

| Order state | Run exit | Meaning |
|---|---:|---|
| completed | 0 | Both prices agreed and all three writes were verified. |
| degraded | 0 | One price source was unavailable. The surviving source priced the order and all writes were verified. |
| rolled_back | 2 | The order failed and no business effects remain. |
| incomplete | 3 | The order failed and the result lists each remaining record and its payload in `left`. |

`status` reads the state and actual effects together. A coordinator killed during processing can leave `running` or `rolling_back`. Use `recover` to undo such an order or retry an incomplete rollback. It refuses a live or finished order and exits 0 on successful repair. Storage failures require restoring access to the journal first.

## Failure policy

- [Client](mesh/client.py) launches a fresh process per attempt. Each session uses the MCP [initialization sequence](https://modelcontextprotocol.io/specification/2025-06-18/basic/lifecycle), [stdio transport](https://modelcontextprotocol.io/specification/2025-06-18/basic/transports) and [tool discovery and calls](https://modelcontextprotocol.io/specification/2025-06-18/server/tools). The supported subset is version 2025-06-18, one outstanding request, no server notifications and 64 KiB maximum replies.
- Each attempt budgets 1 second for startup and discovery, 200 ms for a tool response and 50 ms for graceful shutdown before killing the worker. A timeout, pipe closure or transport error gets one retry after 25 ms. Other failures get none. An exhausted or malformed dependency stays open for the run. A valid refusal applies to that operation, so a locked invoice still allows the reservation to be released.
- [Workflow](mesh/workflow.py) refuses conflicting valid prices or zero usable prices. Only a single valid price can substitute for missing data. Required writes must be confirmed in storage.
- [Storage](mesh/store.py) uses the run directory and effect name as an idempotency key. Replaying the same write is safe. A different payload for the same key fails. A coordinator lock prevents concurrent recovery. Changing the phase prevents late writes inside the same SQLite transaction that checks it.
- On failure, recovery enumerates real writes in reverse insertion order, including writes that lost their reply. It checks each deletion and takes a final inventory. The journal records calls, results, errors, worker exits, retry reasons, breaker actions, conflict values and recovery. Each session uses its own monotonic millisecond clock.
- [Servers](mesh/server.py) model local order records only. Reversibility depends on being able to inspect and undo those records. No external billing or shipping was tested.

## Evidence

[Measured results](evidence/RESULTS.md) and [raw runs](evidence/runs.jsonl) come from [the evaluator](mesh/evaluate.py). Reproduce all nine cases with `make eval`. Each batch writes new journals and reports under `.mesh/`. Use `python3 -m mesh.evaluate --export new-directory` to save another snapshot.

The evaluator starts a separate CLI process per case, checks its exit status, verifies trace events and reads SQLite independently. It stops on a mismatch or a 20-second watchdog timeout. It snapshots an incomplete run before separately testing repair.

| Case | Fault |
|---|---|
| healthy | No injection |
| hang | Catalog never replies. The next item skips it. |
| garbage | Catalog writes an invalid JSON line. |
| death | Dispatch exits 17 after committing shipment on both attempts. |
| rollback | Dispatch rejects the order. Recovery refuses invoice deletion. |
| conflict | Prices differ by one cent. |
| invalid | Valid JSON contains a string price. |
| lost_reply | Dispatch dies after its first commit. The retry acknowledges the existing shipment. |
| no_price | Both sources fail validation. |

## Checks

`make build` compiles Python bytecode. `make test` runs [the tests](tests/test_mesh.py) with the standard library. `make check` also runs Ruff, strict mypy and the full evaluation. The lint and type targets use existing developer tools on PATH or the `RUFF` and `MYPY` Make variables.
