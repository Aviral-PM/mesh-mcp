# MeshMCP

[![Tests and evaluations](https://github.com/Aviral-PM/mesh-mcp/actions/workflows/evals.yml/badge.svg?branch=main)](https://github.com/Aviral-PM/mesh-mcp/actions/workflows/evals.yml)

MeshMCP is a deterministic driver that calls six MCP-style tool servers over stdio to process a simulated order (reserve stock, price it from two sources, invoice, ship). The repo measures what happens to the order when a step fails: a hang, garbage output, a crashed worker, a lost reply, conflicting prices, a refused undo.

There is no model and no planner in this repo. That is deliberate. You cannot measure failure handling when the thing that is failing is unpredictable, so the caller here is plain code that behaves the same way every run. It is not an AI agent. It is the layer an agent needs under it before anyone lets that agent touch a real order.

All business effects are local SQLite records. Running an order needs only Python's standard library: no accounts, credentials, network calls or installed packages. The optional `make check` also runs Ruff and mypy, which you install yourself (see [Checks](#checks)).

## Why this matters

**Who has this problem.** Teams that let software take actions across several tools, such as stock, billing and shipping, where one step can fail after an earlier step already changed something. This matters most to product teams about to give an AI agent write access to those tools.

**What decision the evidence supports.** Whether the layer under the agent is ready: are writes verified, are lost replies reconciled, is each undo checked, and is a failed undo reported with what remains. In this simulation, each of the [nine injected failure scenarios](evidence/RESULTS.md) ended in a state the system detected and reported correctly, including one where it could not fully undo the order.

**What to do differently.** Before an agent gets write access, require that every write is verified in storage and every failure path, including a failed undo, has been tested with injected faults and reports exactly what is left behind.

The evidence is from a local simulation with scripted failures. It says nothing about real billing or shipping systems, and nothing about how an agent would behave.

## Example run

Real output from this repo, run from a clean directory (the `ms` values vary from run to run):

```text
$ python3 -m mesh run .mesh/order-1 --items pen book
{"event": "end", "ms": 235.66, "session": 0, "unavailable": [], "committed": {"reservation": {"items": ["pen", "book"]}, "invoice": {"cents": 1450}, "shipment": {"cents": 1450, "items": ["pen", "book"]}}, "open": [], "undone": [], "left": {}, "state": "completed"}
$ python3 -m mesh run .mesh/order-2 --case rollback
{"event": "end", "ms": 301.95, "session": 0, "reason": "rejected", "undone": ["reservation"], "left": {"invoice": {"cents": 1450}}, "open": [], "state": "incomplete"}
# exit codes: 0 for the first command, 3 for the second
```

## The rollback case

The `rollback` case injects two faults on purpose: dispatch rejects the order, and the recovery tool refuses to delete the invoice. The leftover 1,450-cent invoice is therefore the designed outcome, not a surprise. What the case checks is that the system detects it and reports it: the run ends `incomplete`, exits 3, and lists the remaining invoice in `left`. A separate `recover` then cleared it in 97.51 ms in the recorded run. That timing is one observation on one machine, not a benchmark or a latency guarantee.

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

[Measured results](evidence/RESULTS.md) and [raw runs](evidence/runs.jsonl) come from [the evaluator](mesh/evaluate.py). All nine faults are injected on purpose by the repo's own test servers, so the results show how the driver handles known failures, not how often real failures occur. Reproduce all nine cases with `make eval`. Each batch writes new journals and reports under `.mesh/`. Use `python3 -m mesh.evaluate --export new-directory` to save another snapshot.

The evaluator starts a separate CLI process per case, checks its exit status, verifies trace events and reads SQLite independently. It stops on a mismatch or a 20-second watchdog timeout. It snapshots an incomplete run before separately testing repair.

The timings in the results file are one observation per case on one machine, not a benchmark.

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

`make build` compiles Python bytecode. `make test` runs [the tests](tests/test_mesh.py) with the standard library. `make check` also runs Ruff, strict mypy and the full evaluation. Running orders, `make build`, `make test` and `make eval` need only Python's standard library. `make lint`, `make typecheck` and therefore `make check` need Ruff and mypy, which this repo does not install. Use copies already on PATH or point the `RUFF` and `MYPY` Make variables at them.
