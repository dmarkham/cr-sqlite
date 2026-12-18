use crate::alloc::string::ToString;
use crate::c::crsql_ExtData;
use crate::c::crsql_enlist_table_infos_guard;
use crate::c::crsql_fetchPragmaSchemaVersion;
use crate::c::TABLE_INFO_SCHEMA_VERSION;
use crate::pack_columns::bind_package_to_stmt;
use crate::pack_columns::ColumnValue;
use crate::stmt_cache::reset_cached_stmt;
use crate::util::Countable;
use alloc::boxed::Box;
use alloc::collections::BTreeMap;
use alloc::format;
use alloc::string::String;
use alloc::vec;
use alloc::vec::Vec;
use core::cell::Ref;
use core::cell::RefCell;
use core::ffi::c_char;
use core::ffi::c_int;
use core::ffi::c_void;
use core::mem::forget;
use num_traits::ToPrimitive;
use sqlite::sqlite3;
use sqlite::value;
use sqlite_nostd as sqlite;
use sqlite_nostd::Connection;
use sqlite_nostd::ManagedStmt;
use sqlite_nostd::ResultCode;
use sqlite_nostd::Stmt;
use sqlite_nostd::StrRef;

// TODO: make this configurable with a crsql_config_set.
const MAX_CL_CACHE_SIZE: usize = 1500;
pub struct TableInfo {
    pub tbl_name: String,
    pub pks: Vec<ColumnInfo>,
    pub non_pks: Vec<ColumnInfo>,

    // Lookaside --
    // insert returning?
    // select?
    // insert or ignore returning followed by select?
    // or selecet first?
    select_key_stmt: RefCell<Option<ManagedStmt>>,
    insert_key_stmt: RefCell<Option<ManagedStmt>>,
    insert_or_ignore_returning_key_stmt: RefCell<Option<ManagedStmt>>,

    // For merges --
    set_winner_clock_stmt: RefCell<Option<ManagedStmt>>,
    local_cl_stmt: RefCell<Option<ManagedStmt>>,
    col_version_stmt: RefCell<Option<ManagedStmt>>,
    col_site_id_stmt: RefCell<Option<ManagedStmt>>,
    repaired_stmt: RefCell<Option<ManagedStmt>>,
    merge_pk_only_insert_stmt: RefCell<Option<ManagedStmt>>,
    merge_delete_stmt: RefCell<Option<ManagedStmt>>,
    merge_delete_drop_clocks_stmt: RefCell<Option<ManagedStmt>>,
    // We zero clocks, rather than going to 1, because
    // the current values should be totally ignored at all sites.
    // This is because the current values would not exist had the current node
    // processed the intervening delete.
    // This also means that col_version is not always >= 1. A resurrected column,
    // which missed a delete event, will have a 0 version.
    zero_clocks_on_resurrect_stmt: RefCell<Option<ManagedStmt>>,

    // For local writes --
    combo_insert_clock_stmt: RefCell<Option<ManagedStmt>>,
    select_clock_stmt: RefCell<Option<ManagedStmt>>,
    insert_clock_stmt: RefCell<Option<ManagedStmt>>,
    update_clock_stmt: RefCell<Option<ManagedStmt>>,
    mark_locally_deleted_stmt: RefCell<Option<ManagedStmt>>,
    move_non_pk_col_stmt: RefCell<Option<ManagedStmt>>,
    mark_locally_created_stmt: RefCell<Option<ManagedStmt>>,
    maybe_mark_locally_reinserted_stmt: RefCell<Option<ManagedStmt>>,
    cl_cache: BTreeMap<i64, i64>,
}

impl TableInfo {
    pub fn get_cl(&self, key: i64) -> Option<&i64> {
        self.cl_cache.get(&key)
    }

    pub fn set_cl(&mut self, key: i64, cl: i64) {
        // clear the cache if we are over limit
        if self.cl_cache.len() >= MAX_CL_CACHE_SIZE {
            self.cl_cache.clear();
        }
        self.cl_cache.insert(key, cl);
    }

    /**
     * Drops the cached causal length of `key`.
     *
     * Local writes call this instead of caching the cl they computed: SQLite
     * has no savepoint hook, so a cl cached by a local write could outlive a
     * ROLLBACK TO or statement rollback that undid it. Merges cache cl
     * themselves and clear the cache from the changes vtab's xRollbackTo.
     */
    pub fn invalidate_cl(&mut self, key: i64) {
        self.cl_cache.remove(&key);
    }

    pub fn clear_cl_cache(&mut self) {
        if !self.cl_cache.is_empty() {
            self.cl_cache.clear();
        }
    }

    fn find_non_pk_col(&self, col_name: &str) -> Result<&ColumnInfo, ResultCode> {
        for col in &self.non_pks {
            if col.name == col_name {
                return Ok(col);
            }
        }
        Err(ResultCode::ERROR)
    }

