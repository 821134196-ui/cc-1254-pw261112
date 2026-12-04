# Operations runbook

Concrete steps for a real migration, in order. Each step is safe to stop
between. Run with `PYTHONPATH=. python -m fk2mig …` (below: `fk2mig`).

## 0. Before anything

1. Confirm the child table has a stable unique key (`id`, or a single-column
   unique index) that is **not** part of the reference. If it is, add one.
2. `fk2mig audit --db app.db --relation spec.json` — read-only.
   * `all_null` is the number of legal empty references. It is normal and
     does **not** need to shrink.
   * `partial` and `orphans` are dirty rows.

## 1. Prepare (idempotent, no user data touched)

```bash
fk2mig prepare --db app.db --relation spec.json
fk2mig status  --db app.db --relation spec.json   # stage=legacy
```

Creates the `fk2mig_*` bookkeeping tables. Running it again reconciles the
trigger generation with the recorded stage, so a crashed step is repairable
by re-running it.

## 2. Repair (legacy phase only)

```bash
fk2mig repair --db app.db --relation spec.json --json
```

* Empties every partial reference, archiving `(row_key, old_values)` under a
  `run_id`. **Record that run id** — it is the rollback handle.
* Quarantines complete orphans; it does **not** invent values for them.
  Resolve them manually (`SELECT * FROM fk2mig_quarantine`).
* All-NULL rows are untouched.

Then confirm `partial == 0`:

```bash
fk2mig audit --db app.db --relation spec.json
```

If any orphan remains, enforcement will refuse — resolve it (fix the parent,
fix the child, or delete the row) before step 4.

## 3. Compatibility window

```bash
fk2mig compat --db app.db --relation spec.json
```

Observers are now installed. Old and new application versions can both write:

* all-NULL and complete writes: accepted, not recorded;
* partial writes from **old** code: accepted and recorded in
  `fk2mig_violations` — this is the signal that a legacy writer still exists.

Keep this stage open until (a) your canary/metrics show no new rows in
`fk2mig_violations` over a full business cycle, or (b) you have finished the
legacy writer rollout. Every so often:

```bash
fk2mig drain --db app.db --relation spec.json   # repair what was recorded
```

`drain` runs the same repair under the compat stage and closes log entries
whose row is now clean (including rows deleted or re-keyed since).

### If something goes wrong in compat

```bash
fk2mig rollback --db app.db --relation spec.json            # back to legacy
fk2mig rollback --db app.db --relation spec.json \
        --restore-run <repair run id>                        # also undo repairs
```

Restoring is refused while strict triggers are installed; roll back first.

## 4. Enforce

```bash
fk2mig enforce --db app.db --relation spec.json
```

Under one `BEGIN IMMEDIATE` it: re-audits live data (must be clean), refuses
if any recorded violation is still open, drops the observers, installs strict
triggers, and records `stage=enforced`.

Clients can now switch to v2-only writes. `fk2mig.client.require_enforced`
is the guard to call before flipping that client-side flag.

A refused write surfaces as `sqlite3.IntegrityError` whose text starts with
`fk2mig:v2:` — map it with `fk2mig.client.parse_refusal`, and persist it with
`report_refusal(... audit_conn=<separate connection> ...)` (the failed
transaction rolled back, so a same-connection insert would be lost).

### If enforcement breaks a client

```bash
fk2mig rollback --db app.db --relation spec.json
```

Strict triggers are atomically replaced by observers, so the previously
refused writes are accepted and recorded again. Nobody sees a gap.

## 5. Release

Only after at least one full deploy cycle with the v2 client and no new
violations:

```bash
fk2mig release --db app.db --relation spec.json
fk2mig status  --db app.db --relation spec.json   # stage=released, triggers=[]
```

This removes all managed triggers. From now on the application (native FK or
validation) owns the invariant. After this point `fk2mig rollback` can still
re-open compat (observers are re-installed), but there is no archive-based
restore protection left to rely on — finish the client rollout first.

## Health queries

```sql
-- stage
SELECT relation, stage, updated_at, enforced_at, released_at FROM fk2mig_state;
-- open writes recorded during the compatibility window
SELECT * FROM fk2mig_violations WHERE repaired_at IS NULL;
-- refused writes, by client
SELECT relation, kind, client, COUNT(*) FROM fk2mig_refusals GROUP BY 1, 2, 3;
-- untouched orphans awaiting a decision
SELECT * FROM fk2mig_quarantine;
-- repair breadcrumbs (the undo source)
SELECT run_id, row_key, old_values, undone_at FROM fk2mig_repair_archive;
-- what this tool currently has installed
SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name LIKE '_fk2mig%';
```

## Failure modes and what they mean

| Symptom | Meaning / action |
|---|---|
| `enforce` refused: `N partial/orphan writes recorded …` | a legacy writer is still active; run `drain`, find the writer, or hold in compat |
| `enforce` refused: `N dirty rows remain` | live data has partial/orphan rows (possibly written directly, bypassing triggers); audit and repair |
| a write raises `fk2mig:v2:partial` | the client built a reference by filling columns one at a time; write all columns in one statement or none |
| `fk2mig:v2:orphan` | the parent row is missing; insert the parent first (this is the rule the migration is enforcing) |
| managed triggers disappeared | someone ran a table rebuild (`ALTER TABLE …`); re-run `prepare` to reconcile |
| `ConfigError: isolation_level=None` | open the connection with `isolation_level=None` so the tool can take its own `BEGIN IMMEDIATE` |

## Safety properties (and why)

* **Atomic swaps.** Every generation change is `DROP/CREATE` inside one
  `BEGIN IMMEDIATE`; the write lock is taken before the audit that gates it,
  so no writer can interleave between audit and install.
* **All-NULL is never dirty.** The classification is `CASE
  WHEN count(NULLs)=N THEN 'empty' WHEN any NULL THEN 'partial' WHEN
  complete AND EXISTS(parent) THEN 'valid' ELSE 'orphan'`.
* **Orphan checks do not depend on connection pragmas.** They use
  `EXISTS`, not `PRAGMA foreign_keys`.
* **Repairs are addressed by a stable key** and guarded by a re-check in the
  `WHERE` clause, so a row that changed after the audit is not clobbered.
* **Every repair is undoable** from `fk2mig_repair_archive`; every refusal is
  attributed to a client in `fk2mig_refusals`.
