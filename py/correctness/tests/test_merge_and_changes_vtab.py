import os
import subprocess
import sys

import pytest
import sqlite3

from crsql_correctness import connect, close, extension

SITE_1 = bytes.fromhex("00000000000000000000000000000001")
SITE_2 = bytes.fromhex("00000000000000000000000000000002")
PK_1 = b'\x01\x09\x01'  # crsql_pack_columns(1)


def merge(c, row):
    c.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)


def sync_bit(c):
    return c.execute("SELECT crsql_internal_sync_bit()").fetchone()[0]


def run_isolated(body):
    """Runs `body` in a fresh interpreter so a panic (panic=abort) can't take pytest down."""
    code = (
        "import sqlite3\n"
        "c = sqlite3.connect(':memory:', isolation_level=None)\n"
        "c.enable_load_extension(True)\n"
        f"c.load_extension({os.path.abspath(extension)!r})\n"
        "c.execute('CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)')\n"
        "c.execute(\"SELECT crsql_as_crr('t')\")\n"
        + body
    )
    env = dict(os.environ)
    env.pop("LD_LIBRARY_PATH", None)
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)


def assert_sync_bit_cleared_and_local_writes_tracked(c):
    assert sync_bit(c) == 0
    c.execute("INSERT INTO t VALUES (1000, 1)")
    assert c.execute(
        "SELECT count(*) FROM crsql_changes WHERE pk = crsql_pack_columns(1000)").fetchone()[0] > 0


def test_sync_bit_cleared_after_failed_column_merge():
    """A failed column merge leaves the sync bit set."""
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v INTEGER CHECK (v > 0))")
    c.execute("SELECT crsql_as_crr('t')")
    c.commit()
    with pytest.raises(sqlite3.IntegrityError):
        merge(c, ('t', PK_1, 'v', -1, 1, 1, SITE_1, 1, 0, '0'))
    assert_sync_bit_cleared_and_local_writes_tracked(c)
    close(c)


def test_sync_bit_cleared_after_failed_sentinel_merge():
    """A failed pk-only/resurrect merge leaves the sync bit set."""
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute(
        "CREATE TRIGGER t_no_99 BEFORE INSERT ON t WHEN NEW.id = 99 BEGIN SELECT RAISE(ABORT, 'no 99'); END")
    c.commit()
    with pytest.raises(sqlite3.IntegrityError):
        merge(c, ('t', b'\x01\x09\x63', '-1', None, 1, 1, SITE_1, 1, 0, '0'))
    assert_sync_bit_cleared_and_local_writes_tracked(c)
    close(c)


def test_sync_bit_cleared_after_failed_delete_merge():
    """A failed delete merge leaves the sync bit set."""
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("INSERT INTO t VALUES (1, 'a')")
    c.execute(
        "CREATE TRIGGER t_no_del BEFORE DELETE ON t WHEN OLD.id = 1 BEGIN SELECT RAISE(ABORT, 'no del'); END")
    c.commit()
    with pytest.raises(sqlite3.IntegrityError):
        merge(c, ('t', PK_1, '-1', None, 2, 5, SITE_1, 2, 0, '0'))
    assert_sync_bit_cleared_and_local_writes_tracked(c)
    close(c)


