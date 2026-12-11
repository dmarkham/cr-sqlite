"""crsql_check_versions() and crsql_repair_versions(): a database that holds
versions outside what merges accept (0..=2^62), merged before merges refused
them.

A col_version or cl near i64::MAX makes the next local UPDATE (or DELETE)
overflow; a db_version there pins crsql_db_versions for its site; and peers
refuse every change the database sends for those rows. The tests write the bad
values straight into the clock tables, as such a database holds them.

The repair clamps to 2^62, and re-publishes every repaired row as this
database's own change at a new db_version, so peers that refused the original
pick the repaired row up. Local edits never go past 2^62: a col_version there
stays there, and a re-insert that would push cl past it is refused.
"""
import pytest
import sqlite3

from crsql_correctness import connect, close

MAX = 1 << 62          # the most a merge accepts, and where the repair puts values above it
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


def merge_all(dst, rows):
    for r in rows:
        merge(dst, r)
    dst.commit()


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


def changes(c):
    """cid -> (col_version, db_version, written by this database)"""
    return {r[0]: r[1:] for r in c.execute(
        "SELECT cid, col_version, db_version, site_id = crsql_site_id() FROM crsql_changes")}


def test_a_healthy_database_has_nothing_to_repair():
    c = node()
    peer_row(c)
    c.execute("INSERT INTO t VALUES (2, 'a', 'b')")
    c.commit()
    before = c.execute("SELECT * FROM crsql_changes").fetchall()
    v = c.execute("SELECT crsql_db_version()").fetchone()[0]
    assert check(c) == 0
    assert repair(c) == 0
    assert c.execute("SELECT * FROM crsql_changes").fetchall() == before
    assert c.execute("SELECT crsql_db_version()").fetchone()[0] == v
    close(c)


def test_an_overflowing_col_version_is_repaired_and_stays_repaired():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    assert check(c) == 1
    assert repair(c) == 1
    assert check(c) == 0
    assert changes(c)['v'][0] == MAX
    # room to edit: the next local writes stay in range
    for i in range(3):
        c.execute("UPDATE t SET v = ? WHERE id = 1", (f"local {i}",))
        c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('local 2',)]
    assert check(c) == 0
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
        c.commit()
        assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    else:
        # deleted at the ceiling: a re-insert would need cl 2^62+1
        with pytest.raises(sqlite3.Error, match="causal length"):
            c.execute("INSERT INTO t VALUES (1, 'back', 'again')")
        c.rollback()
    assert check(c) == 0
    close(c)


def test_negative_versions_are_raised_and_republished():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = -5, seq = -2 WHERE col_name = 'v'")
    c.execute("UPDATE t__crsql_clock SET db_version = -7 WHERE col_name = 'w'")
    c.commit()
    assert check(c) == 2
    assert repair(c) == 2
    assert check(c) == 0
    now = c.execute("SELECT crsql_db_version()").fetchone()[0]
    ch = changes(c)
    assert ch['v'] == (0, now, 1)
    assert ch['w'] == (1, now, 1)
    assert ch['-1'] == (1, 3, 0)   # untouched: still SITE_1's
    close(c)


@pytest.mark.parametrize("bad_cl,repaired_cl,alive", [(-2, 2, False), (-3, 1, True)], ids=["even", "odd"])
def test_a_negative_cl_keeps_its_parity_and_a_real_state(bad_cl, repaired_cl, alive):
    """cl 0 means "no row"; a negative cl is raised to the smallest cl with its
    parity, so a deleted row stays deleted."""
    c = node()
    peer_row(c)
    if not alive:
        c.execute("DELETE FROM t WHERE id = 1")
        c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = '-1'", (bad_cl,))
    c.commit()
    assert repair(c) == 1
    assert c.execute("SELECT col_version FROM t__crsql_clock WHERE col_name = '-1'").fetchone()[0] == repaired_cl
    if not alive:
        # an insert at cl 1 is older than the delete: it must not bring the row back
        merge(c, ('t', PK_1, 'v', 'old', 1, 1, SITE_1, 1, 1, '0'))
        c.commit()
        assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    close(c)


def test_a_pinned_site_version_is_brought_back_to_what_the_site_wrote():
    """A forged db_version at the top of the range pinned crsql_db_versions for
    SITE_1. The repair sets it back to the highest in-range version SITE_1's
    remaining clock rows hold, and re-publishes the forged row as its own."""
    c = node()
    peer_row(c)
    c.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = ?", (I64_MAX, SITE_1))
    c.execute("UPDATE t__crsql_clock SET db_version = ? WHERE col_name = 'w'", (I64_MAX,))
    c.commit()
    assert check(c) == 2
    assert repair(c) == 2
    assert c.execute("SELECT db_version FROM crsql_db_versions WHERE site_id = ?", (SITE_1,)).fetchone()[0] == 3
    now = c.execute("SELECT crsql_db_version()").fetchone()[0]
    assert changes(c)['w'] == (1, now, 1)
    close(c)


