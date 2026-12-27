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
