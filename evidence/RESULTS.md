# MeshMCP measurements

2026-12-23 04:36:14 UTC, Python 3.9.6, Darwin arm64.
One fresh CLI run per row. Each run has a 20 s watchdog.
Give-up times start at order processing and include earlier steps, retries and worker shutdown. Wall time includes CLI startup, rollback and exit.
Dependency time starts at its first attempt. A dash means no give-up, retry, undo or residue.

| Case | End state | Give-up or conflict at (ms) | Dependency time (ms) | Wall (ms) | Retries | Undone in order | Left incomplete |
|---|---|---|---|---:|---|---|---|
| healthy | completed | - | - | 716.80 | - | - | - |
| hang | degraded | catalog 854.23 | catalog 758.85 | 1311.05 | catalog (timeout) | - | - |
| garbage | degraded | catalog 188.19 | catalog 92.77 | 614.38 | - | - | - |
| death | rolled_back | dispatch 764.03 | dispatch 207.96 | 1097.02 | dispatch (eof) | shipment, invoice, reservation | - |
| rollback | incomplete | dispatch 678.53, recovery 776.59 | dispatch 98.35, recovery 97.16 | 927.43 | - | reservation | {"invoice": {"cents": 1450}} |
| conflict | rolled_back | conflict 284.92 | - | 435.11 | - | reservation | - |
| invalid | degraded | catalog 184.64 | catalog 91.47 | 613.83 | - | - | - |
| lost_reply | completed | - | - | 817.96 | dispatch (eof) | - | - |
| no_price | rolled_back | catalog 186.33, mirror 278.86 | catalog 92.19, mirror 92.05 | 425.27 | - | reservation | - |

After measurement, a separate recovery run cleared the 1,450-cent invoice in 97.51 ms. A new database read found zero remaining effects.

[Raw traces and independently read effects](runs.jsonl) include per-dependency elapsed_ms in gave_up events. Each line contains one full run.
