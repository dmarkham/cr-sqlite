"""crsql_check_versions() and crsql_repair_versions(): a database that merged
out-of-range versions before merges refused them.

A col_version or cl at the top of the i64 range makes every later local
UPDATE of that column (or DELETE of that row) overflow; a db_version there pins
crsql_db_versions for its site; and peers that refuse out-of-range values refuse
every change such a database sends for those rows. The tests write the bad
values straight into the clock tables, as such a database holds them.
"""
import pytest
import sqlite3

from crsql_correctness import connect, close

MAX = 1 << 62
I64_MAX = (1 << 63) - 1
SITE_1 = bytes.fromhex("00000000000000000000000000000001")
PK_1 = b'\x01\x09\x01'


def node(path=":memory:"):
    c = connect(path)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v, w)")
    c.execute("SELECT crsql_as_crr('t')")
    c.commit()
    return c


def merge(c, row):
    c.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)


def peer_row(c):
    """A row written by SITE_1 at db_version 3, merged with its insert sentinel
    as crsql_changes sends it, so its clock rows are '-1' (cl), 'v' and 'w'."""
    merge(c, ('t', PK_1, '-1', None, 1, 3, SITE_1, 1, 0, '0'))
    merge(c, ('t', PK_1, 'v', 'x', 1, 3, SITE_1, 1, 1, '0'))
    merge(c, ('t', PK_1, 'w', 'y', 1, 3, SITE_1, 1, 2, '0'))
    c.commit()


def check(c):
    return c.execute("SELECT crsql_check_versions()").fetchone()[0]


def repair(c):
    n = c.execute("SELECT crsql_repair_versions()").fetchone()[0]
    c.commit()
    return n


def clock(c):
    return c.execute(
        "SELECT col_name, col_version, db_version, seq FROM t__crsql_clock ORDER BY col_name").fetchall()


def test_a_healthy_database_has_nothing_to_repair():
    c = node()
    peer_row(c)
    c.execute("INSERT INTO t VALUES (2, 'a', 'b')")
    c.commit()
    before = clock(c)
    assert check(c) == 0
    assert repair(c) == 0
    assert clock(c) == before
    close(c)


def test_an_overflowing_col_version_is_repaired_and_the_column_updates_again():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    with pytest.raises(sqlite3.Error):
        c.execute("UPDATE t SET v = 'local' WHERE id = 1")
    c.rollback()
    assert check(c) == 1
    assert repair(c) == 1
    assert check(c) == 0
    assert c.execute("SELECT col_version FROM t__crsql_clock WHERE col_name = 'v'").fetchone()[0] == MAX
    c.execute("UPDATE t SET v = 'local' WHERE id = 1")
    c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('local',)]
    close(c)


@pytest.mark.parametrize("bad_cl,alive", [(I64_MAX, True), (I64_MAX - 1, False)], ids=["odd", "even"])
def test_an_overflowing_cl_keeps_its_parity(bad_cl, alive):
    """cl's parity says whether the row is alive (odd) or deleted (even); the
    repair keeps it."""
    c = node()
    peer_row(c)
    if not alive:
        c.execute("DELETE FROM t WHERE id = 1")
        c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = '-1'", (bad_cl,))
    c.commit()
    assert repair(c) == 1
    cl = c.execute("SELECT col_version FROM t__crsql_clock WHERE col_name = '-1'").fetchone()[0]
    assert cl == (MAX - 1 if alive else MAX)
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == (1 if alive else 0)
    if alive:
        c.execute("DELETE FROM t WHERE id = 1")
    else:
        c.execute("INSERT INTO t VALUES (1, 'back', 'again')")
    c.commit()
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == (0 if alive else 1)
    close(c)


def test_negative_versions_become_zero():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = -5, seq = -2 WHERE col_name = 'v'")
    c.execute("UPDATE t__crsql_clock SET db_version = -7 WHERE col_name = 'w'")
    c.commit()
    assert check(c) == 2
    assert repair(c) == 2
    assert clock(c)[1:] == [('v', 0, 3, 0), ('w', 1, 0, 2)]
    close(c)


def test_a_pinned_site_version_is_brought_back_to_what_the_site_wrote():
    """A forged db_version at the top of the range pinned crsql_db_versions for
    SITE_1. The repair sets it back to the highest in-range version the clock
    tables hold for that site, and gives the forged clock rows that version."""
    c = node()
    peer_row(c)
    c.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = ?", (I64_MAX, SITE_1))
    c.execute("UPDATE t__crsql_clock SET db_version = ? WHERE col_name = 'w'", (I64_MAX,))
    c.commit()
    assert check(c) == 2
    assert repair(c) == 2
    assert c.execute("SELECT db_version FROM crsql_db_versions WHERE site_id = ?", (SITE_1,)).fetchone()[0] == 3
    assert [r[2] for r in clock(c)[1:]] == [3, 3]
    close(c)


def test_a_repaired_database_syncs_with_a_peer_that_refuses_bad_versions():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.execute("UPDATE t__crsql_clock SET seq = -1 WHERE col_name = 'w'")
    c.commit()
    other = node()
    changes = c.execute("SELECT * FROM crsql_changes").fetchall()
    with pytest.raises(sqlite3.Error):
        for ch in changes:
            merge(other, ch)
    other.rollback()
    repair(c)
    for ch in c.execute("SELECT * FROM crsql_changes").fetchall():
        merge(other, ch)
    other.commit()
    assert other.execute("SELECT * FROM t").fetchall() == c.execute("SELECT * FROM t").fetchall()
    close(c)
    close(other)


def test_repair_drops_cached_versions_in_the_same_transaction():
    """Merges cache a row's cl and a site's db_version for the rest of the
    transaction. After a repair in the same transaction, later merges must see
    the repaired values: a delete at cl 2^62 beats the repaired 2^62-1, and a
    newer db_version from the site is recorded."""
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = '-1'", (I64_MAX,))
    c.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = ?", (I64_MAX, SITE_1))
    c.commit()
    c.execute("BEGIN")
    # loses (its cl is below the stored one) but reads, and caches, the row's cl
    # and SITE_1's db_version
    merge(c, ('t', PK_1, 'v', 'late', 1, 4, SITE_1, 1, 1, '0'))
    c.execute("SELECT crsql_repair_versions()")
    merge(c, ('t', PK_1, '-1', None, MAX, 5, SITE_1, MAX, 0, '0'))
    c.execute("COMMIT")
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    assert c.execute("SELECT db_version FROM crsql_db_versions WHERE site_id = ?", (SITE_1,)).fetchone()[0] == 5
    close(c)


def test_repair_is_all_or_nothing_and_can_be_rolled_back():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    c.execute("BEGIN")
    assert c.execute("SELECT crsql_repair_versions()").fetchone()[0] == 1
    c.execute("ROLLBACK")
    assert check(c) == 1
    close(c)


def test_repair_covers_every_crr_table(tmp_path):
    c = node(str(tmp_path / "db"))
    c.execute("CREATE TABLE u (a TEXT PRIMARY KEY NOT NULL, b)")
    c.execute("SELECT crsql_as_crr('u')")
    c.execute("INSERT INTO u VALUES ('k', 1)")
    c.commit()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.execute("UPDATE u__crsql_clock SET col_version = ? WHERE col_name = 'b'", (I64_MAX,))
    c.commit()
    close(c)
    c = connect(str(tmp_path / "db"))
    assert check(c) == 2
    assert repair(c) == 2
    c.execute("UPDATE u SET b = 2")
    c.execute("UPDATE t SET v = 'z'")
    c.commit()
    close(c)
