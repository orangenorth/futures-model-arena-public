"""Dashboard responses follow the database snapshot, not a timer."""
from contextlib import closing
from decimal import Decimal
import math
from pathlib import Path
import random
import sqlite3
from types import SimpleNamespace

from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import pytest

from arena.config import AppConfig
from arena.db import Database
from arena.models import EquityPoint
from arena.server.api import _equity_body, create_app


def point(ts, value):
    return EquityPoint("seat", ts, value, 1000, 0, 0)


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    with closing(Database(tmp_path / "offline.db")) as db:
        db.add_equity(1, [point(i * 60, i + 0.125) for i in range(60)])
        db.add_equity(2, [point(3600, -1.5)])
        engine = SimpleNamespace(db=db, cfg=AppConfig(base_dir=root), comp_id=1,
                                 initial_cash=1000, product_research=None)
        app = create_app(engine, root / "web", control_token="")
        original = db.equity_series
        reads = []

        def counted(*args, **kwargs):
            reads.append((args, kwargs))
            return original(*args, **kwargs)

        monkeypatch.setattr(db, "equity_series", counted)
        endpoint = next(route.endpoint for route in app.routes if route.path == "/api/equity")

        # Call synchronously when a test needs a specific reader connection.
        def chart(since=0, limit=1500, window=0):
            return endpoint(since=since, max_points=limit, range_sec=window)

        yield engine, app, chart, reads


def test_poll_returns_same_bytes_and_honors_every_request_parameter(dashboard):
    engine, app, chart, reads = dashboard
    with TestClient(app) as client:
        first = client.get("/api/equity?range_sec=240&max_points=2")
        second = client.get("/api/equity?range_sec=240&max_points=2")
        assert first.status_code == second.status_code == 200
        assert first.content == second.content
        assert first.headers["content-type"] == second.headers["content-type"] == "application/json"
        assert len(reads) == 1
        assert client.get("/api/equity?range_sec=240&max_points=0").status_code == 422
    assert chart(window=60).body != chart(window=240).body
    assert chart(since=3480).body != chart(since=3540).body
    assert chart(limit=1).body != chart(limit=2).body
    original = chart()
    engine.initial_cash = 1000.0
    assert chart().body != original.body  # int and float have distinct JSON spelling.
    engine.comp_id = 2
    expected = JSONResponse({"series": {"seat": [[3600.0, -1.5]]}, "initial_cash": 1000.0})
    assert chart().body == expected.body


def test_replacement_backfill_append_and_reopen_invalidate_results(dashboard):
    engine, _, chart, reads = dashboard
    db = engine.db
    original = chart(window=120)
    original.headers["x-probe"] = "request-local"
    assert "x-probe" not in chart(window=120).headers
    assert len(reads) == 1
    # This commit changes neither MAX(ts) nor the number of points.
    with closing(Database(db.path)) as writer:
        writer.add_equity(1, [point(3480, 1e-7)])
        replaced = chart(window=120).body
        assert replaced != original.body and b"1e-07" in replaced
        writer.add_equity(1, [point(3500, -4.5)])
        assert b"-4.5" in chart(window=120).body
        writer.add_equity(1, [point(3660, 3.14)])
        changed = chart(window=120).body
        assert b"3.14" in changed and b"-4.5" not in changed
    assert len(reads) == 4
    db.close()
    assert chart(window=120).body == changed
    assert len(reads) == 5


def test_local_writes_and_uncommitted_results_never_escape(dashboard):
    engine, _, chart, reads = dashboard
    db = engine.db
    before = chart().body
    db.add_equity(1, [point(3540, -12.75)])
    committed = chart().body
    assert committed != before and b"-12.75" in committed
    conn = db.conn()
    conn.execute("BEGIN")
    try:
        conn.execute("UPDATE equity_snapshots SET equity=-99 WHERE ts=3540")
        assert b"-99.0" in chart().body
        assert b"-99.0" in chart().body
        assert len(reads) == 4  # Both in-transaction reads bypass the cache.
    finally:
        conn.rollback()
    assert chart().body == committed
    assert chart().body == committed
    assert len(reads) == 5


def test_cache_is_bounded_and_custom_exports_are_not_retained(dashboard):
    engine, _, chart, reads = dashboard
    for window in (0, 86400, 604800, 2592000) * 2:
        chart(window=window)
    assert len(reads) == 4
    chart(window=30)
    chart(window=0)
    assert len(reads) == 6
    engine.db.add_equity(1, [point(1_700_000_000 + i, i / 3) for i in range(16000)])
    large = chart(limit=20000)
    assert len(large.body) > 256 * 1024
    assert chart(limit=20000).body == large.body
    assert len(reads) == 8


