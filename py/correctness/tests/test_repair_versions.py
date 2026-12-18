"""crsql_check_versions() and crsql_repair_versions(): a database that holds
versions outside what merges accept (0..=2^62), merged before merges refused
them.

A col_version or cl near i64::MAX makes the next local UPDATE (or DELETE)
overflow; a db_version there pins crsql_db_versions for its site; and peers
refuse every change the database sends for those rows. The tests write the bad
values straight into the clock tables, as such a database holds them.

No real history comes near 2^61, so a col_version or cl above it can only come
from a hostile or corrupt change, and the check counts it too. The repair
demotes such a value: a col_version to 0 and a cl to 1 or 2 (its parity), so
any honest value a peer holds wins again, and re-publishes every repaired row
as this database's own change at a new db_version, so peers that refused the
original pick the repaired row up. It forgets every crsql_received range, so
pulls by the safe rule fetch everything again, honest values included. Local
writes never go past 2^62: an edit of a column at 2^62, or a re-insert that
would push cl past it, is refused with a message.
"""
import pytest
import sqlite3

from crsql_correctness import connect, close

MAX = 1 << 62          # the most a merge accepts
SUSPECT = 1 << 61      # no real history gets here: above it the check counts a col_version or cl as damage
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


def release(c):
    n = c.execute("SELECT crsql_release_repaired()").fetchone()[0]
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


def test_an_overflowing_col_version_is_demoted_and_stays_repaired():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    assert check(c) == 1
    assert repair(c) == 1
    release(c)  # no peer holds an honest value to pull first
    assert check(c) == 0
    assert changes(c)['v'][0] == 0
    # room to edit: the next local writes stay in range
    for i in range(3):
        c.execute("UPDATE t SET v = ? WHERE id = 1", (f"local {i}",))
        c.commit()
    assert c.execute("SELECT v FROM t").fetchall() == [('local 2',)]
    assert check(c) == 0
    close(c)


@pytest.mark.parametrize("bad_cl,alive", [
    (I64_MAX, True), (I64_MAX - 1, False), (MAX - 1, True), (MAX, False), (SUSPECT + 1, True),
], ids=["odd", "even", "odd_at_ceiling", "even_at_ceiling", "odd_suspect"])
def test_a_cl_above_any_real_history_is_demoted_or_forgotten(bad_cl, alive):
    """An odd cl (alive) becomes 1, which every honest state of the row ties or
    beats. An even one (deleted) can't go low enough: cl 2 would still beat an
    honest live row at cl 1, so the repair forgets the row's state instead (no
    sentinel; the row is deleted here and has no column clocks), and pulls fetch
    the honest state again. Either way the row can be deleted and re-inserted."""
    c = node()
    peer_row(c)
    if not alive:
        c.execute("DELETE FROM t WHERE id = 1")
        c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = '-1'", (bad_cl,))
    c.commit()
    assert check(c) == 1
    assert repair(c) == 1
    release(c)  # no peer holds an honest value to pull first
    cl = c.execute("SELECT col_version FROM t__crsql_clock WHERE col_name = '-1'").fetchall()
    assert cl == ([(1,)] if alive else [])
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == (1 if alive else 0)
    if alive:
        c.execute("DELETE FROM t WHERE id = 1")
        c.commit()
        assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    c.execute("INSERT INTO t VALUES (1, 'back', 'again')")
    c.commit()
    assert c.execute("SELECT * FROM t").fetchall() == [(1, 'back', 'again')]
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


