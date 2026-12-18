"""Copies of a database: a restored backup, or a .db synced as a file, keeps the
original's site_id. Two databases then write under one site_id and reuse its
db_versions: a peer that holds one's change at a version never pulls the
other's.

A merge of a change from this database's own site_id at a db_version past its
own is refused with an error that says so. crsql_resite() gives a database a
new site_id and re-publishes everything it wrote under it, at versions 1..k in
their old order, so peers pull all of it again. It forgets what it recorded
about the old site_id, so it pulls the old site_id's history again too.
"""
import shutil
import sqlite3

import pytest

from crsql_correctness import connect, close

MAX = 1 << 62


def node(path=":memory:"):
    c = connect(path)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("CREATE TABLE u (a TEXT NOT NULL, b INTEGER NOT NULL, w, PRIMARY KEY (a, b))")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("SELECT crsql_as_crr('u')")
    c.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    c.commit()
    return c


def site(c):
    return c.execute("SELECT crsql_site_id()").fetchone()[0]


def version(c):
    return c.execute("SELECT crsql_db_version()").fetchone()[0]


def through(c, s):
    return c.execute("SELECT crsql_received_through(?)", (s,)).fetchone()[0]


def resite(c):
    new = c.execute("SELECT crsql_resite()").fetchone()[0]
    c.commit()
    return new


def pull(dst, src, s):
    """The safe pull rule (see test_received.py)."""
    after, upto = through(dst, s), through(src, s)
    for r in src.execute("SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > ? AND db_version <= ?",
                         (s, after, upto)).fetchall():
        dst.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    if upto > after:
        dst.execute("SELECT crsql_received(?, ?, ?)", (s, after, upto))
    dst.commit()


def known_sites(*cs):
    out = set()
    for c in cs:
        out.update(r[0] for r in c.execute("SELECT site_id FROM crsql_site_id"))
    return out


def heal(*cs):
    for _ in range(4):
        for dst in cs:
            for src in cs:
                if src is dst:
                    continue
                for s in known_sites(*cs):
                    if s != site(dst):
                        pull(dst, src, s)


def state(c):
    return (c.execute("SELECT * FROM t ORDER BY id").fetchall(),
            c.execute("SELECT * FROM u ORDER BY a, b").fetchall())


def copy_of(c, path, tmp_path, name):
    c.commit()
    close(c)
    shutil.copy(path, tmp_path / name)
    return connect(path), connect(str(tmp_path / name))


def test_a_copy_that_falls_behind_is_told_it_is_a_copy(tmp_path):
    path = str(tmp_path / "a")
    a = node(path)
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a, copy = copy_of(a, path, tmp_path, "copy")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    a.commit()
    rows = a.execute("SELECT * FROM crsql_changes WHERE db_version > 1").fetchall()
    with pytest.raises(sqlite3.Error, match="copy.*crsql_resite"):
        copy.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows[0])
    copy.rollback()
    assert copy.execute("SELECT * FROM t").fetchall() == [(1, 'one')]
    close(a)
    close(copy)


def test_its_own_changes_sent_back_are_not_a_copy():
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    for r in a.execute("SELECT * FROM crsql_changes").fetchall():
        a.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    a.commit()
    assert a.execute("SELECT * FROM t").fetchall() == [(1, 'one')]
    close(a)