def test_equity_cursor_does_not_mutate_the_connection_factory(dashboard):
    engine, _, chart, _ = dashboard
    conn = engine.db.conn()
    assert conn.row_factory is sqlite3.Row
    chart(limit=7)
    chart(limit=200)
    assert conn.row_factory is sqlite3.Row
    assert conn.execute("SELECT 7 AS n").fetchone()["n"] == 7


@pytest.mark.parametrize("seat", ["model", "seat-\u4e2d\u6587\n\t\""])
def test_encoding_matches_the_previous_response_at_float_boundaries(seat):
    rng = random.Random(123)
    values = [1e-4, -1e-4, math.nextafter(1e16, 0), 123456789.125]
    values.extend((-1) ** i * 10.0 ** rng.uniform(-4, 16) for i in range(5000))
    for power in (-4, -3, 0, 9, 15):
        edge = 10.0 ** power
        values.extend([edge, math.nextafter(edge, math.inf)])
        if power > -4:
            values.append(math.nextafter(edge, 0))
    for extra in ([], [1e-5], [1e-7], [5e-324], [1e16], [1e200], [0.0, -0.0]):
        series = {seat: [[1_700_000_000.0 + i / 8, value] for i, value in enumerate(values + extra)]}
        expected = JSONResponse({"series": series, "initial_cash": 1_000.0}).body
        assert _equity_body(series, 1_000.0) == expected
    for invalid in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            _equity_body({"seat": [[1.0, invalid]]}, 1_000.0)


def test_legacy_cells_and_keys_retain_the_original_json_behavior(dashboard):
    engine, _, chart, _ = dashboard
    for seat in ("model", "\u6a21\u578b\U0001f680", "\ud800", None, b"opaque"):
        for ts, value in ((1.0, None), (None, 2.0), (1.0, "missing"), (1.0, Decimal("1.1")),
                          (1.0, 1.0), (1.0, b"blob"), (1.0, 1e16)):
            series = {seat: [[ts, value]]}
            try:
                expected = JSONResponse({"series": series, "initial_cash": 1000.0}).body
            except (TypeError, UnicodeError) as error:
                with pytest.raises(type(error)):
                    _equity_body(series, 1000.0)
            else:
                assert _equity_body(series, 1000.0) == expected
    # REAL affinity can retain text in a non-STRICT SQLite database.
    engine.db.conn().execute("UPDATE equity_snapshots SET equity='missing' WHERE competition_id=1 AND ts=3540")
    assert b'"missing"' in chart().body
    assert b'"missing"' in chart().body


def test_older_wal_snapshot_cannot_poison_new_dashboard_reads(dashboard):
    engine, _, chart, _ = dashboard
    conn = engine.db.conn()
    previous = chart().body
    with closing(Database(engine.db.path)) as writer:
        conn.execute("BEGIN")
        try:
            assert chart().body == previous
            writer.add_equity(1, [point(3540, -711.5)])
            assert chart().body == previous
            assert conn.in_transaction
        finally:
            conn.rollback()
        assert b"-711.5" in chart().body
        assert writer.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0


def test_window_endpoint_and_points_share_a_snapshot(dashboard, monkeypatch):
    engine, _, chart, _ = dashboard
    old_latest = engine.db.equity_latest_ts
    commits = []
    with closing(Database(engine.db.path)) as writer:
        def concurrent_append(comp_id):
            latest = old_latest(comp_id)
            if not commits:
                writer.add_equity(1, [point(7200, 100.25)])
                commits.append(True)
            return latest

        monkeypatch.setattr(engine.db, "equity_latest_ts", concurrent_append)
        old = chart(window=60).body
        assert b"3480.0" in old and b"7200.0" not in old
        new = chart(window=60).body
        assert b"3480.0" not in new and b"7200.0" in new
        assert new == chart(window=60).body


def test_unavailable_data_version_disables_reuse(dashboard):
    engine, _, chart, reads = dashboard
    conn = engine.db.conn()

    def no_version(action, name, *args):
        if action == sqlite3.SQLITE_PRAGMA and name == "data_version":
            return sqlite3.SQLITE_IGNORE
        return sqlite3.SQLITE_OK

    conn.set_authorizer(no_version)
    try:
        assert chart().body == chart().body
        assert len(reads) == 2
    finally:
        conn.set_authorizer(None)


