//! crsql_check_versions() and crsql_repair_versions(): find, and repair,
//! versions a database holds outside what merges accept, or above any real
//! history.
//!
//! Merges accept col_version, db_version, cl and seq from 0 to
//! MAX_MERGED_VERSION. A database can still hold values outside that range:
//! ones it merged before merges refused them. They do harm: a col_version or
//! cl near i64::MAX overflows on the next local UPDATE or DELETE, a db_version
//! there pins crsql_db_versions for its site, and peers refuse every change
//! the database sends for those rows. A col_version or cl above
//! SUSPECT_VERSION, though in range, came from a hostile or corrupt change
//! too: it beats every honest value, and at the ceiling it freezes the column
//! (an edit would tie or pass it) or the row (a delete or re-insert would pass
//! it). The check counts those as well.
//!
//! The repair is deterministic, so replicas holding the same bad values
//! repair them to the same values and still converge:
//!
//! - a col_version above SUSPECT_VERSION, or negative, becomes 0, so any
//!   honest value for the column wins against it;
//! - cl (the delete sentinel's col_version) above SUSPECT_VERSION that says
//!   the row is alive (odd) becomes 1, which any honest state ties or beats;
//!   one that says it is deleted (even) can't go low enough (cl 2 still beats
//!   an honest live row at cl 1), so the row's sentinel is removed and its
//!   state forgotten: the row is gone from the table and its column clocks
//!   went with the delete, and pulls bring its honest state back. Below 1 a
//!   cl's parity says nothing (0 reads as "no row"), so it becomes 1 if the
//!   row is in the table and 2 if not;
//! - an out-of-range crsql_db_versions entry is set to the highest in-range
//!   db_version that site's remaining clock rows hold (0 if none); this
//!   database's own entry to at least 2^61, above any real history, so what it
//!   re-publishes comes after anything peers have pulled from it;
//! - every repaired clock row is re-published as this database's own change,
//!   at a new local db_version with a new seq, and so is every column of a row
//!   whose cl was repaired (each change crsql_changes sends for a row carries
//!   its cl, so peers refused them all). Peers that refused the originals, or
//!   have pulled past their db_version, receive them; peers that hold the same
//!   row see an equal version and value and keep theirs;
//! - when it repaired a clock row, every crsql_received range is forgotten:
//!   the value the bad change replaced is gone here, but a peer that refused
//!   the change still holds it, and pulls by the crsql_received rule now
//!   fetch everything again, that value included;
//! - it records what it demoted in crsql_repaired, and local writes to it are
//!   refused until crsql_release_repaired(): an edit made before those pulls
//!   would compete with the honest value (see repaired.rs).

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
use crate::consts::{MAX_MERGED_VERSION, SUSPECT_VERSION};
use crate::tableinfo::{crsql_ensure_table_infos_are_up_to_date, TableInfo};
use crate::util::escape_ident;

const M: i64 = MAX_MERGED_VERSION;
/// Where this database's own crsql_db_versions entry goes when it is out of
/// range: above any version it can really have written, so everything it
/// re-publishes, and every later change, comes after what peers have pulled.
const OWN_FLOOR: i64 = MAX_MERGED_VERSION / 2;

fn out_of_range(col: &str) -> String {
    format!("({col} < 0 OR {col} > {M})")
}

/// A clock row with any version out of range, a col_version (or cl) above
/// any real history, or a sentinel (whose col_version is the row's cl) below
/// 1; `t` qualifies the columns ("" or "c.").
fn bad_clock_row(t: &str) -> String {
    format!(
        "({} OR {t}col_version > {SUSPECT_VERSION} OR {} OR {} \
         OR ({t}col_name = '{sentinel}' AND {t}col_version < 1))",
        out_of_range(&format!("{t}col_version")),
        out_of_range(&format!("{t}db_version")),
        out_of_range(&format!("{t}seq")),
        sentinel = crate::c::DELETE_SENTINEL
    )
}

