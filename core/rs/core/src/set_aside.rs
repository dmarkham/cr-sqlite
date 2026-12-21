//! What crsql_as_table keeps of a table for crsql_as_crr: every clock row,
//! with the value it was for.
//!
//! crsql_as_table drops the table's clock and key tables, and crsql_as_crr
//! builds them again from the rows still in the table. On its own that
//! forgets every deleted row (a peer still holding one live sends it back,
//! and the merge either brought it back or took it for a copy's change) and
//! starts every column over at col_version 1, below what peers hold: an edit
//! made after it loses to their older value, and a replica syncing by the
//! crsql_received rule never pulls their versions again.
//!
//! crsql_as_table copies each clock row into crsql_set_aside: the row's packed
//! primary key, the column, its clock fields, and the column's value in the
//! table (NULL for the delete sentinel, whose col_version is the row's cl).
//! crsql_as_crr puts them back before it backfills:
//!
//! - a row's cl as it was when the row is alive or deleted as it was; a row
//!   gone since was deleted while the table was not a crr, and a deleted row
//!   back since was inserted again then, so its cl goes up by one as this
//!   database's own change at a new db_version;
//! - a live row's column clocks as they were when the value is the one they
//!   were for (compared as a local UPDATE compares them); a value changed
//!   since is this database's own change, one col_version up, at a new
//!   db_version. A row inserted again gets every column at col_version 1, as
//!   a local re-insert does.
//!
//! Keys whose primary key no longer fits the table, and columns it no longer
//! has, are dropped; columns it gained are backfilled. A version only an
//! attack produces (above SUSPECT_VERSION) is put back as it was, for
//! crsql_check_versions to count and crsql_repair_versions to repair.
//! crsql_resite renumbers the set-aside versions this database wrote along
//! with its clock rows.

use alloc::format;
use alloc::string::String;
use alloc::vec::Vec;

use sqlite::{sqlite3, Connection, Destructor, ManagedStmt, ResultCode};
use sqlite_nostd as sqlite;

use crate::compare_values::crsql_compare_sqlite_values;
use crate::consts::SUSPECT_VERSION;
use crate::pack_columns::{bind_package_to_stmt, unpack_columns};
use crate::tableinfo::TableInfo;
use crate::util::escape_ident;

pub const TABLE: &str = "crsql_set_aside";

pub fn create_table(db: *mut sqlite3) -> Result<ResultCode, ResultCode> {
    // Table names compare without case, as SQLite compares them. The index
    // is crsql_resite's, which renumbers this database's own versions here.
    db.exec_safe(
        "CREATE TABLE IF NOT EXISTS crsql_set_aside (
          tbl TEXT NOT NULL COLLATE NOCASE,
          pks BLOB NOT NULL,
          col_name TEXT NOT NULL,
          col_version INTEGER NOT NULL,
          db_version INTEGER NOT NULL,
          site_id INTEGER NOT NULL,
          seq INTEGER NOT NULL,
          ts TEXT NOT NULL,
          val ANY,
          PRIMARY KEY (tbl, pks, col_name)
        ) STRICT;
        CREATE INDEX IF NOT EXISTS crsql_set_aside_dbv ON crsql_set_aside (site_id, db_version);",
    )
}

fn table_exists(db: *mut sqlite3, name: &str) -> Result<bool, ResultCode> {
    let stmt = db.prepare_v2(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
    )?;
    stmt.bind_text(1, name, Destructor::STATIC)?;
    Ok(stmt.step()? == ResultCode::ROW)
}

fn names(db: *mut sqlite3, sql: &str, table: &str) -> Result<Vec<String>, ResultCode> {
    let stmt = db.prepare_v2(sql)?;
    stmt.bind_text(1, table, Destructor::STATIC)?;
    let mut out = Vec::new();
    while stmt.step()? == ResultCode::ROW {
        out.push(String::from(stmt.column_text(0)?));
    }
    Ok(out)
}

