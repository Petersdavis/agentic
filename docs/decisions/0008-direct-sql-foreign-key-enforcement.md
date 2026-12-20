# 0008 — Direct-SQL connections must run with `PRAGMA foreign_keys = ON`

- **Status:** accepted
- **Date:** 2026-12-20
- **Scope:** agentic repository (`src/storage/connection.py`, `src/storage/sqlite.py`,
  `src/storage/migrations.py`, and every module or test that opens SQLite itself)
- **Related:** `docs/decisions/0005-canonical-task-identity-and-child-references.md`,
  `docs/decisions/0006-plan-completion-and-plan-scoped-artifact-names.md`,
  `docs/decisions/0007-plans-project-foreign-key.md`,
  `docs/decisions/0002-run-board-ui.md`,
  `docs/archive/orphaned-task-notes.md`, `src/storage/sqlite.py`,
  `src/storage/migrations.py`

## Context

Foreign key enforcement in SQLite is **connection state**, not schema state.
`PRAGMA foreign_keys` defaults to `OFF` on every new connection, so a foreign key
constraint decided in `docs/decisions/0005-canonical-task-identity-and-child-references.md`
or `docs/decisions/0007-plans-project-foreign-key.md` is worth exactly as much as
the connection's pragma.

Three properties of that pragma make it easy to get wrong, and all three were
verified against SQLite 3.46.1 before writing this decision:

- **It is per connection.** Two connections to the same database file each
  default to `0`; setting the pragma on one leaves the other at `0` (verified).
- **It is a silent no-op inside a transaction.** `BEGIN; PRAGMA foreign_keys =
  OFF;` leaves the setting unchanged (read-back still `1`) — no error, no
  warning. Conversely a rebuild that starts a transaction first and then turns
  the pragma off runs with foreign keys *on*.
- **Dropping a parent table with the pragma on cascade-deletes children.** In a
  probe of the `plans`/`tasks` shape, rebuilding the parent with `PRAGMA
  foreign_keys = ON` left 0 child rows; the same rebuild with the pragma off (and
  set before `BEGIN`) left 1. That is why table rebuilds need the pragma off, and
  why leaving it off by accident is equally destructive in the other direction.

Today only `SqliteStore._configure` (`src/storage/sqlite.py`) sets the pragma,
and it does not check the result:

```python
connection.execute("PRAGMA foreign_keys = ON;")
```

Any connection opened outside `SqliteStore` bypasses it entirely. `sqlite3.connect(`
appears directly in `src/storage/sqlite.py` and in two tests
(`tests/test_migrations_runs.py:64`, `tests/test_migration_float32_embeddings.py:25`),
which each re-issue the pragma by hand, and
`docs/decisions/0002-run-board-ui.md` fixes a raw `sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=0.1)`
for the run board. Each of those paths runs with foreign keys *off* unless the
caller remembered to type the pragma, and a forgotten pragma produces an orphan
`task_notes` row or a cross-plan `task_dependencies` row with no error at all —
the failure recorded in `docs/archive/orphaned-task-notes.md`.

`PlanStore.execute_sql` and any debugging script are the same hazard: they are
deliberately open-ended SQL, so they are exactly where an unenforced foreign key
is least likely to be noticed.

## Decision

**All enforcement lives in one module, `src/storage/connection.py`, which is the
only module in `src/` allowed to call `sqlite3.connect`. It opens connections
with `PRAGMA foreign_keys = ON` and then reads the pragma back, raising
`ForeignKeyEnforcementError` when the value is not `1`. The single exception is
the migration runner in `src/storage/migrations.py`, which may turn the pragma
off for a migration that declares `requires_foreign_keys_off = True`.**

### The enforced connection helper

Module path: **`src/storage/connection.py`**.

| Name | Kind | Contract |
|---|---|---|
| `ForeignKeyEnforcementError` | `class`, subclass of `RuntimeError` | raised when the pragma cannot be enabled or verified |
| `connect_enforced(db_path, *, read_only=False, timeout=5.0)` | function | returns a `sqlite3.Connection` with `row_factory = sqlite3.Row` and `PRAGMA foreign_keys = 1` verified |
| `verify_foreign_keys(connection)` | function | reads `PRAGMA foreign_keys` and raises `ForeignKeyEnforcementError` unless the value is `1` |