@pytest.fixture
def short_chart(dashboard):
    engine, _, chart, _ = dashboard
    engine.comp_id = 3
    db = engine.db
    with closing(Database(db.path)) as writer:
        writer.add_equity(3, [EquityPoint(seat, i * 2, 10000.125 + i + j, 1, 0, 0)
                              for i in range(1, 721) for j, seat in enumerate(("z", "a"))])

        def verify(since=0, limit=300, window=0):
            # Materialize the entire current sample independently of the
            # production sampler, including its first-appearance seat order.
            rows = db.conn().execute(
                "SELECT trader_id, ts, equity FROM equity_snapshots "
                "WHERE competition_id=3 ORDER BY ts, trader_id").fetchall()
            start = max(since, rows[-1][1] - window) if window else since
            expected = {}
            for seat, ts, equity in rows:
                if ts >= start:
                    expected.setdefault(seat, []).append([ts, equity])
            for seat, points in expected.items():
                if len(points) > limit:
                    step = len(points) / limit
                    expected[seat] = [points[int(i * step)] for i in range(limit)] + [points[-1]]
            body = JSONResponse({"series": expected, "initial_cash": engine.initial_cash}).body
            assert chart(since, limit, window).body == body
            assert chart(since, limit, window).body == body
            return body

        verify()
        writer.add_equity(3, [EquityPoint("z", 1442, 800.5, 1, 0, 0)])
        verify()
        yield db, writer, chart, verify


def test_short_windows_resample_after_a_verified_write_and_backfill(short_chart):
    db, writer, _, verify = short_chart
    queries = []
    db.conn().set_trace_callback(queries.append)
    try:
        writer.add_equity(3, [EquityPoint("z", 1442, 808.125, 1, 0, 0)])
        assert b"808.125" in verify()
    finally:
        db.conn().set_trace_callback(None)
    assert any("WHERE rowid>" in sql for sql in queries)
    assert any("ts>=1442" in sql for sql in queries)
    for seat, ts, value in [("z", 1, 3.5), ("a", 708, -16.25), ("aa", 2, 9.25),
                            ("a", 1444, 10.5), ("z", 1444, 5.5)]:
        writer.add_equity(3, [EquityPoint(seat, ts, value, 1, 0, 0)])
        verify()
    verify(since=150, limit=400, window=900)
    writer.add_equity(3, [EquityPoint("a", 1446, -5.125, 1, 0, 0)])
    verify(since=150, limit=400, window=900)
    verify(limit=900)
    verify(since=1440, limit=1)
    verify()


@pytest.mark.parametrize("when", ["before", "after", "between"])
def test_untracked_sql_cannot_hide_behind_a_known_commit(short_chart, when, monkeypatch):
    db, writer, _, verify = short_chart
    with closing(sqlite3.connect(db.path, isolation_level=None)) as external:
        def edit():
            # Same rowid, timestamps and point counts. No application write API.
            external.execute("UPDATE equity_snapshots SET equity=-89.625 "
                             "WHERE competition_id=3 AND trader_id='a' AND ts=2")

        if when == "before":
            edit()
        elif when == "between":
            original = writer._equity_changes.committed

            def interleaved(*args):
                edit()
                return original(*args)

            monkeypatch.setattr(writer._equity_changes, "committed", interleaved)
        writer.add_equity(3, [EquityPoint("a", 1444, 21.75, 1, 0, 0)])
        if when == "after":
            edit()
        body = verify()
        assert b"-89.625" in body and b"21.75" in body


def test_legacy_cells_duplicate_keys_and_trigger_side_effects(short_chart):
    db, writer, _, verify = short_chart
    writer.add_equity(3, [EquityPoint("z", 1444, value, 1, 0, 0) for value in (1.0, -3.25)])
    assert b"-3.25" in verify()
    for value in (0, 1e-7, 1e19, "unknown", 30.125):
        writer.add_equity(3, [EquityPoint("z", 1446, value, 1, 0, 0)])
        verify()
    writer.conn().execute(
        "CREATE TEMP TRIGGER adjust AFTER INSERT ON equity_snapshots BEGIN "
        "UPDATE equity_snapshots SET equity=33.875 WHERE competition_id=3 AND ts=2; END")
    writer.add_equity(3, [EquityPoint("z", 1448, 5.25, 1, 0, 0)])
    assert b"33.875" in verify()
    writer.conn().execute("DROP TRIGGER adjust")
    db.conn().execute("DELETE FROM equity_snapshots WHERE competition_id=3 AND ts=4")
    verify()
    db.conn().execute("UPDATE equity_snapshots SET rowid=9223372036854775807 "
                      "WHERE competition_id=3 AND trader_id='z' AND ts=8")
    writer.add_equity(3, [EquityPoint("a", 1450, 12.75, 1, 0, 0)])
    verify()