def test_resite_republishes_what_it_wrote_under_a_new_site_id_in_order():
    a, peer = node(), node()
    peer.execute("INSERT INTO t VALUES (100, 'peer')")
    peer.commit()
    pull(a, peer, site(peer))
    for i in range(5):
        a.execute("INSERT INTO t VALUES (?, ?)", (i, f"v{i}"))
        a.execute("INSERT INTO u VALUES (?, ?, ?)", (str(i), i, i))
        a.commit()
    a.execute("UPDATE t SET v = 'again' WHERE id = 0")  # leaves version 1 with only u's row
    a.commit()
    old = site(a)
    before = a.execute("SELECT \"table\", pk, cid, val, col_version, db_version, seq, cl FROM crsql_changes "
                       "WHERE site_id = ? ORDER BY db_version, seq", (old,)).fetchall()
    new = resite(a)
    assert new == site(a) and new != old and len(new) == 16
    after = a.execute("SELECT \"table\", pk, cid, val, col_version, db_version, seq, cl FROM crsql_changes "
                      "WHERE site_id = ? ORDER BY db_version, seq", (new,)).fetchall()
    # the same changes, the same grouping and order, versions renumbered from 1
    olds = sorted({r[5] for r in before})
    renumber = {v: i + 1 for i, v in enumerate(olds)}
    assert after == [r[:5] + (renumber[r[5]],) + r[6:] for r in before]
    assert version(a) == len(olds)
    assert a.execute("SELECT count(*) FROM crsql_changes WHERE site_id = ?", (old,)).fetchone()[0] == 0
    # what it merged from others keeps their site_id
    assert a.execute("SELECT count(*) FROM crsql_changes WHERE site_id = ?", (site(peer),)).fetchone()[0] > 0
    # the old site_id is a stranger now: nothing recorded about it
    assert a.execute("SELECT count(*) FROM crsql_db_versions WHERE site_id = ?", (old,)).fetchone()[0] == 0
    assert through(a, old) == 0
    a.execute("INSERT INTO t VALUES (50, 'later')")
    a.commit()
    assert a.execute("SELECT db_version, site_id FROM crsql_changes WHERE pk = crsql_pack_columns(50)").fetchone() \
        == (len(olds) + 1, new)
    close(a)
    close(peer)


def test_a_copy_resited_after_both_wrote_converges_with_everyone(tmp_path):
    path = str(tmp_path / "a")
    a = node(path)
    peer = node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a, copy = copy_of(a, path, tmp_path, "copy")
    # both write under the same site_id, at the same db_versions
    a.execute("INSERT INTO t VALUES (2, 'from a')")
    a.commit()
    copy.execute("INSERT INTO t VALUES (3, 'from copy')")
    copy.commit()
    copy.execute("INSERT INTO u VALUES ('x', 1, 'copy again')")
    copy.commit()
    # the peer took the copy's version 2 under the shared site_id
    pull(peer, copy, site(copy))
    # the original learns from the copy's version 3 that it is a copy too, or
    # rather that one exists: resite both
    with pytest.raises(sqlite3.Error, match="copy"):
        pull(a, copy, site(copy))
    a.rollback()
    resite(copy)
    resite(a)
    heal(a, copy, peer)
    assert state(a) == state(copy) == state(peer)
    assert dict(state(a)[0]) == {1: 'one', 2: 'from a', 3: 'from copy'}
    for c in (a, copy, peer):
        close(c)


def test_resite_brings_back_a_database_whose_own_versions_reached_the_ceiling(tmp_path):
    path = str(tmp_path / "a")
    a = node(path)
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a.execute("UPDATE t__crsql_clock SET db_version = ?", (MAX,))
    a.execute("UPDATE crsql_db_versions SET db_version = ? WHERE site_id = crsql_site_id()", (MAX,))
    a.commit()
    close(a)
    a = connect(path)
    with pytest.raises(sqlite3.Error, match="crsql_resite"):
        a.execute("INSERT INTO t VALUES (2, 'two')")
    a.rollback()
    resite(a)
    assert version(a) == 1
    a.execute("INSERT INTO t VALUES (2, 'two')")
    a.commit()
    assert version(a) == 2
    assert a.execute("SELECT crsql_check_versions()").fetchone()[0] == 0
    close(a)


def test_resite_refuses_inside_a_transaction_that_already_wrote():
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    with pytest.raises(sqlite3.Error, match="transaction"):
        a.execute("SELECT crsql_resite()")
    a.rollback()
    close(a)


def test_resite_refuses_versions_out_of_range():
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a.execute("UPDATE t__crsql_clock SET db_version = -4")
    a.commit()
    old = site(a)
    with pytest.raises(sqlite3.Error, match="crsql_repair_versions"):
        a.execute("SELECT crsql_resite()")
    a.rollback()
    assert site(a) == old
    close(a)


def test_another_connection_to_the_file_follows_the_new_site_id(tmp_path):
    path = str(tmp_path / "a")
    a = node(path)
    b = connect(path)
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    assert site(b) == site(a)
    new = resite(a)
    assert site(b) == new
    b.execute("INSERT INTO t VALUES (2, 'two')")
    b.commit()
    a.execute("INSERT INTO t VALUES (3, 'three')")
    a.commit()
    rows = a.execute("SELECT pk, db_version, site_id FROM crsql_changes WHERE cid = 'v' ORDER BY db_version").fetchall()
    assert [r[1] for r in rows] == [1, 2, 3]
    assert {r[2] for r in rows} == {new}
    close(a)
    close(b)


