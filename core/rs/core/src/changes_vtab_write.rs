use alloc::boxed::Box;
use alloc::ffi::CString;
use alloc::format;
use alloc::vec::Vec;
use core::ffi::{c_char, c_int};
use core::mem;
use sqlite::Stmt;
use sqlite_nostd as sqlite;
use sqlite_nostd::{sqlite3, ResultCode, Value};

use crate::c::crsql_ExtData;
use crate::c::{crsql_Changes_vtab, CrsqlChangesColumn};
use crate::compare_values::crsql_compare_sqlite_values;
use crate::db_version::{get_or_set_site_ordinal, insert_db_version};
use crate::pack_columns::bind_package_to_stmt;
use crate::pack_columns::{unpack_columns, ColumnValue};
use crate::stmt_cache::reset_cached_stmt;
use crate::tableinfo::{crsql_ensure_table_infos_are_up_to_date, TableInfo};
use crate::util::slab_rowid;
use alloc::string::String;

use crate::consts::MAX_MERGED_VERSION;

/// Reads a merged col_version, db_version, cl or seq: a whole number from `min`
/// (0, or 1 for cl, where 0 means "no row") to MAX_MERGED_VERSION. A REAL
/// holding a whole number counts as that integer, since some drivers bind
/// numbers past 2^31 as doubles, and so does text that is exactly a whole
/// number. Anything else (other text, NULL, a blob, a fraction, a negative or
/// a larger number) is refused with a message naming the field and what
/// arrived.
pub fn merged_version(v: *mut sqlite::value, name: &str, min: i64) -> Result<i64, String> {
    let (n, got) = match v.value_type() {
        sqlite::ColumnType::Integer => {
            let n = v.int64();
            (Some(n), format!("{}", n))
        }
        sqlite::ColumnType::Float => {
            let f = v.double();
            // Range first, so the cast cannot saturate; NaN fails both tests.
            let whole = f >= min as f64 && f <= MAX_MERGED_VERSION as f64 && (f as i64) as f64 == f;
            (if whole { Some(f as i64) } else { None }, format!("{}", f))
        }
        sqlite::ColumnType::Text => {
            // Some transports carry 64-bit integers as strings (JSON for
            // JavaScript): text that is exactly a whole number counts.
            let t = v.text();
            let digits = !t.is_empty() && t.len() <= 19 && t.bytes().all(|b| b.is_ascii_digit());
            (if digits { t.parse::<i64>().ok() } else { None }, String::from("text"))
        }
        sqlite::ColumnType::Blob => (None, String::from("a blob")),
        sqlite::ColumnType::Null => (None, String::from("NULL")),
    };
    match n {
        Some(n) if (min..=MAX_MERGED_VERSION).contains(&n) => Ok(n),
        _ => Err(format!(
            "{} must be a whole number from {} to {}, got {}",
            name, min, MAX_MERGED_VERSION, got
        )),
    }
}

/// The merged change's col_version, db_version, cl and seq.
fn merged_versions(args: &[*mut sqlite::value]) -> Result<(i64, i64, i64, i64), String> {
    Ok((
        merged_version(args[2 + CrsqlChangesColumn::ColVrsn as usize], "col_version", 0)?,
        merged_version(args[2 + CrsqlChangesColumn::DbVrsn as usize], "db_version", 0)?,
        merged_version(args[2 + CrsqlChangesColumn::Cl as usize], "cl", 1)?,
        merged_version(args[2 + CrsqlChangesColumn::Seq as usize], "seq", 0)?,
    ))
}

/// Refuses the merged change with `crsql_changes: <msg>`.
unsafe fn refuse(errmsg: *mut *mut c_char, msg: String) -> Result<ResultCode, ResultCode> {
    if let Ok(err) = CString::new(format!("crsql_changes: {}", msg)) {
        *errmsg = err.into_raw();
    }
    Err(ResultCode::ERROR)
}

/// Reads a merged site_id: a non-empty blob of at most SITE_ID_LEN bytes.
pub fn merged_site_id(v: &*mut sqlite::value) -> Result<&[u8], String> {
    if v.value_type() != sqlite::ColumnType::Blob
        || v.bytes() == 0
        || v.bytes() > crate::consts::SITE_ID_LEN
    {
        return Err(format!(
            "site_id must be a non-empty blob of at most {} bytes",
            crate::consts::SITE_ID_LEN
        ));
    }
    Ok(v.blob())
}