def test_short_window_does_not_mix_snapshots_during_refresh(short_chart, monkeypatch):
    db, writer, chart, verify = short_chart
    before = verify(window=1200)
    writer.add_equity(3, [EquityPoint("z", 1442, 987.125, 1, 0, 0)])
    latest = db.equity_latest_ts
    called = []

    def race(comp_id):
        time = latest(comp_id)
        if not called:
            called.append(True)
            writer.add_equity(3, [EquityPoint("a", 1444, -633.125, 1, 0, 0)])
        return time

    monkeypatch.setattr(db, "equity_latest_ts", race)
    pinned = chart(limit=300, window=1200).body
    assert before != pinned and b"987.125" in pinned and b"-633.125" not in pinned
    assert b"-633.125" in verify(window=1200)
    assert not db.conn().in_transaction


def test_failed_writes_uncommitted_data_and_unavailable_monitor(short_chart, monkeypatch):
    db, writer, chart, verify = short_chart
    before = verify()
    with pytest.raises(sqlite3.IntegrityError):
        writer.add_equity(3, [EquityPoint("z", 1444, 8.125, 1, 0, 0),
                              EquityPoint("a", 1444, None, 1, 0, 0)])
    assert verify() == before
    conn = db.conn()
    conn.execute("BEGIN")
    try:
        conn.execute("UPDATE equity_snapshots SET equity=-123.875 WHERE competition_id=3 AND ts=2")
        assert b"-123.875" in chart(limit=300).body
    finally:
        conn.rollback()
    assert verify() == before
    db.close_equity_monitor()

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("observer unavailable")

    monkeypatch.setattr(sqlite3, "connect", unavailable)
    writer.add_equity(3, [EquityPoint("a", 1444, 54.375, 1, 0, 0)])
    assert b"54.375" in verify()


def test_daily_bookkeeping_preserves_commit_boundaries_and_checks_triggers(short_chart):
    db, writer, _, verify = short_chart
    queries = []
    db.conn().set_trace_callback(queries.append)
    try:
        with writer.equity_snapshot():
            writer.add_equity(3, [EquityPoint("a", 1444, 30.375, 1, 0, 0)])
            assert db.equity_latest_ts(3) == 1444
            writer.upsert_daily(3, "a", "2025-03-01", 1000, 1100, 1, 0)
            assert db.daily(3)[0]["end_equity"] == 1100
            writer.kv_set("snapshot_test", "one")
        assert b"30.375" in verify()
    finally:
        db.conn().set_trace_callback(None)
    assert any("WHERE rowid>" in sql for sql in queries)
    writer.conn().execute(
        "CREATE TEMP TRIGGER amend AFTER UPDATE ON kv BEGIN "
        "UPDATE equity_snapshots SET equity=-54.625 WHERE competition_id=3 AND ts=2; END")
    with writer.equity_snapshot():
        writer.add_equity(3, [EquityPoint("a", 1446, 1100.75, 1, 0, 0)])
        writer.kv_set("snapshot_test", "two")
    assert b"-54.625" in verify()
    with pytest.raises(RuntimeError, match="bookkeeping failed"):
        with writer.equity_snapshot():
            writer.add_equity(3, [EquityPoint("z", 1448, 40.875, 1, 0, 0)])
            raise RuntimeError("bookkeeping failed")
    assert b"40.875" in verify()
    assert not writer.conn().in_transaction


def test_multiple_commits_and_reader_reopen_discard_the_prefix(short_chart):
    db, writer, _, verify = short_chart
    writer.add_equity(3, [EquityPoint("a", 2, -94.125, 1, 0, 0)])
    writer.add_equity(3, [EquityPoint("a", 1444, 56.375, 1, 0, 0)])
    body = verify()
    assert b"-94.125" in body and b"56.375" in body
    db.close()
    assert db._equity_changes.observer is None
    assert verify() == body
    writer.add_equity(3, [EquityPoint("z", 1446, -18.375, 1, 0, 0)])
    assert b"-18.375" in verify()
    assert writer.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0