`connect_enforced` does exactly this, in this order:

1. `sqlite3.connect(str(db_path), …)` — with `check_same_thread=False` for
   read-write connections, or with the read-only URI `file:{db_path}?mode=ro`,
   `uri=True` when `read_only=True` (never `mode=rwc`, never a bare path that
   could create the file — `docs/decisions/0002-run-board-ui.md`);
2. `connection.row_factory = sqlite3.Row`;
3. require `connection.in_transaction is False` — otherwise the next step would
   be a silent no-op — and raise `ForeignKeyEnforcementError` if a transaction is
   already open;
4. `connection.execute("PRAGMA foreign_keys = ON;")`;
5. `verify_foreign_keys(connection)` — `PRAGMA foreign_keys;` must read back
   `1`; if it reads `0` (or anything else) the connection is closed and
   `ForeignKeyEnforcementError` is raised with a message naming the database path
   and the observed value, e.g. `PRAGMA foreign_keys is 0 after enabling it
   (db_path=/home/pdavis/dev/agentic/db/agentic.db, read_only=False); refusing to
   use a connection with foreign keys disabled.`;
6. when `read_only=True`, also issue `PRAGMA query_only = ON`.

Rules that follow from this:

- **No module under `src/` may call `sqlite3.connect` except
  `src/storage/connection.py` and `src/storage/migrations.py`** (the exception
  below). `SqliteStore._open` (`src/storage/sqlite.py`) opens its connections
  through `connect_enforced(...)` and keeps its own additional pragmas
  (`busy_timeout`, `journal_mode`, `synchronous`, `temp_store`) and connection
  hooks in `_configure`; it no longer sets `PRAGMA foreign_keys` itself.
- **`read_only=True` stays inside ADR 0002's prohibitions.** It adds only
  connection-local pragmas (`foreign_keys`, `query_only`) and never
  `journal_mode`, `synchronous`, or `temp_store`, and never creates the file. The
  run board's connection call becomes
  `connect_enforced(path, read_only=True, timeout=0.1)`.
- **Tests use the helper too.** A test that wants a raw connection calls
  `connect_enforced(":memory:")`; a test that wants to prove the guard works
  stubs the pragma and asserts `ForeignKeyEnforcementError`.
- **No code path silently falls back.** A connection with foreign keys disabled
  is not "degraded mode"; it is an error raised before the connection is handed
  to the caller.

### The single allowed exception: the migration runner

`src/storage/migrations.py` may temporarily toggle the pragma, and only there,
only for table rebuilds.

- `SchemaMigration` gains one boolean field:
  `requires_foreign_keys_off: bool = False`. A migration that rebuilds a table
  sets it to `True`; every other migration leaves it `False` and runs with
  foreign keys on.
- A context manager `foreign_keys_disabled(connection)` in
  `src/storage/migrations.py` owns the toggle:

  1. assert `connection.in_transaction is False`, else raise
     `ForeignKeyEnforcementError` (the toggle would be a silent no-op inside a
     transaction);
  2. `connection.execute("PRAGMA foreign_keys = OFF;")` and verify the read-back
     is `0`, else raise `ForeignKeyEnforcementError`;
  3. yield — the caller opens `BEGIN IMMEDIATE`, runs the migration statements,
     the `post_hook`, and the `schema_migrations` bookkeeping insert;
  4. still inside that transaction and **before** the commit, run
     `connection.execute("PRAGMA foreign_key_check;")`: it returns one row per
     violation as `(table, rowid, parent, fkid)`. If it returns any row, raise
     `SchemaMigrationError` listing them and roll the migration back — the
     migration must never commit with an unverified graph;
  5. in a `finally`, `connection.execute("PRAGMA foreign_keys = ON;")` and verify
     the read-back is `1`, whether the migration committed or rolled back.

- `apply_pending_migrations` uses `foreign_keys_disabled` only when the migration
  declares `requires_foreign_keys_off = True`. The pragma is restored before the
  function returns, so the connection handed back to `SqliteStore.bootstrap`
  always ends with `PRAGMA foreign_keys = 1`.