    pub fn get_or_create_key(
        &self,
        db: *mut sqlite3,
        pks: &Vec<ColumnValue>,
    ) -> Result<sqlite::int64, ResultCode> {
        match self.get_key(db, pks)? {
            Some(key) => Ok(key),
            None => self.create_key(db, pks),
        }
    }

    /// The key of an existing row's pks, without creating one.
    pub fn get_key(
        &self,
        db: *mut sqlite3,
        pks: &Vec<ColumnValue>,
    ) -> Result<Option<sqlite::int64>, ResultCode> {
        let stmt_ref = self.get_select_key_stmt(db)?;
        let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
        bind_package_to_stmt(stmt.stmt, pks, 0)?;
        let ret = match stmt.step() {
            Ok(ResultCode::DONE) => Ok(None),
            Ok(ResultCode::ROW) => Ok(Some(stmt.column_int64(0))),
            Ok(rc) | Err(rc) => Err(rc),
        };
        reset_cached_stmt(stmt.stmt)?;
        ret
    }

    pub fn get_or_create_key_via_raw_values(
        &self,
        db: *mut sqlite3,
        pks: &[*mut value],
    ) -> Result<sqlite::int64, ResultCode> {
        let stmt_ref = self.get_select_key_stmt(db)?;
        let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
        for (i, pk) in pks.iter().enumerate() {
            if let Err(rc) = stmt.bind_value(i as i32 + 1, *pk) {
                stmt.clear_bindings()?;
                return Err(rc);
            }
        }
        match stmt.step() {
            Ok(ResultCode::DONE) => {
                // create it
                reset_cached_stmt(stmt.stmt)?;
                let ret = self.create_key_via_raw_values(db, pks)?;
                return Ok(ret);
            }
            Ok(ResultCode::ROW) => {
                // return it
                let ret = stmt.column_int64(0);
                reset_cached_stmt(stmt.stmt)?;
                return Ok(ret);
            }
            Ok(rc) | Err(rc) => {
                reset_cached_stmt(stmt.stmt)?;
                return Err(rc);
            }
        }
    }

    pub fn get_or_create_key_for_insert(
        &self,
        db: *mut sqlite3,
        pks: &[*mut value],
    ) -> Result<(bool, sqlite::int64), ResultCode> {
        let stmt_ref = self.get_insert_or_ignore_returning_key_stmt(db)?;
        let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
        for (i, pk) in pks.iter().enumerate() {
            if let Err(rc) = stmt.bind_value(i as i32 + 1, *pk) {
                stmt.clear_bindings()?;
                return Err(rc);
            }
        }
        match stmt.step() {
            Ok(ResultCode::DONE) => {
                // already exists, get it
                reset_cached_stmt(stmt.stmt)?;
                let stmt_ref = self.get_select_key_stmt(db)?;
                let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
                for (i, pk) in pks.iter().enumerate() {
                    stmt.bind_value(i as i32 + 1, *pk)?;
                }
                let ret = stmt.step()?;
                match ret {
                    ResultCode::ROW => {
                        let ret = stmt.column_int64(0);
                        reset_cached_stmt(stmt.stmt)?;
                        Ok((true, ret))
                    }
                    _ => {
                        reset_cached_stmt(stmt.stmt)?;
                        Err(ret)
                    }
                }
            }
            Ok(ResultCode::ROW) => {
                // return it
                let ret = stmt.column_int64(0);
                reset_cached_stmt(stmt.stmt)?;
                Ok((false, ret))
            }
            Ok(rc) | Err(rc) => {
                reset_cached_stmt(stmt.stmt)?;
                Err(rc)
            }
        }
    }

    fn create_key(
        &self,
        db: *mut sqlite3,
        pks: &Vec<ColumnValue>,
    ) -> Result<sqlite::int64, ResultCode> {
        let stmt_ref = self.get_insert_key_stmt(db)?;
        let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
        bind_package_to_stmt(stmt.stmt, pks, 0)?;
        match stmt.step() {
            Ok(ResultCode::ROW) => {
                // return it
                let ret = stmt.column_int64(0);
                reset_cached_stmt(stmt.stmt)?;
                return Ok(ret);
            }
            Ok(rc) | Err(rc) => {
                reset_cached_stmt(stmt.stmt)?;
                return Err(rc);
            }
        }
    }

    fn create_key_via_raw_values(
        &self,
        db: *mut sqlite3,
        pks: &[*mut value],
    ) -> Result<sqlite::int64, ResultCode> {
        let stmt_ref = self.get_insert_key_stmt(db)?;
        let stmt = stmt_ref.as_ref().ok_or(ResultCode::ERROR)?;
        for (i, pk) in pks.iter().enumerate() {
            if let Err(rc) = stmt.bind_value(i as i32 + 1, *pk) {
                stmt.clear_bindings()?;
                return Err(rc);
            }
        }
        match stmt.step() {
            Ok(ResultCode::ROW) => {
                // return it
                let ret = stmt.column_int64(0);
                reset_cached_stmt(stmt.stmt)?;
                return Ok(ret);
            }
            Ok(rc) | Err(rc) => {
                reset_cached_stmt(stmt.stmt)?;
                return Err(rc);
            }
        }
    }