def test_an_edit_of_a_column_a_peer_put_at_the_ceiling_is_refused_until_repaired():
    """A merge accepts col_version 2^62. Past it peers refuse the edit, and held
    at it the edit would tie and could lose to the hostile value by value. The
    edit is refused with a message; the check counts the column, and after the
    repair the edit goes through and wins."""
    c, p = node(), node()
    ceiling = [('t', PK_1, '-1', None, 1, 3, SITE_1, 1, 0, '0'),
               ('t', PK_1, 'v', 'z-hostile', MAX, 3, SITE_1, 1, 1, '0')]
    merge_all(c, ceiling)
    merge_all(p, ceiling)
    with pytest.raises(sqlite3.Error, match="crsql_repair_versions"):
        c.execute("UPDATE t SET v = 'a-edited' WHERE id = 1")
    c.rollback()
    assert c.execute("SELECT v FROM t").fetchall() == [('z-hostile',)]
    assert check(c) == 1 and check(p) == 1
    repair(c)
    release(c)  # no peer holds an honest value to pull first
    repair(p)
    release(p)  # no peer holds an honest value to pull first
    c.execute("UPDATE t SET v = 'a-edited' WHERE id = 1")
    c.commit()
    merge_all(p, c.execute("SELECT * FROM crsql_changes").fetchall())
    merge_all(c, p.execute("SELECT * FROM crsql_changes").fetchall())
    assert p.execute("SELECT v FROM t").fetchall() == c.execute("SELECT v FROM t").fetchall() == [('a-edited',)]
    close(c)
    close(p)


def test_a_reinsert_that_would_pass_the_ceiling_is_refused_until_repaired():
    """A row deleted at cl 2^62 can't come back: cl 2^62+1 would be refused by every
    peer. The local INSERT fails with a message pointing at the repair, nothing out
    of range is written, and the check counts the row; after the repair it comes back."""
    c = node()
    merge_all(c, [('t', PK_1, '-1', None, MAX, 3, SITE_1, MAX, 0, '0')])
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    with pytest.raises(sqlite3.Error, match="causal length.*crsql_repair_versions"):
        c.execute("INSERT INTO t VALUES (1, 'back', 'again')")
    c.rollback()
    assert check(c) == 1
    repair(c)
    release(c)  # no peer holds an honest value to pull first
    c.execute("INSERT INTO t VALUES (1, 'back', 'again')")
    c.commit()
    assert c.execute("SELECT * FROM t").fetchall() == [(1, 'back', 'again')]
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
    release(c)  # no peer holds an honest value to pull first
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
    release(c)  # no peer holds an honest value to pull first
    c.execute("UPDATE u SET b = 2")
    c.execute("UPDATE t SET v = 'z'")
    c.commit()
    assert check(c) == 0
    close(c)


@pytest.mark.parametrize("bad_cl,in_table,repaired_cl", [
    (0, True, 1), (-2, True, 1), (0, False, 2), (-3, False, 2),
], ids=["zero_live", "negative_even_live", "zero_deleted", "negative_odd_deleted"])
def test_a_sentinel_below_one_is_repaired_to_what_the_table_holds(bad_cl, in_table, repaired_cl):
    """Below 1 a cl's parity says nothing (0 reads as "no row"). Whether the row
    is in the table decides: 1 (alive) if it is, 2 (deleted) if not. A peer that
    syncs ends up with the same row."""
    c = node()
    peer_row(c)
    if not in_table:
        c.execute("DELETE FROM t WHERE id = 1")
        c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = '-1'", (bad_cl,))
    c.commit()
    assert repair(c) == 1
    assert c.execute("SELECT col_version FROM t__crsql_clock WHERE col_name = '-1'").fetchone()[0] == repaired_cl
    assert c.execute("SELECT DISTINCT cl FROM crsql_changes").fetchall() == [(repaired_cl,)]
    p = node()
    peer_row(p)
    merge_all(p, c.execute("SELECT * FROM crsql_changes").fetchall())
    assert p.execute("SELECT * FROM t").fetchall() == c.execute("SELECT * FROM t").fetchall()
    close(c)
    close(p)


def reopened_with_own_entry(tmp_path, own, setup=()):
    """A database whose own crsql_db_versions entry is `own`, reopened so the
    connection reads it from disk."""
    path = str(tmp_path / "db")
    c = node(path)
    c.execute("INSERT INTO t VALUES (1, 'a', 'b')")
    c.commit()
    for sql in setup:
        c.execute(sql)
    c.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = crsql_site_id()", (own,))
    c.commit()
    close(c)
    c = connect(path)
    c.isolation_level = None
    return c


