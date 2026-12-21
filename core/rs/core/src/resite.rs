//! crsql_resite(): gives this database a new site_id.
//!
//! A copy of a database (a restored backup, a .db synced as a file) keeps the
//! original's site_id, and the two then reuse that site_id's db_versions for
//! different changes: a peer that holds one's change at a version never pulls
//! the other's. A database whose own db_version has reached
//! MAX_MERGED_VERSION has no version left to write under.
//!
//! The resite:
//!
//! - puts a new random site_id, above the old one, in crsql_site_id at
//!   ordinal 0 (see `above`), so every change
//!   this database wrote (its clock rows at ordinal 0) is now the new
//!   site_id's, and renumbers their db_versions 1..k in their old order,
//!   keeping each version's changes together. Peers pull all of them as new;
//!   for those that already hold them under the old site_id the versions and
//!   values tie and nothing changes;
//! - forgets the old site_id's crsql_db_versions entry and crsql_received
//!   ranges: to this database it is now a stranger, so the next pulls ask for
//!   its whole history, which brings in what a copy wrote under it;
//! - leaves the changes it merged from other sites as they are.
//!
//! Other connections to the database pick the new site_id up when they next
//! refresh their state from the database (ext_data::refresh_connection_state).

use alloc::boxed::Box;
use alloc::format;
use alloc::string::String;
use alloc::vec::Vec;
use core::ffi::c_char;
use core::mem;
use core::ptr::null_mut;

use sqlite::{sqlite3, Connection, Destructor, ResultCode};
use sqlite_nostd as sqlite;

use crate::c::{crsql_ExtData, crsql_enlist_version_guard};
use crate::consts::SITE_ID_LEN;
use crate::tableinfo::{crsql_ensure_table_infos_are_up_to_date, TableInfo};
use crate::util::escape_ident;

fn failed(what: &str, rc: ResultCode) -> String {
    format!("failed to {}: {}", what, rc)
}

pub unsafe fn resite(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
) -> Result<[u8; SITE_ID_LEN as usize], String> {
    crate::ext_data::refresh_connection_state_if_needed(db, ext_data)?;
    if (*ext_data).versionGuardEnlisted != 0 {
        return Err(String::from(
            "this transaction already wrote under the current site_id; run crsql_resite() in \
             a transaction of its own",
        ));
    }
    if crate::repair::versions_out_of_range(db, ext_data, false)? > 0 {
        return Err(String::from(
            "this database holds versions out of range; run crsql_repair_versions() first",
        ));
    }
    let mut err: *mut c_char = null_mut();
    if crsql_ensure_table_infos_are_up_to_date(db, ext_data, &mut err) != ResultCode::OK as i32 {
        let why = crate::util::take_err_msg(err).unwrap_or_default();
        return Err(format!("failed to load the crr table infos: {}", why));
    }
    let clocks: Vec<String> = {
        let tbl_infos =
            mem::ManuallyDrop::new(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>));
        tbl_infos
            .iter()
            .map(|t| format!("\"{}__crsql_clock\"", escape_ident(&t.tbl_name)))
            // The keys crsql_as_table set aside hold versions this database
            // wrote too.
            .chain(core::iter::once(String::from(crate::set_aside::TABLE)))
            .collect()
    };
    let old: [u8; SITE_ID_LEN as usize] =
        core::slice::from_raw_parts((*ext_data).siteId, SITE_ID_LEN as usize)
            .try_into()
            .map_err(|_| String::from("failed to read the site_id"))?;
    let opens_the_transaction = db.get_autocommit();
    let res = db
        .exec_safe("SAVEPOINT crsql_resite")
        .map_err(|rc| failed("open a savepoint", rc))
        .and_then(|_| {
            // Inside the transaction the savepoint opened: a ROLLBACK TO of a
            // savepoint around this call then makes the connection read its
            // site_id again, through the guard's xRollbackTo.
            if crsql_enlist_version_guard(db, ext_data) != ResultCode::OK as i32 {
                return Err(String::from("failed to enlist the version guard"));
            }
            resite_in_savepoint(db, &clocks, &old)
        })
        .and_then(|new| {
            db.exec_safe("RELEASE crsql_resite")
                .map_err(|rc| failed("release the savepoint", rc))?;
            Ok(new)
        });
    if res.is_err() {
        crate::repair::undo_savepoint(db, "crsql_resite", opens_the_transaction);
        // Read everything back from the database on the next refresh.
        (*ext_data).pragmaDataVersion = -1;
    }
    crate::commit::clear_merge_caches(ext_data);
    let new = res?;
    core::slice::from_raw_parts_mut((*ext_data).siteId, SITE_ID_LEN as usize).copy_from_slice(&new);
    crate::db_version::reload_db_version(db, ext_data)?;
    Ok(new)
}