/**
 * did_cid_win does not take into account the causal length.
 * The expectation is that all causal length concerns have already been handle
 * via:
 * - early return because insert_cl < local_cl
 * - automatic win because insert_cl > local_cl
 * - come here to did_cid_win if insert_cl = local_cl
 */
fn did_cid_win(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    insert_tbl: &str,
    tbl_info: &TableInfo,
    unpacked_pks: &Vec<ColumnValue>,
    key: sqlite::int64,
    insert_val: *mut sqlite::value,
    insert_site_id: &[u8],
    col_name: &str,
    col_version: sqlite::int64,
    errmsg: *mut *mut c_char,
) -> Result<bool, ResultCode> {
    let col_vrsn_stmt_ref = tbl_info.get_col_version_stmt(db)?;
    let col_vrsn_stmt = col_vrsn_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    let bind_result = col_vrsn_stmt
        .bind_int64(1, key)
        .and_then(|_| col_vrsn_stmt.bind_text(2, col_name, sqlite::Destructor::STATIC));
    if let Err(rc) = bind_result {
        reset_cached_stmt(col_vrsn_stmt.stmt)?;
        return Err(rc);
    }

    match col_vrsn_stmt.step() {
        Ok(ResultCode::ROW) => {
            let local_version = col_vrsn_stmt.column_int64(0);
            reset_cached_stmt(col_vrsn_stmt.stmt)?;
            // causal lengths are the same. Fall back to original algorithm.
            if col_version > local_version {
                return Ok(true);
            } else if col_version < local_version {
                return Ok(false);
            }
        }
        Ok(ResultCode::DONE) => {
            reset_cached_stmt(col_vrsn_stmt.stmt)?;
            // no rows returned
            // of course the incoming change wins if there's nothing there locally.
            return Ok(true);
        }
        Ok(rc) | Err(rc) => {
            reset_cached_stmt(col_vrsn_stmt.stmt)?;
            let err = CString::new("Bad return code when selecting local column version")?;
            unsafe { *errmsg = err.into_raw() };
            return Err(rc);
        }
    }

    // versions are equal
    // need to compare values
    let col_val_stmt_ref = tbl_info.get_col_value_stmt(db, col_name)?;
    let col_val_stmt = col_val_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    // ?1 is the incoming value, the pks follow.
    let bind_result = col_val_stmt
        .bind_value(1, insert_val)
        .and_then(|_| bind_package_to_stmt(col_val_stmt.stmt, &unpacked_pks, 1));
    if let Err(rc) = bind_result {
        reset_cached_stmt(col_val_stmt.stmt)?;
        return Err(rc);
    }

    let step_result = col_val_stmt.step();
    match step_result {
        Ok(ResultCode::ROW) => {
            let local_value = col_val_stmt.column_value(0)?;
            // compare the incoming value as the column would store it, not as sent.
            let insert_val = col_val_stmt.column_value(1)?;
            let ret = crsql_compare_sqlite_values(insert_val, local_value);
            reset_cached_stmt(col_val_stmt.stmt)?;
            if ret == 0 && unsafe { (*ext_data).mergeEqualValues == 1 } {
                // values are the same (ret == 0) and the option to tie break on site_id is true
                let won = did_site_id_win(
                    db,
                    insert_tbl,
                    tbl_info,
                    key,
                    col_name,
                    insert_site_id,
                    errmsg,
                )?;
                return Ok(won);
            }
            return Ok(ret > 0);
        }
        _ => {
            // ResultCode::DONE would happen if clock values exist but actual values are missing.
            // should we just allow the insert anyway?
            reset_cached_stmt(col_val_stmt.stmt)?;
            let err = CString::new(format!(
                "could not find row to merge with for tbl {}",
                insert_tbl
            ))?;
            unsafe { *errmsg = err.into_raw() };
            return Err(ResultCode::ERROR);
        }
    }
}

