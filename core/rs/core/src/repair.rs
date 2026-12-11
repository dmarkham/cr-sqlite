//! crsql_check_versions() and crsql_repair_versions(): find, and bring back
//! into range, the versions a database merged before merges refused them.
//!
//! Merges accept col_version, db_version, cl and seq from 0 to
//! MAX_MERGED_VERSION. A database that merged values outside that range
//! earlier still holds them, and they keep doing harm: a col_version or cl
//! near i64::MAX overflows on the next local UPDATE or DELETE, a db_version
//! there pins crsql_db_versions for its site, and peers refuse every change
//! the database sends for those rows.
//!
//! The repair is deterministic, so every replica that holds the same bad
//! values repairs them to the same values and they still converge:
//!
//! - col_version and seq are clamped to 0..=MAX_MERGED_VERSION;
//! - cl (the delete sentinel's col_version) is clamped keeping its parity,
//!   since odd means alive and even means deleted;
//! - a crsql_db_versions entry out of range is set to the highest in-range
//!   db_version the clock tables hold for that site (0 if none);
//! - a clock db_version above the range is given its site's repaired entry,
//!   and one below it becomes 0. A db_version never decides a merge, only
//!   which changes a pull returns.

use alloc::boxed::Box;
use alloc::collections::BTreeMap;
use alloc::format;
use alloc::string::String;
use alloc::vec::Vec;
use core::ffi::c_char;
use core::mem;
use core::ptr::null_mut;

use sqlite::{sqlite3, Connection, ResultCode};
use sqlite_nostd as sqlite;

use crate::c::crsql_ExtData;
use crate::consts::MAX_MERGED_VERSION;
use crate::tableinfo::{crsql_ensure_table_infos_are_up_to_date, TableInfo};
use crate::util::escape_ident;

const M: i64 = MAX_MERGED_VERSION;

fn out_of_range(col: &str) -> String {
    format!("({col} < 0 OR {col} > {M})")
}

fn bad_clock_row() -> String {
    format!(
        "{} OR {} OR {}",
        out_of_range("col_version"),
        out_of_range("db_version"),
        out_of_range("seq")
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
/// out of range. With `repair`, also brings them into range in one savepoint
/// and drops the caches that may hold the old values.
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

    let mut n = count(
        db,
        &format!(
            "SELECT count(*) FROM crsql_db_versions WHERE {}",
            out_of_range("db_version")
        ),
    )?;
    for clock in &clocks {
        n += count(
            db,
            &format!("SELECT count(*) FROM {clock} WHERE {}", bad_clock_row()),
        )?;
    }
    if !repair || n == 0 {
        return Ok(n);
    }

    exec(db, "SAVEPOINT crsql_repair_versions")?;
    let res = repair_all(db, &clocks);
    match res {
        Ok(()) => exec(db, "RELEASE crsql_repair_versions")?,
        Err(_) => {
            let _ = exec(
                db,
                "ROLLBACK TO crsql_repair_versions; RELEASE crsql_repair_versions",
            );
        }
    }
    // Whether or not it went through, the caches may now disagree with the
    // tables: drop them so they are read again.
    drop_version_caches(ext_data);
    res.map(|_| n)
}

unsafe fn repair_all(db: *mut sqlite3, clocks: &[String]) -> Result<(), String> {
    // crsql_db_versions first: the highest in-range db_version each site's
    // clock rows hold.
    let in_range_versions = if clocks.is_empty() {
        String::from("SELECT NULL AS db_version WHERE 0")
    } else {
        clocks
            .iter()
            .map(|clock| {
                format!(
                    "SELECT c.db_version FROM {clock} c JOIN crsql_site_id s ON s.ordinal = c.site_id
                     WHERE s.site_id = crsql_db_versions.site_id AND c.db_version BETWEEN 0 AND {M}"
                )
            })
            .collect::<Vec<_>>()
            .join(" UNION ALL ")
    };
    exec(
        db,
        &format!(
            "UPDATE crsql_db_versions
             SET db_version = coalesce((SELECT max(db_version) FROM ({in_range_versions})), 0)
             WHERE {}",
            out_of_range("db_version")
        ),
    )?;

    for clock in clocks {
        exec(
            db,
            &format!(
                "UPDATE {clock} SET
                   col_version = CASE
                     WHEN col_name = '{sentinel}' AND col_version > {M} THEN {M} - (col_version & 1)
                     WHEN col_name = '{sentinel}' AND col_version < 0 THEN col_version & 1
                     WHEN col_version > {M} THEN {M}
                     WHEN col_version < 0 THEN 0
                     ELSE col_version END,
                   seq = max(0, min(seq, {M})),
                   db_version = CASE
                     WHEN db_version > {M} THEN coalesce(
                       (SELECT d.db_version FROM crsql_db_versions d
                        JOIN crsql_site_id s ON s.site_id = d.site_id
                        WHERE s.ordinal = {clock}.site_id), 0)
                     WHEN db_version < 0 THEN 0
                     ELSE db_version END
                 WHERE {bad}",
                sentinel = crate::c::DELETE_SENTINEL,
                bad = bad_clock_row()
            ),
        )?;
    }
    Ok(())
}

/// The causal lengths cached per table and the db_versions cached per site
/// for this transaction.
unsafe fn drop_version_caches(ext_data: *mut crsql_ExtData) {
    let mut tbl_infos =
        mem::ManuallyDrop::new(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>));
    for t in tbl_infos.iter_mut() {
        t.clear_cl_cache();
    }
    let mut last_db_versions = mem::ManuallyDrop::new(Box::from_raw(
        (*ext_data).lastDbVersions as *mut BTreeMap<Vec<u8>, i64>,
    ));
    last_db_versions.clear();
}