@pytest.mark.parametrize("own", [MAX, -10, I64_MAX], ids=["at_ceiling", "negative", "i64_max"])
def test_a_local_write_is_refused_when_its_db_version_would_be_out_of_range(tmp_path, own):
    """A local write takes this database's db_version plus 1. Outside 1..=2^62
    peers refuse every change it would publish, so the write is refused instead."""
    c = reopened_with_own_entry(tmp_path, own)
    with pytest.raises(sqlite3.Error, match="outside 1 to"):
        c.execute("INSERT INTO t VALUES (2, 'c', 'd')")
    assert not c.in_transaction
    assert c.execute("SELECT count(*) FROM t__crsql_clock WHERE db_version != 1").fetchone()[0] == 0
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    close(c)


def test_a_repair_with_no_version_left_says_so_and_leaves_no_transaction(tmp_path):
    """This database's own changes already reach 2^62 and its entry is past it:
    the repair has no version to re-publish under. It says why, and an
    autocommit call leaves no transaction behind."""
    c = reopened_with_own_entry(tmp_path, MAX + 5, setup=(
        f"UPDATE t__crsql_clock SET db_version = {MAX} WHERE col_name = 'w'",
        f"UPDATE t__crsql_clock SET col_version = {I64_MAX} WHERE col_name = 'v'",
    ))
    with pytest.raises(sqlite3.Error, match="outside 1 to"):
        c.execute("SELECT crsql_repair_versions()").fetchone()
    assert not c.in_transaction
    assert check(c) == 2
    close(c)


@pytest.mark.parametrize("in_callers_tx", [False, True], ids=["autocommit", "callers_transaction"])
def test_a_repair_that_fails_part_way_undoes_itself(tmp_path, in_callers_tx):
    """A repair that fails after taking a db_version undoes all of it: an
    autocommit call leaves no transaction open, a caller's transaction can still
    commit, and the connection goes back to the version on disk."""
    c = reopened_with_own_entry(tmp_path, MAX + 5, setup=(
        f"UPDATE t__crsql_clock SET col_version = {I64_MAX} WHERE col_name = 'v'",
        "CREATE TRIGGER refuse_repair BEFORE UPDATE ON t__crsql_clock BEGIN SELECT RAISE(ABORT, 'no'); END",
    ))
    if in_callers_tx:
        c.execute("BEGIN")
    with pytest.raises(sqlite3.Error):
        c.execute("SELECT crsql_repair_versions()").fetchone()
    assert c.in_transaction == in_callers_tx
    # the own entry is still out of range on disk, so a local write is refused
    with pytest.raises(sqlite3.Error, match="outside 1 to"):
        c.execute("INSERT INTO t VALUES (2, 'c', 'd')")
    if in_callers_tx:
        c.execute("COMMIT")
    assert not c.in_transaction
    assert check(c) == 2
    close(c)


@pytest.mark.parametrize("cv,counted", [(SUSPECT, False), (SUSPECT + 1, True), (MAX, True)],
                         ids=["at_threshold", "above_threshold", "at_ceiling"])
def test_the_check_counts_a_col_version_above_any_real_history(cv, counted):
    c = node()
    merge_all(c, [('t', PK_1, '-1', None, 1, 3, SITE_1, 1, 0, '0'),
                  ('t', PK_1, 'v', 'x', cv, 3, SITE_1, 1, 1, '0')])
    assert check(c) == (1 if counted else 0)
    close(c)


def through(c, site):
    return c.execute("SELECT crsql_received_through(?)", (site,)).fetchone()[0]


def safe_pull(dst, src, site):
    """The rule (README, Syncing Safely). A database's own site is pulled whole
    above its own number: nothing is recorded for it, so the source's number
    does not bound it."""
    after, upto = through(dst, site), through(src, site)
    if site == dst.execute("SELECT crsql_site_id()").fetchone()[0]:
        upto = MAX
    merge_all(dst, src.execute("SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > ? "
                               "AND db_version <= ?", (site, after, upto)).fetchall())
    own = dst.execute("SELECT crsql_site_id()").fetchone()[0]
    if upto > after and site != own:
        dst.execute("SELECT crsql_received(?, ?, ?)", (site, after, upto))
        dst.commit()