    // TODO: macro-ify all these
    pub fn get_select_key_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.select_key_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "SELECT __crsql_key FROM \"{table_name}__crsql_pks\" WHERE {pk_where_list}",
                table_name = crate::util::escape_ident(&self.tbl_name),
                pk_where_list = crate::util::where_list(&self.pks, None)?,
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.select_key_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.select_key_stmt.try_borrow()?)
    }

    pub fn get_insert_key_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.insert_key_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "INSERT INTO \"{table_name}__crsql_pks\" ({pk_list}) VALUES ({pk_bindings}) RETURNING __crsql_key",
                table_name = crate::util::escape_ident(&self.tbl_name),
                pk_list = crate::util::as_identifier_list(&self.pks, None)?,
                pk_bindings = crate::util::binding_list(self.pks.len()),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.insert_key_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.insert_key_stmt.try_borrow()?)
    }

    pub fn get_insert_or_ignore_returning_key_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self
            .insert_or_ignore_returning_key_stmt
            .try_borrow()?
            .is_none()
        {
            let sql = format!(
                "INSERT OR IGNORE INTO \"{table_name}__crsql_pks\" ({pk_list}) VALUES ({pk_bindings}) RETURNING __crsql_key",
                table_name = crate::util::escape_ident(&self.tbl_name),
                pk_list = crate::util::as_identifier_list(&self.pks, None)?,
                pk_bindings = crate::util::binding_list(self.pks.len()),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.insert_or_ignore_returning_key_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.insert_or_ignore_returning_key_stmt.try_borrow()?)
    }

    pub fn get_set_winner_clock_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.set_winner_clock_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "INSERT OR REPLACE INTO \"{table_name}__crsql_clock\"
              (key, col_name, col_version, db_version, seq, site_id, ts)
              VALUES (
                ?,
                ?,
                ?,
                ?,
                ?,
                ?,
                ?
              ) RETURNING key",
                table_name = crate::util::escape_ident(&self.tbl_name),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.set_winner_clock_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.set_winner_clock_stmt.try_borrow()?)
    }

    pub fn get_local_cl_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.local_cl_stmt.try_borrow()?.is_none() {
            // prepare it
            let sql = format!(
              "SELECT COALESCE(
                (SELECT col_version FROM \"{table_name}__crsql_clock\" WHERE key = ? AND col_name = '{delete_sentinel}'),
                (SELECT 1 FROM \"{table_name}__crsql_clock\" WHERE key = ?)
              )",
              table_name = crate::util::escape_ident(&self.tbl_name),
              delete_sentinel = crate::c::DELETE_SENTINEL,
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.local_cl_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.local_cl_stmt.try_borrow()?)
    }

    pub fn get_col_version_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.col_version_stmt.try_borrow()?.is_none() {
            let sql = format!(
              "SELECT col_version FROM \"{table_name}__crsql_clock\" WHERE key = ? AND col_name = ?",
              table_name = crate::util::escape_ident(&self.tbl_name),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.col_version_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.col_version_stmt.try_borrow()?)
    }

    pub fn get_col_site_id_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.col_site_id_stmt.try_borrow()?.is_none() {
            let sql = format!(
              "SELECT site_id FROM crsql_site_id WHERE ordinal = (SELECT site_id FROM \"{table_name}__crsql_clock\" WHERE key = ? AND col_name = ?)",
              table_name = crate::util::escape_ident(&self.tbl_name),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.col_site_id_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.col_site_id_stmt.try_borrow()?)
    }

    /// The columns (or the delete sentinel, for the whole row) of a key that
    /// crsql_repair_versions() marked; see repaired.rs.
    pub fn get_repaired_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.repaired_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "SELECT col_name FROM crsql_repaired WHERE tbl = '{tbl}' AND pks = ?",
                tbl = self.tbl_name.replace('\'', "''"),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.repaired_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.repaired_stmt.try_borrow()?)
    }

    pub fn get_merge_pk_only_insert_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.merge_pk_only_insert_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "INSERT OR IGNORE INTO \"{table_name}\" ({pk_idents}) VALUES ({pk_bindings})",
                table_name = crate::util::escape_ident(&self.tbl_name),
                pk_idents = crate::util::as_identifier_list(&self.pks, None)?,
                pk_bindings = crate::util::binding_list(self.pks.len()),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.merge_pk_only_insert_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.merge_pk_only_insert_stmt.try_borrow()?)
    }

    pub fn get_merge_delete_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.merge_delete_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "DELETE FROM \"{table_name}\" WHERE {pk_where_list}",
                table_name = crate::util::escape_ident(&self.tbl_name),
                pk_where_list = crate::util::where_list(&self.pks, None)?,
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.merge_delete_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.merge_delete_stmt.try_borrow()?)
    }

    pub fn get_merge_delete_drop_clocks_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.merge_delete_drop_clocks_stmt.try_borrow()?.is_none() {
            let sql = format!(
              "DELETE FROM \"{table_name}__crsql_clock\" WHERE key = ? AND col_name IS NOT '{sentinel}'",
              table_name = crate::util::escape_ident(&self.tbl_name),
              sentinel = crate::c::DELETE_SENTINEL
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.merge_delete_drop_clocks_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.merge_delete_drop_clocks_stmt.try_borrow()?)
    }

    pub fn get_zero_clocks_on_resurrect_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.zero_clocks_on_resurrect_stmt.try_borrow()?.is_none() {
            let sql = format!(
              "UPDATE \"{table_name}__crsql_clock\" SET col_version = 0 WHERE key = ? AND col_name IS NOT '{sentinel}'",
              table_name = crate::util::escape_ident(&self.tbl_name),
              sentinel = crate::c::INSERT_SENTINEL
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.zero_clocks_on_resurrect_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.zero_clocks_on_resurrect_stmt.try_borrow()?)
    }

    pub fn get_mark_locally_deleted_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.mark_locally_deleted_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "INSERT INTO \"{table_name}__crsql_clock\" (
            key,
            col_name,
            col_version,
            db_version,
            seq,
            site_id,
            ts
          ) SELECT
            ?,
            '{sentinel}',
            2,
            ?,
            ?,
            0,
            ? WHERE true
          ON CONFLICT DO UPDATE SET
            col_version = 1 + col_version,
            db_version = excluded.db_version,
            seq = excluded.seq,
            site_id = 0,
            ts = excluded.ts
          RETURNING col_version",
                table_name = crate::util::escape_ident(&self.tbl_name),
                sentinel = crate::c::DELETE_SENTINEL,
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.mark_locally_deleted_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.mark_locally_deleted_stmt.try_borrow()?)
    }

    pub fn get_move_non_pk_col_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.move_non_pk_col_stmt.try_borrow()?.is_none() {
            // Incrementing col_version is especially important for the case where we
            // are updating to a currently existing pk, so that the columns
            // from the old pk can override the ones from the new at a node
            // following our changes.
            let sql = format!(
                "UPDATE OR REPLACE \"{table_name}__crsql_clock\" SET
                key = ?,
                db_version = ?,
                seq = ?,
                col_version = {next_col_version},
                site_id = 0,
                ts = ?
            WHERE
                key = ? AND col_name = ?",
                table_name = crate::util::escape_ident(&self.tbl_name),
                next_col_version = next_col_version(),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.move_non_pk_col_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.move_non_pk_col_stmt.try_borrow()?)
    }

    pub fn get_mark_locally_created_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.mark_locally_created_stmt.try_borrow()?.is_none() {
            let sql = format!(
              "INSERT INTO \"{table_name}__crsql_clock\" (
                key,
                col_name,
                col_version,
                db_version,
                seq,
                site_id,
                ts
              ) SELECT
                ?,
                '{sentinel}',
                1,
                ?,
                ?,
                0,
                ? WHERE true
                ON CONFLICT DO UPDATE SET
                  col_version = CASE col_version % 2 WHEN 0 THEN col_version + 1 ELSE col_version + 2 END,
                  db_version = excluded.db_version,
                  seq = excluded.seq,
                  site_id = 0,
                  ts = excluded.ts
                  RETURNING col_version",
              table_name = crate::util::escape_ident(&self.tbl_name),
              sentinel = crate::c::INSERT_SENTINEL,
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.mark_locally_created_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.mark_locally_created_stmt.try_borrow()?)
    }

    pub fn get_combo_insert_clock_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.combo_insert_clock_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "INSERT OR IGNORE INTO \"{table_name}__crsql_clock\" (
                    key, col_name, col_version, db_version, seq, site_id, ts
                ) VALUES {values};",
                values = self
                    .non_pks
                    .iter()
                    .map(|_col| "(?, ?, 1, ?, ?, 0, ?)")
                    .collect::<Vec<_>>()
                    .join(", "),
                table_name = crate::util::escape_ident(&self.tbl_name)
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.combo_insert_clock_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.combo_insert_clock_stmt.try_borrow()?)
    }

    #[allow(dead_code)]
    pub fn get_select_clock_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.select_clock_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "SELECT 1 FROM \"{table_name}__crsql_clock\"
                    WHERE key = ? AND col_name = ? LIMIT 1;",
                table_name = crate::util::escape_ident(&self.tbl_name),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.select_clock_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.select_clock_stmt.try_borrow()?)
    }

    pub fn get_insert_clock_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.insert_clock_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "INSERT INTO \"{table_name}__crsql_clock\" (
                    key, col_name, col_version, db_version, seq, site_id, ts
                ) VALUES (?, ?, 1, ?, ?, 0, ?);",
                table_name = crate::util::escape_ident(&self.tbl_name),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.insert_clock_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.insert_clock_stmt.try_borrow()?)
    }

    pub fn get_update_clock_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.update_clock_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "UPDATE \"{table_name}__crsql_clock\"
                SET
                    col_version = {next_col_version},
                    db_version = ?,
                    seq = ?,
                    site_id = 0,
                    ts = ?
                WHERE key = ? AND col_name = ?;",
                table_name = crate::util::escape_ident(&self.tbl_name),
                next_col_version = next_col_version(),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.update_clock_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.update_clock_stmt.try_borrow()?)
    }

    pub fn get_maybe_mark_locally_reinserted_stmt(
        &self,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self
            .maybe_mark_locally_reinserted_stmt
            .try_borrow()?
            .is_none()
        {
            let sql = format!(
              "UPDATE \"{table_name}__crsql_clock\" SET
                col_version = CASE col_version % 2 WHEN 0 THEN col_version + 1 ELSE col_version + 2 END,
                db_version = ?,
                seq = ?,
                site_id = 0,
                ts = ?
              WHERE key = ? AND col_name = ?
              RETURNING col_version",
              table_name = crate::util::escape_ident(&self.tbl_name),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.maybe_mark_locally_reinserted_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.maybe_mark_locally_reinserted_stmt.try_borrow()?)
    }

    pub fn get_col_value_stmt(
        &self,
        db: *mut sqlite3,
        col_name: &str,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        let col_info = self.find_non_pk_col(col_name)?;
        col_info.get_curr_value_stmt(self, db)
    }

    pub fn get_merge_insert_stmt(
        &self,
        db: *mut sqlite3,
        col_name: &str,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        let col_info = self.find_non_pk_col(col_name)?;
        col_info.get_merge_insert_stmt(self, db)
    }

    pub fn get_row_patch_data_stmt(
        &self,
        db: *mut sqlite3,
        col_name: &str,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        let col_info = self.find_non_pk_col(col_name)?;
        col_info.get_row_patch_data_stmt(self, db)
    }

    pub fn clear_stmts(&self) -> Result<ResultCode, ResultCode> {
        // finalize all stmts
        let mut stmt = self.set_winner_clock_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.local_cl_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.col_version_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.col_site_id_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.repaired_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.merge_pk_only_insert_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.merge_delete_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.merge_delete_drop_clocks_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.zero_clocks_on_resurrect_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.mark_locally_deleted_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.move_non_pk_col_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.mark_locally_created_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.select_clock_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.combo_insert_clock_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.insert_clock_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.update_clock_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.maybe_mark_locally_reinserted_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.insert_key_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.insert_or_ignore_returning_key_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.select_key_stmt.try_borrow_mut()?;
        stmt.take();

        // primary key columns shouldn't have statements? right?
        for col in &self.non_pks {
            col.clear_stmts()?;
        }

        Ok(ResultCode::OK)
    }
}