/// Copies `table`'s clock rows, with their values, into crsql_set_aside,
/// replacing any set aside before. Runs before crsql_as_table drops the
/// clock tables.
pub fn set_aside(db: *mut sqlite3, table: &str) -> Result<ResultCode, ResultCode> {
    let pks_table = format!("{table}__crsql_pks");
    if !table_exists(db, &pks_table)? || !table_exists(db, &format!("{table}__crsql_clock"))? {
        return Ok(ResultCode::OK);
    }
    let pk_names = names(
        db,
        "SELECT name FROM pragma_table_info(?) WHERE name != '__crsql_key' ORDER BY cid",
        &pks_table,
    )?;
    if pk_names.is_empty() {
        return Ok(ResultCode::OK);
    }
    let in_table = table_exists(db, table)?;
    let columns = if in_table {
        names(db, "SELECT name FROM pragma_table_info(?) WHERE pk = 0", table)?
    } else {
        Vec::new()
    };

    let delete = db.prepare_v2("DELETE FROM crsql_set_aside WHERE tbl = ?")?;
    delete.bind_text(1, table, Destructor::STATIC)?;
    delete.step()?;

    let t = escape_ident(table);
    let packed = pk_names
        .iter()
        .map(|c| format!("p.\"{}\"", escape_ident(c)))
        .collect::<Vec<_>>()
        .join(", ");
    let join = pk_names
        .iter()
        .map(|c| format!("b.\"{c}\" = p.\"{c}\"", c = escape_ident(c)))
        .collect::<Vec<_>>()
        .join(" AND ");
    // One pass: each clock row with its column's value in the table. The
    // sentinel, and clocks of columns the table no longer has (crsql_as_crr
    // drops them), get no value.
    let val = if columns.is_empty() {
        String::from("NULL")
    } else {
        format!(
            "CASE c.col_name {} ELSE NULL END",
            columns
                .iter()
                .map(|col| format!(
                    "WHEN '{}' THEN b.\"{}\"",
                    col.replace('\'', "''"),
                    escape_ident(col)
                ))
                .collect::<Vec<_>>()
                .join(" ")
        )
    };
    let base_join = if in_table {
        format!("LEFT JOIN \"{t}\" b ON {join}")
    } else {
        String::new()
    };
    let stmt = db.prepare_v2(&format!(
        "INSERT INTO crsql_set_aside
           (tbl, pks, col_name, col_version, db_version, site_id, seq, ts, val)
         SELECT ?1, crsql_pack_columns({packed}), c.col_name, c.col_version,
                c.db_version, c.site_id, c.seq, c.ts, {val}
         FROM \"{t}__crsql_clock\" c
         JOIN \"{t}__crsql_pks\" p ON p.__crsql_key = c.key
         {base_join}"
    ))?;
    stmt.bind_text(1, table, Destructor::STATIC)?;
    stmt.step()?;
    Ok(ResultCode::OK)
}

struct Restorer {
    read: ManagedStmt,
    current: ManagedStmt,
    select_key: ManagedStmt,
    create_key: ManagedStmt,
    as_it_was: ManagedStmt,
    changed_here: ManagedStmt,
}

/// Puts back what crsql_as_table set aside for this table, into its new
/// clock and key tables, and forgets it. Runs before the backfill.
pub fn restore(db: *mut sqlite3, info: &TableInfo) -> Result<ResultCode, ResultCode> {
    let t = escape_ident(&info.tbl_name);
    let n = info.pks.len();
    let ident = |name: &str| format!("\"{}\"", escape_ident(name));
    let pk_names = info.pks.iter().map(|c| ident(&c.name)).collect::<Vec<_>>();
    let pk_where = pk_names
        .iter()
        .enumerate()
        .map(|(i, c)| format!("{c} = ?{}", i + 1))
        .collect::<Vec<_>>()
        .join(" AND ");
    let current_cols = info
        .non_pks
        .iter()
        .map(|c| format!(", {}", ident(&c.name)))
        .collect::<String>();
    let sentinel = crate::c::DELETE_SENTINEL;

    let r = Restorer {
        read: db.prepare_v2(
            "SELECT col_name, col_version, db_version, site_id, seq, ts, val
             FROM crsql_set_aside WHERE tbl = ?1 AND pks = ?2",
        )?,
        current: db.prepare_v2(&format!("SELECT 1{current_cols} FROM \"{t}\" WHERE {pk_where}"))?,
        select_key: db.prepare_v2(&format!(
            "SELECT __crsql_key FROM \"{t}__crsql_pks\" WHERE {pk_where}"
        ))?,
        create_key: db.prepare_v2(&format!(
            "INSERT INTO \"{t}__crsql_pks\" ({cols}) VALUES ({slots}) RETURNING __crsql_key",
            cols = pk_names.join(", "),
            slots = (1..=n).map(|i| format!("?{i}")).collect::<Vec<_>>().join(", "),
        ))?,
        as_it_was: db.prepare_v2(&format!(
            "INSERT OR REPLACE INTO \"{t}__crsql_clock\"
               (key, col_name, col_version, db_version, site_id, seq, ts)
             VALUES (?, ?, ?, ?, ?, ?, ?)"
        ))?,
        changed_here: db.prepare_v2(&format!(
            "INSERT OR REPLACE INTO \"{t}__crsql_clock\"
               (key, col_name, col_version, db_version, site_id, seq, ts)
             VALUES (?, ?, ?, crsql_next_db_version(), 0, crsql_increment_and_get_seq(), '0')"
        ))?,
    };

    // One key at a time: this reads crsql_set_aside and writes only the new
    // clock and key tables until the DELETE below.
    let keys = db.prepare_v2("SELECT DISTINCT pks FROM crsql_set_aside WHERE tbl = ?")?;
    keys.bind_text(1, &info.tbl_name, Destructor::STATIC)?;
    while keys.step()? == ResultCode::ROW {
        let packed = keys.column_blob(0)?.to_vec();
        let pks = match unpack_columns(&packed) {
            Ok(pks) if pks.len() == n => pks,
            _ => continue,
        };
        restore_key(info, &r, &packed, &pks, sentinel)?;
    }
    keys.reset()?;

    let delete = db.prepare_v2("DELETE FROM crsql_set_aside WHERE tbl = ?")?;
    delete.bind_text(1, &info.tbl_name, Destructor::STATIC)?;
    delete.step()?;
    Ok(ResultCode::OK)
}