fn did_site_id_win(
    db: *mut sqlite3,
    insert_tbl: &str,
    tbl_info: &TableInfo,
    key: sqlite::int64,
    col_name: &str,
    insert_site_id: &[u8],
    errmsg: *mut *mut c_char,
) -> Result<bool, ResultCode> {
    let col_site_id_stmt_ref = tbl_info.get_col_site_id_stmt(db)?;
    let col_site_id_stmt = col_site_id_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    let bind_result = col_site_id_stmt
        .bind_int64(1, key)
        .and_then(|_| col_site_id_stmt.bind_text(2, col_name, sqlite::Destructor::STATIC));
    if let Err(rc) = bind_result {
        reset_cached_stmt(col_site_id_stmt.stmt)?;
        return Err(rc);
    }

    match col_site_id_stmt.step() {
        Ok(ResultCode::ROW) => {
            let local_site_id = col_site_id_stmt.column_blob(0)?;
            let ret = insert_site_id.cmp(local_site_id) as c_int;
            reset_cached_stmt(col_site_id_stmt.stmt)?;
            Ok(ret > 0)
        }
        Ok(ResultCode::DONE) => {
            reset_cached_stmt(col_site_id_stmt.stmt)?;
            let err = CString::new(format!(
                "could not find site_id for previous change, cr-sqlite clock table might be corrupt for tbl {}",
                insert_tbl
            ))?;
            unsafe { *errmsg = err.into_raw() };
            return Err(ResultCode::ERROR);
        }
        Ok(rc) | Err(rc) => {
            reset_cached_stmt(col_site_id_stmt.stmt)?;
            let err = CString::new("Bad return code when selecting local column site_id")?;
            unsafe { *errmsg = err.into_raw() };
            return Err(rc);
        }
    }
}

fn copy_message(why: String) -> String {
    format!(
        "{}: another database shares this site_id, a copy of this one or a restored \
         backup. Run crsql_resite() on the copy, and on this database too if both wrote \
         since the copy was made",
        why
    )
}

/// A change from this database's own site_id at a db_version it has reached
/// is normally its own change coming back from a peer. It can't be when it
/// says the row is alive (odd cl) and this database has no key for the row:
/// this database never had the row, so it never wrote it, and another
/// database wrote under this site_id (a copy of this one, or this one is the
/// copy). A delete is let through, as a reaper may have removed the key of a
/// long-deleted row. A table made a crr again keeps its keys (see
/// set_aside.rs). A row whose state a repair forgot can lose its key when the
/// keys are rebuilt; while the repair's mark on it stands, the pull that
/// brings it back is let through (see repaired.rs).
///
/// The cell's clock row is not compared: honest merges change this
/// database's own clock rows (an older echo that wins a col_version-0 tie
/// puts its db_version back, commit_alter backfills with new seqs, a peer
/// makes a sentinel from a column change), so a copy that only changed rows
/// both databases had, at the same db_versions, is not told from an echo.
fn echo_contradicts(
    db: *mut sqlite3,
    tbl_info: &TableInfo,
    unpacked_pks: &Vec<ColumnValue>,
    packed_pks: &[u8],
    insert_db_vrsn: i64,
    insert_cl: i64,
) -> Result<Option<String>, ResultCode> {
    if insert_cl % 2 == 0
        || tbl_info.get_key(db, unpacked_pks)?.is_some()
        || crate::repaired::row_marked(db, tbl_info, packed_pks)?
    {
        return Ok(None);
    }
    Ok(Some(format!(
        "this change comes from this database's own site_id at db_version {}, for a row \
         this database has no record of: another database shares this site_id, a copy of \
         this one or a restored backup. Run crsql_resite() on this database, and on the \
         copy if there is one",
        insert_db_vrsn
    )))
}

/// Whether `insert_site_id` is above the site_id of the row's stored
/// sentinel. A row with no stored sentinel (cl 1, kept only by its columns)
/// has nothing to relabel: false.
fn sentinel_site_id_won(
    db: *mut sqlite3,
    tbl_info: &TableInfo,
    key: sqlite::int64,
    insert_site_id: &[u8],
) -> Result<bool, ResultCode> {
    let stmt_ref = tbl_info.get_col_site_id_stmt(db)?;
    let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
    let won = stmt
        .bind_int64(1, key)
        .and_then(|_| stmt.bind_text(2, crate::c::INSERT_SENTINEL, sqlite::Destructor::STATIC))
        .and_then(|_| stmt.step())
        .and_then(|rc| match rc {
            ResultCode::ROW => Ok(insert_site_id > stmt.column_blob(0)?),
            _ => Ok(false),
        });
    reset_cached_stmt(stmt.stmt)?;
    won
}

