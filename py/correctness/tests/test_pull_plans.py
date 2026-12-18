"""Pulls that filter crsql_changes on db_version without naming one site.

The clock tables are indexed on (site_id, db_version). A pull of one site
(`site_id = ? AND db_version > ?`) seeks into that index; a pull of everyone
(`db_version > ?`) or of everyone but this database
(`site_id IS NOT crsql_site_id() AND db_version > ?`) used to scan every clock
row, so it grew with the whole history. It now seeks once per known site.

The cost is measured as SQLite VM instructions (the progress handler counts
every statement on the connection, the one crsql_changes runs inside
included), so the test does not depend on timing.
"""
import pytest

from crsql_correctness import connect, close

ROWS = 4000
PEER = bytes.fromhex("000000000000000000000000000000aa")


def history():
    c = connect(":memory:")
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("CREATE TABLE u (a TEXT NOT NULL, b INTEGER NOT NULL, w, PRIMARY KEY (a, b))")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("SELECT crsql_as_crr('u')")
    c.commit()
    for i in range(ROWS):
        c.execute("INSERT INTO t VALUES (?, ?)", (i, i))
        c.execute("INSERT INTO u VALUES (?, ?, ?)", (str(i), i, i))
        c.commit()
    # a peer's history too, so "everyone but me" has something to return
    for i in range(ROWS):
        c.execute("INSERT INTO crsql_changes VALUES ('t', crsql_pack_columns(?), 'v', ?, 1, ?, ?, 1, 0, '0')",
                  (ROWS + i, i, i + 1, PEER))
    c.commit()
    return c


def cost(c, sql, args=()):
    steps = [0]

    def tick():
        steps[0] += 1
        return 0
    c.set_progress_handler(tick, 100)
    rows = c.execute(sql, args).fetchall()
    c.set_progress_handler(None, 100)
    return steps[0], rows


def everything(c):
    return c.execute("SELECT * FROM crsql_changes").fetchall()


@pytest.fixture(scope="module")
def db():
    c = history()
    yield c
    close(c)


def test_pulls_without_one_site_cost_about_what_per_site_pulls_cost(db):
    me = db.execute("SELECT crsql_site_id()").fetchone()[0]
    since = ROWS - 5
    one_site, _ = cost(db, "SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > ?", (me, since))
    per_site = one_site + cost(db, "SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > ?",
                               (PEER, since))[0]
    for sql, args in [
        ("SELECT * FROM crsql_changes WHERE db_version > ?", (since,)),
        ("SELECT * FROM crsql_changes WHERE db_version >= ?", (since,)),
        ("SELECT * FROM crsql_changes WHERE site_id IS NOT crsql_site_id() AND db_version > ?", (since,)),
        ("SELECT * FROM crsql_changes WHERE site_id != ? AND db_version > ?", (me, since)),
        ("SELECT * FROM crsql_changes WHERE db_version > ? ORDER BY db_version, seq", (since,)),
    ]:
        steps, _ = cost(db, sql, args)
        assert steps <= 3 * per_site + 20, (sql, steps, per_site)


@pytest.mark.parametrize("where,args,keep", [
    ("db_version > ?", (3990,), lambda r, me: r[5] > 3990),
    ("db_version >= ?", (3990,), lambda r, me: r[5] >= 3990),
    ("db_version = ?", (17,), lambda r, me: r[5] == 17),
    ("db_version < ?", (4,), lambda r, me: r[5] < 4),
    ("db_version BETWEEN ? AND ?", (10, 12), lambda r, me: 10 <= r[5] <= 12),
    ("site_id IS NOT crsql_site_id() AND db_version > ?", (3990,), lambda r, me: r[6] != me and r[5] > 3990),
    ("site_id = crsql_site_id() AND db_version > ?", (3990,), lambda r, me: r[6] == me and r[5] > 3990),
    ("db_version > ? AND cid = 'w'", (3990,), lambda r, me: r[5] > 3990 and r[2] == 'w'),
], ids=["gt", "ge", "eq", "lt", "between", "not_mine", "mine", "and_cid"])
def test_pulls_return_the_same_rows_as_filtering_everything(db, where, args, keep):
    me = db.execute("SELECT crsql_site_id()").fetchone()[0]
    want = sorted(r for r in everything(db) if keep(r, me))
    got = sorted(db.execute(f"SELECT * FROM crsql_changes WHERE {where}", args).fetchall())
    assert want and got == want


def test_ordered_pulls_come_back_in_db_version_and_seq_order(db):
    rows = db.execute("SELECT db_version, seq FROM crsql_changes WHERE db_version > ? ORDER BY db_version, seq",
                      (ROWS - 50,)).fetchall()
    assert rows == sorted(rows) and len(rows) > 50
    rows = db.execute("SELECT db_version, seq FROM crsql_changes WHERE db_version > ?", (ROWS - 50,)).fetchall()
    assert rows == sorted(rows)