@pytest.mark.parametrize("body", [
    # empty pk
    "c.execute(\"INSERT INTO crsql_changes VALUES ('t', x'', 'v', 1, 1, 1, x'00000000000000000000000000000001', 1, 0, '0')\")",
    # NULL pk
    "c.execute(\"INSERT INTO crsql_changes VALUES ('t', NULL, 'v', 1, 1, 1, x'00000000000000000000000000000001', 1, 0, '0')\")",
    # integer with a 9 byte length
    "c.execute(\"INSERT INTO crsql_changes VALUES ('t', x'0149000000000000000001', 'v', 1, 1, 1, x'00000000000000000000000000000001', 1, 0, '0')\")",
    # blob/text with a 31 byte length prefix (and enough bytes after it)
    "c.execute(\"INSERT INTO crsql_changes VALUES ('t', x'01fc00000000000000000000000000000000000000000000000000000000000000000000000000000000', 'v', 1, 1, 1, x'00000000000000000000000000000001', 1, 0, '0')\")",
    "c.execute(\"INSERT INTO crsql_changes VALUES ('t', x'01fb00000000000000000000000000000000000000000000000000000000000000000000000000000000', 'v', 1, 1, 1, x'00000000000000000000000000000001', 1, 0, '0')\")",
    # zero pk columns
    "c.execute(\"INSERT INTO crsql_changes VALUES ('t', x'00', 'v', 1, 1, 1, x'00000000000000000000000000000001', 1, 0, '0')\")",
    "c.execute(\"SELECT * FROM crsql_unpack_columns(x'')\").fetchall()",
    "c.execute(\"SELECT * FROM crsql_unpack_columns(x'0149000000000000000001')\").fetchall()",
], ids=["empty_pk", "null_pk", "intlen_9", "textlen_31", "bloblen_31", "zero_cols", "unpack_empty", "unpack_intlen_9"])
def test_malformed_pk_blob_is_an_error_not_a_crash(body):
    """Malformed packed pks panic the process."""
    r = run_isolated(
        "try:\n"
        "    " + body + "\n"
        "except sqlite3.Error as e:\n"
        "    print('error', e)\n"
        "print('survived')\n")
    assert r.returncode == 0, r.stderr
    assert "survived" in r.stdout
    assert "error" in r.stdout


def test_pack_unpack_roundtrip_lengths():
    """Blob lengths are read signed; must round trip for all sizes."""
    c = connect(":memory:")
    for n in [0, 1, 127, 128, 200, 255, 256, 40000, 70000]:
        b = bytes(i % 251 for i in range(n))
        t = 'x' * n
        got = c.execute(
            "SELECT cell FROM crsql_unpack_columns(crsql_pack_columns(?, ?, ?, ?))",
            (b, t, n, -n)).fetchall()
        assert got == [(b,), (t,), (n,), (-n,)]
    close(c)


def test_unpack_columns_results_are_not_dangling():
    """Text/blob results point into freed cursor memory."""
    c = connect(":memory:")
    c.execute("CREATE TABLE p (x)")
    c.execute("INSERT INTO p SELECT crsql_pack_columns('zzzz-' || printf('%040d', 1))")
    for i in range(2, 50):
        c.execute("INSERT INTO p SELECT crsql_pack_columns('aaaa-' || printf('%040d', ?))", (i,))
    c.execute("INSERT INTO p SELECT crsql_pack_columns(CAST(x'ffff' || randomblob(40) AS BLOB))")
    for i in range(2, 50):
        c.execute("INSERT INTO p SELECT crsql_pack_columns(CAST(x'0000' || randomblob(40) AS BLOB))")
    expected_text = 'zzzz-' + '%040d' % 1
    for _ in range(3):
        assert c.execute(
            "SELECT max(u.cell) FROM p CROSS JOIN crsql_unpack_columns(p.x) u WHERE typeof(u.cell) = 'text'"
        ).fetchone()[0] == expected_text
        assert c.execute(
            "SELECT hex(max(u.cell)) FROM p CROSS JOIN crsql_unpack_columns(p.x) u WHERE typeof(u.cell) = 'blob'"
        ).fetchone()[0].startswith("FFFF")
    close(c)


def make_two_row_db():
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v, w)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("INSERT INTO t VALUES (1, 'a1', 'b1'), (2, 'a2', 'b2')")
    c.commit()
    return c