@pytest.mark.parametrize("bad_cv", [I64_MAX, MAX, SUSPECT + 5], ids=["overflow", "ceiling", "suspect"])
def test_after_a_repair_the_honest_value_comes_back(bad_cv):
    """SITE_1 wrote v = 'honest' at col_version 2, which c and p both pulled. A
    hostile change (from SITE_2) then reached c alone. The repair demotes it and
    forgets what c received, so c's next pulls by the safe rule fetch
    everything again: the honest value wins on both sides."""
    site_2 = bytes.fromhex("00000000000000000000000000000002")
    origin, c, p = node(), node(), node()
    for x in (origin, c, p):
        x.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    origin.execute("INSERT INTO t VALUES (1, 'first', 'w')")
    origin.commit()
    origin.execute("UPDATE t SET v = 'honest' WHERE id = 1")
    origin.commit()
    o = origin.execute("SELECT crsql_site_id()").fetchone()[0]
    safe_pull(c, origin, o)
    safe_pull(p, origin, o)
    c.execute("UPDATE t SET v = 'hostile'")
    c.execute("UPDATE t__crsql_clock SET col_version = ?, site_id = "
              "(SELECT ordinal FROM crsql_site_id WHERE site_id = ?) WHERE col_name = 'v'", (bad_cv, o))
    c.commit()
    assert repair(c) == 1
    assert through(c, o) == 0
    for site in (o, c.execute("SELECT crsql_site_id()").fetchone()[0]):
        safe_pull(c, p, site)
        safe_pull(p, c, site)
    assert c.execute("SELECT v FROM t").fetchall() == p.execute("SELECT v FROM t").fetchall() == [('honest',)]
    for x in (origin, c, p):
        close(x)


def test_a_row_frozen_by_a_hostile_cl_is_unfrozen_on_every_replica():
    """A hostile peer deletes a row at cl 2^62 on two replicas. Neither can re-insert
    it. Both repair, the same way, and the row can be re-inserted and syncs."""
    a, b = node(), node()
    for c in (a, b):
        peer_row(c)
        merge_all(c, [('t', PK_1, '-1', None, MAX, 4, SITE_1, MAX, 0, '0')])
        with pytest.raises(sqlite3.Error, match="causal length"):
            c.execute("INSERT INTO t VALUES (1, 'back', 'again')")
        c.rollback()
        repair(c)
        release(c)  # no peer holds an honest value to pull first
    a.execute("INSERT INTO t VALUES (1, 'back', 'again')")
    a.commit()
    merge_all(b, a.execute("SELECT * FROM crsql_changes").fetchall())
    merge_all(a, b.execute("SELECT * FROM crsql_changes").fetchall())
    assert a.execute("SELECT * FROM t").fetchall() == b.execute("SELECT * FROM t").fetchall() == [(1, 'back', 'again')]
    close(a)
    close(b)


def test_a_repair_of_a_clock_row_forgets_what_was_received():
    c = node()
    c.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    peer_row(c)
    c.execute("SELECT crsql_received(?, 0, 3)", (SITE_1,))
    c.commit()
    assert through(c, SITE_1) == 3
    c.execute("UPDATE crsql_db_versions SET db_version = -1 WHERE site_id = ?", (SITE_1,))
    c.commit()
    assert repair(c) == 1          # only a crsql_db_versions entry: nothing to fetch again
    assert through(c, SITE_1) == 3
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    assert repair(c) == 1
    assert through(c, SITE_1) == 0
    close(c)