def pull_by_site(src, dst):
    """The usual pull: per site, everything above what dst has recorded."""
    have = dict(dst.execute("SELECT site_id, db_version FROM crsql_db_versions").fetchall())
    sites = [r[0] for r in src.execute("SELECT DISTINCT site_id FROM crsql_changes")]
    for s in sites:
        merge_all(dst, src.execute(
            "SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > ?", (s, have.get(s, 0))).fetchall())


def test_repaired_rows_reach_peers_that_already_pulled_past_them():
    """A peer that refused the bad change, but took the rest of SITE_1's version
    3, has SITE_1 recorded at 3: a pull from SITE_1 above 3 would never return
    the repaired row. Re-published as the repairing database's own change, it
    arrives."""
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    p = node()
    for ch in c.execute("SELECT * FROM crsql_changes").fetchall():
        try:
            merge(p, ch)
        except sqlite3.Error:
            pass   # the out-of-range 'v' is refused
    p.commit()
    assert p.execute("SELECT db_version FROM crsql_db_versions WHERE site_id = ?", (SITE_1,)).fetchone()[0] == 3
    repair(c)
    pull_by_site(c, p)
    assert p.execute("SELECT * FROM t").fetchall() == c.execute("SELECT * FROM t").fetchall()
    close(c)
    close(p)


def test_an_edit_of_a_value_at_the_ceiling_stays_at_the_ceiling():
    """A merge accepts col_version 2^62. A local edit keeps it at 2^62 rather than
    going past what peers accept; a peer holding the old value at 2^62 settles the
    tie by value, the same way on both sides."""
    c, p = node(), node()
    ceiling = [('t', PK_1, '-1', None, 1, 3, SITE_1, 1, 0, '0'),
               ('t', PK_1, 'v', 'a-old', MAX, 3, SITE_1, 1, 1, '0')]
    merge_all(c, ceiling)
    merge_all(p, ceiling)
    c.execute("UPDATE t SET v = 'z-edited' WHERE id = 1")
    c.commit()
    assert changes(c)['v'][0] == MAX
    assert check(c) == 0
    merge_all(p, c.execute("SELECT * FROM crsql_changes").fetchall())
    merge_all(c, p.execute("SELECT * FROM crsql_changes").fetchall())
    assert p.execute("SELECT * FROM t").fetchall() == c.execute("SELECT * FROM t").fetchall()
    close(c)
    close(p)


def test_a_reinsert_that_would_pass_the_ceiling_is_refused():
    """A row deleted at cl 2^62 can't come back: cl 2^62+1 would be refused by every
    peer. The local INSERT fails with a message, and nothing out of range is written."""
    c = node()
    merge_all(c, [('t', PK_1, '-1', None, MAX, 3, SITE_1, MAX, 0, '0')])
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    with pytest.raises(sqlite3.Error, match="causal length"):
        c.execute("INSERT INTO t VALUES (1, 'back', 'again')")
    c.rollback()
    assert check(c) == 0
    close(c)


def test_a_repaired_cl_republishes_the_whole_row():
    """Every change crsql_changes sends for a row carries the row's cl, so a peer
    refused all of them. Repairing the cl re-publishes the row's columns too, or a
    peer that pulled past them would get the row without its values."""
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = '-1'", (I64_MAX,))
    c.commit()
    p = node()
    for ch in c.execute("SELECT * FROM crsql_changes").fetchall():
        try:
            merge(p, ch)
        except sqlite3.Error:
            pass
    p.commit()
    p.execute("SELECT crsql_set_db_version(?, 3)", (SITE_1,))   # p pulled SITE_1 up to 3
    p.commit()
    assert repair(c) == 1
    pull_by_site(c, p)
    assert p.execute("SELECT * FROM t").fetchall() == c.execute("SELECT * FROM t").fetchall() == [(1, 'x', 'y')]
    close(c)
    close(p)


