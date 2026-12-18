"""A table made a crr again: crsql_as_table, then crsql_as_crr.

crsql_as_table drops the table's clock and key tables. crsql_as_crr builds them
again from the rows still in the table, so on its own it forgets every deleted
row, and every row deleted while the table was not a crr. A peer that still
holds such a row live then sends it back: the merge took the change from this
database's own site_id for a row it had no record of as a copy's, and before
that check it brought the row back.

crsql_as_table sets each row's key and causal length aside, and crsql_as_crr
puts them back: a deleted row stays deleted, a row deleted while the table was
not a crr is recorded as deleted then, and a deleted row inserted again then is
recorded as inserted again.
"""
import sqlite3

import pytest

from crsql_correctness import connect, close


def node():
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    c.commit()
    return c


def site(c):
    return c.execute("SELECT crsql_site_id()").fetchone()[0]


def changes(c, where="1", args=()):
    return c.execute("SELECT * FROM crsql_changes WHERE " + where, args).fetchall()


def apply(dst, rows):
    for r in rows:
        dst.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    dst.commit()


def sync(*cs):
    for _ in range(2):
        for dst in cs:
            for src in cs:
                if src is not dst:
                    apply(dst, changes(src))


def rows(c):
    return c.execute("SELECT * FROM t ORDER BY id").fetchall()


def crr_again(c, between=()):
    c.execute("SELECT crsql_as_table('t')")
    c.commit()
    for sql in between:
        c.execute(sql)
    c.commit()
    c.execute("SELECT crsql_as_crr('t')")
    c.commit()


def test_a_deleted_row_stays_deleted_when_a_peer_sends_it_back():
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.execute("INSERT INTO t VALUES (2, 'y')")
    a.commit()
    apply(p, changes(a))
    a.execute("DELETE FROM t WHERE id = 1")
    a.commit()
    crr_again(a)

    apply(a, changes(p))  # p has not seen the delete
    assert rows(a) == [(2, 'y')]
    sync(a, p)
    assert rows(a) == rows(p) == [(2, 'y')]
    close(a)
    close(p)


def test_a_delete_from_another_site_stays_deleted():
    a, p, q = node(), node(), node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.commit()
    apply(p, changes(a))
    apply(q, changes(a))
    p.execute("DELETE FROM t WHERE id = 1")
    p.commit()
    apply(a, changes(p))
    crr_again(a)

    apply(a, changes(q))  # q has not seen p's delete
    assert rows(a) == []
    sync(a, p, q)
    assert rows(a) == rows(p) == rows(q) == []
    for c in (a, p, q):
        close(c)


def test_a_row_deleted_while_not_a_crr_is_deleted_on_peers():
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.execute("INSERT INTO t VALUES (2, 'y')")
    a.commit()
    apply(p, changes(a))
    crr_again(a, ["DELETE FROM t WHERE id = 2"])

    apply(a, changes(p))
    assert rows(a) == [(1, 'x')]
    sync(a, p)
    assert rows(a) == rows(p) == [(1, 'x')]
    close(a)
    close(p)


def test_a_deleted_row_inserted_while_not_a_crr_comes_back_on_peers():
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.commit()
    a.execute("DELETE FROM t WHERE id = 1")
    a.commit()
    apply(p, changes(a))
    assert rows(p) == []
    crr_again(a, ["INSERT INTO t VALUES (1, 'z')"])

    sync(a, p)
    assert rows(a) == rows(p) == [(1, 'z')]
    close(a)
    close(p)


def test_a_live_row_keeps_its_causal_length():
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.commit()
    a.execute("DELETE FROM t WHERE id = 1")
    a.commit()
    a.execute("INSERT INTO t VALUES (1, 'x')")  # cl 3
    a.commit()
    apply(p, changes(a))
    crr_again(a)
    assert {r[0] for r in a.execute("SELECT cl FROM crsql_changes")} == {3}
    sync(a, p)
    assert rows(a) == rows(p) == [(1, 'x')]
    close(a)
    close(p)


def test_the_set_aside_keys_are_dropped_when_the_primary_key_changed():
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.execute("DELETE FROM t WHERE id = 1")
    a.commit()
    a.execute("SELECT crsql_as_table('t')")
    a.execute("DROP TABLE t")
    a.execute("CREATE TABLE t (id INTEGER NOT NULL, k TEXT NOT NULL, v, PRIMARY KEY (id, k))")
    a.execute("INSERT INTO t VALUES (1, 'a', 'x')")
    a.execute("SELECT crsql_as_crr('t')")
    a.commit()
    assert a.execute("SELECT * FROM t").fetchall() == [(1, 'a', 'x')]
    assert a.execute("SELECT count(*) FROM crsql_changes WHERE cid = '-1'").fetchone()[0] == 0
    close(a)


def test_a_resite_while_the_keys_are_set_aside_renumbers_them(tmp_path):
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.commit()
    apply(p, changes(a))
    a.execute("DELETE FROM t WHERE id = 1")
    a.commit()
    a.execute("SELECT crsql_as_table('t')")
    a.commit()
    a.execute("SELECT crsql_resite()")
    a.commit()
    a.execute("SELECT crsql_as_crr('t')")
    a.commit()

    (dbv, s), = a.execute("SELECT db_version, site_id FROM crsql_changes WHERE cid = '-1'").fetchall()
    assert s == site(a)
    assert 1 <= dbv <= a.execute("SELECT crsql_db_version()").fetchone()[0]
    sync(a, p)
    assert rows(a) == rows(p) == []
    close(a)
    close(p)