@pytest.mark.parametrize("interior", ["aligned", "replaced", "different", "unavailable"])
def test_short_rebuild_uses_verified_points_before_sampling(short_chart, monkeypatch, interior):
    db, writer, _, verify = short_chart
    calls = []
    grouped = db._equity_aligned

    def traced(conn, comp_id, since, seats, count, limit, *, check_column=None):
        if count == limit:
            assert check_column is not None
            calls.append((tuple(seats), count))
            if interior == "unavailable":
                return None
        return grouped(conn, comp_id, since, seats, count, limit, check_column=check_column)

    monkeypatch.setattr(db, "_equity_aligned", traced)
    if interior == "replaced":
        writer.add_equity(3, [EquityPoint("a", 500, 700.125, 1, 0, 0)])
    if interior == "different":
        # Identical counts and boundary timestamps, different interior keys.
        writer.conn().execute(
            "UPDATE equity_snapshots SET ts=501 WHERE competition_id=3 AND trader_id='a' AND ts=500")
        writer.conn().commit()
    # Any intervening writes must lead to a fresh, verified revision.
    verify()
    writer.add_equity(3, [EquityPoint("a", 1442, 999.75, 1, 0, 0)])
    # Moving the window back forces a rebuild. A replaced key and an
    # interior hole both need their own exact fallback.
    verify(since=100, limit=301)
    calls.clear()
    writer.add_equity(3, [EquityPoint(seat, 1444, 1001.25, 1, 0, 0) for seat in ("z", "a")])
    verify(limit=301)
    assert calls == [(("a", "z"), 722)]
    calls.clear()
    writer.add_equity(3, [EquityPoint(seat, 1446, 900.125, 1, 0, 0) for seat in ("z", "a")])
    verify(limit=301)
    assert not calls
    verify(limit=900)


def test_retained_column_has_the_same_numeric_rules_as_response_pairs():
    from arena.equity_window import _numeric_column, numeric_pairs

    for edge in (1e-4, 1e16):
        for sign in (-1, 1):
            n = sign * edge
            for value in (math.nextafter(n, -math.inf), n, math.nextafter(n, math.inf)):
                assert _numeric_column([1.0, value]) == numeric_pairs([[1.0, value]])
    for value in (0.0, -0.0, 1, True, None, Decimal("5.0"), "1", math.nan, math.inf, -math.inf):
        assert not _numeric_column([1.0, value])


@pytest.mark.parametrize("unseen", [1e-9, "legacy", -1e16])
def test_unselected_irregular_value_does_not_enter_a_numeric_window(short_chart, unseen):
    db, writer, _, verify = short_chart
    # Ordinal 1 is not visible with the first limit. An in-place update
    # leaves row order and seat lengths unchanged.
    writer.conn().execute(
        "UPDATE equity_snapshots SET equity=? WHERE competition_id=3 AND trader_id='a' AND ts=4", (unseen,))
    writer.conn().commit()
    verify()
    writer.add_equity(3, [EquityPoint("a", 1442, 25.5, 1, 0, 0)])
    verify(limit=301)
    writer.add_equity(3, [EquityPoint(seat, 1444, 27.5, 1, 0, 0) for seat in ("z", "a")])
    verify(limit=901)
    # Regular calls still return the mutable, detached list representation.
    plain = db.equity_series(3, max_points=901)
    assert type(plain) is dict and plain["a"][1] == [4, unseen]


@pytest.fixture
def new_chart(dashboard):
    engine, _, chart, calls = dashboard
    engine.comp_id = 8
    db = engine.db
    with closing(Database(db.path)) as writer:
        writer.add_equity(8, [EquityPoint(seat, i * 2, 1200.5 + i + j, 1, 0, 0)
                              for i in range(1, 513) for j, seat in enumerate(("z", "a"))])
        db.close()

        def expected(limit, start=0):
            raw = writer.conn().execute(
                "SELECT trader_id, ts, equity FROM equity_snapshots "
                "WHERE competition_id=8 AND ts>=? ORDER BY ts, trader_id", (start,))
            groups = {}
            for seat, ts, equity in raw:
                groups.setdefault(seat, []).append([ts, equity])
            for seat, points in groups.items():
                if len(points) > limit:
                    step = len(points) / limit
                    groups[seat] = [points[int(i * step)] for i in range(limit)] + [points[-1]]
            return JSONResponse({"series": groups, "initial_cash": engine.initial_cash}).body

        yield db, writer, chart, calls, expected


def append_tick(writer, time):
    writer.add_equity(8, [EquityPoint(seat, time, time + j + 0.25, 1, 0, 0)
                          for j, seat in enumerate(("z", "a"))])