def test_changes_cursors_do_not_share_row_stmt():
    """Cursors share the cached row stmt (self join / subquery)."""
    c = make_two_row_db()
    self_join = c.execute(
        "SELECT a.pk, a.val, b.pk, b.val FROM crsql_changes a, crsql_changes b "
        "WHERE a.cid = 'v' AND b.cid = 'v' ORDER BY a.pk, b.pk").fetchall()
    p1 = c.execute("SELECT crsql_pack_columns(1)").fetchone()[0]
    p2 = c.execute("SELECT crsql_pack_columns(2)").fetchone()[0]
    assert self_join == [(p1, 'a1', p1, 'a1'), (p1, 'a1', p2, 'a2'),
                         (p2, 'a2', p1, 'a1'), (p2, 'a2', p2, 'a2')]

    sub = c.execute(
        "SELECT a.val, (SELECT group_concat(b.val, ',') FROM crsql_changes b WHERE b.cid = 'w') "
        "FROM crsql_changes a WHERE a.cid = 'v' ORDER BY a.pk").fetchall()
    assert sub == [('a1', 'b1,b2'), ('a2', 'b1,b2')]

    corr = c.execute(
        "SELECT a.val, (SELECT b.val FROM crsql_changes b WHERE b.cid = 'w' AND b.pk = a.pk) "
        "FROM crsql_changes a WHERE a.cid = 'v' ORDER BY a.pk").fetchall()
    assert corr == [('a1', 'b1'), ('a2', 'b2')]
    close(c)


def test_changes_mixed_direction_order_by():
    """One DESC/ASC applied to every ORDER BY term."""
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v, w)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("INSERT INTO t VALUES (1, 'a1', 'b1'), (2, 'a2', 'b2')")
    c.commit()
    c.execute("INSERT INTO t VALUES (3, 'a3', 'b3')")
    c.commit()
    rows = c.execute(
        "SELECT db_version, seq FROM crsql_changes ORDER BY db_version DESC, seq ASC").fetchall()
    assert rows == sorted(rows, key=lambda r: (-r[0], r[1]))
    rows = c.execute(
        "SELECT db_version, seq FROM crsql_changes ORDER BY db_version ASC, seq DESC").fetchall()
    assert rows == sorted(rows, key=lambda r: (r[0], -r[1]))
    close(c)


def test_changes_order_by_untranslatable_column():
    """ORDER BY val builds `ORDER BY  ASC` -> SQL logic error."""
    c = make_two_row_db()
    assert c.execute("SELECT val FROM crsql_changes WHERE cid = 'v' ORDER BY val DESC").fetchall() == [
        ('a2',), ('a1',)]
    assert c.execute(
        "SELECT val FROM crsql_changes WHERE cid = 'w' ORDER BY db_version, val DESC").fetchall() == [
        ('b2',), ('b1',)]
    assert len(c.execute("SELECT * FROM crsql_changes ORDER BY rowid").fetchall()) == 4
    close(c)


def test_empty_site_id_merge_updates_cl_cache():
    """The cl cache was only updated for merges that
    recorded a db_version, so a delete left a stale cl cache and an older cl change then
    resurrected the row. Empty site_ids are now rejected (test_site_id_and_load_failure.py); the cl
    cache must still be updated for every winning merge."""
    c = make_two_row_db()
    c.execute("BEGIN")
    # delete (cl 2)
    merge(c, ('t', PK_1, '-1', None, 2, 5, SITE_2, 2, 0, '0'))
    assert c.execute("SELECT id FROM t WHERE id = 1").fetchall() == []
    # an older cl=1 change must be ignored, not resurrect the row
    merge(c, ('t', PK_1, 'w', 'zzz', 9, 4, SITE_1, 1, 0, '0'))
    c.execute("COMMIT")
    assert c.execute("SELECT id FROM t WHERE id = 1").fetchall() == []
    close(c)


def test_empty_site_id_merge_tie_break():
    """An empty site_id wrote a NULL clock site_id
    which later failed a mergeEqualValues tie with 'clock table might be corrupt'. Empty
    and NULL site_ids are now rejected, so no such clock row can be written."""
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    c.commit()
    for site_id in (b'', None):
        with pytest.raises(sqlite3.Error, match="site_id must be a non-empty blob"):
            merge(c, ('t', PK_1, 'v', 'x', 1, 1, site_id, 1, 0, '0'))
        c.rollback()
    assert c.execute("SELECT count(*) FROM t__crsql_clock").fetchone()[0] == 0
    merge(c, ('t', PK_1, 'v', 'x', 1, 1, SITE_1, 1, 0, '0'))
    c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('x',)]
    close(c)