fn set_winner_clock(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    tbl_info: &TableInfo,
    key: sqlite::int64,
    insert_col_name: &str,
    insert_col_vrsn: sqlite::int64,
    insert_db_vrsn: sqlite::int64,
    insert_site_id: &[u8],
    insert_seq: sqlite::int64,
    insert_ts: &str,
) -> Result<sqlite::int64, ResultCode> {
    // set the site_id ordinal
    // get the returned ordinal
    // use that in place of insert_site_id in the metadata table(s)

    // on changes read, join to gather the proper site id.
    let ordinal = unsafe {
        if insert_site_id.is_empty() {
            None
        } else {
            Some(get_or_set_site_ordinal(ext_data, insert_site_id)?)
        }
    };

    let set_stmt_ref = tbl_info.get_set_winner_clock_stmt(db)?;
    let set_stmt = set_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    let bind_result = set_stmt
        .bind_int64(1, key)
        .and_then(|_| set_stmt.bind_text(2, insert_col_name, sqlite::Destructor::STATIC))
        .and_then(|_| set_stmt.bind_int64(3, insert_col_vrsn))
        .and_then(|_| set_stmt.bind_int64(4, insert_db_vrsn))
        .and_then(|_| set_stmt.bind_int64(5, insert_seq))
        .and_then(|_| match ordinal {
            Some(ordinal) => set_stmt.bind_int64(6, ordinal),
            None => set_stmt.bind_null(6),
        })
        .and_then(|_| set_stmt.bind_text(7, insert_ts, sqlite::Destructor::STATIC));

    if let Err(rc) = bind_result {
        reset_cached_stmt(set_stmt.stmt)?;
        return Err(rc);
    }

    let rowid = match set_stmt.step() {
        Ok(ResultCode::ROW) => {
            let rowid = set_stmt.column_int64(0);
            reset_cached_stmt(set_stmt.stmt)?;
            rowid
        }
        _ => {
            reset_cached_stmt(set_stmt.stmt)?;
            return Err(ResultCode::ERROR);
        }
    };

    Ok(rowid)
}

/**
 * Runs `f` with the sync bit set so the crr triggers ignore the writes `f` makes.
 * The bit is per-connection and nothing else clears it, so it is cleared again whether
 * or not `f` (or setting the bit) succeeded. `f`'s error wins over a clear error.
 */
unsafe fn with_sync_bit<T>(
    ext_data: *mut crsql_ExtData,
    f: impl FnOnce() -> Result<T, ResultCode>,
) -> Result<T, ResultCode> {
    let set_rc = (*ext_data)
        .pSetSyncBitStmt
        .step()
        .and_then(|_| (*ext_data).pSetSyncBitStmt.reset());
    let rc = set_rc.and_then(|_| f());
    let clear_rc = (*ext_data).pClearSyncBitStmt.step();
    let clear_reset_rc = (*ext_data).pClearSyncBitStmt.reset();
    let ret = rc?;
    clear_rc?;
    clear_reset_rc?;
    Ok(ret)
}

/// Steps a merge statement and resets it, returning the step's error if there was one.
fn step_and_reset(stmt: &sqlite::ManagedStmt) -> Result<ResultCode, ResultCode> {
    let rc = stmt.step();
    let reset_rc = reset_cached_stmt(stmt.stmt);
    let rc = rc?;
    reset_rc?;
    Ok(rc)
}

fn merge_sentinel_only_insert(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    tbl_info: &TableInfo,
    unpacked_pks: &Vec<ColumnValue>,
    key: sqlite::int64,
    remote_col_vrsn: sqlite::int64,
    remote_db_vsn: sqlite::int64,
    remote_site_id: &[u8],
    remote_seq: sqlite::int64,
    remote_ts: &str,
) -> Result<sqlite::int64, ResultCode> {
    let merge_stmt_ref = tbl_info.get_merge_pk_only_insert_stmt(db)?;
    let merge_stmt = merge_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    let rc = bind_package_to_stmt(merge_stmt.stmt, unpacked_pks, 0);
    if let Err(rc) = rc {
        reset_cached_stmt(merge_stmt.stmt)?;
        return Err(rc);
    }
    unsafe { with_sync_bit(ext_data, || step_and_reset(merge_stmt))? };

    zero_clocks_on_resurrect(db, tbl_info, key)?;
    set_winner_clock(
        db,
        ext_data,
        tbl_info,
        key,
        crate::c::INSERT_SENTINEL,
        remote_col_vrsn,
        remote_db_vsn,
        remote_site_id,
        remote_seq,
        remote_ts,
    )
}

fn zero_clocks_on_resurrect(
    db: *mut sqlite3,
    tbl_info: &TableInfo,
    key: sqlite::int64,
) -> Result<ResultCode, ResultCode> {
    let zero_stmt_ref = tbl_info.get_zero_clocks_on_resurrect_stmt(db)?;
    let zero_stmt = zero_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    let ret = zero_stmt.bind_int64(1, key).and_then(|_| zero_stmt.step());
    reset_cached_stmt(zero_stmt.stmt)?;
    return ret;
}