impl Drop for TableInfo {
    fn drop(&mut self) {
        // we'll leak rather than panic
        let _ = self.clear_stmts();
    }
}

/// A local edit's col_version: one more than the column's. At the ceiling
/// peers would refuse one more, and staying there would tie with the value a
/// hostile peer put there and could lose to it, so the edit is refused with a
/// message (crsql_internal_at_ceiling raises it) until crsql_repair_versions
/// demotes the column.
fn next_col_version() -> String {
    format!(
        "CASE WHEN col_version >= {max} THEN crsql_internal_at_ceiling(col_name) ELSE col_version + 1 END",
        max = crate::consts::MAX_MERGED_VERSION
    )
}

pub struct ColumnInfo {
    pub cid: i32,
    pub name: String,
    // > 0 if it is a primary key columns
    // the value refers to the position in the `PRIMARY KEY (cols...)` statement
    pub pk: i32,
    // can we one day delete this and use site id for ties?
    // if we do, how does that impact the backup and restore story?
    // e.g., restoring a database snapshot on a new machine with a new siteid but
    // bootstrapped from a backup?
    // If we track that "we've seen this restored node since the backup point with the old site_id"
    // then site_id comparisons could change merge results after restore for nodes that
    // have different "seen since" records for the old site_id.
    curr_value_stmt: RefCell<Option<ManagedStmt>>,
    merge_insert_stmt: RefCell<Option<ManagedStmt>>,
    row_patch_data_stmt: RefCell<Option<ManagedStmt>>,
}