- `PRAGMA foreign_keys = OFF` appears nowhere else in `src/` or `tests/`.
- This exception is what makes the rebuild migrations of
  `docs/decisions/0005-canonical-task-identity-and-child-references.md` and
  `docs/decisions/0007-plans-project-foreign-key.md` possible at all: with the
  pragma on, `DROP TABLE` destroys the child rows (verified), and with the pragma
  off the child rows survive and `PRAGMA foreign_key_check` verifies the rebuilt
  graph before commit.

### Verification of the rule itself

The enforcement is checked by a test that walks every `.py` file under `src/`
and asserts that `sqlite3.connect(` and `PRAGMA foreign_keys` occur only in
`src/storage/connection.py` (connect + both pragma values) and
`src/storage/migrations.py` (the `foreign_keys_disabled` toggle and the
`PRAGMA foreign_key_check` verification). A new module that opens SQLite directly
therefore fails the suite instead of quietly running with foreign keys off.

## Alternatives considered

- **Keep the pragma only in `SqliteStore._configure`, rely on callers to use the
  store.** Rejected: the bypass already exists (two tests and the ADR 0002 board
  connection), and `SqliteStore` is unsuitable for the read-only board path
  (it migrates and writes `journal_mode`).
- **Set the pragma but do not verify it.** Rejected: the assignment is a silent
  no-op inside a transaction, so an unverified `PRAGMA foreign_keys = ON` can
  report success while enforcement is off. The read-back is O(1) and is the only
  way to know the connection's actual state.
- **Verify with `PRAGMA foreign_key_check` on connect.** Rejected: it scans the
  whole database on every connection and checks existing rows, not whether this
  connection will enforce anything.
- **`sqlite3.Connection` subclass or `connect` a factory via a hook.** Rejected:
  a subclass still has to be used by every caller (the same discipline as this
  helper), and a hook installed in `_configure` runs after the connection is
  already usable and again does not prove the setting took effect.
- **An authorizer callback that blocks writes when the pragma is off.**
  Rejected: it is registered per connection, so it needs the same single entry
  point, and it converts a broken invariant into a confusing `not authorized`
  error instead of a named `ForeignKeyEnforcementError`.
- **Leave migrations permanently at `PRAGMA foreign_keys = OFF`.** Rejected:
  non-rebuild migrations would then run unenforced, and the setting would leak
  onto the connection that continues to serve the application.
- **Turn the pragma off inside the migration's transaction.** Rejected: it is a
  silent no-op there (verified: the read-back stays `1` after `BEGIN`), so the
  rebuild would run with foreign keys on and cascade-delete the child rows.
- **Run `PRAGMA foreign_keys = OFF` in ad-hoc rebuild scripts instead of the
  migration runner.** Rejected: a second, undocumented place to disable
  enforcement; the exception must be declared on the migration and go through
  `PRAGMA foreign_key_check`.

## Consequences

- `src/storage/connection.py` is a new module with three public names;
  `ForeignKeyEnforcementError` is a `RuntimeError` so callers that catch
  `RuntimeError` generically must not swallow it.
- `src/storage/sqlite.py` imports the helper (the dependency is one-way:
  `connection.py` takes an already-resolved path and never imports `sqlite.py`,
  so there is no import cycle); `SqliteStore._open`/`_configure` lose their own
  `sqlite3.connect` and `PRAGMA foreign_keys` lines.
- `src/storage/migrations.py` gains `requires_foreign_keys_off` and
  `foreign_keys_disabled`; the rebuild migrations must be written after this
  change and declare the flag.
- `tests/test_migrations_runs.py` and `tests/test_migration_float32_embeddings.py`
  switch their hand-rolled `sqlite3.connect` + pragma to `connect_enforced`.
- The run board's connection becomes `connect_enforced(path, read_only=True,
  timeout=0.1)`; ADR 0002's prohibitions (never create the file, never run
  migrations, never issue a write pragma, never write) are unchanged.
- Any future debugging entry point that wants "just a connection" gets the
  enforced one; there is no opt-out parameter.
- Out of scope: the rebuild migrations themselves (ADR 0005, ADR 0007), plan
  completion and artifact names (ADR 0006), and any change to `SqliteStore`'s
  other pragmas.