def test_a_hostile_delete_loses_to_the_honest_row_after_the_repair():
    """A hostile peer deletes a row at a cl only an attack produces. The honest
    replica never took it; the victim did. After the victim's repair and a pull
    of everything, both hold the honest row."""
    honest, victim = node(), node()
    for c in (honest, victim):
        c.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    honest.execute("INSERT INTO t VALUES (1, 'keep me', 'w')")
    honest.commit()
    h = honest.execute("SELECT crsql_site_id()").fetchone()[0]
    safe_pull(victim, honest, h)
    merge_all(victim, [('t', PK_1, '-1', None, MAX, 9, SITE_1, MAX, 0, '0')])
    assert victim.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    assert repair(victim) == 1
    me = victim.execute("SELECT crsql_site_id()").fetchone()[0]
    for site in (h, me, SITE_1):
        safe_pull(victim, honest, site)
        safe_pull(honest, victim, site)
    assert honest.execute("SELECT * FROM t").fetchall() == victim.execute("SELECT * FROM t").fetchall() \
        == [(1, 'keep me', 'w')]
    close(honest)
    close(victim)


def busy_file(tmp_path, setup=()):
    """A rollback-journal database, in autocommit, and another connection
    holding a read lock: committing a write gets BUSY."""
    path = str(tmp_path / "db")
    c = node(path)
    c.execute("PRAGMA journal_mode=DELETE")
    c.execute("INSERT INTO t VALUES (1, 'a', 'b')")
    c.commit()
    for sql in setup:
        c.execute(sql)
    c.commit()
    c.isolation_level = None
    c.execute("PRAGMA busy_timeout=0")
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT * FROM t").fetchall()
    return c, reader


@pytest.mark.parametrize("call", ["crsql_repair_versions()", "crsql_resite()"])
def test_a_repair_or_resite_that_cannot_commit_leaves_no_transaction(tmp_path, call):
    bad = (f"UPDATE t__crsql_clock SET col_version = {SUSPECT + 5} WHERE col_name = 'v'",)
    c, reader = busy_file(tmp_path, setup=bad if "repair" in call else ())
    with pytest.raises(sqlite3.Error):
        c.execute(f"SELECT {call}").fetchone()
    assert not c.in_transaction
    reader.execute("COMMIT")
    reader.close()
    c.execute("INSERT INTO t VALUES (2, 'c', 'd')")
    assert not c.in_transaction
    other = sqlite3.connect(str(tmp_path / "db"))
    assert other.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    other.close()
    close(c)


# The repair marks what it changed: a demoted column, and a row whose cl it
# repaired or forgot. Until crsql_release_repaired() a local write to a marked
# column or row is refused: the honest value is still on its way, and an edit
# made now competes with it by col_version (or cl), so either could win. A
# project releases the marks after it has pulled from its peers by the
# crsql_received rule. Merges still reach the marked cells.

def demoted_column(c):
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    assert repair(c) == 1


def repaired_cl(c, alive):
    peer_row(c)
    if not alive:
        c.execute("DELETE FROM t WHERE id = 1")
        c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = '-1'",
              (SUSPECT + 1 if alive else SUSPECT + 2,))
    c.commit()
    assert repair(c) == 1


def refused(c, sql):
    with pytest.raises(sqlite3.Error, match="crsql_release_repaired"):
        c.execute(sql)
    c.rollback()


def test_a_repaired_column_cannot_be_edited_until_released():
    c = node()
    demoted_column(c)
    refused(c, "UPDATE t SET v = 'early' WHERE id = 1")
    c.execute("UPDATE t SET w = 'another column' WHERE id = 1")
    c.commit()
    assert release(c) == 1
    c.execute("UPDATE t SET v = 'late' WHERE id = 1")
    c.commit()
    assert c.execute("SELECT v, w FROM t").fetchall() == [('late', 'another column')]
    assert release(c) == 0
    close(c)


def test_the_pull_after_a_repair_reaches_a_marked_column():
    c = node()
    demoted_column(c)
    merge_all(c, [('t', PK_1, 'v', 'honest', 2, 4, SITE_1, 1, 3, '0')])
    assert c.execute("SELECT v FROM t").fetchall() == [('honest',)]
    refused(c, "UPDATE t SET v = 'early' WHERE id = 1")
    close(c)


def test_a_row_whose_cl_was_repaired_cannot_be_written_until_released():
    c = node()
    repaired_cl(c, alive=True)
    refused(c, "DELETE FROM t WHERE id = 1")
    refused(c, "UPDATE t SET w = 'early' WHERE id = 1")
    refused(c, "UPDATE t SET id = 2 WHERE id = 1")
    assert release(c) == 1
    c.execute("DELETE FROM t WHERE id = 1")
    c.commit()
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    close(c)