impl ColumnInfo {
    fn affinity(
        &self,
        tbl_info: &TableInfo,
        db: *mut sqlite3,
    ) -> Result<crate::compare_values::Affinity, ResultCode> {
        let stmt =
            db.prepare_v2("SELECT \"type\" FROM pragma_table_info(?1) WHERE \"name\" = ?2")?;
        stmt.bind_text(1, &tbl_info.tbl_name, sqlite::Destructor::STATIC)?;
        stmt.bind_text(2, &self.name, sqlite::Destructor::STATIC)?;
        let decl_type = if stmt.step()? == ResultCode::ROW {
            stmt.column_text(0)?.to_string()
        } else {
            String::new()
        };
        // pragma_table_list needs sqlite 3.37; older versions have no STRICT tables anyway.
        let strict = db
            .prepare_v2("SELECT \"strict\" FROM pragma_table_list(?1)")
            .and_then(|stmt| {
                stmt.bind_text(1, &tbl_info.tbl_name, sqlite::Destructor::STATIC)?;
                Ok(stmt.step()? == ResultCode::ROW && stmt.column_int(0) != 0)
            })
            .unwrap_or(false);
        Ok(crate::compare_values::affinity_of_decl_type(
            &decl_type, strict,
        ))
    }

    fn get_curr_value_stmt(
        &self,
        tbl_info: &TableInfo,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.curr_value_stmt.try_borrow()?.is_none() {
            // ?1 is the incoming value; the second result column is that value with this
            // column's affinity applied so it can be compared with the stored one.
            // The pks bind from ?2.
            let affinity = self.affinity(tbl_info, db)?;
            let sql = format!(
                "SELECT \"{col_name}\", {converted} FROM \"{table_name}\" WHERE {pk_where_list}",
                col_name = crate::util::escape_ident(&self.name),
                converted = crate::compare_values::affinity_conversion_sql(affinity, "?1"),
                table_name = crate::util::escape_ident(&tbl_info.tbl_name),
                pk_where_list = crate::util::where_list(&tbl_info.pks, None)?,
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.curr_value_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.curr_value_stmt.try_borrow()?)
    }

    fn get_merge_insert_stmt(
        &self,
        tbl_info: &TableInfo,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.merge_insert_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "INSERT INTO \"{table_name}\" ({pk_list}, \"{col_name}\")
                VALUES ({pk_bind_list}, ?)
                ON CONFLICT DO UPDATE
                SET \"{col_name}\" = ?",
                table_name = crate::util::escape_ident(&tbl_info.tbl_name),
                pk_list = crate::util::as_identifier_list(&tbl_info.pks, None)?,
                col_name = crate::util::escape_ident(&self.name),
                pk_bind_list = crate::util::binding_list(tbl_info.pks.len()),
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.merge_insert_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.merge_insert_stmt.try_borrow()?)
    }

