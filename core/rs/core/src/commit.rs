use alloc::{boxed::Box, collections::BTreeMap, vec::Vec};
use core::{
    ffi::{c_int, c_void},
    mem,
};

use sqlite_nostd::ResultCode;

use crate::c::crsql_ExtData;
use crate::tableinfo::TableInfo;

#[no_mangle]
pub unsafe extern "C" fn crsql_commit_hook(user_data: *mut c_void) -> c_int {
    let ext_data = user_data as *mut crsql_ExtData;

    if (*ext_data).pendingDbVersion > -1 {
        (*ext_data).dbVersion = (*ext_data).pendingDbVersion;
    }

    commit_or_rollback_reset(ext_data);

    ResultCode::OK as c_int
}

// SQLite's rollback-hook callback is `void(*)(void*)` (see sqlite3.h and the C decl in
// crsqlite.c). Returning a value gave this function the wasm type `(i32)->i32`, which
// mismatches the `(i32)->void` `call_indirect` in sqlite3RollbackAll and traps under the
// staticlib WASM build. Return void to match.
#[no_mangle]
pub unsafe extern "C" fn crsql_rollback_hook(user_data: *mut c_void) {
    let ext_data = user_data as *mut crsql_ExtData;
    // A rolled back schema change takes `PRAGMA schema_version` back to an earlier value that a
    // later schema change in a new transaction can reach again. Forget the version the table
    // infos were loaded at so they are re-pulled rather than matched against a reused number.
    (*ext_data).pragmaSchemaVersionForTableInfos = -1;
    commit_or_rollback_reset(ext_data);
    // The rollback may have undone writes whose effect is cached in ExtData
    // (e.g. crsql_config_set). Forget the cached data version so the next
    // refresh_connection_state_if_needed reloads it all from the database.
    (*ext_data).pragmaDataVersion = -1;
}

pub unsafe fn commit_or_rollback_reset(ext_data: *mut crsql_ExtData) {
    (*ext_data).pendingDbVersion = -1;
    // The commit hook runs after the guard's xSync, so the pending version
    // has been persisted by now; never let the flag outlive its transaction.
    (*ext_data).versionGuardEnlisted = 0;
    (*ext_data).seq = 0;
    (*ext_data).timestamp = 0;
    (*ext_data).updatedTableInfosThisTx = 0;

    clear_merge_caches(ext_data);
}

/// Drops what merges cache for the rest of a transaction: each table's causal
/// lengths, the db_version last recorded per site, and the site ordinals.
/// Called at commit and rollback, on ROLLBACK TO, and after
/// crsql_repair_versions rewrites the values they cache.
pub unsafe fn clear_merge_caches(ext_data: *mut crsql_ExtData) {
    let mut ordinals: mem::ManuallyDrop<Box<BTreeMap<Vec<u8>, i64>>> = mem::ManuallyDrop::new(
        Box::from_raw((*ext_data).ordinalMap as *mut BTreeMap<Vec<u8>, i64>),
    );

    let mut table_infos =
        mem::ManuallyDrop::new(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>));

    let mut last_db_versions: mem::ManuallyDrop<Box<BTreeMap<Vec<u8>, i64>>> =
        mem::ManuallyDrop::new(Box::from_raw(
            (*ext_data).lastDbVersions as *mut BTreeMap<Vec<u8>, i64>,
        ));

    last_db_versions.clear();
    ordinals.clear();
    for tbl_info in table_infos.iter_mut() {
        tbl_info.clear_cl_cache();
    }
}
