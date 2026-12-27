"""Offline regression and scaling checks for the dashboard's equity history."""
import csv
from datetime import timezone
from pathlib import Path
import sqlite3
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from arena.config import AppConfig, load_config
from arena.db import Database
from arena.engine.loop import Engine
from arena.models import EquityPoint
from arena.server.api import create_app


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "curves.db")
    try:
        yield database
    finally:
        database.close()


def point(seat, ts, value):
    return EquityPoint(seat, ts, value, 1000, 0, 0)


def reference(db, cid, since, limit):
    """Original full-materialization algorithm as a small-data oracle."""
    result = {}
    for seat, ts, value in db.conn().execute(
        "SELECT trader_id, ts, equity FROM equity_snapshots "
        "WHERE competition_id=? AND ts>=? ORDER BY ts", (cid, since),
    ):
        result.setdefault(seat, []).append([ts, value])
    for seat, points in result.items():
        if len(points) > limit:
            step = len(points) / limit
            selected = [points[int(i * step)] for i in range(limit)]
            if selected[-1] is not points[-1]:
                selected.append(points[-1])
            result[seat] = selected
    return result


def test_sampling_matches_history_including_replacements_and_unregistered_seats(db):
    assert db.equity_latest_ts(1) is None
    assert db.equity_series(1) == {}
    # Uneven timestamps, backfills, identical timestamps across seats, and a
    # non-integer stride where int(i * step) can differ from i * n // limit.
    db.add_equity(1, [point("late", 800.5, 0), point("early", -1, -4)])
    db.add_equity(1, [point(seat, i / 8 + (i // 9) * 8, i / 3)
                      for seat, count in (("z", 116), ("a", 497), ("late", 19))
                      for i in reversed(range(count))])
    db.add_equity(1, [point("a", 0, 3.14), point("a", 0, 9.1)])
    db.add_equity(2, [point("z", 12345.5, -1)])
    assert db.equity_latest_ts(1) == 800.5
    assert db.equity_latest_ts(2) == 12345.5
    assert db.equity_latest_ts(3) is None
    for since in (-1, 0, 0.125, 8, 8.001, 75, 800.5, 801):
        for limit in (1, 2, 3, 7, 29, 30, 100, 115, 116, 117, 125, 2000):
            expected = reference(db, 1, since, limit)
            actual = db.equity_series(1, since, limit)
            assert list(actual.items()) == list(expected.items()), (since, limit)


def test_read_stays_in_one_snapshot_when_another_connection_writes(db):
    db.add_equity(1, [point("a", i, i) for i in range(100)])
    expected = reference(db, 1, 0, 5)
    writer = Database(db.path)
    commits = []

    def interleave(sql):
        if not commits and sql.startswith("SELECT ts, equity"):
            writer.add_equity(1, [point("a", 10.5, -1), point("a", 99, -2), point("a", 100, -3)])
            commits.append(True)

    try:
        db.conn().set_trace_callback(interleave)
        assert db.equity_series(1, max_points=5) == expected
        assert commits == [True]
    finally:
        db.conn().set_trace_callback(None)
        writer.close()
    assert not db.conn().in_transaction
    assert db.equity_series(1, max_points=5) == reference(db, 1, 0, 5)


def test_read_preserves_callers_transaction_and_recovers_on_error(db, monkeypatch):
    db.conn().execute("BEGIN")
    try:
        db.conn().execute("INSERT INTO equity_snapshots VALUES (1,'a',1,3,1,0,0)")
        assert db.equity_series(1) == {"a": [[1, 3]]}
        assert db.conn().in_transaction
    finally:
        db.conn().rollback()
    assert db.equity_series(1) == {}

    db.add_equity(1, [point("a", 0, 3)])

    def fail(*args):
        raise RuntimeError("read failed")

    monkeypatch.setattr(db, "_equity_points", fail)
    with pytest.raises(RuntimeError, match="read failed"):
        db.equity_series(1)
    assert not db.conn().in_transaction


def test_chart_sampling_batches_mix_uneven_sparse_and_dense_history(db):
    # More sparse seats than one batch, plus empty, short and near-cutoff
    # histories. Tied start times preserve the index's seat order.
    for i, count in enumerate((0, 1, 7, 8, 27, 28, 29, 34, 50, 86, 101, 111, 125, 150, 220, 245, 411)):
        db.add_equity(1, [point(f"seat{i:02}", (i % 3) + j * (i + 1) / 8, j - i)
                          for j in reversed(range(count))])
    for since in (0, 0.25, 1, 5.5, 50, 900):
        for limit in (1, 7, 8, 11, 300):
            expected = reference(db, 1, since, limit)
            actual = db.equity_series(1, since, limit)
            assert list(actual.items()) == list(expected.items()), (since, limit)


def test_multi_seat_reads_share_snapshot_across_batches(db):
    db.add_equity(1, [point(f"s{i:02}", j, j) for j in range(100) for i in range(12)])
    expected = reference(db, 1, 0, 5)
    writer = Database(db.path)
    changes = []

    def update_while_sampling(sql):
        if not changes and sql.startswith("SELECT ts, equity"):
            writer.add_equity(1, [point("s00", 99, -1), point("s11", 99, -2), point("s11", 100, -3)])
            changes.append(True)

    try:
        db.conn().set_trace_callback(update_while_sampling)
        assert db.equity_series(1, max_points=5) == expected
        assert changes == [True]
    finally:
        db.conn().set_trace_callback(None)
        writer.close()
    assert not db.conn().in_transaction
    assert db.equity_series(1, max_points=5) == reference(db, 1, 0, 5)


def test_moderate_gaps_use_ordered_keys_for_exact_points_with_bounded_queries(db):
    # Deliberately decouple rowid, seat and timestamp order, including keys
    # beyond the exact integer range of binary64. Replacements change rowids.
    db.add_equity(1, [point(seat, i / 8, i / 3) for i in reversed(range(10081))
                      for seat in ("a", "b")])
    db.add_equity(1, [point("b", 0, -3.125), point("a", 1260, -0.125)])
    db.add_equity(2, [point("a", 0, 999)])
    conn = db.conn()
    conn.execute("UPDATE equity_snapshots SET rowid=? WHERE competition_id=1 AND trader_id='a' AND ts=0",
                 (2**63 - 1,))
    conn.execute("PRAGMA reverse_unordered_selects=ON")
    json_available = any(r[0] == "json_each" for r in conn.execute("PRAGMA module_list"))
    expected = reference(db, 1, 0, 1500)
    statements = []
    conn.set_trace_callback(lambda sql: statements.append(sql[:64]))
    try:
        assert list(db.equity_series(1, 0, 1500).items()) == list(expected.items())
    finally:
        conn.set_trace_callback(None)
    if json_available:
        assert len(statements) < 16
    for since in (0.125, 73.125, 391.75, 996.0):
        assert db.equity_series(1, since, 1500) == reference(db, 1, since, 1500)


def test_key_selection_falls_back_without_json_extension(db):
    db.add_equity(1, [point("a", i, i / 3) for i in range(1500)])
    conn = db.conn()

    def no_modules(action, name, *args):
        if action == sqlite3.SQLITE_PRAGMA and name == "module_list":
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    conn.set_authorizer(no_modules)
    try:
        for limit in (200, 400, 750):
            assert db.equity_series(1, 0, limit) == reference(db, 1, 0, limit)
    finally:
        conn.set_authorizer(None)


def test_selected_rows_survive_a_concurrent_replacement(db):
    db.add_equity(1, [point("a", i, i) for i in range(1200)])
    old = reference(db, 1, 0, 200)
    writer = Database(db.path)
    commits = []

    def replace(sql):
        if not commits and sql.startswith("SELECT ts, equity"):
            writer.add_equity(1, [point("a", 0, -1.5), point("a", 1199, -2.5)])
            commits.append(True)

    db.conn().set_trace_callback(replace)
    try:
        assert db.equity_series(1, 0, 200) == old
        assert commits == [True]
    finally:
        db.conn().set_trace_callback(None)
        writer.close()
    assert db.equity_series(1, 0, 200) == reference(db, 1, 0, 200) != old


@pytest.mark.parametrize("limit", [96, 600])
def test_shared_snapshot_reads_preserve_seat_order_values_and_ordinals(db, limit):
    # Seat names are bound as data. Physical order need not match index order.
    seats = ("z", "a", "b'b", "\u6a21\u578b")
    db.add_equity(1, [point(seat, i / 8, (i + j * 1000) / 3)
                      for i in range(600) for j, seat in enumerate(seats)])
    db.add_equity(2, [point("z", 0.0, 999)])
    conn = db.conn()
    conn.execute("PRAGMA reverse_unordered_selects=ON")
    has_json = any(r[0] == "json_each" for r in conn.execute("PRAGMA module_list"))
    statements = []

    def check():
        expected = reference(db, 1, 0, limit)
        actual = db.equity_series(1, max_points=limit)
        assert list(actual.items()) == list(expected.items())
        assert all(type(pair) is list for series in actual.values() for pair in series)

    conn.set_trace_callback(lambda sql: statements.append(sql[:96]))
    try:
        check()
    finally:
        conn.set_trace_callback(None)
    if limit >= 600 or has_json:
        assert sum("p0.ts, p0.equity" in sql for sql in statements) == 1
    # Equal counts and endpoints can hide a different interior sample.
    db.add_equity(1, [point("z", 300 / 8, -911.5), point("a", 301 / 8, -77)])
    check()
    conn.execute("UPDATE equity_snapshots SET ts=ts+1.0625 "
                 "WHERE competition_id=1 AND trader_id=? AND ts=?", ("b'b", 299 / 8))
    check()
    conn.execute("UPDATE equity_snapshots SET ts=ts+0.03125 "
                 "WHERE competition_id=1 AND trader_id='a' AND ts=?", (150 / 8,))
    check()
    # A new earliest time changes dictionary order despite equal lengths.
    conn.execute("UPDATE equity_snapshots SET ts=0.0625 "
                 "WHERE competition_id=1 AND trader_id='a' AND ts=0")
    check()


def test_segmented_equity_reads_resume_at_each_seats_selected_boundary(db, monkeypatch):
    # Force several chunks with a fractional stride and interleaved seats.
    monkeypatch.setattr("arena.db._EQUITY_KEY_LIMIT", 512)
    seats = ("z", "a", "b")
    count, limit = 1913, 123
    db.add_equity(1, [point(seat, i / 8, j + i / 13)
                      for i in reversed(range(count)) for j, seat in enumerate(seats)])
    conn = db.conn()
    conn.execute("PRAGMA reverse_unordered_selects=ON")
    # Change an ordinal on a chunk boundary and move just one timestamp
    # without changing its ordinal. A shared continuation time would skip a row.
    targets = [int(i * (count / limit)) for i in range(limit)]
    edge = max(i for i in targets if i < 256)
    db.add_equity(1, [point("z", edge / 8, -17.25), point("b", targets[35] / 8, -39)])
    conn.execute("UPDATE equity_snapshots SET ts=ts+0.0625 WHERE trader_id='b' AND ts=?", (edge / 8,))
    expected = reference(db, 1, 0, limit)
    queries = []
    conn.set_trace_callback(lambda sql: queries.append(sql[:220]))
    try:
        assert db.equity_series(1, 0, limit) == expected
    finally:
        conn.set_trace_callback(None)
    if any(r[0] == "json_each" for r in conn.execute("PRAGMA module_list")):
        chunks = [sql for sql in queries if sql.startswith("SELECT group_concat")]
        assert len(chunks) >= 2 * len(seats)
        assert all(int(sql.rsplit("LIMIT ", 1)[1].rstrip(")")) <= 256 for sql in chunks)
        assert len(queries) < limit
    assert not conn.in_transaction


def test_sample_positions_match_the_original_between_one_and_two_strides(db):
    db.add_equity(1, [point(seat, i, i / 17) for i in range(501) for seat in ("z", "a")])
    for limit in (251, 299, 499, 500, 501):
        chart = db.equity_series(1, max_points=limit)
        assert chart == reference(db, 1, 0, limit)
        assert chart["a"][-1][0] == 500


def test_one_key_pass_detects_unequal_counts_and_truncation(db, monkeypatch):
    monkeypatch.setattr("arena.db._EQUITY_KEY_LIMIT", 512)
    db.add_equity(1, [point(s, i, i + j / 10)
                      for i in range(516) for j, s in enumerate(("z", "a", "b"))])
    conn = db.conn()
    # Equal rowid offsets at both ends, unequal lengths inside. Seat z has
    # more than the cap even though the reference seat fits in one pass.
    conn.execute("DELETE FROM equity_snapshots WHERE trader_id='a' AND ts BETWEEN 2 AND 17")
    conn.execute("DELETE FROM equity_snapshots WHERE trader_id='b' AND ts BETWEEN 18 AND 69")
    for limit in (80, 97):
        assert db.equity_series(1, max_points=limit) == reference(db, 1, 0, limit)
    conn.execute("DELETE FROM equity_snapshots WHERE trader_id='z' AND ts BETWEEN 30 AND 37")
    assert db.equity_series(1, max_points=80) == reference(db, 1, 0, 80)


def test_long_seeks_share_positions_but_not_timestamps(db, monkeypatch):
    monkeypatch.setattr("arena.db._EQUITY_GROUP_LIMIT", 512)
    seats = ("z", "a", "b'b", "\u6a21\u578b")
    db.add_equity(1, [point(s, i * (j + 1) + j / 8, i / 3 + j)
                      for i in reversed(range(809)) for j, s in enumerate(seats)])
    db.add_equity(2, [point("a", 0, 987)])
    db.add_equity(1, [point("z", 808, -7), point("a", 1 / 8, 5)])
    conn = db.conn()
    conn.execute("PRAGMA reverse_unordered_selects=ON")
    expected = reference(db, 1, 0, 17)
    queries = []
    conn.set_trace_callback(lambda sql: queries.append(sql[:140]))
    try:
        actual = db.equity_series(1, max_points=17)
    finally:
        conn.set_trace_callback(None)
    assert list(actual.items()) == list(expected.items())
    assert sum(s.startswith("SELECT p0.ts, p0.equity, p1.ts") for s in queries) == 18
    for limit in (1, 3, 18, 71):
        assert db.equity_series(1, max_points=limit) == reference(db, 1, 0, limit)
    assert not conn.in_transaction


def test_equal_times_empty_seats_and_uneven_full_windows(db, monkeypatch):
    monkeypatch.setattr("arena.db._EQUITY_GROUP_LIMIT", 512)
    for cid, sizes in enumerate(((0, 500, 500), (500, 0, 500), (774, 775, 774), (779, 779, 779)), 1):
        # An archived seat may have no point at or after the requested time.
        for seat, size in zip(("a", "b", "c"), sizes):
            db.add_equity(cid, [point(seat, -1, 10)])
            db.add_equity(cid, [point(seat, i, i + ord(seat)) for i in reversed(range(size))])
        for limit in (1, 17, 99):
            expected = reference(db, cid, 0, limit)
            actual = db.equity_series(cid, max_points=limit)
            assert list(actual.items()) == list(expected.items())
            assert list(actual) == sorted(actual)
        assert db.equity_series(cid, since=1000) == {}


def test_shared_snapshot_keys_preserve_signed_integer_extremes_and_no_json_fallback(db):
    db.add_equity(1, [point(s, i, i * 2 + j)
                      for i in range(600) for j, s in enumerate(("z", "a", "b"))])
    conn = db.conn()
    expected = reference(db, 1, 0, 100)
    for seat, rid in (("z", 2**63 - 1), ("b", -(2**63))):
        conn.execute("UPDATE equity_snapshots SET rowid=? WHERE trader_id=? AND ts=300", (rid, seat))
    assert db.equity_series(1, max_points=100) == expected

    def no_json(action, name, *args):
        if action == sqlite3.SQLITE_PRAGMA and name == "module_list":
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    conn.set_authorizer(no_json)
    try:
        assert db.equity_series(1, max_points=100) == expected
    finally:
        conn.set_authorizer(None)


@pytest.mark.parametrize("limit", [100, 600])
def test_shared_reads_hold_one_wal_snapshot_through_a_writer_commit(db, limit):
    db.add_equity(1, [point(seat, i, i / 7) for i in range(600) for seat in ("b", "a")])
    conn = db.conn()
    if limit < 600 and not any(r[0] == "json_each" for r in conn.execute("PRAGMA module_list")):
        pytest.skip("SQLite JSON is unavailable")
    old = reference(db, 1, 0, limit)
    writer = Database(db.path)
    commits = []

    def interleave(sql):
        if not commits and "p0.ts, p0.equity" in sql:
            writer.add_equity(1, [point("b", 300, -1.0), point("a", 600, -2.5)])
            commits.append(True)

    conn.set_trace_callback(interleave)
    try:
        assert db.equity_series(1, max_points=limit, range_sec=599) == old
        assert commits == [True]
    finally:
        conn.set_trace_callback(None)
        writer.close()
    assert not conn.in_transaction
    assert db.equity_series(1, max_points=limit, range_sec=599) == reference(db, 1, 1, limit) != old


def test_sparse_read_error_releases_snapshot(db, monkeypatch):
    db.add_equity(1, [point(seat, i, i) for i in range(100) for seat in ("a", "b")])
    original = db._equity_samples

    def interrupted(conn, comp_id, seat, *args):
        for index, sample in enumerate(original(conn, comp_id, seat, *args)):
            if seat == "b" and index == 2:
                raise RuntimeError("interrupted sample")
            yield sample

    with monkeypatch.context() as context:
        context.setattr(db, "_equity_samples", interrupted)
        with pytest.raises(RuntimeError, match="interrupted sample"):
            db.equity_series(1, max_points=5)
    assert not db.conn().in_transaction
    assert db.equity_series(1, max_points=5) == reference(db, 1, 0, 5)


def test_sparse_charts_return_bounded_rows_and_recent_queries_skip_old_history(db):
    db.add_equity(1, [point(seat, ts, ts + 1) for ts in range(5000) for seat in ("a", "b")])
    conn = db.conn()
    original = conn.row_factory
    rows = 0
    steps = 0

    def count_row(cursor, row):
        nonlocal rows
        rows += 1
        return original(cursor, row)

    def progress():
        nonlocal steps
        steps += 100
        return 0

    conn.row_factory = count_row
    try:
        chart = db.equity_series(1, max_points=10)
        assert len(chart["a"]) == len(chart["b"]) == 11
        assert rows < 40  # Includes the metadata for both seats.
        conn.set_progress_handler(progress, 100)
        latest = db.equity_latest_ts(1)
        recent = db.equity_series(1, since=latest - 1)
        assert recent["a"] == recent["b"] == [[4998, 4999], [4999, 5000]]
        assert steps < 5000  # Generous headroom, still below one full history scan.
    finally:
        conn.row_factory = original
        conn.set_progress_handler(None, 0)


def test_dashboard_range_and_export_are_independent(db):
    db.add_equity(1, [point("a", i * 60, i + 0.5) for i in range(60)])
    db.add_equity(2, [point("other", 99999, 2)])
    root = Path(__file__).resolve().parents[1]
    engine = SimpleNamespace(db=db, cfg=AppConfig(base_dir=root), comp_id=1,
                             initial_cash=1000, product_research=None, tz=timezone.utc)
    with TestClient(create_app(engine, root / "web", control_token="")) as client:
        for limit in (0, -1):
            with pytest.raises(ValueError, match="max_points"):
                db.equity_series(1, max_points=limit)
            assert client.get(f"/api/equity?max_points={limit}").status_code == 422
        for since in (0, 3480, 3600):
            res = client.get(f"/api/equity?range_sec=240&since={since}&max_points=1")
            assert res.status_code == 200
            assert res.json() == {"series": reference(db, 1, max(3300, since), 1), "initial_cash": 1000}
        res = client.get("/api/export/equity.csv")
        assert res.status_code == 200
        rows = list(csv.reader(res.content.decode("utf-8-sig").splitlines()))
        assert rows[0] == ["trader", "time", "equity"]
        assert [float(row[2]) for row in rows[1:]] == [i + 0.5 for i in range(60)]


def test_offline_demo_returns_the_documented_chart(db):
    root = Path(__file__).resolve().parents[1]
    cfg = load_config(root / "config" / "demo.yaml", base_dir=root)
    assert cfg.competition.market == "replay" and all(t.provider == "rule" for t in cfg.traders)
    cfg.storage.db_path = str(db.path)
    cfg.storage.log_dir = str(db.path.parent / "logs")
    engine = Engine(cfg, db, accelerate=True)
    try:
        for _ in range(13):
            engine._tick()
            engine._snapshot()
        with TestClient(create_app(engine, root / "web", control_token="")) as client:
            res = client.get("/api/equity?range_sec=86400&max_points=3")
            assert res.status_code == 200
            series = res.json()["series"]
            assert set(series) == {t.id for t in cfg.traders}
            assert all(len(points) == 4 for points in series.values())
            latest = db.equity_latest_ts(engine.comp_id)
            assert series == reference(db, engine.comp_id, latest - 86400, 3)
    finally:
        engine.stop()
