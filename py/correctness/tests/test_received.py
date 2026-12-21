"""crsql_received(site_id, after, through) and crsql_received_through(site_id):
how far a database has received each site's changes with no gaps.

crsql_db_versions holds the highest db_version merged from each site, gaps
or not: a pull of "everything above it" never asks again for what an
out-of-order or partial delivery skipped. crsql_received records the ranges a
project says it applied, in the transaction that applied them, and
crsql_received_through returns the end of the run that starts at version 1.

The pull rule: ask a source for site X's changes above
crsql_received_through(X), read the source's own crsql_received_through(X)
in the same read, apply the changes, and call
crsql_received(X, <the number you asked from>, <the source's number>) in the
same transaction.

The rule needs merge-equal-values on every replica: two replicas that make
the same change (insert the same row) tie, and each keeps its own site_id on
it unless ties go to the higher site_id everywhere. A third replica pulling
each site from the replica that labelled the change with the other one would
never get it. crsql_received refuses to record without it.
"""
import random
import sqlite3

import pytest

from crsql_correctness import connect, close

MAX = 1 << 62
SITE_X = bytes.fromhex("00000000000000000000000000000011")
SITE_Y = bytes.fromhex("00000000000000000000000000000022")


def node(path=":memory:"):
    c = connect(path)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY NOT NULL, v)")
    c.execute("CREATE TABLE tags (name TEXT PRIMARY KEY NOT NULL)")
    c.execute("SELECT crsql_as_crr('t')")
    c.execute("SELECT crsql_as_crr('tags')")
    c.execute("SELECT crsql_config_set('merge-equal-values', 1)")
    c.commit()
    return c


def through(c, site):
    return c.execute("SELECT crsql_received_through(?)", (site,)).fetchone()[0]


def received(c, site, after, upto):
    return c.execute("SELECT crsql_received(?, ?, ?)", (site, after, upto)).fetchone()[0]


def ranges(c, site):
    return c.execute("SELECT after, through FROM crsql_received WHERE site_id = ? ORDER BY after",
                     (site,)).fetchall()


def test_nothing_received_is_zero_and_this_database_is_its_own_db_version():
    c = node()
    assert through(c, SITE_X) == 0
    me = c.execute("SELECT crsql_site_id()").fetchone()[0]
    assert through(c, me) == 0
    c.execute("INSERT INTO t VALUES (1, 'a')")
    c.commit()
    c.execute("INSERT INTO t VALUES (2, 'b')")
    c.commit()
    assert through(c, me) == c.execute("SELECT crsql_db_version()").fetchone()[0] == 2
    close(c)


def test_ranges_in_order_advance_the_number():
    c = node()
    assert received(c, SITE_X, 0, 10) == 10
    assert received(c, SITE_X, 10, 25) == 25
    c.commit()
    assert through(c, SITE_X) == 25
    assert ranges(c, SITE_X) == [(0, 25)]
    assert through(c, SITE_Y) == 0
    close(c)


def test_a_range_after_a_gap_waits_for_the_gap():
    c = node()
    assert received(c, SITE_X, 0, 10) == 10
    assert received(c, SITE_X, 20, 30) == 10
    assert received(c, SITE_X, 40, 50) == 10
    assert ranges(c, SITE_X) == [(0, 10), (20, 30), (40, 50)]
    assert received(c, SITE_X, 10, 20) == 30
    assert ranges(c, SITE_X) == [(0, 30), (40, 50)]
    assert received(c, SITE_X, 25, 45) == 50
    assert ranges(c, SITE_X) == [(0, 50)]
    close(c)


def test_overlapping_and_repeated_ranges_merge():
    c = node()
    received(c, SITE_X, 5, 15)
    received(c, SITE_X, 12, 18)
    received(c, SITE_X, 5, 15)
    received(c, SITE_X, 6, 7)
    assert ranges(c, SITE_X) == [(5, 18)]
    assert through(c, SITE_X) == 0
    assert received(c, SITE_X, 0, 5) == 18
    assert received(c, SITE_X, 3, 3) == 18
    close(c)