    fn get_row_patch_data_stmt(
        &self,
        tbl_info: &TableInfo,
        db: *mut sqlite3,
    ) -> Result<Ref<Option<ManagedStmt>>, ResultCode> {
        if self.row_patch_data_stmt.try_borrow()?.is_none() {
            let sql = format!(
                "SELECT \"{col_name}\" FROM \"{table_name}\" WHERE {where_list}\0",
                col_name = crate::util::escape_ident(&self.name),
                table_name = crate::util::escape_ident(&tbl_info.tbl_name),
                where_list = crate::util::where_list(&tbl_info.pks, None)?
            );
            let ret = db.prepare_v3(&sql, sqlite::PREPARE_PERSISTENT)?;
            *self.row_patch_data_stmt.try_borrow_mut()? = Some(ret);
        }
        Ok(self.row_patch_data_stmt.try_borrow()?)
    }

    pub fn clear_stmts(&self) -> Result<ResultCode, ResultCode> {
        let mut stmt = self.curr_value_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.merge_insert_stmt.try_borrow_mut()?;
        stmt.take();
        let mut stmt = self.row_patch_data_stmt.try_borrow_mut()?;
        stmt.take();

        Ok(ResultCode::OK)
    }
}

impl Drop for ColumnInfo {
    fn drop(&mut self) {
        // we'll leak rather than panic
        let _ = self.clear_stmts();
    }
}

/**
 * Finds the table info for `table_name`. SQLite matches identifiers ASCII-case-insensitively,
 * so `Foo` and `foo` name the same table whichever spelling crsql_as_crr was given.
 */
pub fn find_table_info_index(table_infos: &[TableInfo], table_name: &str) -> Option<usize> {
    table_infos
        .iter()
        .position(|t| t.tbl_name.eq_ignore_ascii_case(table_name))
}

#[no_mangle]
pub extern "C" fn crsql_init_table_info_vec(ext_data: *mut crsql_ExtData) {
    let vec: Vec<TableInfo> = vec![];
    unsafe { (*ext_data).tableInfos = Box::into_raw(Box::new(vec)) as *mut c_void }
}

#[no_mangle]
pub extern "C" fn crsql_drop_table_info_vec(ext_data: *mut crsql_ExtData) {
    unsafe {
        drop(Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>));
    }
}

#[no_mangle]
pub extern "C" fn crsql_ensure_table_infos_are_up_to_date(
    db: *mut sqlite::sqlite3,
    ext_data: *mut crsql_ExtData,
    err: *mut *mut c_char,
) -> c_int {
    ensure_table_infos_are_up_to_date(db, ext_data, err, true)
}

/// For the changes vtab's xConnect, which runs while SQLite prepares a
/// statement: no other statement (the guard INSERT) is stepped from there.
#[no_mangle]
pub extern "C" fn crsql_ensure_table_infos_are_up_to_date_in_connect(
    db: *mut sqlite::sqlite3,
    ext_data: *mut crsql_ExtData,
    err: *mut *mut c_char,
) -> c_int {
    ensure_table_infos_are_up_to_date(db, ext_data, err, false)
}