@pytest.mark.parametrize("limit", [256, 399, 510, 511, 512, 800])
def test_first_append_only_fetches_the_missing_ordinals(new_chart, monkeypatch, limit):
    db, writer, chart, calls, expected = new_chart
    fetch = db._equity_join
    seen = []

    def measured(*args, **kw):
        rows = fetch(*args, **kw)
        seen.append(len(rows))
        return rows

    monkeypatch.setattr(db, "_equity_join", measured)
    assert chart(limit=limit).body == expected(limit)
    assert chart(limit=limit).body == expected(limit) and len(calls) == 1
    assert seen == [min(limit + 1, 512)]
    append_tick(writer, 1026)
    assert chart(limit=280).body == expected(280)
    assert seen[1:] == ([511 - limit] if limit < 511 else [])
    append_tick(writer, 1028)
    assert chart(since=6, limit=800).body == expected(800, 6)
    assert seen[1:] == ([511 - limit] if limit < 511 else [])
    assert not db.conn().in_transaction


@pytest.mark.parametrize("kind", ["moved", "missing", "other_clock", "bad_cell", "outside", "backfill",
                                  "replaced", "two_commits", "trigger", "reopen"])
def test_first_refresh_respects_unaligned_or_changed_history(new_chart, kind):
    db, writer, chart, _, expected = new_chart
    conn = writer.conn()
    if kind == "moved":
        writer.add_equity(8, [EquityPoint("a", 4, -901.25, 1, 0, 0)])
    if kind == "missing":
        conn.execute("DELETE FROM equity_snapshots WHERE competition_id=8 AND trader_id='z' AND ts=4")
    if kind == "other_clock":
        conn.execute("UPDATE equity_snapshots SET ts=5 WHERE competition_id=8 AND trader_id='z' AND ts=4")
    if kind == "bad_cell":
        conn.execute("UPDATE equity_snapshots SET equity='legacy' WHERE competition_id=8 AND ts=4")
    if kind == "trigger":
        conn.execute("CREATE TRIGGER on_tick AFTER INSERT ON equity_snapshots BEGIN "
                     "UPDATE equity_snapshots SET equity=-7.125 WHERE competition_id=8 AND ts=2; END")
    assert chart(limit=256).body == expected(256)
    if kind == "outside":
        conn.execute("UPDATE equity_snapshots SET equity=-689.25 WHERE competition_id=8 AND ts=2")
    if kind == "reopen":
        db.close()
    if kind == "two_commits":
        append_tick(writer, 1026)
    append_tick(writer, {"backfill": 3, "replaced": 4}.get(kind, 1028))
    assert chart(limit=900).body == expected(900)
    append_tick(writer, 1030)
    assert chart(limit=415).body == expected(415)


def test_existing_implicit_wal_reader_never_certifies_an_old_sample(new_chart):
    db, writer, chart, _, expected = new_chart
    prior = expected(256)
    reader = db.conn()
    with closing(reader.execute("SELECT ts FROM equity_snapshots ORDER BY rowid")) as held:
        assert held.fetchone() and not reader.in_transaction
        writer.conn().execute("UPDATE equity_snapshots SET equity=-12.25 WHERE competition_id=8 AND ts=2")
        assert chart(limit=256).body == prior
    append_tick(writer, 1026)
    assert chart(limit=800).body == expected(800)


def test_new_reader_detects_change_between_observations(new_chart, monkeypatch):
    db, writer, chart, _, expected = new_chart
    prior = expected(256)
    latest = db.equity_latest_ts

    def edit_after_snapshot(comp_id):
        result = latest(comp_id)
        writer.conn().execute("UPDATE equity_snapshots SET equity=-55.125 WHERE competition_id=8 AND ts=2")
        return result

    monkeypatch.setattr(db, "equity_latest_ts", edit_after_snapshot)
    assert chart(limit=256, window=1200).body == prior
    append_tick(writer, 1026)
    assert chart(limit=800).body == expected(800)


def test_append_during_first_gap_read_is_seen_only_by_the_next_request(new_chart, monkeypatch):
    db, writer, chart, _, expected = new_chart
    assert chart(limit=256).body == expected(256)
    append_tick(writer, 1026)
    prior = expected(800)
    original = db._equity_join
    seen = []

    def append(*args, **kwargs):
        if not seen:
            append_tick(writer, 1028)
            seen.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(db, "_equity_join", append)
    assert chart(limit=800).body == prior and seen
    assert chart(limit=800).body == expected(800)
    assert not db.conn().in_transaction