def test_unpack_columns_best_index_join():
    """Unusable package constraint not rejected."""
    c = connect(":memory:")
    c.execute("CREATE TABLE p (id INTEGER PRIMARY KEY, x)")
    c.execute("INSERT INTO p VALUES (1, crsql_pack_columns('a', 2)), (2, crsql_pack_columns(3))")
    assert c.execute(
        "SELECT p.id, u.cell FROM p, crsql_unpack_columns(p.x) u ORDER BY p.id, u.rowid").fetchall() == [
        (1, 'a'), (1, 2), (2, 3)]
    assert c.execute(
        "SELECT p.id, u.cell FROM crsql_unpack_columns(p.x) u, p ORDER BY p.id, u.rowid").fetchall() == [
        (1, 'a'), (1, 2), (2, 3)]
    # constraints on `cell` are left to sqlite
    assert c.execute(
        "SELECT p.id FROM p, crsql_unpack_columns(p.x) u WHERE u.cell = 2").fetchall() == [(1,)]
    close(c)


def test_did_cid_win_applies_column_affinity():
    """Value compared before column affinity -> divergence."""
    def node():
        c = connect(":memory:")
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v TEXT, n NUMERIC, r REAL)")
        c.execute("SELECT crsql_as_crr('t')")
        c.commit()
        return c

    changes = [
        [('t', PK_1, 'v', 'abc', 1, 1, SITE_1, 1, 0, '0'),
         ('t', PK_1, 'v', 5, 1, 1, SITE_2, 1, 0, '0')],
        [('t', PK_1, 'n', 'abc', 1, 1, SITE_1, 1, 0, '0'),
         ('t', PK_1, 'n', '7', 1, 1, SITE_2, 1, 0, '0')],
        [('t', PK_1, 'n', 7, 1, 1, SITE_1, 1, 0, '0'),
         ('t', PK_1, 'n', '7.0', 1, 1, SITE_2, 1, 0, '0'),
         ('t', PK_1, 'n', 6.5, 1, 1, SITE_2, 1, 0, '0')],
        [('t', PK_1, 'r', 7, 1, 1, SITE_1, 1, 0, '0'),
         ('t', PK_1, 'r', 6.5, 1, 1, SITE_2, 1, 0, '0')],
        [('t', PK_1, 'r', 'abc', 1, 1, SITE_1, 1, 0, '0'),
         ('t', PK_1, 'r', ' 8 ', 1, 1, SITE_2, 1, 0, '0')],
    ]
    for group in changes:
        a = node()
        b = node()
        for ch in group:
            merge(a, ch)
        for ch in reversed(group):
            merge(b, ch)
        a.commit()
        b.commit()
        q = "SELECT v, typeof(v), n, typeof(n), r, typeof(r) FROM t"
        assert a.execute(q).fetchall() == b.execute(q).fetchall(), group
        close(a)
        close(b)


# Merges take col_version, db_version, cl and seq from the wire. Local writes
# add 1 to the stored col_version, cl and db_version; a value at the top of the
# i64 range overflows into a REAL that the STRICT clock tables reject, so every
# later local write to that column (or delete of that row) fails, on every
# replica the change reaches.
MAX_MERGED_VERSION = 1 << 62

# field name -> index in a crsql_changes row
VERSION_FIELDS = {"col_version": 4, "db_version": 5, "cl": 7, "seq": 8}


def range_node():
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("SELECT crsql_as_crr('t')")
    c.commit()
    return c


def merge_state(c):
    return (c.execute("SELECT * FROM t").fetchall(),
            c.execute("SELECT count(*) FROM t__crsql_pks").fetchone()[0],
            c.execute("SELECT count(*) FROM t__crsql_clock").fetchone()[0],
            c.execute("SELECT * FROM crsql_db_versions").fetchall())


def good_change():
    return ['t', PK_1, 'v', 'x', 1, 1, SITE_1, 1, 0, '0']


@pytest.mark.parametrize("field", list(VERSION_FIELDS))
@pytest.mark.parametrize("bad", [
    (1 << 63) - 1, MAX_MERGED_VERSION + 1, -1, -(1 << 63), 'abc', ' 5', '5.0', '+5', '0x5', '',
    str(MAX_MERGED_VERSION + 1), None, b'\x05', 1.5, 1e300,
], ids=["i64_max", "max_plus_1", "minus_1", "i64_min", "text", "padded_text", "decimal_text",
        "signed_text", "hex_text", "empty_text", "text_past_max", "null", "blob", "fraction",
        "huge_real"])