fn ensure_table_infos_are_up_to_date(
    db: *mut sqlite::sqlite3,
    ext_data: *mut crsql_ExtData,
    err: *mut *mut c_char,
    may_enlist: bool,
) -> c_int {
    // Always consult the schema version: a crsql_as_crr / crsql_commit_alter (or a rollback of
    // one) can happen after the first write of a transaction.
    let schema_changed =
        unsafe { crsql_fetchPragmaSchemaVersion(db, ext_data, TABLE_INFO_SCHEMA_VERSION) };

    if schema_changed < 0 {
        return ResultCode::ERROR as c_int;
    }

    let mut table_infos: Box<Vec<TableInfo>> =
        unsafe { Box::from_raw((*ext_data).tableInfos as *mut Vec<TableInfo>) };

    if schema_changed > 0 || table_infos.len() == 0 {
        match pull_all_table_infos(db, ext_data, err) {
            Ok(new_table_infos) => {
                *table_infos = new_table_infos;
                forget(table_infos);
                unsafe {
                    (*ext_data).updatedTableInfosThisTx = 1;
                }
                // The schema version these were pulled at can be undone by a ROLLBACK TO and
                // reached again by later DDL; the version guard's xRollbackTo forgets them.
                // Without the guard they are only trusted until the next lookup.
                let rc = unsafe {
                    crsql_enlist_table_infos_guard(db, ext_data, may_enlist as c_int)
                };
                if rc != ResultCode::OK as c_int {
                    unsafe {
                        (*ext_data).pragmaSchemaVersionForTableInfos = -1;
                    }
                }
                return ResultCode::OK as c_int;
            }
            Err(e) => {
                forget(table_infos);
                return e as c_int;
            }
        }
    }

    forget(table_infos);
    unsafe {
        (*ext_data).updatedTableInfosThisTx = 1;
    }
    return ResultCode::OK as c_int;
}

fn pull_all_table_infos(
    db: *mut sqlite::sqlite3,
    ext_data: *mut crsql_ExtData,
    err: *mut *mut c_char,
) -> Result<Vec<TableInfo>, ResultCode> {
    let mut clock_table_names = vec![];
    let stmt = unsafe { (*ext_data).pSelectClockTablesStmt };
    loop {
        match stmt.step() {
            Ok(ResultCode::ROW) => {
                clock_table_names.push(stmt.column_text(0).to_string());
            }
            Ok(ResultCode::DONE) => {
                stmt.reset()?;
                break;
            }
            Ok(rc) | Err(rc) => {
                stmt.reset()?;
                return Err(rc);
            }
        }
    }

    let mut ret = vec![];
    for name in clock_table_names {
        let table_name = match name.strip_suffix("__crsql_clock") {
            Some(table_name) => table_name,
            None => continue,
        };
        let table_info = pull_table_info(db, table_name, err)?;
        // A clock table whose base table was dropped (or that never belonged to a CRR) has no
        // primary key to track. Skip it so it doesn't break crsql_changes for every other table.
        if table_info.pks.is_empty() {
            continue;
        }
        ret.push(table_info)
    }

    Ok(ret)
}

/**
 * Given a table name, return the table info that describes that table.
 * TableInfo is a struct that represents the results
 * of pragma_table_info, pragma_index_list, pragma_index_info on a given table
 * and its indices as well as some extra fields to facilitate crr creation.
 */