def test_a_failed_resite_changes_nothing(tmp_path):
    path = str(tmp_path / "a")
    a = node(path)
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a.execute("UPDATE crsql_db_versions SET db_version = 9 WHERE site_id = crsql_site_id()")
    a.execute("UPDATE t__crsql_clock SET db_version = 9")
    a.execute("CREATE TRIGGER refuse BEFORE UPDATE ON t__crsql_clock BEGIN SELECT RAISE(ABORT, 'no'); END")
    a.commit()
    close(a)
    a = connect(path)
    old = site(a)
    before = a.execute("SELECT * FROM crsql_changes").fetchall()
    a.isolation_level = None
    with pytest.raises(sqlite3.Error):
        a.execute("SELECT crsql_resite()").fetchone()
    assert not a.in_transaction
    assert site(a) == old
    assert a.execute("SELECT * FROM crsql_changes").fetchall() == before
    a.execute("INSERT INTO t VALUES (2, 'two')")
    assert version(a) == 10
    close(a)


@pytest.mark.parametrize("undo", ["ROLLBACK", "ROLLBACK TO sp"], ids=["rollback", "rollback_to"])
def test_a_resite_rolled_back_leaves_the_old_site_id(undo):
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    old = site(a)
    a.isolation_level = None
    a.execute("BEGIN")
    a.execute("SAVEPOINT sp")
    new = a.execute("SELECT crsql_resite()").fetchone()[0]
    assert site(a) == new != old
    a.execute(undo)
    assert site(a) == old
    if a.in_transaction:
        a.execute("COMMIT")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    assert {r[0] for r in a.execute("SELECT site_id FROM crsql_changes")} == {old}
    assert version(a) == 2
    close(a)


def pull_own_site_from_zero(dst, src):
    """The copy check: this database's own site's whole history from a source.
    Its own changes coming back are fine; ones it never wrote are a copy's."""
    for r in src.execute("SELECT * FROM crsql_changes WHERE site_id = ?", (site(dst),)).fetchall():
        dst.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    dst.commit()


def test_a_copy_at_the_same_version_is_found_by_pulling_its_own_site_from_zero(tmp_path):
    """The original and the copy each write one transaction after the copy: both
    reach version 2 with different changes, neither is ahead, and the pull rule
    never asks either for the other's version 2. Pulling its own site from 0
    brings the other's version 2 in, which it never wrote: refused as a copy."""
    path = str(tmp_path / "a")
    a = node(path)
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a, copy = copy_of(a, path, tmp_path, "copy")
    peer = node()
    a.execute("INSERT INTO t VALUES (2, 'from a')")
    a.commit()
    copy.execute("INSERT INTO t VALUES (3, 'from copy')")
    copy.commit()
    heal(a, copy, peer)   # no error: the rule alone can't see it
    with pytest.raises(sqlite3.Error, match="copy"):
        pull_own_site_from_zero(copy, peer)
    copy.rollback()
    with pytest.raises(sqlite3.Error, match="copy"):
        pull_own_site_from_zero(a, copy)
    a.rollback()
    resite(a)
    resite(copy)
    heal(a, copy, peer)
    assert state(a) == state(copy) == state(peer)
    assert dict(state(a)[0]) == {1: 'one', 2: 'from a', 3: 'from copy'}
    for c in (a, copy, peer):
        close(c)


def test_a_copy_that_wrote_new_rows_at_the_same_version_is_told_on_its_echo(tmp_path):
    """A row the copy added, sent back to the original under their shared
    site_id, is a row the original never had. (A copy that only changed rows
    both had, at the same versions, can't be told from an echo: resite a
    restored database before it syncs.)"""
    path = str(tmp_path / "a")
    a = node(path)
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a, copy = copy_of(a, path, tmp_path, "copy")
    a.execute("INSERT INTO u VALUES ('k', 1, 'a')")
    copy.execute("INSERT INTO t VALUES (9, 'copy')")
    a.commit()
    copy.commit()
    with pytest.raises(sqlite3.Error, match="copy"):
        pull_own_site_from_zero(copy, a)
    copy.rollback()
    for c in (a, copy):
        close(c)