def test_merge_rejects_out_of_range_versions(field, bad):
    """A version outside 0..=2^62, or not a whole number, is refused and writes nothing."""
    c = range_node()
    ch = good_change()
    ch[VERSION_FIELDS[field]] = bad
    if field == "cl" and isinstance(bad, int) and bad % 2 == 0:
        ch[2], ch[3] = '-1', None   # an even cl is a delete
    before = merge_state(c)
    with pytest.raises(sqlite3.Error) as e:
        merge(c, tuple(ch))
    assert field in str(e.value)
    c.rollback()
    assert merge_state(c) == before
    close(c)


@pytest.mark.parametrize("field", ["col_version", "db_version", "seq"])
@pytest.mark.parametrize("ok", [0, MAX_MERGED_VERSION, 3.0], ids=["zero", "max", "whole_real"])
def test_merge_accepts_versions_in_range(field, ok):
    """0 and 2^62 are in range; a REAL holding a whole number (how some drivers bind
    numbers) counts as that integer."""
    c = range_node()
    ch = good_change()
    ch[VERSION_FIELDS[field]] = ok
    merge(c, tuple(ch))
    c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('x',)]
    close(c)


def test_largest_merged_versions_leave_the_row_writable():
    """Near the ceiling local writes still work: the column updates (its
    col_version stays at 2^62) and the row deletes and comes back."""
    c = range_node()
    top_odd_cl = MAX_MERGED_VERSION - 3
    merge(c, ('t', PK_1, 'v', 'x', MAX_MERGED_VERSION, MAX_MERGED_VERSION, SITE_1, top_odd_cl, 0, '0'))
    c.commit()
    c.execute("UPDATE t SET v = 'local' WHERE id = 1")
    c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('local',)]
    c.execute("DELETE FROM t WHERE id = 1")
    c.execute("INSERT INTO t VALUES (1, 'again')")
    c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('again',)]
    close(c)


def test_merge_rejects_a_site_id_that_is_not_a_blob():
    c = range_node()
    ch = good_change()
    ch[6] = 'abc'
    before = merge_state(c)
    with pytest.raises(sqlite3.Error) as e:
        merge(c, tuple(ch))
    assert "site_id" in str(e.value)
    c.rollback()
    assert merge_state(c) == before
    close(c)


@pytest.mark.parametrize("row_exists", [False, True])
def test_merge_names_an_unknown_column(row_exists):
    """A change for a column this table lacks (a peer on a newer schema) names the
    table and column, and writes nothing."""
    c = range_node()
    if row_exists:
        merge(c, tuple(good_change()))
        c.commit()
    ch = good_change()
    ch[2] = 'zz'
    ch[5] = 2
    before = merge_state(c)
    with pytest.raises(sqlite3.Error) as e:
        merge(c, tuple(ch))
    assert "zz" in str(e.value) and "t" in str(e.value)
    c.rollback()
    assert merge_state(c) == before
    close(c)


def test_merge_matches_column_names_exactly():
    """cid must match the declared column name exactly, as crsql_changes emits it;
    a different case gets the unknown-column error, not a bare SQL logic error."""
    c = range_node()
    ch = good_change()
    ch[2] = 'V'
    with pytest.raises(sqlite3.Error) as e:
        merge(c, tuple(ch))
    assert "V" in str(e.value)
    close(c)


def test_merge_accepts_a_delete_whatever_its_cid():
    """A delete names no column; its cid is not checked."""
    c = range_node()
    merge(c, tuple(good_change()))
    merge(c, ('t', PK_1, 'zz', None, 2, 2, SITE_1, 2, 0, '0'))
    c.commit()
    assert c.execute("SELECT * FROM t").fetchall() == []
    close(c)


