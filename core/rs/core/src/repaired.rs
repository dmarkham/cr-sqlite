//! What crsql_repair_versions() demoted, held until the project says it has
//! pulled again (crsql_release_repaired()).
//!
//! The repair demotes a hostile col_version to 0 and a hostile cl to 1 (or
//! forgets the row's state), so the honest value a peer holds wins again,
//! once the next pulls bring it. A local edit made before then competes with
//! that honest value: it writes col_version 1 (or the next cl), which an
//! honest value at a higher version beats, losing the edit, and which ties or
//! beats an honest value at a lower one, losing that. So the repair marks
//! what it demoted in crsql_repaired, and local writes to it are refused:
//!
//! - a column whose col_version it demoted (col_name is the column): an
//!   UPDATE that changes the column;
//! - a row whose cl it repaired or forgot (col_name is the delete sentinel):
//!   any INSERT, UPDATE or DELETE of the row.
//!
//! A mark names its row by packed primary key, as crsql_changes does, not by
//! the key table's rowid: crsql_as_table and crsql_as_crr number the keys
//! anew, and the marks must follow the rows. A crsql_commit_alter that
//! changes the primary key starts the table's history over and drops them.
//! A row whose state the repair forgot may lose its key too (a rebuild keeps
//! only keys with clock rows); while its mark stands, the pull that brings it
//! back is not taken for a copy's change (see changes_vtab_write.rs).
//!
//! Merges are not refused: they are how the honest values come back. The
//! project pulls from its peers (by the crsql_received rule, which the repair
//! made start over), then calls crsql_release_repaired(), which clears every
//! mark and returns how many it cleared. A demoted value may be one this
//! database wrote: peers hold it under this database's site_id, so while
//! marks stand crsql_received_through of its own site is 0 and the rule pulls
//! its own site again too. Peers pulling this database's site from it get
//! nothing new meanwhile (they ask up to its crsql_received_through of it).

use alloc::format;
use alloc::string::String;

use sqlite::{sqlite3, Connection, Destructor, ResultCode};
use sqlite_nostd as sqlite;

use crate::stmt_cache::reset_cached_stmt;
use crate::tableinfo::TableInfo;

pub fn create_table(db: *mut sqlite3) -> Result<ResultCode, ResultCode> {
    db.exec_safe(
        "CREATE TABLE IF NOT EXISTS crsql_repaired (
          tbl TEXT NOT NULL COLLATE NOCASE,
          pks BLOB NOT NULL,
          col_name TEXT NOT NULL,
          PRIMARY KEY (tbl, pks, col_name)
        ) WITHOUT ROWID, STRICT",
    )
    .map(|_| ResultCode::OK)
}

/// Whether any mark stands.
pub fn any(db: *mut sqlite3) -> Result<bool, String> {
    let stmt = db
        .prepare_v2("SELECT 1 FROM crsql_repaired LIMIT 1")
        .map_err(|rc| format!("failed to read crsql_repaired: {}", rc))?;
    match stmt.step() {
        Ok(ResultCode::ROW) => Ok(true),
        Ok(_) => Ok(false),
        Err(rc) => Err(format!("failed to read crsql_repaired: {}", rc)),
    }
}

/// Clears every mark; returns how many there were.
pub fn release(db: *mut sqlite3) -> Result<i64, String> {
    db.exec_safe("DELETE FROM crsql_repaired")
        .map_err(|rc| format!("failed to release the repaired cells: {}", rc))?;
    Ok(sqlite::changes64(db))
}

/// Forgets the marks of a table whose rows' identities are gone (a migration
/// that drops the table, a crsql_commit_alter that changes its primary key).
pub fn forget_table(db: *mut sqlite3, table: &str) -> Result<ResultCode, ResultCode> {
    let stmt = db.prepare_v2("DELETE FROM crsql_repaired WHERE tbl = ?")?;
    stmt.bind_text(1, table, Destructor::STATIC)?;
    stmt.step()
}

/// Whether the repair marked anything of the row with these packed primary
/// key values.
pub fn row_marked(db: *mut sqlite3, tbl_info: &TableInfo, pks: &[u8]) -> Result<bool, ResultCode> {
    let stmt_ref = tbl_info.get_repaired_stmt(db)?;
    let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
    stmt.bind_blob(1, pks, Destructor::STATIC)?;
    let marked = stmt.step();
    reset_cached_stmt(stmt.stmt)?;
    Ok(marked? == ResultCode::ROW)
}

/// Refuses a local write to the row with primary key values `pks` when the
/// repair marked the row, or marked one of `columns` (the columns the write
/// changes).
pub(crate) fn refuse_if_marked(
    db: *mut sqlite3,
    tbl_info: &TableInfo,
    pks: &[*mut sqlite::value],
    columns: &[&str],
) -> Result<(), String> {
    let packed = crate::pack_columns::pack_columns(pks)
        .map_err(|_| "failed to pack the primary key")?;
    let stmt_ref = tbl_info
        .get_repaired_stmt(db)
        .map_err(|_| "failed to get the repaired cells stmt")?;
    let stmt = stmt_ref
        .as_ref()
        .ok_or("failed to deref the repaired cells stmt")?;
    stmt.bind_blob(1, &packed, Destructor::STATIC)
        .map_err(|_| "failed to bind to the repaired cells stmt")?;
    let mut marked: Option<String> = None;
    loop {
        match stmt.step() {
            Ok(ResultCode::ROW) => {
                let col = stmt.column_text(0).unwrap_or_default();
                if col == crate::c::DELETE_SENTINEL {
                    marked = Some(String::from("this row"));
                    break;
                }
                if columns.iter().any(|c| *c == col) {
                    marked = Some(format!("column {} of this row", col));
                    break;
                }
            }
            Ok(_) => break,
            Err(_) => {
                let _ = reset_cached_stmt(stmt.stmt);
                return Err(String::from("failed to read the repaired cells"));
            }
        }
    }
    reset_cached_stmt(stmt.stmt).map_err(|_| "failed to reset the repaired cells stmt")?;
    match marked {
        None => Ok(()),
        Some(what) => Err(format!(
            "crsql: crsql_repair_versions() repaired {what} of {table}, and its honest value \
             may still be on its way from a peer: an edit now would compete with it. Pull \
             from every peer (by the crsql_received rule), then call \
             crsql_release_repaired(), before writing it",
            table = tbl_info.tbl_name
        )),
    }
}