unsafe fn merge_delete(
    db: *mut sqlite3,
    ext_data: *mut crsql_ExtData,
    tbl_info: &TableInfo,
    unpacked_pks: &Vec<ColumnValue>,
    key: sqlite::int64,
    remote_col_vrsn: sqlite::int64,
    remote_db_vrsn: sqlite::int64,
    remote_site_id: &[u8],
    remote_seq: sqlite::int64,
    remote_ts: &str,
) -> Result<sqlite::int64, ResultCode> {
    let delete_stmt_ref = tbl_info.get_merge_delete_stmt(db)?;
    let delete_stmt = delete_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    if let Err(rc) = bind_package_to_stmt(delete_stmt.stmt, unpacked_pks, 0) {
        reset_cached_stmt(delete_stmt.stmt)?;
        return Err(rc);
    }
    with_sync_bit(ext_data, || step_and_reset(delete_stmt))?;

    let ret = set_winner_clock(
        db,
        ext_data,
        tbl_info,
        key,
        crate::c::DELETE_SENTINEL,
        remote_col_vrsn,
        remote_db_vrsn,
        remote_site_id,
        remote_seq,
        remote_ts,
    )?;

    // Drop clocks _after_ setting the winner clock so we don't lose track of the max db_version!!
    // This must never come before `set_winner_clock`
    let drop_clocks_stmt_ref = tbl_info.get_merge_delete_drop_clocks_stmt(db)?;
    let drop_clocks_stmt = drop_clocks_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

    let rc = drop_clocks_stmt
        .bind_int64(1, key)
        .and_then(|_| drop_clocks_stmt.step());
    reset_cached_stmt(drop_clocks_stmt.stmt)?;
    rc?;

    return Ok(ret);
}

#[no_mangle]
pub unsafe extern "C" fn crsql_merge_insert(
    vtab: *mut sqlite::vtab,
    argc: c_int,
    argv: *mut *mut sqlite::value,
    rowid: *mut sqlite::int64,
    errmsg: *mut *mut c_char,
) -> c_int {
    match merge_insert(vtab, argc, argv, rowid, errmsg) {
        Err(rc) | Ok(rc) => rc as c_int,
    }
}

fn get_local_cl(
    db: *mut sqlite::sqlite3,
    tbl_info: &mut TableInfo,
    key: sqlite::int64,
) -> Result<sqlite::int64, ResultCode> {
    if let Some(cl) = tbl_info.get_cl(key) {
        return Ok(*cl);
    }

    let cl = {
        let local_cl_stmt_ref = tbl_info.get_local_cl_stmt(db)?;
        let local_cl_stmt = local_cl_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

        let rc = local_cl_stmt
            .bind_int64(1, key)
            .and_then(|_| local_cl_stmt.bind_int64(2, key));
        if let Err(rc) = rc {
            reset_cached_stmt(local_cl_stmt.stmt)?;
            return Err(rc);
        }

        let step_result = local_cl_stmt.step();
        match step_result {
            Ok(ResultCode::ROW) => {
                let ret = local_cl_stmt.column_int64(0);
                reset_cached_stmt(local_cl_stmt.stmt)?;
                ret
            }
            Ok(ResultCode::DONE) => {
                reset_cached_stmt(local_cl_stmt.stmt)?;
                0
            }
            Ok(rc) | Err(rc) => {
                reset_cached_stmt(local_cl_stmt.stmt)?;
                return Err(rc);
            }
        }
    };

    tbl_info.set_cl(key, cl);
    Ok(cl)
}