def test_echoes_of_its_own_changes_after_later_writes_are_not_a_copy():
    """Its own changes come back from peers at every stage: overwritten by its
    later writes, by a peer's, deleted and re-inserted, repaired, moved to a
    new primary key. None of them is a copy."""
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.execute("INSERT INTO t VALUES (2, 'two')")
    a.execute("INSERT INTO u VALUES ('k', 1, 'w')")
    a.commit()
    pull(p, a, site(a))
    old = p.execute("SELECT * FROM crsql_changes").fetchall()
    a.execute("UPDATE t SET v = 'one again' WHERE id = 1")
    a.execute("DELETE FROM t WHERE id = 2")
    a.commit()
    a.execute("INSERT INTO t VALUES (2, 'back')")
    a.execute("UPDATE u SET b = 5 WHERE a = 'k'")
    a.commit()
    p.execute("UPDATE t SET v = 'peer' WHERE id = 1")
    p.commit()
    pull(a, p, site(p))
    for r in old + p.execute("SELECT * FROM crsql_changes").fetchall():
        a.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    a.commit()
    close(a)
    close(p)


def test_a_sentinel_a_peer_made_from_a_column_change_is_not_a_copy():
    """A peer that gets a column change for a re-inserted row before the row's
    sentinel makes the sentinel itself, from the column change's db_version and
    seq, under this database's site_id. Sent back, it differs from the sentinel
    this database wrote, and is still no copy's."""
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    a.execute("DELETE FROM t WHERE id = 1")
    a.commit()
    a.execute("INSERT INTO t VALUES (1, 'back')")
    a.commit()
    a.execute("UPDATE t SET v = 'later' WHERE id = 1")
    a.commit()
    col = a.execute("SELECT * FROM crsql_changes WHERE cid = 'v'").fetchall()
    for r in col:
        p.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    p.commit()
    for r in p.execute("SELECT * FROM crsql_changes").fetchall():
        a.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    a.commit()
    assert a.execute("SELECT * FROM t").fetchall() == p.execute("SELECT * FROM t").fetchall() == [(1, 'later')]
    close(a)
    close(p)


def test_a_column_this_database_wrote_reset_by_a_newer_row_is_not_a_copy():
    """A peer deletes and re-inserts a row this database wrote. When this
    database takes the new row with only some of its columns, it resets the
    col_version of the others to 0 and keeps its own db_version and seq on them.
    Its original change to such a column, sent back, differs in col_version
    only, and is no copy's."""
    a, p = node(), node()
    for c in (a, p):
        c.execute("CREATE TABLE x (id INTEGER PRIMARY KEY NOT NULL, m, n)")
        c.execute("SELECT crsql_as_crr('x')")
        c.commit()
    a.execute("INSERT INTO x VALUES (1, 'm', 'n')")
    a.commit()
    mine = a.execute("SELECT * FROM crsql_changes WHERE \"table\" = 'x'").fetchall()
    pull(p, a, site(a))
    p.execute("DELETE FROM x WHERE id = 1")
    p.commit()
    p.execute("INSERT INTO x VALUES (1, 'm2', 'n2')")
    p.commit()
    for r in p.execute("SELECT * FROM crsql_changes WHERE \"table\" = 'x' AND cid != 'n'").fetchall():
        a.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    a.commit()
    for r in mine:
        a.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    a.commit()
    close(a)
    close(p)



def xnode():
    c = node()
    c.execute("CREATE TABLE x (id INTEGER PRIMARY KEY NOT NULL, m, n)")
    c.execute("SELECT crsql_as_crr('x')")
    c.commit()
    return c


def apply_rows(dst, rows):
    for r in rows:
        dst.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    dst.commit()


def site_rows(src, s):
    return src.execute("SELECT * FROM crsql_changes WHERE site_id = ?", (s,)).fetchall()