def test_random_ranges_give_the_same_number_as_counting_versions():
    rng = random.Random(7)
    c = node()
    have = set()
    for _ in range(300):
        a = rng.randrange(0, 200)
        b = a + rng.randrange(0, 12)
        got = received(c, SITE_X, a, b)
        have.update(range(a + 1, b + 1))
        n = 0
        while n + 1 in have:
            n += 1
        assert got == n
    rs = ranges(c, SITE_X)
    assert all(x[1] < y[0] for x, y in zip(rs, rs[1:]))
    close(c)


def test_the_record_rolls_back_with_the_transaction_that_applied_the_changes():
    c = node()
    received(c, SITE_X, 0, 10)
    c.commit()
    c.execute("INSERT INTO crsql_changes VALUES ('t', X'010901', 'v', 'x', 1, 11, ?, 1, 0, '0')", (SITE_X,))
    received(c, SITE_X, 10, 11)
    c.rollback()
    assert through(c, SITE_X) == 10
    assert c.execute("SELECT count(*) FROM t").fetchone()[0] == 0
    close(c)


def test_the_number_survives_a_reopen(tmp_path):
    path = str(tmp_path / "db")
    c = node(path)
    received(c, SITE_X, 0, 7)
    c.commit()
    close(c)
    c = connect(path)
    assert through(c, SITE_X) == 7
    close(c)


@pytest.mark.parametrize("args,why", [
    ((SITE_X, -1, 4), "after"),
    ((SITE_X, 0, MAX + 1), "through"),
    ((SITE_X, 'a', 4), "after"),
    ((SITE_X, 0, None), "through"),
    (('xyz', 0, 4), "site_id"),
    ((b'', 0, 4), "site_id"),
    ((None, 0, 4), "site_id"),
], ids=["negative", "past_ceiling", "text", "null", "text_site", "empty_site", "null_site"])
def test_bad_arguments_are_refused_and_record_nothing(args, why):
    c = node()
    with pytest.raises(sqlite3.Error, match=why):
        c.execute("SELECT crsql_received(?, ?, ?)", args)
    assert c.execute("SELECT count(*) FROM crsql_received").fetchone()[0] == 0
    close(c)


def test_this_database_does_not_record_receiving_its_own_changes():
    c = node()
    me = c.execute("SELECT crsql_site_id()").fetchone()[0]
    with pytest.raises(sqlite3.Error, match="own"):
        received(c, me, 0, 4)
    close(c)


# --- the pull rule, end to end -------------------------------------------------

def write(c, n, base):
    """n local transactions, each touching a few rows."""
    for i in range(n):
        for j in range(3):
            c.execute("INSERT OR REPLACE INTO t VALUES (?, ?)", ((base + i * 3 + j) % 17, f"{base}-{i}-{j}"))
        c.commit()


def pull(dst, src, site, limit_versions=None):
    """The safe pull: everything src holds from `site` above what dst received
    with no gaps, recorded up to src's own number, in one transaction."""
    after = through(dst, site)
    upto = through(src, site)
    if limit_versions is not None:
        # page by whole versions, never by rows
        upto = min(upto, after + limit_versions)
    rows = src.execute(
        "SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > ? AND db_version <= ?",
        (site, after, upto)).fetchall()
    for r in rows:
        dst.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", r)
    if upto > after:
        received(dst, site, after, upto)
    dst.commit()


def state(c):
    return c.execute("SELECT * FROM t ORDER BY id").fetchall()


def sites(*cs):
    return [c.execute("SELECT crsql_site_id()").fetchone()[0] for c in cs]


def test_relayed_paged_pulls_in_any_order_converge():
    rng = random.Random(3)
    nodes = [node() for _ in range(4)]
    ids = sites(*nodes)
    for round_ in range(30):
        w = rng.randrange(4)
        write(nodes[w], rng.randrange(1, 4), round_ * 10)
        for _ in range(3):
            dst, src = rng.sample(nodes, 2)
            site = rng.choice(ids)
            if site == dst.execute("SELECT crsql_site_id()").fetchone()[0]:
                continue
            pull(dst, src, site, limit_versions=rng.choice([None, 1, 2]))
    # heal by the same rule: keep pulling until nothing moves
    for _ in range(20):
        for dst in nodes:
            for src in nodes:
                if src is dst:
                    continue
                for site in ids:
                    if site != sites(dst)[0]:
                        pull(dst, src, site)
    want = state(nodes[0])
    for c in nodes[1:]:
        assert state(c) == want
    for c in nodes:
        for site in ids:
            assert through(c, site) == through(nodes[ids.index(site)], site)
    for c in nodes:
        close(c)