def test_the_set_aside_keys_go_with_a_rollback():
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.execute("DELETE FROM t WHERE id = 1")
    a.commit()
    a.execute("BEGIN")
    a.execute("SELECT crsql_as_table('t')")
    a.rollback()
    assert a.execute("SELECT count(*) FROM crsql_changes WHERE cid = '-1'").fetchone()[0] == 1
    close(a)


def versions(c):
    return sorted(c.execute("SELECT pk, cid, col_version FROM crsql_changes").fetchall())


def test_column_versions_are_kept():
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.commit()
    for v in ("y", "z", "w"):
        a.execute("UPDATE t SET v = ? WHERE id = 1", (v,))
        a.commit()
    before = versions(a)
    crr_again(a)
    assert versions(a) == before
    close(a)


def test_an_edit_after_the_table_is_a_crr_again_wins_on_peers():
    """p wrote v at col_version 3 and a pulled it. Made a crr again, a keeps
    col_version 3, so its next edit (4) wins on p. Started over at 1, the edit
    lost to p's older value."""
    a, p = node(), node()
    p.execute("INSERT INTO t VALUES (1, 'x')")
    p.commit()
    for v in ("y", "z"):
        p.execute("UPDATE t SET v = ? WHERE id = 1", (v,))
        p.commit()
    apply(a, changes(p))
    crr_again(a)
    a.execute("UPDATE t SET v = 'edited' WHERE id = 1")
    a.commit()
    sync(a, p)
    assert rows(a) == rows(p) == [(1, 'edited')]
    close(a)
    close(p)


def test_a_value_changed_while_not_a_crr_reaches_peers():
    a, p = node(), node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.commit()
    for v in ("y", "z"):
        a.execute("UPDATE t SET v = ? WHERE id = 1", (v,))
        a.commit()
    apply(p, changes(a))
    crr_again(a, ["UPDATE t SET v = 'plain' WHERE id = 1"])
    sync(a, p)
    assert rows(a) == rows(p) == [(1, 'plain')]
    close(a)
    close(p)


def test_a_replica_syncing_by_the_received_rule_converges():
    """a pulled p's value at col_version 2 and recorded the range. Made a crr
    again, a must not hold it at a lower version: the rule never pulls it
    again."""
    a, p = node(), node()
    p.execute("INSERT INTO t VALUES (1, 'b')")
    p.commit()
    p.execute("UPDATE t SET v = 'a' WHERE id = 1")
    p.commit()
    s = site(p)
    upto = p.execute("SELECT crsql_received_through(?)", (s,)).fetchone()[0]
    apply(a, changes(p, "site_id = ?", (s,)))
    a.execute("SELECT crsql_received(?, 0, ?)", (s, upto))
    a.commit()
    crr_again(a, ["UPDATE t SET v = 'c' WHERE id = 1"])  # one up from 2
    apply(p, changes(a, "site_id = ?", (site(a),)))
    assert rows(a) == rows(p) == [(1, 'c')]
    close(a)
    close(p)


def test_a_row_inserted_again_with_a_default_value_replaces_the_old_value_on_peers():
    """A local re-insert writes every column, defaults included, so peers that
    bring the row back drop the values it had before the delete. A re-insert
    while the table was not a crr must do the same."""
    a, p = node(), node()
    for c in (a, p):
        c.execute("CREATE TABLE d (id INTEGER PRIMARY KEY NOT NULL, w DEFAULT 'dflt')")
        c.execute("SELECT crsql_as_crr('d')")
        c.commit()
    a.execute("INSERT INTO d VALUES (1, 'old')")
    a.commit()
    apply(p, changes(a))
    a.execute("DELETE FROM d WHERE id = 1")
    a.commit()
    a.execute("SELECT crsql_as_table('d')")
    a.execute("INSERT INTO d (id) VALUES (1)")
    a.execute("SELECT crsql_as_crr('d')")
    a.commit()
    sync(a, p)
    assert a.execute("SELECT * FROM d").fetchall() == p.execute("SELECT * FROM d").fetchall() == [(1, 'dflt')]
    close(a)
    close(p)


@pytest.mark.parametrize("off,on", [("T", "t"), ("t", "T")])
def test_the_table_name_is_matched_whatever_its_case(off, on):
    a = node()
    a.execute("INSERT INTO t VALUES (1, 'x')")
    a.execute("DELETE FROM t WHERE id = 1")
    a.execute("INSERT INTO t VALUES (2, 'y')")
    a.execute("UPDATE t SET v = 'z' WHERE id = 2")
    a.commit()
    before = versions(a)
    a.execute(f"SELECT crsql_as_table('{off}')")
    a.execute(f"SELECT crsql_as_crr('{on}')")
    a.commit()
    assert versions(a) == before
    assert a.execute("SELECT count(*) FROM crsql_set_aside").fetchone()[0] == 0
    close(a)