@pytest.fixture
def aligned_chart(dashboard):
    engine, _, chart, reads = dashboard
    db = engine.db
    engine.comp_id = 9
    seats = ("z", "a", "y", "c")
    with closing(Database(db.path)) as writer:
        def tick(ts, keys=seats):
            return [EquityPoint(seat, ts, ts + j + 0.25, 1, 0, 0) for j, seat in enumerate(keys)]

        writer.add_equity(9, [point for i in range(1, 513) for point in tick(2 * i)])
        db.close()

        def expected(limit=300, since=0):
            rows = writer.conn().execute(
                "SELECT trader_id, ts, equity FROM equity_snapshots "
                "WHERE competition_id=9 AND ts>=? ORDER BY ts, trader_id", (since,))
            result = {}
            for seat, ts, value in rows:
                result.setdefault(seat, []).append([ts, value])
            for seat, pairs in result.items():
                if len(pairs) > limit:
                    step = len(pairs) / limit
                    result[seat] = [pairs[int(i * step)] for i in range(limit)] + [pairs[-1]]
            return JSONResponse({"series": result, "initial_cash": engine.initial_cash}).body

        yield db, writer, chart, tick, expected, lambda: reads[-1][1]["_window"]


@pytest.mark.parametrize("limit,span", [(256, 0), (413, 0), (512, 0), (600, 640)])
def test_dense_chart_advances_and_replaces_one_verified_tick(aligned_chart, limit, span):
    db, writer, chart, tick, expected, window = aligned_chart
    assert chart(limit=limit, window=span).body == expected(limit, 1024 - span if span else 0)
    initial = window().aligned
    assert (initial is not None) == (limit < 512)
    for ts, seats in [(1026, "czya"), (1026, "aycz"), (1028, "yzac")]:
        writer.add_equity(9, tick(ts, seats))
        assert chart(limit=limit, window=span).body == expected(limit, ts - span if span else 0)
        assert window().aligned is initial
    # Different limits, widening the window and ordinary callers may not reuse
    # a narrower sample or expose mutable references to the retained history.
    got = db.equity_series(9, max_points=800)
    assert type(got["a"][0]) is list
    got["a"][0][1] = -1
    writer.add_equity(9, tick(1030))
    assert chart(limit=800).body == expected(800)
    assert not db.conn().in_transaction


@pytest.mark.parametrize("edit", ["hole", "extra", "offset", "clock", "legacy"])
def test_dense_chart_needs_proof_of_hidden_keys_and_values(aligned_chart, edit):
    _, writer, chart, tick, expected, window = aligned_chart
    sql = {
        "hole": "DELETE FROM equity_snapshots WHERE trader_id='a' AND ts=4",
        "offset": "UPDATE equity_snapshots SET rowid=99999 WHERE trader_id='c' AND ts=4",
        "clock": "UPDATE equity_snapshots SET ts=5 WHERE trader_id='y' AND ts=4",
        "legacy": "UPDATE equity_snapshots SET equity='text' WHERE trader_id='y' AND ts=4",
    }
    if edit == "extra":
        writer.add_equity(9, tick(5, "z"))
    else:
        writer.conn().execute(sql[edit])
    assert chart(limit=256).body == expected(256)
    assert window().aligned is None
    writer.add_equity(9, tick(1026))
    assert chart(limit=900).body == expected(900)


@pytest.mark.parametrize("edit", ["backfill", "new", "repeated", "separate", "mixed", "untracked",
                                  "older", "trigger", "irregular", "lower_bound", "gap", "limit"])
def test_dense_chart_rejects_unproved_appends(aligned_chart, monkeypatch, edit):
    db, writer, chart, tick, expected, window = aligned_chart
    if edit == "trigger":
        writer.conn().execute("CREATE TRIGGER changed AFTER INSERT ON equity_snapshots BEGIN "
                              "UPDATE equity_snapshots SET equity=-70.25 WHERE ts=4; END")
    assert chart(limit=300, since=4 if edit == "lower_bound" else 0).body == expected(
        since=4 if edit == "lower_bound" else 0)
    saved = window().aligned
    assert saved is not None
    if edit == "older":
        with closing(db.conn().execute("SELECT ts FROM equity_snapshots ORDER BY rowid")) as held:
            assert held.fetchone() and not db.conn().in_transaction
            old = expected(301)
            writer.add_equity(9, tick(1026))
            assert chart(limit=301).body == old
    else:
        if edit == "separate":
            writer.add_equity(9, tick(1025))
        if edit == "untracked":
            writer.conn().execute("UPDATE equity_snapshots SET equity=-70.25 WHERE ts=4")
        if edit == "gap":
            writer.conn().execute("UPDATE equity_snapshots SET rowid=99999 WHERE ts=4 AND trader_id='z'")
        if edit == "limit":
            monkeypatch.setattr("arena.db._EQUITY_KEY_LIMIT", 2048)
        rows = tick(1026)
        if edit == "backfill":
            rows = tick(256, "aycz")
        if edit == "new":
            rows = tick(1026, "zacx")
        if edit == "repeated":
            rows = tick(1026, "zzca")
        if edit == "mixed":
            rows[-1] = tick(1027, "c")[0]
        if edit == "irregular":
            rows[-1] = EquityPoint("c", 1026, "legacy", 1, 0, 0)
        writer.add_equity(9, rows)
    assert chart(limit=800).body == expected(800)
    writer.add_equity(9, tick(1028))
    assert chart(limit=900).body == expected(900)
    assert window().aligned is not saved