@pytest.mark.parametrize("bad", [(1 << 63) - 1, MAX_MERGED_VERSION + 1, -1, 'abc', None])
def test_set_db_version_rejects_out_of_range(bad):
    c = range_node()
    with pytest.raises(sqlite3.Error) as e:
        c.execute("SELECT crsql_set_db_version(?, ?)", (SITE_1, bad))
    assert "db_version" in str(e.value)
    assert c.execute("SELECT * FROM crsql_db_versions").fetchall() == []
    close(c)


@pytest.mark.parametrize("bad,shown", [
    ((1 << 63) - 1, str((1 << 63) - 1)), (-1, "-1"), (1.5, "1.5"), ('abc', "text"), (None, "NULL"),
    (b'\x05', "blob"),
], ids=["i64_max", "minus_1", "fraction", "text", "null", "blob"])
def test_version_error_shows_what_arrived(bad, shown):
    """The refusal says what was received, so a bad peer can be found."""
    c = range_node()
    ch = good_change()
    ch[4] = bad
    with pytest.raises(sqlite3.Error) as e:
        merge(c, tuple(ch))
    assert "col_version" in str(e.value) and shown in str(e.value)
    close(c)


@pytest.mark.parametrize("site", [b'', 'abc', None, 5, bytes(17)],
                         ids=["empty", "text", "null", "integer", "17_bytes"])
def test_set_db_version_rejects_a_bad_site_id(site):
    """crsql_set_db_version takes a site id the same way a merge does."""
    c = range_node()
    with pytest.raises(sqlite3.Error) as e:
        c.execute("SELECT crsql_set_db_version(?, 3)", (site,))
    assert "site_id" in str(e.value)
    assert c.execute("SELECT * FROM crsql_db_versions").fetchall() == []
    close(c)


def test_set_db_version_accepts_a_site_id():
    c = range_node()
    c.execute("SELECT crsql_set_db_version(?, 3)", (SITE_1,))
    c.commit()
    assert c.execute("SELECT site_id, db_version FROM crsql_db_versions").fetchall() == [(SITE_1, 3)]
    close(c)


def dropped_column_node():
    """t had a column d; it was dropped, and row 1 was deleted and re-inserted
    since (local cl 3)."""
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v, d)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("INSERT INTO t VALUES (1, 'a', 'b')")
    c.commit()
    c.execute("SELECT crsql_begin_alter('t')")
    c.execute("ALTER TABLE t DROP COLUMN d")
    c.execute("SELECT crsql_commit_alter('t')")
    c.commit()
    c.execute("DELETE FROM t WHERE id = 1")
    c.execute("INSERT INTO t VALUES (1, 'again')")
    c.commit()
    return c


def test_an_old_change_for_a_dropped_column_is_ignored_like_any_older_change():
    """A change whose cl is below the row's loses before its column matters, as
    it did before columns were checked: a full resync that re-sends it must not
    fail."""
    c = dropped_column_node()
    before = merge_state(c)
    merge(c, ('t', PK_1, 'd', 'old', 1, 1, SITE_1, 1, 0, '0'))
    c.commit()
    assert c.execute("SELECT * FROM t").fetchall() == [(1, 'again')]
    assert merge_state(c)[:3] == before[:3]
    close(c)


def test_a_current_change_for_a_dropped_column_is_refused_without_a_key():
    """At or above the row's cl, or for a row this replica never had, the
    unknown column is refused and no pk key is created."""
    c = dropped_column_node()
    with pytest.raises(sqlite3.Error, match="no column d"):
        merge(c, ('t', PK_1, 'd', 'new', 1, 9, SITE_1, 3, 0, '0'))
    c.rollback()
    pk_2 = b'\x01\x09\x02'
    before = merge_state(c)
    with pytest.raises(sqlite3.Error, match="no column d"):
        merge(c, ('t', pk_2, 'd', 'new', 1, 9, SITE_1, 1, 0, '0'))
    c.rollback()
    assert merge_state(c) == before
    close(c)


def test_merge_refuses_cl_zero():
    """cl 0 means "no row"; crsql_changes never sends it. A merge refuses it rather
    than creating a key for a row that doesn't exist."""
    c = range_node()
    before = merge_state(c)
    with pytest.raises(sqlite3.Error, match="cl must be a whole number from 1"):
        merge(c, ('t', PK_1, '-1', None, 0, 5, SITE_1, 0, 0, '0'))
    c.rollback()
    assert merge_state(c) == before
    close(c)