unsafe fn merge_insert(
    vtab: *mut sqlite::vtab,
    argc: c_int,
    argv: *mut *mut sqlite::value,
    rowid: *mut sqlite::int64,
    errmsg: *mut *mut c_char,
) -> Result<ResultCode, ResultCode> {
    let tab = vtab.cast::<crsql_Changes_vtab>();
    let db = (*tab).db;

    if let Err(msg) = crate::ext_data::refresh_connection_state_if_needed(db, (*tab).pExtData) {
        let err = CString::new(format!("failed to refresh connection state: {}", msg))?;
        *errmsg = err.into_raw();
        return Err(ResultCode::ERROR);
    }

    let rc = crsql_ensure_table_infos_are_up_to_date(db, (*tab).pExtData, errmsg);
    if rc != ResultCode::OK as i32 {
        let err = CString::new("Failed to update CRR table information")?;
        *errmsg = err.into_raw();
        return Err(ResultCode::ERROR);
    }

    let args = sqlite::args!(argc, argv);
    let insert_tbl = args[2 + CrsqlChangesColumn::Tbl as usize];
    if insert_tbl.bytes() > crate::consts::MAX_TBL_NAME_LEN {
        let err = CString::new("crsql - table name exceeded max length")?;
        *errmsg = err.into_raw();
        return Err(ResultCode::ERROR);
    }

    let insert_tbl = insert_tbl.text();
    let insert_pks = args[2 + CrsqlChangesColumn::Pk as usize];
    let insert_col = args[2 + CrsqlChangesColumn::Cid as usize];
    if insert_col.bytes() > crate::consts::MAX_TBL_NAME_LEN {
        let err = CString::new("crsql - column name exceeded max length")?;
        *errmsg = err.into_raw();
        return Err(ResultCode::ERROR);
    }

    let insert_col = insert_col.text();
    let insert_val = args[2 + CrsqlChangesColumn::Cval as usize];
    let (insert_col_vrsn, insert_db_vrsn, insert_cl, insert_seq) = match merged_versions(args) {
        Ok(v) => v,
        Err(m) => return refuse(errmsg, m),
    };
    // A delete (even cl) names no column: crsql_changes sends it as the
    // sentinel, whatever cid another sender puts on it. A sentinel's
    // col_version is the row's cl in everything crsql_changes sends, and the
    // merge stores it as the sentinel's clock value. Take the cl, so a
    // mismatched change can't plant cl 0 ("no row") or flip a row between
    // alive and deleted.
    let insert_col = if insert_cl % 2 == 0 {
        crate::c::DELETE_SENTINEL
    } else {
        insert_col
    };
    let insert_col_vrsn = if insert_col == crate::c::INSERT_SENTINEL {
        insert_cl
    } else {
        insert_col_vrsn
    };
    let insert_ts = args[2 + CrsqlChangesColumn::Ts as usize].text();

    // Every merged change must say where it came from: its db_version is recorded for
    // that site, and a change with no site would be attributed to us at a db_version
    // our own clock never reached.
    let insert_site_id = match merged_site_id(&args[2 + CrsqlChangesColumn::SiteId as usize]) {
        Ok(s) => s,
        Err(m) => return refuse(errmsg, m),
    };

    // Peers send this database's own changes back at db_versions it has
    // reached. One past them was written by another database under this
    // site_id: a copy of this one, or this one is the copy.
    let own_site_id = core::slice::from_raw_parts(
        (*(*tab).pExtData).siteId,
        crate::consts::SITE_ID_LEN as usize,
    );
    let from_own_site = insert_site_id == own_site_id;
    if from_own_site && insert_db_vrsn > (*(*tab).pExtData).dbVersion {
        return refuse(
            errmsg,
            copy_message(format!(
                "this change comes from this database's own site_id at db_version {}, past \
                 this database's {}",
                insert_db_vrsn,
                (*(*tab).pExtData).dbVersion
            )),
        );
    }

    let mut tbl_infos = mem::ManuallyDrop::new(Box::from_raw(
        (*(*tab).pExtData).tableInfos as *mut Vec<TableInfo>,
    ));

    // TODO: will this work given `insert_tbl` is null termed?
    let tbl_info_index = crate::tableinfo::find_table_info_index(&tbl_infos, insert_tbl);

    if tbl_info_index.is_none() {
        let err = CString::new(format!(
            "crsql - could not find the schema information for table {}",
            insert_tbl
        ))?;
        *errmsg = err.into_raw();
        return Err(ResultCode::ERROR);
    }
    // TODO: technically safe since we checked `is_none` but this should be more idiomatic
    let tbl_info_index = tbl_info_index.unwrap();

    let tbl_info = &mut tbl_infos[tbl_info_index];

    let unpacked_pks = match unpack_columns(insert_pks.blob()) {
        Ok(pks) if pks.len() == tbl_info.pks.len() => pks,
        _ => {
            let err = CString::new(format!(
                "crsql - malformed primary key for table {}",
                insert_tbl
            ))?;
            *errmsg = err.into_raw();
            return Err(ResultCode::ERROR);
        }
    };

    // A change that sets a column must name one the table has, exactly as
    // crsql_changes emits it (a peer on a newer schema sends columns this
    // replica lacks). Deletes (even cl) and sentinels name no column. A change
    // older than the row (lower cl) loses before its column matters, so it is
    // let through to be ignored below, as before: a resync may re-send changes
    // for a column this replica has since dropped. Otherwise it is refused
    // before get_or_create_key, which would write a key for a new row.
    let sets_a_column = insert_cl % 2 == 1 && insert_col != crate::c::INSERT_SENTINEL;
    if sets_a_column && !tbl_info.non_pks.iter().any(|c| c.name == insert_col) {
        let older_than_the_row = match tbl_info.get_key(db, &unpacked_pks)? {
            Some(key) => insert_cl < get_local_cl(db, tbl_info, key)?,
            None => false,
        };
        if !older_than_the_row {
            return refuse(
                errmsg,
                format!("table {} has no column {}", insert_tbl, insert_col),
            );
        }
    }

    // An own change at a db_version this database has reached is an echo,
    // unless it is for a live row this database never had (see echo_contradicts).
    if from_own_site {
        if let Some(why) =
            echo_contradicts(db, tbl_info, &unpacked_pks, insert_pks.blob(), insert_db_vrsn, insert_cl)?
        {
            return refuse(errmsg, why);
        }
    }

    // Get or create key as the first thing we do.
    // We'll need the key for all later operations.
    let key = tbl_info.get_or_create_key(db, &unpacked_pks)?;

    let local_cl = get_local_cl(db, tbl_info, key)?;

    // We can ignore all updates from older causal lengths.
    // They won't win at anything.
    let res = (|| {
        if insert_cl < local_cl {
            return Ok(ResultCode::OK);
        }

        let is_delete = insert_cl % 2 == 0;
        // Resurrect or update to latest cl.
        // The current node might have missed the delete preceeding this causal length
        // in out-of-order delivery setups but we still call it a resurrect as special
        // handling needs to happen in the "alive -> missed_delete -> alive" case.
        let needs_resurrect = insert_cl > local_cl && insert_cl % 2 == 1;
        let row_exists_locally = local_cl != 0;
        let is_sentinel_only = crate::c::INSERT_SENTINEL == insert_col;

        if is_delete {
            // We got a delete event but we've already processed a delete at that version.
            // Just bail.
            if insert_cl == local_cl {
                if unsafe { (*(*tab).pExtData).mergeEqualValues == 1 }
                    && did_site_id_win(
                        db,
                        insert_tbl,
                        &tbl_info,
                        key,
                        insert_col,
                        insert_site_id,
                        errmsg,
                    )?
                {
                    // here we set the same winner for the clock if incoming site_id won
                    set_winner_clock(
                        db,
                        (*tab).pExtData,
                        &tbl_info,
                        key,
                        insert_col,
                        insert_col_vrsn,
                        insert_db_vrsn,
                        insert_site_id,
                        insert_seq,
                        insert_ts,
                    )?;
                }
                return Ok(ResultCode::OK);
            }
            // else, it is a delete and the cl is > than ours. Drop the row.
            let merge_result = merge_delete(
                db,
                (*tab).pExtData,
                &tbl_info,
                &unpacked_pks,
                key,
                insert_col_vrsn,
                insert_db_vrsn,
                insert_site_id,
                insert_seq,
                insert_ts,
            );
            match merge_result {
                Err(rc) => {
                    return Err(rc);
                }
                Ok(inner_rowid) => {
                    (*(*tab).pExtData).rowsImpacted += 1;
                    *rowid = slab_rowid(tbl_info_index as i32, inner_rowid);
                    return Ok(ResultCode::OK);
                }
            }
        }

        /*
        || crsql_columnExists(
                // TODO: only safe because we _know_ this is actually a cstr
                insert_col.as_ptr() as *const c_char,
                (*tbl_info).nonPks,
                (*tbl_info).nonPksLen,
            ) == 0
         */
        if is_sentinel_only {
            // If it is a sentinel but the local_cl already matches, the row is
            // already in the state it describes.
            if insert_cl == local_cl {
                // A tie: the same insert or delete made on two replicas. With
                // merge-equal-values the higher site_id's clock wins, as it
                // does for a column, so every replica labels the row the same
                // way and a pull of either site through a relay carries it.
                if unsafe { (*(*tab).pExtData).mergeEqualValues == 1 }
                    && sentinel_site_id_won(db, &tbl_info, key, insert_site_id)?
                {
                    set_winner_clock(
                        db,
                        (*tab).pExtData,
                        &tbl_info,
                        key,
                        insert_col,
                        insert_col_vrsn,
                        insert_db_vrsn,
                        insert_site_id,
                        insert_seq,
                        insert_ts,
                    )?;
                }
                return Ok(ResultCode::OK);
            }
            let inner_rowid = merge_sentinel_only_insert(
                db,
                (*tab).pExtData,
                &tbl_info,
                &unpacked_pks,
                key,
                insert_col_vrsn,
                insert_db_vrsn,
                insert_site_id,
                insert_seq,
                insert_ts,
            )?;
            // a success & rowid of -1 means the merge was a no-op
            if inner_rowid != -1 {
                (*(*tab).pExtData).rowsImpacted += 1;
                *rowid = slab_rowid(tbl_info_index as i32, inner_rowid);
            }
            return Ok(ResultCode::OK);
        }

        // we got a causal length which would resurrect the row.
        // In an in-order delivery situation then `sentinel_only` would have already resurrected the row
        // In out-of-order delivery, we need to resurrect the row as soon as we get a value
        // which should resurrect the row. I.e., don't wait on the sentinel value to resurrect the row!
        // If the row does not exist locally and the insert_cl is > 1 then we need to create a sentinel to record the insert cl.
        // Not doing so will cause us to assume a cl of 1.
        if needs_resurrect && (row_exists_locally || (!row_exists_locally && insert_cl > 1)) {
            // this should work -- same as `merge_sentinel_only_insert` except we're not done once we do it
            // and the version to set to is the cl not col_vrsn of current insert
            let inner_rowid = merge_sentinel_only_insert(
                db,
                (*tab).pExtData,
                &tbl_info,
                &unpacked_pks,
                key,
                insert_cl,
                insert_db_vrsn,
                insert_site_id,
                insert_seq,
                insert_ts,
            )?;
            // a success & rowid of -1 means the merge was a no-op
            if inner_rowid != -1 {
                (*(*tab).pExtData).rowsImpacted += 1;
                *rowid = slab_rowid(tbl_info_index as i32, inner_rowid);
            }
        }

        // we can short-circuit via needs_resurrect
        // given the greater cl automatically means a win.
        // or if we realize that the row does not exist locally at all.
        let does_cid_win = needs_resurrect
            || !row_exists_locally
            || did_cid_win(
                db,
                (*tab).pExtData,
                insert_tbl,
                &tbl_info,
                &unpacked_pks,
                key,
                insert_val,
                insert_site_id,
                insert_col,
                insert_col_vrsn,
                errmsg,
            )?;

        if !does_cid_win {
            // doesCidWin == 0? compared against our clocks, nothing wins. OK and
            // Done.
            return Ok(ResultCode::OK);
        }

        // TODO: this is all almost identical between all three merge cases!
        let merge_stmt_ref = tbl_info.get_merge_insert_stmt(db, insert_col)?;
        let merge_stmt = merge_stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;

        let bind_result = bind_package_to_stmt(merge_stmt.stmt, &unpacked_pks, 0)
            .and_then(|_| merge_stmt.bind_value(unpacked_pks.len() as i32 + 1, insert_val))
            .and_then(|_| merge_stmt.bind_value(unpacked_pks.len() as i32 + 2, insert_val));
        if let Err(rc) = bind_result {
            reset_cached_stmt(merge_stmt.stmt)?;
            return Err(rc);
        }

        with_sync_bit((*tab).pExtData, || step_and_reset(merge_stmt))?;

        let merge_result = set_winner_clock(
            db,
            (*tab).pExtData,
            &tbl_info,
            key,
            insert_col,
            insert_col_vrsn,
            insert_db_vrsn,
            insert_site_id,
            insert_seq,
            insert_ts,
        );
        match merge_result {
            Err(rc) => {
                return Err(rc);
            }
            Ok(inner_rowid) => {
                (*(*tab).pExtData).rowsImpacted += 1;
                *rowid = slab_rowid(tbl_info_index as i32, inner_rowid);
                return Ok(ResultCode::OK);
            }
        }
    })();

    if res.is_err() {
        return res;
    }

    // Update the received db_version whether the change won or not.
    if let Err(rc) = insert_db_version((*tab).pExtData, insert_site_id, insert_db_vrsn) {
        let err = CString::new(format!(
            "Unable to insert db version {} for site id {:?}: {:?}",
            insert_db_vrsn, insert_site_id, rc
        ))?;
        *errmsg = err.into_raw();
        return Err(rc);
    }

    // a bigger cl always wins, whoever sent it
    if insert_cl > local_cl {
        tbl_info.set_cl(key, insert_cl);
    }

    res
}