/// Whether the row of the clock row being updated is in its table, as SQL;
/// a cl below 1 says nothing about that, so the repair asks the table.
fn in_table(t: &TableInfo) -> String {
    let tbl = escape_ident(&t.tbl_name);
    let clock = format!("\"{tbl}__crsql_clock\"");
    let join = t
        .pks
        .iter()
        .map(|c| {
            let c = escape_ident(&c.name);
            format!("b.\"{c}\" = p.\"{c}\"")
        })
        .collect::<Vec<_>>()
        .join(" AND ");
    format!(
        "EXISTS (SELECT 1 FROM \"{tbl}__crsql_pks\" p JOIN \"{tbl}\" b ON {join} \
         WHERE p.__crsql_key = {clock}.key)"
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
/// out of range (not counting the in-range columns re-published with a row
/// whose cl is repaired). With `repair`, also repairs them in one savepoint. Counting
/// first (two passes over each clock table) keeps a repair of a healthy
/// database from allocating a db_version.
pub unsafe fn versions_out_of_range(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    repair: bool,
) -> Result<i64, String> {
    let mut err: *mut c_char = null_mut();
    if crsql_ensure_table_infos_are_up_to_date(db, ext_data, &mut err) != ResultCode::OK as i32 {
        let why = crate::util::take_err_msg(err)
            .unwrap_or_else(|| format!("{}", db.errmsg().unwrap_or_default()));
        return Err(format!("failed to load the crr table infos: {}", why));
    }
    let tables: Vec<(String, String, String, String)> = {
        let tbl_infos =
            mem::ManuallyDrop::new(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>));
        tbl_infos
            .iter()
            .map(|t| {
                (
                    format!("\"{}__crsql_clock\"", escape_ident(&t.tbl_name)),
                    in_table(t),
                    t.tbl_name.clone(),
                    packed_pks(t),
                )
            })
            .collect()
    };
    let clocks: Vec<String> = tables.iter().map(|(clock, _, _, _)| clock.clone()).collect();

    let bad_sites = count(
        db,
        &format!(
            "SELECT count(*) FROM crsql_db_versions WHERE {}",
            out_of_range("db_version")
        ),
    )?;
    let mut bad_rows: Vec<i64> = Vec::with_capacity(clocks.len());
    for clock in &clocks {
        bad_rows.push(count(
            db,
            &format!("SELECT count(*) FROM {clock} WHERE {}", bad_clock_row("")),
        )?);
    }
    let n = bad_sites + bad_rows.iter().sum::<i64>();
    if !repair || n == 0 {
        return Ok(n);
    }

    let guard_was_enlisted = (*ext_data).versionGuardEnlisted != 0;
    let opens_the_transaction = db.get_autocommit();
    let res = exec(db, "SAVEPOINT crsql_repair_versions")
        .and_then(|_| repair_all(db, ext_data, &tables, &bad_rows))
        .and_then(|_| exec(db, "RELEASE crsql_repair_versions"));
    if res.is_err() {
        // A db_version the repair took went with everything it wrote. Let go
        // of it, or the commit (the RELEASE below in autocommit, the caller's
        // COMMIT otherwise) would try to persist it below the entry the
        // ROLLBACK TO put back, fail, and leave the transaction open.
        if !guard_was_enlisted {
            (*ext_data).versionGuardEnlisted = 0;
            (*ext_data).pendingDbVersion = -1;
        }
        undo_savepoint(db, "crsql_repair_versions", opens_the_transaction);
    }
    // Repaired or rolled back, the caches may hold values the tables no
    // longer do.
    crate::commit::clear_merge_caches(ext_data);
    res.map(|_| n)
}

/// Undoes a savepoint that failed, its RELEASE included. When the savepoint
/// opened the transaction (the caller was in autocommit) the whole
/// transaction is rolled back: RELEASE commits it there, and a commit that
/// failed (BUSY) would fail again and leave the caller in a transaction it
/// never began. Otherwise ROLLBACK TO and RELEASE leave the caller's
/// transaction as it was. If SAVEPOINT itself failed these fail harmlessly.
pub(crate) fn undo_savepoint(db: *mut sqlite3, name: &str, opens_the_transaction: bool) {
    if opens_the_transaction {
        let _ = db.exec_safe("ROLLBACK");
    } else {
        let _ = db.exec_safe(&format!("ROLLBACK TO {name}"));
        let _ = db.exec_safe(&format!("RELEASE {name}"));
    }
}

/// The row's packed primary key, as SQL over the key table aliased p.
fn packed_pks(t: &TableInfo) -> String {
    let cols = t
        .pks
        .iter()
        .map(|c| format!("p.\"{}\"", escape_ident(&c.name)))
        .collect::<Vec<_>>()
        .join(", ");
    format!("crsql_pack_columns({cols})")
}

fn mark_demoted(db: *mut sqlite3, clock: &str, tbl: &str, packed: &str) -> Result<(), String> {
    let sentinel = crate::c::DELETE_SENTINEL;
    let pks_table = format!("{}__crsql_pks\"", clock.trim_end_matches("__crsql_clock\""));
    let sql = format!(
        "INSERT OR IGNORE INTO crsql_repaired (tbl, pks, col_name)
         SELECT ?, {packed}, c.col_name FROM {clock} c
         JOIN {pks_table} p ON p.__crsql_key = c.key
         WHERE (c.col_name = '{sentinel}' AND (c.col_version > {SUSPECT_VERSION} OR c.col_version < 1))
            OR (c.col_name != '{sentinel}' AND (c.col_version > {SUSPECT_VERSION} OR c.col_version < 0))"
    );
    let stmt = db
        .prepare_v2(&sql)
        .map_err(|rc| format!("failed to prepare {}: {}", sql, rc))?;
    stmt.bind_text(1, tbl, sqlite::Destructor::STATIC)
        .and_then(|_| stmt.step())
        .map(|_| ())
        .map_err(|rc| format!("failed to run {}: {}", sql, rc))
}

unsafe fn repair_all(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    tables: &[(String, String, String, String)],
    bad_rows: &[i64],
) -> Result<(), String> {
    let clocks: Vec<&String> = tables.iter().map(|(clock, _, _, _)| clock).collect();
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
             SET db_version = CASE
               WHEN site_id = crsql_site_id() THEN max({OWN_FLOOR}, {highest})
               ELSE {highest} END
             WHERE {}",
            out_of_range("db_version"),
            highest = format!("coalesce((SELECT max(db_version) FROM ({site_versions})), 0)")
        ),
    )?;

    // This database's own entry may have been among those repaired, and the
    // connection caches it: read it again before anything takes a version
    // from it. A write earlier in this transaction already took one.
    if (*ext_data).versionGuardEnlisted != 0 {
        if (*ext_data).pendingDbVersion > M {
            return Err(String::from(
                "this database's own db_version is out of range and a write in this \
                 transaction already used it; run crsql_repair_versions in a transaction \
                 of its own",
            ));
        }
    } else {
        crate::db_version::reload_db_version(db, ext_data)?;
    }

    if bad_rows.iter().all(|n| *n == 0) {
        return Ok(());
    }

    // Refused when this database's own changes already reach the ceiling.
    let version = crate::db_version::next_db_version(db, ext_data)?;

    let sentinel = crate::c::DELETE_SENTINEL;
    for ((clock, in_table, tbl, packed), n) in tables.iter().zip(bad_rows) {
        if *n == 0 {
            continue;
        }
        // What it demotes, before it does: local writes to it wait for the
        // pull that brings the honest values back (see repaired.rs). A row
        // repaired only for its db_version or seq keeps its versions, and an
        // edit of it wins as any edit does.
        mark_demoted(db, clock, tbl, packed)?;
        // The columns of a row whose cl is repaired: re-published as they are.
        exec(
            db,
            &format!(
                "UPDATE {clock} SET
                   db_version = {version},
                   site_id = 0,
                   seq = crsql_increment_and_get_seq()
                 WHERE col_name != '{sentinel}' AND NOT {bad}
                   AND key IN (SELECT key FROM {clock} WHERE col_name = '{sentinel}' AND {bad})",
                bad = bad_clock_row("")
            ),
        )?;
        // A delete at a cl only an attack produces: no cl stays a delete and
        // loses to an honest live row (cl 1), so forget the row's state. The
        // row is not in the table and its column clocks went with the delete;
        // the next pulls bring back its honest state.
        exec(
            db,
            &format!(
                "DELETE FROM {clock} WHERE col_name = '{sentinel}'
                   AND col_version > {SUSPECT_VERSION} AND col_version % 2 = 0"
            ),
        )?;
        exec(
            db,
            &format!(
                "UPDATE {clock} SET
                   col_version = CASE
                     WHEN col_name = '{sentinel}' AND col_version > {SUSPECT_VERSION} THEN 1
                     WHEN col_name = '{sentinel}' AND col_version < 1 THEN
                       CASE WHEN {in_table} THEN 1 ELSE 2 END
                     WHEN col_version > {SUSPECT_VERSION} OR col_version < 0 THEN 0
                     ELSE col_version END,
                   db_version = {version},
                   site_id = 0,
                   seq = crsql_increment_and_get_seq()
                 WHERE {bad}",
                bad = bad_clock_row("")
            ),
        )?;
    }
    // The values the repaired rows held before the bad changes are gone here,
    // but peers that refused those changes hold them: pull everything again.
    crate::received::forget_received(db, None)?;
    Ok(())
}