@pytest.mark.parametrize("field", ["col_version", "db_version", "seq"])
@pytest.mark.parametrize("ok", ['0', '7', str(MAX_MERGED_VERSION)], ids=["zero", "seven", "max"])
def test_merge_accepts_versions_as_whole_number_text(field, ok):
    """Some transports send 64-bit integers as strings (JSON for JavaScript). Text
    that is exactly a whole number in range counts as that number."""
    c = range_node()
    ch = good_change()
    ch[VERSION_FIELDS[field]] = ok
    merge(c, tuple(ch))
    c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('x',)]
    assert c.execute(f"SELECT {field} FROM t__crsql_clock WHERE col_name = 'v'").fetchone()[0] == int(ok)
    close(c)


@pytest.mark.parametrize("col_version,cl,alive", [(0, 4, False), (3, 2, False), (2, 1, True), (8, 5, True)],
                         ids=["zero_vs_deleted", "odd_vs_deleted", "even_vs_alive", "big_vs_alive"])
def test_a_sentinel_change_takes_its_cl_as_its_col_version(col_version, cl, alive):
    """A sentinel ('-1') change's col_version is the row's cl in everything
    crsql_changes sends. A change where they differ is stored at its cl, so a
    col_version can't plant cl 0 or flip a row between alive and deleted."""
    c = range_node()
    merge(c, ('t', PK_1, '-1', None, col_version, 5, SITE_1, cl, 0, '0'))
    c.commit()
    assert c.execute("SELECT col_version FROM t__crsql_clock WHERE col_name = '-1'").fetchone()[0] == cl
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == (1 if alive else 0)
    assert c.execute("SELECT DISTINCT cl FROM crsql_changes").fetchall() == [(cl,)]
    close(c)


SITE_HIGH = bytes.fromhex("000000000000000000000000000000ff")


def alive_then(c):
    """A row SITE_1 wrote at cl 1, as crsql_changes sends it."""
    merge(c, ('t', PK_1, '-1', None, 1, 3, SITE_1, 1, 0, '0'))
    merge(c, ('t', PK_1, 'v', 'x', 1, 3, SITE_1, 1, 1, '0'))
    c.commit()


@pytest.mark.parametrize("col_version", [0, 1, 3, 8])
def test_a_delete_naming_a_column_is_stored_as_the_sentinel_at_its_cl(col_version):
    """crsql_changes sends a delete as the '-1' sentinel, but a delete (even cl)
    names no column whatever its cid says. It is stored as the sentinel at its cl,
    so its col_version can't plant cl 0, or an odd cl that an older insert
    re-sent by a resync would bring back to life."""
    c = range_node()
    alive_then(c)
    merge(c, ('t', PK_1, 'v', None, col_version, 4, SITE_1, 2, 0, '0'))
    c.commit()
    assert c.execute("SELECT col_name, col_version FROM t__crsql_clock").fetchall() == [('-1', 2)]
    merge(c, ('t', PK_1, 'v', 'x', 1, 3, SITE_1, 1, 1, '0'))
    c.commit()
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    assert c.execute("SELECT cid, cl FROM crsql_changes").fetchall() == [('-1', 2)]
    close(c)


def test_an_equal_cl_delete_naming_a_column_merges_like_the_sentinel():
    """With merge-equal-values on, a delete at the cl the row already has is a tie
    the higher site wins. Naming a column instead of '-1' changes nothing: the
    sentinel takes the winner's clock, and no clock row appears for the column."""
    c = range_node()
    c.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    alive_then(c)
    merge(c, ('t', PK_1, '-1', None, 2, 4, SITE_1, 2, 0, '0'))
    c.commit()
    merge(c, ('t', PK_1, 'v', None, 2, 9, SITE_HIGH, 2, 0, '0'))
    c.commit()
    assert c.execute("SELECT col_name, col_version, db_version FROM t__crsql_clock").fetchall() == [('-1', 2, 9)]
    assert c.execute("SELECT site_id FROM crsql_changes").fetchall() == [(SITE_HIGH,)]
    close(c)