def test_an_older_echo_that_wins_a_tie_is_not_followed_by_a_copy_error():
    """B deletes and re-inserts a row A wrote, and C overwrites one of its
    columns, so pulling site B from C brings the new row without that column
    and resets it to col_version 0 everywhere. P's older copy of A's write then
    wins the tie and puts its older db_version on A's own clock row; Q's copy of
    A's newer write must still be taken."""
    a, p, q, b, c = xnode(), xnode(), xnode(), xnode(), xnode()
    A, B = site(a), site(b)
    a.execute("INSERT INTO x VALUES (1, 'z', 'n')")
    a.commit()
    apply_rows(p, site_rows(a, A))
    a.execute("UPDATE x SET m = 'b' WHERE id = 1")
    a.commit()
    apply_rows(q, site_rows(a, A))
    apply_rows(b, site_rows(a, A))
    b.execute("DELETE FROM x WHERE id = 1")
    b.execute("INSERT INTO x VALUES (1, 'm2', 'n2')")
    b.commit()
    apply_rows(c, site_rows(b, B))
    c.execute("UPDATE x SET m = 'c' WHERE id = 1")
    c.commit()
    for n in (a, p, q):
        apply_rows(n, site_rows(c, B))
    apply_rows(a, site_rows(p, A))
    apply_rows(a, site_rows(q, A))
    for n in (a, p, q, b, c):
        close(n)


def test_pulling_everything_again_after_a_repair_is_not_followed_by_a_copy_error():
    """The repair re-publishes a demoted column at a new db_version, which Q
    takes. Pulling everything again brings back A's own original from P, which
    wins and puts the older db_version back. Q's copy of the re-publication must
    still be taken."""
    a, p, q = xnode(), xnode(), xnode()
    a.execute("INSERT INTO x VALUES (1, 'orig', 'n')")
    a.commit()
    apply_rows(p, a.execute("SELECT * FROM crsql_changes").fetchall())
    pk = a.execute("SELECT pk FROM crsql_changes WHERE cid = 'm'").fetchone()[0]
    apply_rows(a, [("x", pk, "m", "evil", MAX, 1, bytes.fromhex("00" * 15 + "ff"), 1, 0, "0")])
    assert a.execute("SELECT crsql_repair_versions()").fetchone()[0] == 1
    a.commit()
    apply_rows(q, a.execute("SELECT * FROM crsql_changes").fetchall())
    apply_rows(a, p.execute("SELECT * FROM crsql_changes").fetchall())
    apply_rows(a, q.execute("SELECT * FROM crsql_changes").fetchall())
    for n in (a, p, q):
        close(n)


def test_a_column_added_back_by_a_migration_is_not_followed_by_a_copy_error():
    """commit_alter backfills a column added back with this database's site_id
    at its current db_version and new seqs. A peer's copy of the original
    write must still be taken."""
    a, p = xnode(), xnode()
    a.execute("INSERT INTO x VALUES (1, 'm', 'n')")
    a.commit()
    apply_rows(p, a.execute("SELECT * FROM crsql_changes").fetchall())
    a.execute("SELECT crsql_begin_alter('x')")
    a.execute("ALTER TABLE x DROP COLUMN n")
    a.execute("SELECT crsql_commit_alter('x')")
    a.commit()
    a.execute("SELECT crsql_begin_alter('x')")
    a.execute("ALTER TABLE x ADD COLUMN n")
    a.execute("UPDATE x SET n = 'n'")
    a.execute("SELECT crsql_commit_alter('x')")
    a.commit()
    apply_rows(a, p.execute("SELECT * FROM crsql_changes").fetchall())
    close(a)
    close(p)


def test_a_resited_database_s_changes_win_ties_with_its_old_site_id(tmp_path):
    """P holds A's change under A's old site_id without having received that
    site through it (a delivery it could not record). After A resites, P takes
    A's re-published change as a tie: it must take the new site_id's label, or
    a replica that pulls the new site from P never gets the change, and no one
    serves the abandoned site_id's history to the end."""
    path = str(tmp_path / "a")
    a = node(path)
    # the largest site_id short of all ones, so a random new one is below it
    a.execute("UPDATE crsql_site_id SET site_id = ? WHERE ordinal = 0", (bytes([0xff] * 15 + [0xfe]),))
    a.commit()
    close(a)
    a = connect(path)
    p, q = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    apply_rows(p, a.execute("SELECT * FROM crsql_changes").fetchall())   # not recorded
    new = resite(a)
    assert new > bytes([0xff] * 15 + [0xfe])
    pull(p, a, new)
    pull(q, p, new)
    assert q.execute("SELECT * FROM t").fetchall() == [(1, 'one')]
    for c in (a, p, q):
        close(c)
