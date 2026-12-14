# Rehearsing the indexed SQLite startup path

The optional layout targets a database with a large evidence and replay history.
The normal application initializer, production start and fixed migration do
not install it. A missing or incompatible layout retains the native scan and
the existing timeout. There is no switch to waive a failed check.

## When to use it

Measure a protected, disposable restore on the intended storage first. Use the
candidate Python and SQLite builds, CPU and memory limits, and the actual
number of concurrently starting processes. Measure a cold file and repeated
opens separately. A single warmed reader can hide disk latency or contention.

If the source already meets its deadlines with margin, retain the ordinary
layout. Otherwise compare the following option. Extra indexes consume disk
and increase writes. A compact index can let a cold scan read adjacent
leaves in key order. Inserts, splits and free-page reuse can erase that
benefit. Measure again after representative churn. Allow space for the
largest transaction, WAL, sorting, rollback materials and the mandatory
free-space floor throughout.

## Plan and verify offline

1. Use a verified, consistent restore with all writers stopped and no
   application mounts. Record the source schema and metadata digests, full
   retained export digest, business counts and publication watermarks. Require
   a clean native integrity and foreign-key check. Keep the original artifact
   and the old environment available independently.
2. Review the exact DDL with the candidate interpreter. This command only
   **prints** the statements.

   ```sh
   python -c 'from db.startup_indexes import INDEX_SQL; print(*(sql + ";" for sql in INDEX_SQL), sep="\n")'
   ```

3. Provision the statements in order on the disposable restore with an
   independent, exclusive maintenance procedure. Use WAL, foreign keys on,
   synchronous FULL, bounded resources and durable commit confirmation.
   Confirm that the restored schema matches the reviewed starting point before
   any DDL. Refuse existing names, substitutions and unexpected schema drift.
   Reject the entire staging copy on any interruption or partial build.

   This layout uses compact keys for the reader. Separate indexes cover
   the signal, capture time and frozen mapping checks in the migration.
   Some key prefixes also exist on ordinary indexes. A rebuild of an
   existing unique key can still reuse scattered free pages. Measure cold
   reads and the space and write overhead on the target filesystem.
4. Close and reopen the database. Compare every schema object against the
   expected addition of exactly these indexes. Verify unchanged business
   counts, export contents, metadata and watermarks. Require
   `PRAGMA integrity_check` to return only `ok` and
   `PRAGMA foreign_key_check` to return no rows. Index scans assume
   structurally valid SQLite storage. A foreign-key check alone cannot
   establish that an index contains all its source rows.
5. Bind the exact indexed source and target schema hashes in a new reviewed
   permit. Rehearse authorization, the immediate pre-intent check, all fixed
   transactions, requery of the same operation, and the actual startup
   descriptor check. Include cold starts and newly created sidecars. See the
   [cutover checklist](controlled-cutover-readiness.md). Keep business closed.
   No check on a restore authorizes replacing a live file, copying an old
   snapshot over newer data, or modifying a running service.

Any use on a current source requires a separately reviewed maintenance
operation, a quiescent verified source, custody of all intervening writes,
new identities and fresh evidence. Do not run the DDL on an active database.
Keep an independently verified recovery path. After any committed migration
step or new business write, resolve the original journal and reconcile deltas
before considering an older image or file.

## What a passing rehearsal covers

* Keep the 15-second startup check, 30-second inspection and 120-second
  per-step deadlines. Include the second source read before the intent,
  both in-transaction checks during migration and the cold operation
  requery. Run both full native checks on the resulting target as well
  (integrity and foreign keys). Reject differences before activation.
* Include the API master alongside the worker, the configured Gunicorn
  children and activation preparation. Record page-cache conditions,
  container limits, read bytes, CPU time and elapsed time per process.
  Separate image startup and process health from database timings.
  If concurrent cold starts miss the deadline, treat that profile as
  failed. On a separate cold restore, measure an approved sequential
  start, with all API slot receipts verified before the worker starts.
  Check the full operation window as well as each individual deadline.
  Do not retry a failed slot or change the topology using the same grant.
* Retain the database and WAL pair throughout closed startup. Filesystems
  can reuse inode numbers after the last handle closes. Matching numbers
  alone cannot certify continuity after a restart. Reconcile any lost
  lock, missing pair or unexpected restart with the original operation
  before issuing new grants.
* Stop on any incomplete journal, changed database, or failed storage
  check. Query the same operation after an intent exists. A successful
  query reporting a partial migration is a failed cutover.
* Check the stopped, retained database against the old image as well.
  Before routing traffic, prove the actual replay, publication,
  configuration, scheduler and ingress contracts for the same candidate.

## What each reader checks

* An indexed foreign-key scan requires a single transaction over `main`
  in SQLite's query-only mode, with the complete canonical index definitions.
  Use a fresh connection after integrity checks. Even a registered temporary
  database in `PRAGMA database_list` makes the optimized path ineligible.
  Writable phases, additional schemas, unfamiliar table names and incomplete
  layouts retain SQLite's native foreign-key scan. The reviewed
  [INDEXED BY](https://www.sqlite.org/lang_indexedby.html) clauses on
  other validation queries can also be used inside migration transactions.
* SQLite compiles the complete native check to resolve parent keys and detect
  schema mismatches. For known relationships the reader walks the child keys
  and rejects the first missing parent. It compares every component of a
  composite key with the parent column on the left. A NULL component exempts
  only that relationship. All other foreign keys on the row still apply.
  The implementation follows SQLite's [foreign-key comparison rules](https://www.sqlite.org/foreignkeys.html)
  and [expression affinity](https://www.sqlite.org/datatype3.html#affinity_of_expressions).
* Each unknown table or different key group receives SQLite's native table
  check. There is no saved pass bit or sample. The event references, observation
  timestamps, complete outbox, schema, journal and storage checks remain in
  place. SQL failures and expired deadlines still stop the operation.
* Step 9 can be validation-only when backfill is already complete, the
  score marker exists and the outbox needs no upgrade. Step 14 verifies the
  target. These phases can use the same full indexed scan under
  [query_only](https://www.sqlite.org/pragma.html#pragma_query_only).
  The runner retains the original `BEGIN IMMEDIATE` transaction, the file
  locks and foreign-key enforcement. SQLite blocks data and schema writes
  during validation. Query-only mode on its own permits commits and
  checkpoints. The step authorizer separately denies transaction control
  and checkpoint requests. Check the transaction, schema version, connection
  change counter, query-only mode and enforcement before restoring the
  original mode. A failed guard aborts the step. The journal record is
  written only after that phase succeeds. A real backfill, upgrade or
  resync retains the native database-wide check.
* Each transaction takes a fresh fingerprint before its step and another
  after it. A journal check can share the before hash within that transaction
  only. Authorization, the pre-intent read, result queries and new processes
  all perform independent reads. The index plan never treats a previous
  foreign-key result as proof of the next snapshot.