def test_a_torn_delivery_does_not_advance_the_number():
    """A transport that applies only part of a range (committed) leaves the
    number where it was, so the next pull asks for the whole range again."""
    a, b = node(), node()
    x = sites(a)[0]
    a.execute("INSERT INTO t VALUES (1, 'one'), (2, 'two'), (3, 'three')")
    a.commit()
    rows = a.execute("SELECT * FROM crsql_changes WHERE site_id = ? AND db_version > 0", (x,)).fetchall()
    b.execute("INSERT INTO crsql_changes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows[0])
    b.commit()  # the transport died here: no crsql_received
    assert through(b, x) == 0
    pull(b, a, x)
    assert state(b) == state(a)
    close(a)
    close(b)


def test_recording_without_merge_equal_values_is_refused():
    c = connect(":memory:")
    with pytest.raises(sqlite3.Error, match="merge-equal-values"):
        received(c, SITE_X, 0, 4)
    assert through(c, SITE_X) == 0
    close(c)


@pytest.mark.parametrize("same", ["row", "column"])
def test_the_same_change_made_on_two_replicas_reaches_a_third_through_relays(same):
    """r0 and r2 insert the same tag (or set the same value) on their own, so the
    changes tie. r2 takes r0's change too. r1 pulls r0's site from r2, and r2's
    site from r0: each source must hold the tie under the same site_id, or r1
    records both sites without ever getting the tag."""
    r0, r1, r2 = node(), node(), node()
    s0, s2 = sites(r0, r2)
    if same == "row":
        r0.execute("INSERT INTO tags VALUES ('o')")
        r2.execute("INSERT INTO tags VALUES ('o')")
    else:
        r0.execute("INSERT INTO t VALUES (1, 'same')")
        r2.execute("INSERT INTO t VALUES (1, 'same')")
    r0.commit()
    r2.commit()
    pull(r2, r0, s0)
    pull(r0, r2, s2)
    pull(r1, r2, s0)
    pull(r1, r0, s2)
    for c in (r0, r1, r2):
        assert c.execute("SELECT * FROM tags").fetchall() + c.execute("SELECT * FROM t").fetchall() \
            == r0.execute("SELECT * FROM tags").fetchall() + r0.execute("SELECT * FROM t").fetchall()
    assert r1.execute("SELECT count(*) FROM tags").fetchone()[0] + r1.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    for c in (r0, r1, r2):
        close(c)


def test_a_source_behind_this_database_records_nothing():
    """The rule as the README writes it: a source whose number is below this
    database's has nothing to add, and recording its range changes nothing."""
    c = node()
    assert received(c, SITE_X, 0, 5) == 5
    assert received(c, SITE_X, 5, 3) == 5
    assert received(c, SITE_X, 5, 5) == 5
    assert ranges(c, SITE_X) == [(0, 5)]
    close(c)


def test_the_received_functions_follow_a_resite_on_another_connection(tmp_path):
    path = str(tmp_path / "db")
    a = node(path)
    b = connect(path)
    a.execute("INSERT INTO t VALUES (1, 'one')")
    a.commit()
    old = sites(b)[0]
    assert through(b, old) == 1
    new = a.execute("SELECT crsql_resite()").fetchone()[0]
    a.commit()
    # first call on b after the resite: old is a stranger now, new is b's own
    assert through(b, old) == 0
    b2 = connect(path)
    b2.execute("SELECT 1")
    a.execute("SELECT crsql_resite()").fetchone()
    a.commit()
    newer = sites(a)[0]
    assert through(b2, newer) == 1
    with pytest.raises(sqlite3.Error, match="own"):
        received(b2, newer, 0, 3)
    for c in (a, b, b2):
        close(c)
