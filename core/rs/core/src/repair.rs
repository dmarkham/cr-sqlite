//! crsql_check_versions() and crsql_repair_versions(): find, and bring back
//! into range, versions a database holds outside what merges accept.
//!
//! Merges accept col_version, db_version, cl and seq from 0 to
//! MAX_MERGED_VERSION. A database can still hold values outside that range:
//! ones it merged before merges refused them, or a local edit of a value a
//! hostile or corrupt peer placed at the ceiling. They do harm: a col_version
//! or cl near i64::MAX overflows on the next local UPDATE or DELETE, a
//! db_version there pins crsql_db_versions for its site, and peers refuse
//! every change the database sends for those rows.
//!
//! The repair is deterministic, so replicas holding the same bad values
//! repair them to the same values and still converge:
//!
//! - a col_version above the range becomes REPAIRED_VERSION (2^61), leaving
//!   local edits 2^61 steps before the ceiling; a negative one becomes 0;
//! - cl (the delete sentinel's col_version) keeps its parity, odd alive and
//!   even deleted: above the range it becomes REPAIRED_VERSION or one less,
//!   below it 1 or 2 (0 would read as "no row");
//! - an out-of-range crsql_db_versions entry is set to the highest in-range
//!   db_version that site's remaining clock rows hold (0 if none);
//! - every repaired clock row is re-published as this database's own change,
//!   at a new local db_version with a new seq. Peers that refused the
//!   original, or have pulled past its db_version, receive it again; peers
//!   that hold the same row see an equal version and value and keep theirs.

use alloc::format;
use alloc::string::String;
use alloc::vec::Vec;
use core::ffi::c_char;
use core::ptr::null_mut;

use alloc::boxed::Box;
use core::mem;

use sqlite::{sqlite3, Connection, ResultCode};
use sqlite_nostd as sqlite;

use crate::c::crsql_ExtData;
use crate::consts::{MAX_MERGED_VERSION, REPAIRED_VERSION};
use crate::tableinfo::{crsql_ensure_table_infos_are_up_to_date, TableInfo};
use crate::util::escape_ident;

const M: i64 = MAX_MERGED_VERSION;
const R: i64 = REPAIRED_VERSION;

fn out_of_range(col: &str) -> String {
    format!("({col} < 0 OR {col} > {M})")
}

/// A clock row with any version out of range; `t` qualifies the columns
/// ("" or "c.").
fn bad_clock_row(t: &str) -> String {
    format!(
        "({} OR {} OR {})",
        out_of_range(&format!("{t}col_version")),
        out_of_range(&format!("{t}db_version")),
        out_of_range(&format!("{t}seq"))
    )
}

fn count(db: *mut sqlite3, sql: &str) -> Result<i64, String> {
    let stmt = db
        .prepare_v2(sql)
        .map_err(|rc| format!("failed to prepare {}: {}", sql, rc))?;
    match stmt.step() {
        Ok(ResultCode::ROW) => Ok(stmt.column_int64(0)),
        Ok(rc) | Err(rc) => Err(format!("failed to run {}: {}", sql, rc)),
    }
}

fn exec(db: *mut sqlite3, sql: &str) -> Result<(), String> {
    db.exec_safe(sql)
        .map(|_| ())
        .map_err(|rc| format!("failed to run {}: {}", sql, rc))
}

/// The number of clock rows and crsql_db_versions rows holding a version
/// out of range. With `repair`, also repairs them in one savepoint. Counting
/// first (two passes over each clock table) keeps a repair of a healthy
/// database from allocating a db_version.
pub unsafe fn versions_out_of_range(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    repair: bool,
) -> Result<i64, String> {
    let mut err: *mut c_char = null_mut();
    if crsql_ensure_table_infos_are_up_to_date(db, ext_data, &mut err) != ResultCode::OK as i32 {
        let why = if err.is_null() {
            String::from("unknown error")
        } else {
            let msg = core::ffi::CStr::from_ptr(err).to_string_lossy().into_owned();
            sqlite::free(err as *mut core::ffi::c_void);
            msg
        };
        return Err(format!("failed to load the crr table infos: {}", why));
    }
    let clocks: Vec<String> = {
        let tbl_infos =
            mem::ManuallyDrop::new(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>));
        tbl_infos
            .iter()
            .map(|t| format!("\"{}__crsql_clock\"", escape_ident(&t.tbl_name)))
            .collect()
    };

    let bad_sites = count(
        db,
        &format!(
            "SELECT count(*) FROM crsql_db_versions WHERE {}",
            out_of_range("db_version")
        ),
    )?;
    let mut bad_rows = 0;
    for clock in &clocks {
        bad_rows += count(
            db,
            &format!("SELECT count(*) FROM {clock} WHERE {}", bad_clock_row("")),
        )?;
    }
    let n = bad_sites + bad_rows;
    if !repair || n == 0 {
        return Ok(n);
    }

    let res = exec(db, "SAVEPOINT crsql_repair_versions")
        .and_then(|_| repair_all(db, ext_data, &clocks, bad_rows > 0))
        .and_then(|_| exec(db, "RELEASE crsql_repair_versions"));
    if res.is_err() {
        // Undo whatever went in and close the savepoint, even when RELEASE
        // itself failed. If SAVEPOINT failed there is nothing to undo and
        // these fail harmlessly.
        let _ = db.exec_safe("ROLLBACK TO crsql_repair_versions");
        let _ = db.exec_safe("RELEASE crsql_repair_versions");
    }
    // Repaired or rolled back, the caches may hold values the tables no
    // longer do.
    crate::commit::clear_merge_caches(ext_data);
    res.map(|_| n)
}

unsafe fn repair_all(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    clocks: &[String],
    any_bad_rows: bool,
) -> Result<(), String> {
    // crsql_db_versions first, from the clock rows that stay the site's:
    // the bad ones are re-published below as this database's own.
    let site_versions = if clocks.is_empty() {
        String::from("SELECT NULL AS db_version WHERE 0")
    } else {
        clocks
            .iter()
            .map(|clock| {
                format!(
                    "SELECT c.db_version FROM {clock} c JOIN crsql_site_id s ON s.ordinal = c.site_id
                     WHERE s.site_id = crsql_db_versions.site_id AND NOT {bad}",
                    bad = bad_clock_row("c.")
                )
            })
            .collect::<Vec<_>>()
            .join(" UNION ALL ")
    };
    exec(
        db,
        &format!(
            "UPDATE crsql_db_versions
             SET db_version = coalesce((SELECT max(db_version) FROM ({site_versions})), 0)
             WHERE {}",
            out_of_range("db_version")
        ),
    )?;

    if !any_bad_rows {
        return Ok(());
    }
    let version = crate::db_version::next_db_version(db, ext_data)?;
    for clock in clocks {
        exec(
            db,
            &format!(
                "UPDATE {clock} SET
                   col_version = CASE
                     WHEN col_name = '{sentinel}' AND col_version > {M} THEN {R} - (col_version & 1)
                     WHEN col_name = '{sentinel}' AND col_version < 0 THEN 2 - (col_version & 1)
                     WHEN col_version > {M} THEN {R}
                     WHEN col_version < 0 THEN 0
                     ELSE col_version END,
                   db_version = {version},
                   site_id = 0,
                   seq = crsql_increment_and_get_seq()
                 WHERE {bad}",
                sentinel = crate::c::DELETE_SENTINEL,
                bad = bad_clock_row("")
            ),
        )?;
    }
    Ok(())
}