def test_a_row_whose_hostile_delete_was_forgotten_cannot_be_inserted_until_released():
    c = node()
    repaired_cl(c, alive=False)
    refused(c, "INSERT INTO t VALUES (1, 'early', 'w')")
    c.execute("INSERT INTO t VALUES (2, 'another row', 'w')")
    c.commit()
    assert release(c) == 1
    c.execute("INSERT INTO t VALUES (1, 'late', 'w')")
    c.commit()
    assert c.execute("SELECT id, v FROM t ORDER BY id").fetchall() == [(1, 'late'), (2, 'another row')]
    close(c)


def test_the_marks_hold_for_every_connection_to_the_file(tmp_path):
    path = str(tmp_path / "db")
    c = node(path)
    demoted_column(c)
    d = connect(path)
    refused(d, "UPDATE t SET v = 'early' WHERE id = 1")
    assert release(d) == 1
    c.execute("UPDATE t SET v = 'late' WHERE id = 1")
    c.commit()
    close(c)
    close(d)


def test_a_repair_rolled_back_marks_nothing():
    c = node()
    peer_row(c)
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    c.execute("BEGIN")
    c.execute("SELECT crsql_repair_versions()").fetchone()
    c.rollback()
    assert release(c) == 0
    close(c)


def test_marks_hold_through_a_table_made_a_crr_again():
    """crsql_as_table keeps the demoted clocks for crsql_as_crr, so it keeps
    the marks too: an edit before the release would still compete with the
    honest value. The marks name rows by primary key, so they follow rows
    whose keys crsql_as_crr numbers anew."""
    c = node()
    for i in (1, 2, 3):
        c.execute("INSERT INTO t VALUES (?, 'a', 'b')", (i,))
    c.execute("DELETE FROM t WHERE id = 1")
    c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v' AND key = "
              "(SELECT __crsql_key FROM t__crsql_pks WHERE id = 3)", (I64_MAX,))
    c.commit()
    assert repair(c) == 1
    c.execute("SELECT crsql_as_table('t')")
    c.execute("SELECT crsql_as_crr('t')")
    c.commit()
    refused(c, "UPDATE t SET v = 'early' WHERE id = 3")
    c.execute("UPDATE t SET v = 'fine' WHERE id = 2")
    c.commit()
    assert release(c) == 1
    c.execute("UPDATE t SET v = 'late' WHERE id = 3")
    c.commit()
    close(c)


def test_a_primary_key_change_drops_the_marks_with_the_history():
    """A crsql_commit_alter that changes the primary key starts the table's
    history over; marks naming rows by the old key go with it."""
    c = node()
    for i in (1, 2, 3):
        c.execute("INSERT INTO t VALUES (?, 'a', 'b')", (i,))
    c.commit()
    c.execute("UPDATE t__crsql_clock SET col_version = ? WHERE col_name = 'v'", (I64_MAX,))
    c.commit()
    assert repair(c) == 3
    c.execute("SELECT crsql_begin_alter('t')")
    c.execute("CREATE TABLE t2 (id INTEGER NOT NULL, k TEXT NOT NULL DEFAULT 'k', v, w, PRIMARY KEY (id, k))")
    c.execute("INSERT INTO t2 (id, v, w) SELECT id, v, w FROM t")
    c.execute("DROP TABLE t")
    c.execute("ALTER TABLE t2 RENAME TO t")
    c.execute("SELECT crsql_commit_alter('t')")
    c.commit()
    c.execute("UPDATE t SET v = 'edited'")
    c.commit()
    assert release(c) == 0
    close(c)


def test_the_marks_ignore_the_case_of_the_table_name():
    c = node()
    demoted_column(c)
    refused(c, "UPDATE T SET v = 'early' WHERE id = 1")
    c.execute("SELECT crsql_as_table('T')")
    c.execute("SELECT crsql_as_crr('t')")
    c.commit()
    refused(c, "UPDATE t SET v = 'early' WHERE id = 1")
    close(c)


