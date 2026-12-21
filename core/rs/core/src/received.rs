//! crsql_received(site_id, after, through) and crsql_received_through(site_id):
//! how far this database has received each site's changes with no gaps.
//!
//! crsql_db_versions holds the highest db_version merged from each site, gaps
//! or not, so a pull of "everything above it" never asks again for what an
//! out-of-order, torn or paged delivery skipped. crsql_received holds, per
//! site, the ranges (after, through] a project says it applied, in the
//! transaction that applied them; overlapping and adjacent ranges are merged,
//! so ranges that arrive out of order join up. crsql_received_through is the
//! end of the range that starts at 0 (0 if there is none). For this
//! database's own site it is crsql_db_version(): its own history has no gaps.
//!
//! The pull rule: ask a source for site X's changes with db_version above
//! crsql_received_through(X), read the source's crsql_received_through(X) in
//! the same read, apply what came back, and call
//! crsql_received(X, <what you asked from>, <the source's number>) in the same
//! transaction. The source's number covers everything X wrote up to it,
//! including changes the source holds only as the later changes that
//! overwrote them, so the rule holds through relays. That needs every
//! replica to label a tie (the same change made on two replicas) with the same
//! site_id, which merge-equal-values does: recording refuses without it.

use alloc::format;
use alloc::string::String;

use sqlite::{sqlite3, Connection, Destructor, ResultCode};
use sqlite_nostd as sqlite;

use crate::c::crsql_ExtData;
use crate::consts::SITE_ID_LEN;

pub fn create_table(db: *mut sqlite3) -> Result<ResultCode, ResultCode> {
    db.exec_safe(
        "CREATE TABLE IF NOT EXISTS crsql_received (
          site_id BLOB NOT NULL,
          after INTEGER NOT NULL,
          through INTEGER NOT NULL,
          PRIMARY KEY (site_id, after)
        ) STRICT",
    )
}

unsafe fn is_own_site(ext_data: *mut crsql_ExtData, site_id: &[u8]) -> bool {
    let own = core::slice::from_raw_parts((*ext_data).siteId, SITE_ID_LEN as usize);
    own == site_id
}

fn read_through(db: *mut sqlite3, site_id: &[u8]) -> Result<i64, String> {
    let stmt = db
        .prepare_v2("SELECT through FROM crsql_received WHERE site_id = ? AND after = 0")
        .map_err(|rc| format!("failed to read crsql_received: {}", rc))?;
    stmt.bind_blob(1, site_id, Destructor::STATIC)
        .map_err(|rc| format!("failed to read crsql_received: {}", rc))?;
    match stmt.step() {
        Ok(ResultCode::ROW) => Ok(stmt.column_int64(0)),
        Ok(ResultCode::DONE) => Ok(0),
        Ok(rc) | Err(rc) => Err(format!("failed to read crsql_received: {}", rc)),
    }
}

/// The end of the run of `site_id`'s changes received with no gaps from
/// version 1; this database's own db_version for its own site, except while
/// a repair's marks stand: then 0, as the repair may have demoted a value this
/// database wrote, and only a pull of its own site from its peers brings that
/// value back (see repaired.rs).
pub unsafe fn received_through(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    site_id: &[u8],
) -> Result<i64, String> {
    // Another connection's crsql_resite may have changed the site_id.
    crate::ext_data::refresh_connection_state_if_needed(db, ext_data)?;
    if is_own_site(ext_data, site_id) {
        if crate::repaired::any(db)? {
            return Ok(0);
        }
        return Ok((*ext_data).dbVersion);
    }
    read_through(db, site_id)
}

/// Records that every change `site_id` wrote with a db_version in
/// (after, through] has been applied, and returns the new
/// crsql_received_through for it.
pub unsafe fn record_received(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    site_id: &[u8],
    after: i64,
    through: i64,
) -> Result<i64, String> {
    // Another connection's crsql_resite may have changed the site_id.
    crate::ext_data::refresh_connection_state_if_needed(db, ext_data)?;
    if is_own_site(ext_data, site_id) {
        return Err(String::from(
            "site_id is this database's own: its own changes need no record",
        ));
    }
    if (*ext_data).mergeEqualValues != 1 {
        return Err(String::from(
            "turn on merge-equal-values first (SELECT crsql_config_set('merge-equal-values', 1)) \
             on every replica: without it, the same change made on two replicas keeps a \
             different site_id on each, and a replica pulling through them can miss it",
        ));
    }
    // A source behind this database (through <= after) has nothing to add.
    if after < through {
        // Merge with every range that overlaps or touches (after, through].
        let run = |sql: &str, lo: i64, hi: i64| -> Result<(i64, i64), String> {
            let stmt = db
                .prepare_v2(sql)
                .map_err(|rc| format!("failed to update crsql_received: {}", rc))?;
            stmt.bind_blob(1, site_id, Destructor::STATIC)
                .and_then(|_| stmt.bind_int64(2, hi))
                .and_then(|_| stmt.bind_int64(3, lo))
                .map_err(|rc| format!("failed to update crsql_received: {}", rc))?;
            match stmt.step() {
                Ok(ResultCode::ROW) => Ok((stmt.column_int64(0), stmt.column_int64(1))),
                Ok(ResultCode::DONE) => Ok((lo, hi)),
                Ok(rc) | Err(rc) => Err(format!("failed to update crsql_received: {}", rc)),
            }
        };
        let (lo, hi) = run(
            "SELECT coalesce(min(after), ?3), coalesce(max(through), ?2) FROM crsql_received
             WHERE site_id = ?1 AND after <= ?2 AND through >= ?3",
            after,
            through,
        )?;
        let (lo, hi) = (lo.min(after), hi.max(through));
        let stmt = db
            .prepare_v2(
                "DELETE FROM crsql_received WHERE site_id = ?1 AND after <= ?2 AND through >= ?3",
            )
            .map_err(|rc| format!("failed to update crsql_received: {}", rc))?;
        stmt.bind_blob(1, site_id, Destructor::STATIC)
            .and_then(|_| stmt.bind_int64(2, hi))
            .and_then(|_| stmt.bind_int64(3, lo))
            .and_then(|_| stmt.step())
            .map_err(|rc| format!("failed to update crsql_received: {}", rc))?;
        let stmt = db
            .prepare_v2("INSERT INTO crsql_received (site_id, after, through) VALUES (?, ?, ?)")
            .map_err(|rc| format!("failed to update crsql_received: {}", rc))?;
        stmt.bind_blob(1, site_id, Destructor::STATIC)
            .and_then(|_| stmt.bind_int64(2, lo))
            .and_then(|_| stmt.bind_int64(3, hi))
            .and_then(|_| stmt.step())
            .map_err(|rc| format!("failed to update crsql_received: {}", rc))?;
    }
    read_through(db, site_id)
}

/// Forgets every received range, so the next pulls by the rule above ask
/// every source for everything again. `site_id` limits it to one site.
pub fn forget_received(db: *mut sqlite3, site_id: Option<&[u8]>) -> Result<(), String> {
    let res = match site_id {
        None => db.exec_safe("DELETE FROM crsql_received").map(|_| ()),
        Some(site_id) => db
            .prepare_v2("DELETE FROM crsql_received WHERE site_id = ?")
            .and_then(|stmt| {
                stmt.bind_blob(1, site_id, Destructor::STATIC)?;
                stmt.step()
            })
            .map(|_| ()),
    };
    res.map_err(|rc| format!("failed to clear crsql_received: {}", rc))
}