def test_an_out_of_range_own_db_version_is_repaired(tmp_path):
    """This database's own crsql_db_versions entry out of range: the repair lowers it
    and the versions it gives repaired rows come from the lowered value."""
    path = str(tmp_path / "db")
    c = node(path)
    c.execute("INSERT INTO t VALUES (1, 'a', 'b')")
    c.commit()
    c.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = crsql_site_id()", (I64_MAX - 5,))
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    close(c)
    c = connect(path)
    # read it first, as an app would: the connection now caches the bad value
    assert c.execute("SELECT crsql_db_version()").fetchone()[0] == I64_MAX - 5
    assert check(c) == 2
    assert repair(c) == 2
    assert check(c) == 0
    assert 0 < c.execute("SELECT crsql_db_version()").fetchone()[0] <= MAX
    c.execute("UPDATE t SET v = 'later'")
    c.commit()
    assert check(c) == 0
    close(c)


def test_an_out_of_range_own_entry_alone_is_repaired_and_reloaded(tmp_path):
    """Only this database's crsql_db_versions entry is out of range, no clock row.
    The repair still reloads the version the connection cached, so the next local
    write takes one from the repaired entry."""
    path = str(tmp_path / "db")
    c = node(path)
    c.execute("INSERT INTO t VALUES (1, 'a', 'b')")
    c.commit()
    c.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = crsql_site_id()", (I64_MAX,))
    c.commit()
    close(c)
    c = connect(path)
    assert c.execute("SELECT crsql_db_version()").fetchone()[0] == I64_MAX
    assert check(c) == 1
    assert repair(c) == 1
    c.execute("INSERT INTO t VALUES (2, 'c', 'd')")
    c.commit()
    assert check(c) == 0
    assert c.execute("SELECT crsql_db_version()").fetchone()[0] <= MAX
    close(c)


def test_an_out_of_range_own_entry_is_raised_above_any_real_history(tmp_path):
    """Peers may have pulled this database's changes up to any in-range version.
    Its repaired entry starts at 2^61 at least, so what it re-publishes, and every
    later change, comes after anything they hold."""
    path = str(tmp_path / "db")
    c = node(path)
    c.execute("INSERT INTO t VALUES (1, 'a', 'b')")
    c.commit()
    c.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = crsql_site_id()", (I64_MAX,))
    c.execute("UPDATE t__crsql_clock SET seq = -1 WHERE col_name = 'v'")
    c.commit()
    close(c)
    c = connect(path)
    c.execute("SELECT crsql_db_version()").fetchone()
    assert repair(c) == 2
    assert changes(c)['v'][1] > 1 << 61
    assert c.execute("SELECT crsql_db_version()").fetchone()[0] > 1 << 61
    close(c)


def test_a_sentinel_at_zero_is_found_and_repaired_as_deleted():
    """A sentinel col_version (the row's cl) of 0, which merges now refuse, reads as
    "no row". The check finds it, and the repair makes it 2: deleted."""
    c = node()
    peer_row(c)
    c.execute("DELETE FROM t WHERE id = 1")
    c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = 0 WHERE col_name = '-1'")
    c.commit()
    assert check(c) == 1
    assert repair(c) == 1
    assert c.execute("SELECT col_version FROM t__crsql_clock WHERE col_name = '-1'").fetchone()[0] == 2
    assert c.execute("SELECT DISTINCT cl FROM crsql_changes").fetchall() == [(2,)]
    close(c)


def test_a_repaired_database_syncs_with_a_peer_that_refuses_bad_versions():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.execute("UPDATE t__crsql_clock SET seq = -1 WHERE col_name = 'w'")
    c.commit()
    other = node()
    with pytest.raises(sqlite3.Error):
        merge_all(other, c.execute("SELECT * FROM crsql_changes").fetchall())
    other.rollback()
    repair(c)
    merge_all(other, c.execute("SELECT * FROM crsql_changes").fetchall())
    assert other.execute("SELECT * FROM t").fetchall() == c.execute("SELECT * FROM t").fetchall()
    close(c)
    close(other)


def test_two_replicas_holding_the_same_bad_values_converge_after_repair():
    a, b = node(), node()
    for c in (a, b):
        peer_row(c)
        c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
        c.commit()
        repair(c)
    merge_all(a, b.execute("SELECT * FROM crsql_changes").fetchall())
    merge_all(b, a.execute("SELECT * FROM crsql_changes").fetchall())
    assert a.execute("SELECT * FROM t").fetchall() == b.execute("SELECT * FROM t").fetchall()
    assert check(a) == 0 and check(b) == 0
    close(a)
    close(b)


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
    v = c.execute("SELECT crsql_db_version()").fetchone()[0]
    c.execute("BEGIN")
    assert c.execute("SELECT crsql_repair_versions()").fetchone()[0] == 1
    c.execute("ROLLBACK")
    assert check(c) == 1
    assert c.execute("SELECT crsql_db_version()").fetchone()[0] == v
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
    assert check(c) == 0
    close(c)
