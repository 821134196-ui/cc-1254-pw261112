# fk2mig — two-generation foreign-key semantics migrator (SQLite)

Moves a composite reference from **legacy** semantics to **v2** semantics
without downtime and with a reversible compatibility window.

| Generation | Rule |
|---|---|
| legacy | if *any* child column is NULL, the reference is not checked at all |
| v2 | the reference is either **all NULL** (empty, legal) or **fully non-NULL** (complete, must resolve to a parent row). A single-NULL mix is *partial* and is never legal. |

The trap this tool exists to avoid: naively applying "no NULLs in a
reference" rejects perfectly legal `(NULL, NULL)` rows, while naively applying
"any NULL ⇒ skip" lets half-filled rows through forever after the switch.
`fk2mig` keeps the two apart at every phase.

## Phases (all reversible except the final release)

```
legacy ──repair──▶ legacy(clean) ──compat──▶ compat ──enforce──▶ enforced ──release──▶ released
   ▲                                          │                    │
   └──────────── rollback (restore repairs) ───┴──── rollback ──────┘
```

| Phase | What is installed | What it does |
|---|---|---|
| **legacy** | nothing | old semantics; `repair()` is the only writer of user rows |
| **compat** | two *observer* triggers (INSERT, UPDATE OF child cols) | legacy partial writes are **recorded** in `fk2mig_violations`, not rejected. All-NULL never matches, so it is never recorded |
| **enforced** | two *strict* triggers | partial and orphan writes are `RAISE(ABORT)`ed; all-NULL and complete-valid writes pass |
| **released** | nothing | migration is over; the application's native FK / validation takes over |

Every transition between *compat* and *enforced* happens inside one
`BEGIN IMMEDIATE` transaction, so a concurrent writer sees either the old
generation or the new one — never neither and never both. The final
`enforce` audit runs under the same write lock as the trigger swap, so a
row written partially by a legacy process a millisecond earlier is either
repaired first or blocks enforcement.

## Why triggers and not a FK constraint

SQLite `FOREIGN KEY` cannot express "empty-or-complete" for composite
references (its MATCH rules are FULL/SIMPLE/PARTIAL, none of which is this),
and FK checking is per-connection (`PRAGMA foreign_keys` is off by default).
Triggers are schema objects that all connections honour. The strict ORPHAN
check uses `EXISTS` against the parent table, so it holds even when
`PRAGMA foreign_keys=OFF`.

`RAISE()` accepts a literal message only. The triggers therefore select the
failure kind with a `CASE WHEN ... THEN RAISE(ABORT, 'fk2mig:v2:partial:…')`
and clients classify the `sqlite3.IntegrityError` text via
`fk2mig.client.parse_refusal`.

## Repair policy

* **partial** `(r1, NULL)` → emptied to `(NULL, NULL)`, previous values
  archived in `fk2mig_repair_archive` under the run id, and undoable with
  `rollback(restore_repaired=True, run_id=…)`.
* **complete orphan** `(r9, c9)` → **never guessed**. The row is recorded in
  `fk2mig_quarantine` and the operator resolves it (delete, fix the parent,
  or correct the child). Enforcement refuses to proceed while it exists.
* **all-NULL** → untouched, never archived, never counted as dirty.

`key_column` must be a stable unique key (single-column PK or unique index;
`rowid` is the fallback). Repairs and the archive are addressed by it, so a
value-based re-fetch is never needed. If the key is part of the reference
itself, `prepare` refuses the declaration.

## The two-writer contract

`tests/test_two_writers.py` runs a legacy writer and a v2 client on
separate connections, including a threaded race, and asserts:

* during compat, both writers' all-NULL writes are accepted and **not**
  recorded as dirty, while legacy partial writes are accepted and recorded;
* after enforce, a *new* partial reference from either writer is refused
  with `fk2mig:v2:partial`, an orphan with `fk2mig:v2:orphan`, and an
  unrelated `UPDATE` of a non-reference column still passes;
* refused attempts are persisted through a separate connection
  (`report_refusal`), because the failed write's transaction rolled back.

## Usage

```python
from fk2mig import Database, RelationSpec

spec = RelationSpec(
    name="shipment_warehouse",
    child_table="shipments",
    child_columns=("warehouse_region", "warehouse_code"),
    parent_table="warehouses",
    parent_columns=("region", "code"),
    key_column="id",                # stable unique key, not part of the reference
)

db = Database(conn)                 # conn opened with isolation_level=None
db.prepare(spec)
report = db.audit(spec)             # dirty / partial / orphans / all_null
db.repair(spec)                     # legacy phase only
db.start_compat(spec)               # open the client compatibility window
db.repair_recorded(spec)            # drain writes recorded during compat
db.enforce(spec)                    # atomic swap to strict triggers
# ... run with enforcement for at least one deploy cycle ...
db.rollback(spec)                   # if anything goes wrong: back to compat
db.release(spec)                    # final: remove all managed triggers
```

CLI equivalent:

```bash
PYTHONPATH=. python -m fk2mig audit    --db app.db --relation examples/shipment_warehouse.json
PYTHONPATH=. python -m fk2mig prepare  --db app.db --relation examples/shipment_warehouse.json
PYTHONPATH=. python -m fk2mig repair   --db app.db --relation examples/shipment_warehouse.json
PYTHONPATH=. python -m fk2mig compat   --db app.db --relation examples/shipment_warehouse.json
PYTHONPATH=. python -m fk2mig drain    --db app.db --relation examples/shipment_warehouse.json
PYTHONPATH=. python -m fk2mig enforce  --db app.db --relation examples/shipment_warehouse.json
PYTHONPATH=. python -m fk2mig rollback --db app.db --relation examples/shipment_warehouse.json \
                                      --restore-run <repair run id>
PYTHONPATH=. python -m fk2mig release  --db app.db --relation examples/shipment_warehouse.json
```

Exit codes: `0` success, `1` guard refusal (nothing was applied), `2`
configuration error.

## Bookkeeping tables

All are `fk2mig_`-prefixed and owned by the tool; inspect or drop them when
the migration is released.

| table | contents |
|---|---|
| `fk2mig_state` | stage per relation (`legacy`/`compat`/`enforced`/`released`) |
| `fk2mig_events` | append-only audit trail (stage changes, repair runs, counts) |
| `fk2mig_violations` | writes caught by compat observers (never all-NULL) |
| `fk2mig_refusals` | refused attempts reported by clients via a second connection |
| `fk2mig_repair_archive` | prior values of every emptied row, keyed by run id |
| `fk2mig_quarantine` | untouched complete-orphan rows awaiting an operator |
| `fk2mig_objects` | catalog of managed triggers (drift detection) |

## Verifying

```bash
scripts/run_all.sh        # unit + concurrency tests, end-to-end asserts, demo
```

## Limitations / deliberate choices

* SQLite only (triggers, `sqlite_master`, `BEGIN IMMEDIATE`).
* A `BEFORE UPDATE OF <cols>` trigger does not fire when a rewrite via
  `INSERT OR REPLACE` or an `UPDATE` that does not mention the columns
  changes the stored value indirectly; normal application writes always
  name the columns. Enforcement of stored state is additionally guaranteed
  by the enforce gate.
* `release` removes all protection. Roll back to `compat`, not to `legacy`,
  if the client switch is not yet complete.