/// A random site_id above `old`. Peers that took this database's changes
/// under the old site_id hold them labelled so; with merge-equal-values a tie
/// goes to the higher site_id, so a re-published change must win it, or a
/// peer keeps the old label, serves the change under a site_id whose history
/// no one completes any more, and replicas pulling the new site from it never
/// get it. None if `old` is all 0xff.
fn above(old: &[u8]) -> Option<[u8; SITE_ID_LEN as usize]> {
    let mut new = crate::bootstrap::uuid();
    if new.as_slice() > old {
        return Some(new);
    }
    // Keep old's leading 0xff bytes, raise the first byte that can grow by a
    // random amount, and leave the rest random.
    let i = old.iter().position(|b| *b < 0xff)?;
    new[..i].copy_from_slice(&old[..i]);
    let room = (0xff - old[i]) as u16;
    new[i] = old[i] + 1 + ((new[i] as u16 % room) as u8);
    Some(new)
}

unsafe fn resite_in_savepoint(
    db: *mut sqlite3,
    clocks: &[String],
    old: &[u8],
) -> Result<[u8; SITE_ID_LEN as usize], String> {
    // This database's own db_versions, oldest first.
    let mut versions: Vec<i64> = Vec::new();
    if !clocks.is_empty() {
        let union = clocks
            .iter()
            .map(|c| format!("SELECT db_version FROM {c} WHERE site_id = 0"))
            .collect::<Vec<_>>()
            .join(" UNION ");
        let stmt = db
            .prepare_v2(&format!("SELECT db_version FROM ({union}) ORDER BY db_version"))
            .map_err(|rc| failed("read this database's versions", rc))?;
        loop {
            match stmt.step() {
                Ok(ResultCode::ROW) => versions.push(stmt.column_int64(0)),
                Ok(ResultCode::DONE) => break,
                Ok(rc) | Err(rc) => return Err(failed("read this database's versions", rc)),
            }
        }
    }

    // Renumber them 1..k, each to its rank, in place. Versions are distinct
    // and at least 0, so only a run 0, 1, 2.. at the start moves up (by one):
    // those go first, newest first, then the ones that move down, oldest
    // first. Either way a new number never lands on a version still to be
    // moved. A history with no holes from 1 keeps its numbers.
    let updates = clocks
        .iter()
        .map(|c| {
            db.prepare_v2(&format!(
                "UPDATE {c} SET db_version = ?1 WHERE site_id = 0 AND db_version = ?2"
            ))
            .map_err(|rc| failed("renumber this database's versions", rc))
        })
        .collect::<Result<Vec<_>, _>>()?;
    let renumber: Vec<(i64, i64)> = versions
        .iter()
        .enumerate()
        .map(|(i, v)| (*v, i as i64 + 1))
        .collect();
    let up = renumber.iter().rev().filter(|(v, n)| n > v);
    let down = renumber.iter().filter(|(v, n)| n < v);
    for (v, n) in up.chain(down) {
        for stmt in &updates {
            stmt.bind_int64(1, *n)
                .and_then(|_| stmt.bind_int64(2, *v))
                .and_then(|_| stmt.step())
                .and_then(|_| stmt.reset())
                .map_err(|rc| failed("renumber this database's versions", rc))?;
        }
    }

    let new = loop {
        let candidate = above(old)
            .ok_or_else(|| String::from("this database's site_id is the largest there is"))?;
        let stmt = db
            .prepare_v2("SELECT 1 FROM crsql_site_id WHERE site_id = ?")
            .map_err(|rc| failed("pick a new site_id", rc))?;
        stmt.bind_blob(1, &candidate, Destructor::STATIC)
            .map_err(|rc| failed("pick a new site_id", rc))?;
        match stmt.step() {
            Ok(ResultCode::DONE) if candidate != old => break candidate,
            Ok(_) => continue,
            Err(rc) => return Err(failed("pick a new site_id", rc)),
        }
    };

    let run = |sql: &str, blob: &[u8], n: Option<i64>| -> Result<(), String> {
        let stmt = db.prepare_v2(sql).map_err(|rc| failed(sql, rc))?;
        stmt.bind_blob(1, blob, Destructor::STATIC)
            .and_then(|rc| match n {
                Some(n) => stmt.bind_int64(2, n),
                None => Ok(rc),
            })
            .and_then(|_| stmt.step())
            .map(|_| ())
            .map_err(|rc| failed(sql, rc))
    };
    run("UPDATE crsql_site_id SET site_id = ? WHERE ordinal = 0", &new, None)?;
    run("DELETE FROM crsql_db_versions WHERE site_id = ?", old, None)?;
    if !versions.is_empty() {
        run(
            "INSERT INTO crsql_db_versions (site_id, db_version) VALUES (?, ?)",
            &new,
            Some(versions.len() as i64),
        )?;
    }
    crate::received::forget_received(db, Some(old))?;
    Ok(new)
}
