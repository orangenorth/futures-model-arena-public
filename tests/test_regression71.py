"""Offline CSV export must only read the supplied competition database."""
import csv
import sqlite3
import sys
from contextlib import closing

import pytest

from arena.db import Database
from scripts import export_results


def export(monkeypatch, source, output, *extra):
    monkeypatch.setattr(sys, "argv", [
        "export_results.py", "--db", str(source), "--out", str(output), *extra,
    ])
    export_results.main()


def test_missing_database_is_not_created(tmp_path, monkeypatch):
    source = tmp_path / "missing" / "arena.db"
    with pytest.raises(SystemExit) as exc:
        export(monkeypatch, source, tmp_path / "results")
    assert exc.value.code == 2
    assert not source.parent.exists()


def test_unrelated_database_keeps_its_schema(tmp_path, monkeypatch):
    source = tmp_path / "other.db"
    with closing(sqlite3.connect(source)) as con:
        con.execute("CREATE TABLE unrelated (id INTEGER)")
    original = source.read_bytes()
    with pytest.raises(SystemExit) as exc:
        export(monkeypatch, source, tmp_path / "results")
    assert exc.value.code == 2
    assert source.read_bytes() == original
    assert not (tmp_path / "results").exists()


def test_invalid_competition_fails_without_stale_success(tmp_path, monkeypatch):
    source = tmp_path / "arena.db"
    with closing(Database(source)) as db:
        db.create_competition("demo", "replay", 1000, "{}")
    with pytest.raises(SystemExit) as exc:
        export(monkeypatch, source, tmp_path / "results", "--competition", "999")
    assert exc.value.code == 2
    assert not (tmp_path / "results").exists()


def test_export_cannot_overwrite_its_source(tmp_path, monkeypatch):
    source = tmp_path / "daily.csv"
    with closing(Database(source)) as db:
        db.create_competition("demo", "replay", 1000, "{}")
    original = source.read_bytes()
    with pytest.raises(SystemExit) as exc:
        export(monkeypatch, source, tmp_path)
    assert exc.value.code == 2
    assert source.read_bytes() == original
    assert not (tmp_path / "leaderboard.csv").exists()


def test_live_export_uses_one_snapshot_and_releases_reader(tmp_path, monkeypatch):
    source = tmp_path / "arena #1 %.db"
    output = tmp_path / "results"
    with closing(Database(source)) as writer:
        cid = writer.create_competition("demo", "replay", 1000, "{}")
        writer.upsert_daily(cid, "t", "2026-01-01", 1000, 1001, 0, 0)
        original = Database.traders

        def concurrent_update(reader, comp_id):
            writer.upsert_daily(cid, "t", "2026-01-02", 1001, 1002, 0, 0)
            return original(reader, comp_id)

        monkeypatch.setattr(Database, "traders", concurrent_update)
        export(monkeypatch, source, output)
        with (output / "daily.csv").open(encoding="utf-8-sig", newline="") as f:
            assert [row["day"] for row in csv.DictReader(f)] == ["2026-01-01"]
        assert len(writer.daily(cid)) == 2
        assert writer.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0


def test_read_only_connection_rejects_writes(tmp_path):
    source = tmp_path / "arena.db"
    with closing(Database(source)) as db:
        db.create_competition("demo", "replay", 1000, "{}")
    with closing(Database(source, read_only=True)) as reader:
        assert reader.active_competition()["name"] == "demo"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.conn().execute("DELETE FROM competitions")