fn restore_key(
    info: &TableInfo,
    r: &Restorer,
    packed: &[u8],
    pks: &Vec<crate::pack_columns::ColumnValue>,
    sentinel: &str,
) -> Result<(), ResultCode> {
    let read_rows = |f: &mut dyn FnMut(&ManagedStmt) -> Result<(), ResultCode>| {
        r.read.bind_text(1, &info.tbl_name, Destructor::STATIC)?;
        r.read.bind_blob(2, packed, Destructor::STATIC)?;
        let res = (|| -> Result<(), ResultCode> {
            while r.read.step()? == ResultCode::ROW {
                f(&r.read)?;
            }
            Ok(())
        })();
        r.read.reset()?;
        res
    };

    // The row's cl, and whether it had a sentinel (a live row with none is
    // at cl 1, kept by its column clocks).
    let mut cl: i64 = 1;
    let mut had_sentinel = false;
    read_rows(&mut |row| {
        if row.column_text(0)? == sentinel {
            cl = row.column_int64(1);
            had_sentinel = true;
        }
        Ok(())
    })?;

    bind_package_to_stmt(r.current.stmt, pks, 0)?;
    let present = r.current.step()? == ResultCode::ROW;
    let alive = cl % 2 == 1;
    let reinserted = present && !alive;
    let res = (|| -> Result<(), ResultCode> {
        let key = key_of(r, pks)?;
        read_rows(&mut |row| {
            let col = row.column_text(0)?;
            let col_version = row.column_int64(1);
            let trusted = col_version > 0 && col_version <= SUSPECT_VERSION;
            if col == sentinel {
                if present != alive && trusted {
                    return changed_here(r, key, col, col_version + 1);
                }
                return as_it_was(r, key, row);
            }
            // Column clocks: a live row's only; a row inserted again gets
            // new ones below.
            if !present || reinserted {
                return Ok(());
            }
            let idx = match info.non_pks.iter().position(|c| c.name == col) {
                Some(i) => i,
                None => return Ok(()),
            };
            let now = r.current.column_value(idx as i32 + 1)?;
            let then = row.column_value(6)?;
            if crsql_compare_sqlite_values(now, then) != 0 && col_version >= 0 && col_version <= SUSPECT_VERSION {
                return changed_here(r, key, col, col_version + 1);
            }
            as_it_was(r, key, row)
        })?;
        // A row inserted again writes every column, as a local re-insert does:
        // peers bringing the row back drop the values it had before, the
        // columns at their default included (the backfill skips those).
        if reinserted && cl > 0 && cl <= SUSPECT_VERSION {
            for col in &info.non_pks {
                changed_here(r, key, &col.name, 1)?;
            }
        }
        // No sentinel, and the row's state changed while the table was not a
        // crr: a live row (cl 1) deleted then.
        if present != alive && !had_sentinel {
            changed_here(r, key, sentinel, 2)?;
        }
        Ok(())
    })();
    r.current.reset()?;
    res
}

fn key_of(r: &Restorer, pks: &Vec<crate::pack_columns::ColumnValue>) -> Result<i64, ResultCode> {
    bind_package_to_stmt(r.select_key.stmt, pks, 0)?;
    let found = if r.select_key.step()? == ResultCode::ROW {
        Some(r.select_key.column_int64(0))
    } else {
        None
    };
    r.select_key.reset()?;
    if let Some(key) = found {
        return Ok(key);
    }
    bind_package_to_stmt(r.create_key.stmt, pks, 0)?;
    r.create_key.step()?;
    let key = r.create_key.column_int64(0);
    r.create_key.reset()?;
    Ok(key)
}

fn as_it_was(r: &Restorer, key: i64, row: &ManagedStmt) -> Result<(), ResultCode> {
    let s = &r.as_it_was;
    s.bind_int64(1, key)?;
    for i in 0..6 {
        s.bind_value(i + 2, row.column_value(i)?)?;
    }
    s.step()?;
    s.reset()?;
    Ok(())
}

fn changed_here(r: &Restorer, key: i64, col: &str, col_version: i64) -> Result<(), ResultCode> {
    let s = &r.changed_here;
    s.bind_int64(1, key)?;
    s.bind_text(2, col, Destructor::TRANSIENT)?;
    s.bind_int64(3, col_version)?;
    s.step()?;
    s.reset()?;
    Ok(())
}
