# cr-sqlite (Fly.io Fork)

A [run-time loadable extension](https://www.sqlite.org/loadext.html) for [SQLite](https://www.sqlite.org/index.html) that adds multi-master replication via conflict-free replicated data types (CRDTs). This is a fork of [vlcn-io/cr-sqlite](https://github.com/vlcn-io/cr-sqlite), maintained by [Fly.io](https://fly.io) and used as the replication engine for [Corrosion](https://github.com/superfly/corrosion), a distributed SQLite database.

## Relationship to Upstream

This fork diverges from upstream cr-sqlite v0.15.0 and introduces significant, breaking changes to the change bookkeeping model. The current version is **0.17.0**. Databases created with cr-sqlite < 0.17.0 are not supported and must be migrated.

The core CRDT approach (history-free, last-write-wins per column, causal length sets) remains the same. The differences are in **how changes are tracked, timestamped, and replicated**.

## Key Changes from Upstream

### Per-Site DB Version Tracking

Upstream cr-sqlite maintains a single global `db_version` counter. This fork introduces a `crsql_db_versions` table that tracks the latest `db_version` seen from **each site** (actor):

```sql
CREATE TABLE crsql_db_versions (site_id BLOB NOT NULL PRIMARY KEY, db_version INTEGER NOT NULL);
```

Unlike upstream cr-sqlite, which provides some built-in peer tracking via `crsql_tracked_peers`, this fork expects the **application** to handle all bookkeeping — gap detection, seq tracking, and buffering — outside the extension. The extension only tracks the latest `db_version` seen per site in `crsql_db_versions`. Corrosion implements this bookkeeping with:
- `__corro_bookkeeping_gaps` — tracks missing db_version ranges per peer
- `__corro_seq_bookkeeping` — tracks which seq ranges have been received within each db_version
- `__corro_buffered_changes` — buffers partial transactions (individual changes from a db_version whose seqs haven't all arrived yet) until the full transaction can be applied

A project without bookkeeping of its own can use `crsql_received` and `crsql_received_through` instead, which track the ranges of each site's history applied with no gaps (see [Syncing Safely](#syncing-safely)).

New SQL functions:

- **`crsql_peek_next_db_version()`** — Returns the next db_version without incrementing it. Used to inspect what the next version will be before writes happen.
- **`crsql_set_db_version(site_id, db_version)`** — Sets the db_version for a specific remote site. Used when applying changes from a peer to record how far we've synced from that peer, even if no changes won the merge.

The `crsql_next_db_version()` function no longer accepts a `merging_version` argument (breaking change). The db_version is now committed to storage immediately when computed, rather than only at transaction commit.

#### Important: seqs can disappear from a db_version

`db_version`s are monotonic per peer, and site_id ordinal 0 is always the local node. The clock table uses `PRIMARY KEY (key, col_name)`, so when a newer write updates the same column of the same row, it **replaces** the old clock entry — the old `db_version` and `seq` for that column are gone.

This means that when querying `crsql_changes WHERE db_version = X AND site_id = Y`, some seqs may be missing even though the version was fully written. For example, if db_version X originally produced seqs 0-10 for site_id Y, but a newer write superseded the value at (X, 5), querying for db_version X will return seqs 0-4 and 6-10 — seq 5 is gone because it got supersceded by a newer write (the extension is history-free, so old clock entries are not retained).

Applications must treat a version as **complete** even when some seqs are missing, since those seqs were superseded by newer writes. In the extreme case, all seqs in a db_version can be missing — the version is effectively empty because every column it touched has since been overwritten. Corrosion handles this by sending metadata indicating whether a given version is fully complete (no missing seqs due to network fragmentation).

### Timestamps (`ts` column)

Every change record now carries a timestamp. A `ts TEXT NOT NULL DEFAULT '0'` column has been added to all `__crsql_clock` tables and to the `crsql_changes` virtual table. The timestamp is set per-transaction via a new SQL function:

```sql
SELECT crsql_set_ts('1719878400000');
-- subsequent writes in this transaction will record this timestamp
INSERT INTO foo VALUES (1, 'bar');
```

The timestamp is stored as a string representation of a `u64`. The value itself is an NTP64 timestamp — in Corrosion, this is the physical-time component extracted from a [Hybrid Logical Clock](https://www.cse.iitb.ac.in/~br/publications/2014-saurabh-mtech-thesis.pdf) (`uhlc::HLC`), which combines wall-clock time with a logical counter to maintain causal ordering while staying close to real time. This enables time-based retention policies — the Corrosion reaper uses `ts` to garbage-collect tombstones (delete sentinel rows) older than a configurable retention period.

The current timestamp for a transaction can be read with `crsql_get_ts()`.

### In-Memory Caching

This fork introduces several in-memory caches to avoid repeated lookups during merges and local writes. All caches are scoped to a transaction and cleared on commit/rollback (including savepoint rollback via `xRollbackTo`).

- **Site ordinal cache**: A `BTreeMap<site_id, ordinal>` on `ExtData` avoids repeated lookups to `crsql_site_id` during merge operations. Triggers on the `crsql_site_id` table keep this cache in sync when rows are inserted, updated, or deleted directly — a new `crsql_update_site_id(site_id, ordinal)` function updates the `BTreeMap` in-memory (it does not write to persistent storage; the `crsql_site_id` table is the source of truth). This allows external tooling (e.g., Corrosion's `corro-admin`) to manipulate site IDs directly in the table without reloading the extension.
- **Causal length cache**: Causal lengths (cl) are cached per-transaction in a `BTreeMap` on each `TableInfo`, with a configurable max size (currently 1500 entries). This avoids repeated lookups to the clock table for the sentinel row during merges and local writes.
- **Last db versions map**: A `BTreeMap<site_id, db_version>` on `ExtData` tracks the highest db_version inserted per site during merge transactions, avoiding redundant writes to `crsql_db_versions`.

Proper SQLite commit and rollback hooks are registered to manage the cache lifecycle. On commit, `pendingDbVersion` becomes `dbVersion`. On rollback, all caches are cleared.

### Clock Table Schema Changes

The `__crsql_clock` table schema is now:

```sql
CREATE TABLE "table_name__crsql_clock" (
  key INTEGER NOT NULL,
  col_name TEXT NOT NULL,
  col_version INTEGER NOT NULL,
  db_version INTEGER NOT NULL,
  site_id INTEGER NOT NULL DEFAULT 0,
  seq INTEGER NOT NULL,
  ts TEXT NOT NULL DEFAULT '0',
  PRIMARY KEY (key, col_name)
) WITHOUT ROWID, STRICT;
```

The db_version index has changed from `(db_version)` to `(site_id, db_version)` to optimize per-site change queries.

### Optimized Local Write Path

Local writes (insert/update/delete triggers) have been significantly reworked:

- **Insert**: Uses a new `mark_locally_inserted` function that tries an `UPDATE` on clock rows first, then falls back to `INSERT` only for columns where the update was a no-op (detected via `sqlite3_changes64()`). A combo-insert fast path batches all column inserts into a single statement when none of the updates hit existing rows.
- **Update**: Uses `peek_next_db_version()` to avoid incrementing the version if nothing actually changed. Only calls `next_db_version()` (which writes to storage) if at least one column value differed.
- **Delete**: The `mark_locally_deleted` statement now returns the new causal length via `RETURNING`, which is cached in the cl cache.
- **PK change**: When a primary key changes during an update, non-sentinel clock rows are moved from the old key to the new key via `UPDATE OR REPLACE`, preserving their col_version (so they can override values at downstream nodes).

### Merge Write Path Changes

- `set_winner_clock` now takes an `insert_ts` parameter and binds it to the clock table.
- `zero_clocks_on_resurrect` no longer sets `db_version` during resurrect (only zeroes `col_version`).
- `merge_sentinel_only_insert` now accepts and binds `remote_ts`.
- After any merge (win or lose), `insert_db_version` is called to update `crsql_db_versions` for the remote site.
- The merge code is restructured to handle all three cases (sentinel-only, resurrect, normal) in a unified path.

### New SQL Functions

| Function | Description |
|---|---|
| `crsql_set_ts(ts)` | Set the timestamp for the current transaction (string u64) |
| `crsql_get_ts()` | Get the current transaction's timestamp |
| `crsql_peek_next_db_version()` | Peek at the next db_version without incrementing |
| `crsql_set_db_version(site_id, db_version)` | Set the db_version for a specific site |
| `crsql_set_debug(enabled)` | Enable/disable debug logging |
| `crsql_version()` | Return the cr-sqlite version integer (re-enabled; was commented out upstream) |
| `crsql_check_versions()`, `crsql_repair_versions()`, `crsql_release_repaired()` | Find and repair versions merges would refuse or that only a hostile peer produces, and let local writes reach what the repair demoted once the pulls after it are done ([Repairing a Database](#repairing-a-database)) |
| `crsql_received(site_id, after, through)`, `crsql_received_through(site_id)` | Track each site's changes received with no gaps ([Syncing Safely](#syncing-safely)) |
| `crsql_resite()` | Give a copied or restored database a new site ID ([Copies of a Database](#copies-of-a-database)) |

### Other Changes

- **Debug logging**: A `crsql_set_debug(1)` function enables `libc_print`-based debug output.
- **ASAN support**: Added `make asan` target with proper Rust sanitizer flags.
- **Config lifetime fix**: `crsql_config_set` now properly manages the statement lifetime to prevent use-after-free of returned values.
- **`crsql_changes` schema**: The `crsql_changes` virtual table now includes a `ts` column (column index 9).

## Usage

```sql
-- load the extension
.load crsqlite
.mode qbox

-- create tables as normal
CREATE TABLE foo (a PRIMARY KEY NOT NULL, b);
CREATE TABLE baz (a PRIMARY KEY NOT NULL, b, c, d);

-- upgrade tables to be CRRs (conflict-free replicated relations)
SELECT crsql_as_crr('foo');
SELECT crsql_as_crr('baz');

-- optionally set a timestamp for this transaction
SELECT crsql_set_ts('1719878400000');

-- insert data as normal
INSERT INTO foo (a, b) VALUES (1, 2);
INSERT INTO baz (a, b, c, d) VALUES ('a', 'woo', 'doo', 'daa');

-- fetch changes (note the ts column)
SELECT "table", "pk", "cid", "val", "col_version", "db_version", "site_id", "cl", "seq", "ts"
  FROM crsql_changes
  WHERE db_version > 0 AND site_id = crsql_site_id();

-- apply changes from a peer
INSERT INTO crsql_changes
  ("table", "pk", "cid", "val", "col_version", "db_version", "site_id", "cl", "seq", "ts")
  VALUES
  ('foo', x'010905', 'b', 'thing', 5, 5, X'7096E2D505314699A59C95FABA14ABB5', 1, 0, '1719878400000');

-- tear down before closing the connection
SELECT crsql_finalize();
```

### Altering CRR Tables

```sql
SELECT crsql_begin_alter('table_name');
-- 1 or more alterations
ALTER TABLE table_name ...;
SELECT crsql_commit_alter('table_name');
```

## How It Is Used in Corrosion

[Corrosion](https://github.com/superfly/corrosion) is a distributed, eventually-consistent SQLite database. It embeds cr-sqlite as a loadable extension (with pre-built binaries bundled for darwin-aarch64, linux-x86_64, and linux-aarch64) and builds a full clustering layer on top:

- **Actor identity**: Corrosion uses `crsql_site_id()` as the actor ID in its cluster. The `crsql_site_id` table (with ordinals) maps to Corrosion's actor tracking.
- **Change extraction**: Corrosion queries `crsql_changes` filtered by `db_version` and `site_id` to extract changesets for broadcast to peers. It uses `crsql_peek_next_db_version()` to determine the version before writes are committed, then queries `MAX(seq)` and `MAX(ts)` to track the last sequence and timestamp per version.
- **Change application**: Remote changesets are inserted into `crsql_changes` in bulk (via `unnest` for batch inserts). Corrosion uses `crsql_rows_impacted()` to verify that merges actually affected rows.
- **Timestamps**: Corrosion uses a Hybrid Logical Clock (HLC) and calls `crsql_set_ts()` before each transaction to stamp changes with an NTP64 timestamp. This enables the reaper to garbage-collect tombstones based on age.
- **Per-site version tracking**: Corrosion uses the `crsql_db_versions` table to track the latest `db_version` received from each peer. When processing incomplete or buffered changes, it calls `crsql_set_db_version(site_id, version)` to advance the tracked version even when no changes won the merge.
- **Schema management**: Corrosion uses `crsql_as_crr()` to register tables and `crsql_begin_alter()` / `crsql_commit_alter()` for schema migrations. When migrating from older cr-sqlite versions that lacked the `(site_id, db_version)` index on clock tables, it creates `corro_{table}__crsql_clock_site_id_dbv` indexes.
- **Buffered changes & gap tracking**: Corrosion handles two kinds of gaps. Missing **db_versions** from a peer are tracked in `__corro_bookkeeping_gaps`. Partial transactions (a db_version split across multiple messages with missing **seqs**) are buffered in `__corro_buffered_changes` (same schema as `crsql_changes`), with received seq ranges tracked in `__corro_seq_bookkeeping`. Once all seqs for a db_version are received, the changes are applied to `crsql_changes` in bulk.
- **Reaper**: A background reaper process uses the `ts` column to find tombstones (delete sentinel rows where `col_name = -1 AND col_version % 2 = 0 AND ts < cutoff`) and cleans them up along with orphaned entries in `__crsql_clock` and `__crsql_pks`.
- **Config**: Corrosion enables `crsql_config_set('merge-equal-values', 1)` to optimize merges where values are equal.
- **Migration**: Corrosion includes a `crsqlite_v0_17_migration` that adds the `ts` column to existing clock tables and recreates indexes.

## Building

You'll need Rust (nightly toolchain required).

### Run Time Loadable Extension

```bash
rustup toolchain install nightly
git clone --recurse-submodules git@github.com:superfly/cr-sqlite.git
cd cr-sqlite/core
make loadable
```

This creates a shared library at `dist/crsqlite.[so|dylib|dll]`.

> Note: loading the extension should be the _first_ operation after opening a connection. The extension must be loaded on every connection.

### CLI (statically linked sqlite3)

```bash
cd core
make sqlite3
```

Creates `dist/sqlite3` with cr-sqlite statically linked and pre-loaded.

### Tests

C tests:

```bash
cd core
make test
```

Python integration tests:

```bash
cd core
make loadable
cd ../py/correctness
./install-and-test.sh
```

### Performance Benchmarking

A Rust-based benchmarking tool is in `tools/`:

```bash
cd tools
cargo run -- ../core/dist/crsqlite
```

## API Reference

### Core Functions

| Function | Description |
|---|---|
| `crsql_as_crr('table')` | Upgrade a table to a conflict-free replicated relation |
| `crsql_as_table('table')` | Stop tracking a table as a CRR. Its clock rows are set aside, and a later `crsql_as_crr` puts them back: deleted rows stay deleted and columns keep their versions. Rows and values changed in between become this database's own changes |
| `crsql_site_id()` | Return this database's 16-byte site ID |
| `crsql_db_version()` | Return the current db_version |
| `crsql_next_db_version()` | Return and persist the next db_version |
| `crsql_peek_next_db_version()` | Peek at the next db_version without persisting |
| `crsql_set_db_version(site_id, version)` | Set the db_version for a specific site |
| `crsql_set_ts(ts)` | Set the timestamp for the current transaction |
| `crsql_get_ts()` | Get the current transaction's timestamp |
| `crsql_rows_impacted()` | Return rows impacted by the last merge insert |
| `crsql_finalize()` | Tear down the extension (call before closing connection) |
| `crsql_version()` | Return the cr-sqlite version integer |
| `crsql_config_set(name, value)` | Set a configuration option |
| `crsql_set_debug(enabled)` | Enable/disable debug logging |
| `crsql_check_versions()` | Count clock and `crsql_db_versions` rows holding a version merges would refuse, or one above any real history |
| `crsql_repair_versions()` | Repair those versions; returns the number of rows repaired (see [Repairing a Database](#repairing-a-database)) |
| `crsql_release_repaired()` | Let local writes reach the columns and rows `crsql_repair_versions()` demoted, after the pulls that follow it; returns how many it released (see [Repairing a Database](#repairing-a-database)) |
| `crsql_received(site_id, after, through)` | Record, in the transaction that applied them, that every change `site_id` wrote with a `db_version` in (after, through] is applied; returns the new `crsql_received_through` (see [Syncing Safely](#syncing-safely)) |
| `crsql_received_through(site_id)` | How far this database has received `site_id`'s changes with no gaps; its own `db_version` for its own site |
| `crsql_resite()` | Give this database a new site ID and re-publish what it wrote under it; returns the new ID (see [Copies of a Database](#copies-of-a-database)) |

### What a Merge Accepts

An `INSERT INTO crsql_changes` is refused, and writes nothing, unless:

- `col_version`, `db_version` and `seq` are whole numbers from 0 to 2^62, and `cl` from 1 to 2^62 (0 means "no row"). A REAL holding a whole number counts, since some drivers bind large numbers as doubles, and so does text that is exactly a whole number, since some transports send 64-bit integers as strings. A delete (even `cl`) names no column: whatever its `cid`, it is stored as the sentinel (`cid` `-1`), and a sentinel change is stored at its `cl`, whatever its `col_version` says. Without a ceiling, a merged value at the top of the i64 range overflowed on the next local write and made that column impossible to update, or that row impossible to delete, on every replica it reached.
- `site_id` is a non-empty blob of at most 16 bytes.
- a change from this database's own `site_id` could be one it wrote. Peers send its own changes back, which is harmless. One at a `db_version` past its own, or one for a live row it has no record of, was written by another database under the same `site_id`, and is refused with an error that says so (see [Copies of a Database](#copies-of-a-database)).
- a change that sets a column (odd `cl`, `cid` not `-1`) names a column the table has, exactly as `crsql_changes` emits it. A change whose `cl` is below the row's still loses quietly, as any older change does. Otherwise it is refused with `crsql_changes: table t has no column d`, as it was refused before (with `SQL logic error`). From a peer on a newer schema, keep it and apply it after this replica upgrades; for a column this replica has dropped, skip it.

`crsql_set_db_version` applies the same rules to its `site_id` and `db_version`.

Local writes never go past the ceiling, so peers never refuse what a replica sends. Each of these is refused with a message that names the way out:

- an edit of a column whose `col_version` is at 2^62 (held there, it would tie with the value a peer put there and could lose to it), and a write that would push a `cl` past it (re-inserting a row a peer deleted at cl 2^62). Only a hostile or corrupt peer puts a value there; `crsql_repair_versions()` brings the column or row back;
- any local write once this database's own `db_version` is out of range (`crsql_repair_versions()`), or has reached 2^62 (`crsql_resite()` renumbers its versions from 1 under a new site ID).

### Repairing a Database

A database that merged out-of-range versions before merges refused them still holds them, and peers refuse its changes for those rows, with an error naming the field and the value. A `col_version` or `cl` above 2^61 is in range, but no real history comes near it: only a hostile or corrupt change puts it there, it beats every honest value, and at 2^62 it freezes the column or row (see above). The check counts both. Run, on that database (and on every replica that may hold the same values):

```sql
SELECT crsql_check_versions();   -- how many rows are affected; changes nothing
SELECT crsql_repair_versions();  -- repairs them in one savepoint; returns the same count
```

The repair is deterministic, so replicas holding the same bad values repair them to the same values and still converge:

- a `col_version` above 2^61, or negative, becomes 0, so any honest value for that column wins against it;
- a `cl` above 2^61 that says the row is alive (odd) becomes 1, which any honest state of the row ties or beats;
- a `cl` above 2^61 that says the row is deleted (even) cannot go low enough: cl 2 would still beat an honest live row at cl 1. The repair removes the row's sentinel instead, forgetting the row's state. The row is already gone from the table, its column clocks went with the delete, and the next pulls bring its honest state back;
- a `cl` below 1 says nothing by its parity (0 reads as "no row"), so it becomes 1 if the row is in the table and 2 if not;
- an out-of-range `crsql_db_versions` entry is set to the highest in-range `db_version` that site's remaining clock rows hold; this database's own entry to at least 2^61, so what it re-publishes comes after anything peers have pulled from it;
- every repaired row is re-published as this database's own change at a new local `db_version`, together with the columns of any row whose `cl` was repaired (each change for a row carries its `cl`, so peers refused them all). Peers that refused the originals, or have pulled past their version, receive them. These re-published columns are not in the count;
- when it repaired a clock row, it forgets every `crsql_received` range.

The value a bad change replaced is gone from this database, but a peer that refused the change still holds it. After the repair, pull everything again: with the [Syncing Safely](#syncing-safely) rule that happens by itself, because the forgotten ranges make the next pulls ask every source for everything, and the honest value wins against the demoted one. A project that pulls by `crsql_db_versions` must pull everything once itself.

Until that pull, an edit here would compete with the honest value by `col_version` (or `cl`), and either could win: the edit is lost, or it beats a value it never saw. So the repair records what it demoted in `crsql_repaired`, and local writes to it are refused until the project releases it:

- a column whose `col_version` it demoted: an `UPDATE` that changes that column;
- a row whose `cl` it repaired or forgot: any `INSERT`, `UPDATE` or `DELETE` of that row.

Merges still reach them; that is how the honest values come back. After pulling from every peer, call:

```sql
SELECT crsql_release_repaired();  -- lets local writes reach them again; returns how many it released
```

A database with no peer that could hold an honest value calls it right after the repair.

A demoted value may be one this database wrote itself, and peers hold it under this database's own site ID. So until the release, `crsql_received_through` of this database's own site returns 0, and the [Syncing Safely](#syncing-safely) rule pulls its own site from every peer again too. Meanwhile peers pulling this database's own site from it get nothing new: they ask up to that number.

A hostile peer that keeps sending changes can put values back; stop syncing with it first. Then, on every replica, including those holding nothing bad:

1. `SELECT crsql_repair_versions();`
2. `DELETE FROM crsql_received;` A replica that never held the bad change may still have recorded another site's history from one that did, without the value the bad change had replaced. The repair forgets the ranges only where it repaired something.
3. Pull from every peer by the [Syncing Safely](#syncing-safely) rule, then `SELECT crsql_release_repaired();`, and keep syncing.

When a bad change replaced the only copy of an honest value, that value is gone, and replicas can disagree about the cell afterwards. A merge that brings a deleted row back keeps the row's older column values at `col_version` 0 under their old `db_version`, and the received rule never pulls a version it has recorded again, so such a leftover can stay on one replica. Honest syncing does not hit this: a local insert writes every column above 0, so those leftovers always lose.

A repair that fails part way undoes all of it and leaves the transaction as it found it.

### Syncing Safely

`crsql_db_versions` holds the highest `db_version` merged from each site, gaps or not. A project that pulls "each site's changes above what `crsql_db_versions` says I have" loses changes for good whenever a delivery skips some: files listed or fetched out of order, a download or batch that applied only part of its changes, or a `LIMIT` page that ended in the middle of one transaction's changes.

`crsql_received` records instead the ranges of each site's history a project has applied, and `crsql_received_through(site)` is how far that history is complete. The rule:

1. Turn on `merge-equal-values` on every replica, once: `SELECT crsql_config_set('merge-equal-values', 1)`. Two replicas that make the same change (insert the same row) tie; with it on, every replica gives the tie the higher site ID, so a replica pulling through relays gets it under that site. `crsql_received` refuses to record without it.
2. For each site a source knows (`SELECT site_id FROM crsql_site_id` on the source), read in one read transaction on the source:
   - `after` = `crsql_received_through(site)` on the destination;
   - `upto` = `crsql_received_through(site)` on the source. To page, lower it: `upto = min(upto, after + n)`. Page by whole versions, never by rows. For the destination's own site, there is no `upto` (see below);
   - the changes: `SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > after AND db_version <= upto`.
3. On the destination, in one transaction: apply the changes, then `SELECT crsql_received(site, after, upto)`. Never record a range you did not apply completely (a short file, an interrupted batch); just don't record it, and the next pull asks for it again. A source behind this database (`upto <= after`) has nothing to add, and recording its range changes nothing.

```sql
-- on the source, in one read transaction, for each site
SELECT crsql_received_through(:site);                       -- :upto
SELECT * FROM crsql_changes
 WHERE site_id = :site AND db_version > :after AND db_version <= :upto;

-- on the destination
BEGIN;
INSERT INTO crsql_changes VALUES (...);                     -- every change pulled
SELECT crsql_received(:site, :after, :upto);
COMMIT;
```

The source's number covers everything that site wrote up to it. A change the source no longer holds was overwritten by a later one, and the later one comes with the pull, so the rule holds through relays. Ranges that arrive out of order are kept and join up once the gap between them is filled. With files in a bucket, each file carries the ranges it covers: a replica uploading its own changes since its last upload covers `(last upload, crsql_db_version()]` of its own site; a snapshot of everything a replica holds covers `(0, crsql_received_through(site)]` for each site it knows.

Pull this database's own site too, whole: every change above `crsql_received_through` of its own site, with no `upto` and no pages. `crsql_received` does not record a database's own site, so the source's number does not bound this pull.

- Normally that number is this database's `db_version`, and a source returns rows only if a copy of this database got ahead of it. The merge refuses them with the copy error below.
- After a repair the number is 0 until the release. The pull then brings back the values this database wrote that the repair demoted, from any peer that holds them, including one that repaired too.
- A copy that wrote as many versions shows up only when this database pulls its own site from version 0 (see [Copies of a Database](#copies-of-a-database)).

`db_version` filters on `crsql_changes` search the clock tables' `(site_id, db_version)` index once per site, whether or not the query names a site, so pulls of everything above a version (`db_version > ?`, or `site_id IS NOT crsql_site_id() AND db_version > ?`) cost about what per-site pulls cost, not a scan of the whole history.

### Copies of a Database

A restored backup, a phone moved by copying files, or a `.db` file kept in a file-sync service is a second database with the same site ID. The two write different changes under the same `(site_id, db_version)`, and a peer that holds one never pulls the other.

A merge refuses a change from this database's own site ID that it cannot have written, with an error that says `another database shares this site_id`:

- one at a `db_version` past its own. Pulls by the [Syncing Safely](#syncing-safely) rule find a copy that got ahead this way;
- one for a live row it has no record of. A copy that wrote as many versions as the original, adding rows, is found this way, but only when this database pulls its own site from version 0 (`SELECT * FROM crsql_changes WHERE site_id = <this database's site ID>` on a source, applied here); do that now and then, and after restoring any database. A delete is let through, as a reaper may have removed a long-deleted row's key.

A copy that only changed rows both databases had, at the same `db_version`s, cannot be told from the original's own changes coming back: honest merges change a database's record of its own writes (a tie, a migration's backfill), so the extension does not compare them. Resite a restored database before it syncs, and it never happens. `crsql_resite()` then:

- gives this database a new random site ID, above the old one, and re-publishes everything it wrote under it, at versions 1..k in their old order. With `merge-equal-values` a tie goes to the higher site ID, so a peer that holds one of these changes under the old site ID takes the new label, and serves the change under the site ID whose history is still complete;
- forgets the old site ID's `crsql_db_versions` entry and `crsql_received` ranges, so the next pulls bring in what the other database wrote under it;
- leaves the changes it merged from other sites as they are.

Other connections to the same file pick the new site ID up on their next write, merge or `crsql_site_id()` call. `crsql_resite()` refuses inside a transaction that already wrote, and while the database holds versions out of range (repair first).

The rules:

- run `crsql_resite()` on a restored backup or a copied file before it syncs for the first time;
- on the copy error, run it on the database that got the error, and on the other database too if it wrote since the copy was made;
- never sync the `.db` file itself through a file-sync service.

A database whose own changes reached `db_version` 2^62 can write again after `crsql_resite()`, which renumbers its versions from 1.

### Schema Alter Functions

| Function | Description |
|---|---|
| `crsql_begin_alter('table')` | Begin an alter session on a CRR table |
| `crsql_commit_alter('table')` | Commit alterations to a CRR table |

### Virtual Tables

- **`crsql_changes`** — Query and apply changesets. Columns: `table, pk, cid, val, col_version, db_version, site_id, cl, seq, ts`
- **`crsql_site_id`** — Maps site IDs to ordinals (ordinal 0 is the local site)

### Internal Tables (per CRR table)

- **`{table}__crsql_clock`** — Per-column clock metadata (col_version, db_version, site_id, seq, ts)
- **`{table}__crsql_pks`** — Maps primary key values to integer keys for clock table lookups

### Global Tables

- **`crsql_db_versions`** — Per-site db_version tracking
- **`crsql_received`** — Per-site ranges of changes applied, `(site_id, after, through)`; see [Syncing Safely](#syncing-safely)
- **`crsql_repaired`** — The columns and rows `crsql_repair_versions()` demoted, `(tbl, pks, col_name)` with the row's packed primary key, closed to local writes until `crsql_release_repaired()`. They hold through `crsql_as_table` and `crsql_as_crr`; a `crsql_commit_alter` that changes the primary key drops them with the table's history
- **`crsql_set_aside`** — The clock rows, with their values, that `crsql_as_table` kept of a table, until `crsql_as_crr` puts them back
- **`crsql_master`** — Extension metadata and config key-value store
- **`crsql_tracked_peers`** — Peer tracking table (site_id, version, seq, tag, event). Created by the extension but bookkeeping is expected to be handled by the application.

## How It Works

CR-SQLite uses history-free CRDTs based on [causal length sets](https://dl.acm.org/doi/pdf/10.1145/3380787.3393678). Each table upgraded to a CRR gets:

1. **Clock tables** (`__crsql_clock`) that track per-column version metadata (col_version, db_version, site_id, seq, ts)
2. **PK lookaside tables** (`__crsql_pks`) that map composite primary keys to integer keys for efficient clock table joins
3. **Triggers** (insert, update, delete) that automatically record changes to the clock tables

Merging works by comparing column versions and causal lengths. For each incoming change:
- If the incoming `col_version` is greater than the local one, the change wins
- If versions are equal, the column values are compared
- If values are equal, the `site_id` is used as a tiebreaker
- Deletes are tracked via sentinel rows (tombstones) with even `col_version` values; the causal length determines whether a delete or a create wins

The `crsql_changes` virtual table provides a unified view across all CRR clock tables, allowing you to extract and apply changesets without knowing the underlying schema.

## Research & Prior Art

- [Towards a General Database Management System of Conflict-Free Replicated Relations](https://munin.uit.no/bitstream/handle/10037/22344/thesis.pdf?sequence=2)
- [Conflict-Free Replicated Relations for Multi-Synchronous Database Management at Edge](https://hal.inria.fr/hal-02983557/document)
- [Merkle-CRDTs](https://arxiv.org/pdf/2004.00107.pdf)
- [Time, Clocks, and the Ordering of Events in a Distributed System](https://lamport.azurewebsites.net/pubs/time-clocks.pdf)
- [Replicated abstract data types: Building blocks for collaborative applications](http://csl.skku.edu/papers/jpdc11.pdf)
- [CRDTs for Brrr](https://josephg.com/blog/crdts-go-brrr/)