def test_a_row_the_repair_forgot_comes_back_after_its_key_is_rebuilt():
    """The repair forgets a row a hostile delete froze, keeping only its key.
    crsql_as_table and crsql_as_crr rebuild the keys from clock rows, so the
    key goes; the row's mark stays, and the pull of this database's own site
    that brings the row back is not taken for a copy's change."""
    c, p = node(), node()
    for x in (c, p):
        x.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    c.execute("INSERT INTO t VALUES (1, 'honest', 'w')")
    c.commit()
    me = c.execute("SELECT crsql_site_id()").fetchone()[0]
    safe_pull(p, c, me)
    merge_all(c, [('t', PK_1, '-1', None, SUSPECT + 2, 1, SITE_1, SUSPECT + 2, 0, '0')])
    assert repair(c) == 1
    c.execute("SELECT crsql_as_table('t')")
    c.execute("SELECT crsql_as_crr('t')")
    c.commit()
    safe_pull(c, p, me)
    assert c.execute("SELECT * FROM t").fetchall() == [(1, 'honest', 'w')]
    close(c)
    close(p)


def test_after_a_repair_the_honest_value_this_database_wrote_comes_back():
    """c wrote v = 'honest', which p pulled. A hostile change then reached c
    alone. The honest value is c's own change, so only a pull of c's own site
    brings it back: until crsql_release_repaired(), crsql_received_through of
    c's own site is 0 on c, and the rule pulls it from every peer again."""
    c, p = node(), node()
    for x in (c, p):
        x.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    c.execute("INSERT INTO t VALUES (1, 'first', 'w')")
    c.commit()
    c.execute("UPDATE t SET v = 'honest' WHERE id = 1")
    c.commit()
    me = c.execute("SELECT crsql_site_id()").fetchone()[0]
    safe_pull(p, c, me)
    merge_all(c, [('t', PK_1, 'v', 'hostile', SUSPECT + 5, 1, SITE_1, 1, 0, '0')])
    assert repair(c) == 1
    assert through(c, me) == 0
    for site in (me, SITE_1):
        safe_pull(c, p, site)
        safe_pull(p, c, site)
    assert c.execute("SELECT v FROM t").fetchall() == p.execute("SELECT v FROM t").fetchall() == [('honest',)]
    release(c)
    assert through(c, me) == c.execute("SELECT crsql_db_version()").fetchone()[0]
    close(c)
    close(p)


def test_a_value_this_database_wrote_comes_back_from_a_peer_that_repaired_too():
    """c wrote v = 'honest', which p pulled. A hostile change reached each of
    them, for a different column. Both repair, and p forgets what it received,
    so it offers none of c's history by its numbers; c pulls its own site from
    p whole and gets its value back."""
    c, p = node(), node()
    for x in (c, p):
        x.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    c.execute("INSERT INTO t VALUES (1, 'honest', 'w')")
    c.commit()
    me = c.execute("SELECT crsql_site_id()").fetchone()[0]
    safe_pull(p, c, me)
    merge_all(c, [('t', PK_1, 'v', 'hostile', SUSPECT + 5, 1, SITE_1, 1, 0, '0')])
    merge_all(p, [('t', PK_1, 'w', 'hostile', SUSPECT + 5, 2, SITE_1, 1, 0, '0')])
    assert repair(c) == 1 and repair(p) == 1
    assert through(p, me) == 0
    for site in (me, p.execute("SELECT crsql_site_id()").fetchone()[0], SITE_1):
        safe_pull(c, p, site)
        safe_pull(p, c, site)
    release(c)
    release(p)
    for site in (me, p.execute("SELECT crsql_site_id()").fetchone()[0], SITE_1):
        safe_pull(c, p, site)
        safe_pull(p, c, site)
    assert c.execute("SELECT v, w FROM t").fetchall() == p.execute("SELECT v, w FROM t").fetchall() \
        == [('honest', 'w')]
    close(c)
    close(p)