def test_commit_during_dense_refresh_stays_out_of_the_pinned_snapshot(aligned_chart, monkeypatch):
    _, writer, chart, tick, expected, window = aligned_chart
    assert chart(limit=300).body == expected()
    advance = window().advance
    writer.add_equity(9, tick(1026))
    before = expected()
    with monkeypatch.context() as patch:
        def write_during_read(*args):
            writer.add_equity(9, tick(1028))
            return advance(*args)

        patch.setattr(window(), "advance", write_during_read)
        assert chart(limit=300).body == before
    assert expected() != before
    assert chart(limit=300).body == expected()


@pytest.mark.parametrize("window_sec", [0, 880])
def test_packed_chart_rechecks_every_endpoint_across_limit_changes(aligned_chart, window_sec):
    db, writer, chart, tick, expected, window = aligned_chart
    # The arrangement is a private SQLite fixture. Keep exactly one contiguous
    # block of rows to exercise the span proof without any other competition.
    writer.conn().execute("DELETE FROM equity_snapshots WHERE competition_id <> 9")
    assert chart(limit=300, window=window_sec).body == expected(300, 1024 - window_sec if window_sec else 0)
    initial = window().aligned
    assert initial is not None
    for index, end in enumerate([1026, 1030, 1030, 1032, 1036, 1040, 1040, 1044]):
        limit = [256, 270, 700, 4096][index % 4]
        writer.add_equity(9, tick(end, "ayzc" if index % 2 else "zyca"))
        assert chart(limit=limit, window=window_sec).body == expected(limit, end - window_sec if window_sec else 0)
        assert window().aligned is initial
        assert not db.conn().in_transaction


def test_dense_chart_keeps_matching_ordinals_after_a_long_time_gap(aligned_chart):
    _, writer, chart, tick, expected, window = aligned_chart
    assert chart(limit=300).body == expected()
    initial = window().aligned
    assert initial is not None
    writer.add_equity(9, tick(5000))
    assert chart(limit=300, window=60).body == expected(300, 4940)
    assert window().aligned is initial
    writer.add_equity(9, tick(5001))
    assert chart(limit=300, window=60).body == expected(300, 4941)
    assert chart(limit=300, window=0).body == expected(300)
    assert window().aligned is not initial


@pytest.mark.parametrize("edit", ["replace_old", "external_append", "other_competition"])
def test_unobserved_commit_before_snapshot_prevents_reuse(aligned_chart, monkeypatch, edit):
    db, writer, chart, tick, expected, window = aligned_chart
    assert chart(limit=300).body == expected()
    initial = window().aligned
    assert initial is not None
    writer.add_equity(9, tick(1026))
    original = db._equity_changes.snapshot
    changed = False

    def race(**kwargs):
        nonlocal changed
        revision = original(**kwargs)
        if not changed:
            changed = True
            if edit == "replace_old":
                writer.conn().execute("UPDATE equity_snapshots SET equity=-31.5 WHERE ts=2")
            else:
                writer.add_equity(9 if edit == "external_append" else 42, tick(1028))
        return revision

    with monkeypatch.context() as patch:
        patch.setattr(db._equity_changes, "snapshot", race)
        actual = chart(limit=300).body
    assert changed and actual == expected()
    writer.add_equity(9, tick(1030))
    assert chart(limit=700).body == expected(700)
    assert window().aligned is not initial
    assert not db.conn().in_transaction


def test_numeric_pairs_still_encode_without_tuple_support(aligned_chart, monkeypatch):
    _, writer, chart, tick, expected, window = aligned_chart
    monkeypatch.setattr("arena.server.api._WINDOW_ENCODER", None)
    assert chart(limit=300).body == expected()
    assert window().aligned is not None
    writer.add_equity(9, tick(1026))
    assert chart(limit=300).body == expected()