pub fn pull_table_info(
    db: *mut sqlite::sqlite3,
    table: &str,
    err: *mut *mut c_char,
) -> Result<TableInfo, ResultCode> {
    let columns_len = match db
        .prepare_v2("SELECT count(*) FROM pragma_table_info(?)")
        .and_then(|stmt| {
            stmt.bind_text(1, table, sqlite::Destructor::STATIC)?;
            stmt.step()?;
            stmt.column_int(0).to_usize().ok_or(ResultCode::ERROR)
        }) {
        Ok(count) => count,
        Err(code) => {
            err.set(&format!("Failed to find columns for crr -- {table}"));
            return Err(code);
        }
    };

    let sql = "SELECT \"cid\", \"name\", \"pk\"
         FROM pragma_table_info(?) ORDER BY cid ASC";
    let column_infos = match db.prepare_v2(sql) {
        Ok(stmt) => {
            let mut cols: Vec<ColumnInfo> = vec![];
            stmt.bind_text(1, table, sqlite::Destructor::STATIC)?;

            while stmt.step()? == ResultCode::ROW {
                cols.push(ColumnInfo {
                    name: stmt.column_text(1)?.to_string(),
                    cid: stmt.column_int(0),
                    pk: stmt.column_int(2),
                    curr_value_stmt: RefCell::new(None),
                    merge_insert_stmt: RefCell::new(None),
                    row_patch_data_stmt: RefCell::new(None),
                });
            }

            if cols.len() != columns_len {
                err.set("Number of fetched columns did not match expected number of columns");
                return Err(ResultCode::ERROR);
            }
            cols
        }
        Err(code) => {
            err.set(&format!("Failed to prepare select for crr -- {table}"));
            return Err(code);
        }
    };

    let (mut pks, non_pks): (Vec<_>, Vec<_>) = column_infos.into_iter().partition(|x| x.pk > 0);
    pks.sort_by_key(|x| x.pk);

    Ok(TableInfo {
        tbl_name: table.to_string(),
        pks,
        non_pks,
        set_winner_clock_stmt: RefCell::new(None),
        local_cl_stmt: RefCell::new(None),
        col_version_stmt: RefCell::new(None),
        col_site_id_stmt: RefCell::new(None),
        repaired_stmt: RefCell::new(None),

        select_key_stmt: RefCell::new(None),
        insert_key_stmt: RefCell::new(None),
        insert_or_ignore_returning_key_stmt: RefCell::new(None),

        merge_pk_only_insert_stmt: RefCell::new(None),
        merge_delete_stmt: RefCell::new(None),
        merge_delete_drop_clocks_stmt: RefCell::new(None),
        zero_clocks_on_resurrect_stmt: RefCell::new(None),

        mark_locally_deleted_stmt: RefCell::new(None),
        move_non_pk_col_stmt: RefCell::new(None),
        mark_locally_created_stmt: RefCell::new(None),
        maybe_mark_locally_reinserted_stmt: RefCell::new(None),
        combo_insert_clock_stmt: RefCell::new(None),
        select_clock_stmt: RefCell::new(None),
        insert_clock_stmt: RefCell::new(None),
        update_clock_stmt: RefCell::new(None),
        cl_cache: BTreeMap::new(),
    })
}

pub fn is_table_compatible(
    db: *mut sqlite::sqlite3,
    table: &str,
    err: *mut *mut c_char,
) -> Result<bool, ResultCode> {
    let table_val = crate::util::escape_ident_as_value(table);
    // No unique indices besides primary key
    if db.count(&format!(
        "SELECT count(*) FROM pragma_index_list('{table_val}')
            WHERE \"origin\" != 'pk' AND \"unique\" = 1"
    ))? != 0
    {
        err.set(&format!(
            "Table {table} has unique indices besides\
                        the primary key. This is not allowed for CRRs"
        ));
        return Ok(false);
    }

    // Must have a primary key
    let valid_pks = db.count(&format!(
        // pragma_index_list does not include primary keys that alias rowid...
        // hence why we cannot use
        // `select * from pragma_index_list where origin = pk`
        "SELECT count(*) FROM pragma_table_info('{table_val}')
        WHERE \"pk\" > 0 AND \"notnull\" > 0"
    ))?;
    if valid_pks == 0 {
        err.set(&format!(
            "Table {table} has no primary key or primary key is nullable. \
            CRRs must have a non nullable primary key"
        ));
        return Ok(false);
    }

    // All primary keys have to be non-nullable
    if db.count(&format!(
        "SELECT count(*) FROM pragma_table_info('{table_val}') WHERE \"pk\" > 0"
    ))? != valid_pks
    {
        err.set(&format!(
            "Table {table} has composite primary key part of which is nullable. \
            CRRs must have a non nullable primary key"
        ));
        return Ok(false);
    }

    // No auto-increment primary keys
    let stmt = db.prepare_v2(&format!(
        "SELECT 1 FROM sqlite_master WHERE name = ? AND type = 'table' AND sql
            LIKE '%autoincrement%' limit 1"
    ))?;
    stmt.bind_text(1, table, sqlite::Destructor::STATIC)?;
    if stmt.step()? == ResultCode::ROW {
        err.set(&format!(
            "{table} has auto-increment primary keys. This is likely a mistake as two \
                concurrent nodes will assign unrelated rows the same primary key. \
                Either use a primary key that represents the identity of your row or \
                use a database friendly UUID such as UUIDv7"
        ));
        return Ok(false);
    };

    // No checked foreign key constraints
    if db.count(&format!(
        "SELECT count(*) FROM pragma_foreign_key_list('{table_val}')"
    ))? != 0
    {
        err.set(&format!(
            "Table {table} has checked foreign key constraints. \
            CRRs may have foreign keys but must not have \
            checked foreign key constraints as they can be violated \
            by row level security or replication."
        ));
        return Ok(false);
    }

    // Check for default value or nullable.
    // pragma_table_info, not _xinfo: generated columns are never written to (they are not
    // tracked as non_pks either), so their NOT NULL is not a compatibility problem.
    if db.count(&format!(
        "SELECT count(*) FROM pragma_table_info('{table_val}')
        WHERE \"notnull\" = 1 AND \"dflt_value\" IS NULL AND \"pk\" = 0"
    ))? != 0
    {
        err.set(&format!(
            "Table {table} has a NOT NULL column without a DEFAULT VALUE. \
            This is not allowed as it prevents forwards and backwards \
            compatibility between schema versions. Make the column \
            nullable or assign a default value to it."
        ));
        return Ok(false);
    }

    return Ok(true);
}
