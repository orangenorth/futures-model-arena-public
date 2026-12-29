"""Track a short, verified prefix of the equity chart without a database migration."""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from math import isfinite
from operator import itemgetter
from pathlib import Path
import sqlite3
import threading
from weakref import WeakValueDictionary


def _scalar(conn, sql):
    cursor = conn.cursor()
    cursor.row_factory = None
    row = cursor.execute(sql).fetchone()
    return row[0] if row else None


@dataclass(frozen=True, eq=False)
class Revision:
    # A parent is recorded only for an isolated, successful add_equity commit.
    # Retain the token rather than a linked list of superseded revisions.
    token: object
    parent: object = None
    inserted: int = 0
    last_id: int | None = None


@dataclass
class _Write:
    previous: Revision
    version: int
    total: int
    inserted: int = 0
    metadata: int = 0
    last_id: int | None = None

    def record(self, writer, inserted):
        try:
            self.last_id = _scalar(writer, "SELECT last_insert_rowid()")
            self.inserted = inserted
        except sqlite3.Error:
            # The actual write has already committed.
            self.last_id = None


class EquityChanges:
    """Observe commits with one optional read-only connection per database.

    SQLite's data_version is local to a connection. It can coalesce several
    commits, so a +1 on the reader alone cannot prove a pure append. The
    observer flags changes outside the known snapshot and the writer checks
    that nobody else committed between its BEGIN IMMEDIATE and publication.
    The writer also counts all changes, including triggers. Only fixed daily
    and key/value upserts can accompany the equity insertions.
    """

    _files = WeakValueDictionary()
    _files_lock = threading.Lock()

    @classmethod
    def for_file(cls, path: Path):
        path = path.resolve()
        with cls._files_lock:
            monitor = cls._files.get(path)
            if monitor is None:
                monitor = cls._files[path] = cls(path)
            return monitor

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.armed = False
        self.observer = None
        self.version = None
        self.revision = None

    def close(self):
        with self.lock:
            if self.observer is not None:
                self.armed = False
                self.observer.close()
                self.observer = self.revision = self.version = None

    def _observe(self):
        version = _scalar(self.observer, "PRAGMA data_version")
        if version is None or version != self.version:
            self.version = version
            self.revision = Revision(object()) if version is not None else None
        return self.revision

    def snapshot(self, *, arm=False, start=False):
        with self.lock:
            try:
                if self.observer is None:
                    if not (arm or start):
                        return None
                    self.observer = sqlite3.connect(
                        self.path.as_uri() + "?mode=ro", uri=True, timeout=0,
                        check_same_thread=False, isolation_level=None,
                    )
                if arm:
                    self.armed = True
                return self._observe()
            except sqlite3.Error:
                self.revision = self.version = None
                return None

    def before_write(self, writer):
        # Only the first write following a compatible chart can extend it.
        if not self.armed:
            return None
        with self.lock:
            try:
                if self.armed:
                    self.armed = False
                    revision = self._observe()
                    version = _scalar(writer, "PRAGMA data_version")
                    if revision is not None and version is not None:
                        return _Write(revision, version, writer.total_changes)
            except sqlite3.Error:
                pass
        return None

    def committed(self, writer, write):
        if (write is None or not 0 < write.inserted <= 256 or write.last_id is None
                or writer.in_transaction):
            return
        with self.lock:
            if self.revision is not write.previous:
                return
            try:
                current = _scalar(self.observer, "PRAGMA data_version")
                if (current is not None and current != self.version
                        and writer.total_changes == write.total + write.inserted + write.metadata
                        and _scalar(writer, "PRAGMA data_version") == write.version):
                    self.revision = Revision(object(), write.previous.token, write.inserted, write.last_id)
                    self.version = current
            except sqlite3.Error:
                # A missing proof only means the next reader must rebuild.
                self.revision = self.version = None


class NumericSeries(dict):
    """A request-local selection of verified pairs for the numeric JSON encoder."""


def numeric_pairs(points):
    for ts, eq in points:
        if not (type(ts) is float and type(eq) is float
                and 1e-4 <= abs(ts) < 1e16 and 1e-4 <= abs(eq) < 1e16):
            return False
    return True


def _numeric_column(values):
    # Match numeric_pairs on a dense column. Timestamp values are shared
    # across seats, so the join needs to check that column only once.
    for value in values:
        if type(value) is not float or not (1e-4 <= value < 1e16 or -1e16 < value <= -1e-4):
            return False
    return True


class DeferredRows:
    """Keep only SQLite keys for unselected ordinals until a verified append."""

    def __init__(self):
        self.keys = None

    def capture(self, ids, targets, offsets):
        # ids are the complete, ordered rowids of the first seat. The caller
        # has compared all other seats' normalized keys, including hidden rows.
        visible = set(targets)
        missing = [i for i in range(len(ids)) if i not in visible]
        self.keys = "[" + ",".join(ids[i] for i in missing) + "]"
        self.offsets = offsets
        self.visible = targets
        self.missing = missing

    def check(self, values):
        if self.keys is not None and not _numeric_column(values):
            self.keys = None

    def expand(self, cursor, comp_id, since, sample, join):
        # In the same read transaction, fetch the unselected points once.
        # The checked join also detects a missing seat or mismatched timestamp.
        rows = join(cursor, comp_id, since, self.offsets, self.keys)
        if len(rows) != len(self.missing):
            return None
        stamps = list(map(itemgetter(1), rows))
        if not _numeric_column(stamps):
            return None
        complete = {}
        for i, seat in enumerate(self.offsets, 2):
            values = list(map(itemgetter(i), rows))
            if not _numeric_column(values):
                return None
            points = [None] * (len(self.missing) + len(self.visible))
            for j, point in zip(self.visible, sample[seat], strict=True):
                points[j] = point
            for j, ts, value in zip(self.missing, stamps, values, strict=True):
                points[j] = [ts, value]
            complete[seat] = points
        return complete


class NumericTuples(dict):
    """Private request-local immutable pairs for the chart serializer."""


class _AlignedHistory:
    """Bounded snapshot rows with one verified clock for every seat."""

    def __init__(self, seats, rows):
        self.seats = tuple(seats)
        self.rows = rows

    def sample(self, limit, positions):
        rows = self.rows
        if len(rows) > limit:
            rows = itemgetter(*positions(len(rows), limit))(rows)
        return NumericTuples({seat: list(map(itemgetter(0, i), rows))
                              for i, seat in enumerate(self.seats, 1)})

    def advance(self, cursor, previous, revision, comp_id, since, bound):
        # Only a single, fully aligned tick may extend or replace the endpoint.
        # Check the new keys in the reader's snapshot even after writer attestation:
        # an older implicit WAL transaction may still be held by a live cursor.
        n = len(self.seats)
        if revision.inserted != n or revision.last_id != previous.last_id + n:
            return False
        rows = cursor.execute(
            "SELECT rowid, competition_id, trader_id, ts, equity FROM equity_snapshots "
            "WHERE rowid>? ORDER BY rowid LIMIT ?", (previous.last_id, n + 1)
        ).fetchall()
        if len(rows) != n or rows[-1][0] != revision.last_id:
            return False
        previous_end = self.rows[-1][0]
        end = rows[0][3]
        if not _numeric_column((end,)) or end < previous_end or end < since:
            return False
        values = {seat: value for _, cid, seat, ts, value in rows
                  if cid == comp_id and ts == end and type(ts) is float}
        if values.keys() != set(self.seats) or not _numeric_column(values.values()):
            return False
        first = bisect_left(self.rows, (since,))
        last = len(self.rows) - (end == previous_end)
        if (last - first + 1) * n > bound:
            return False
        tick = (end, *(values[seat] for seat in self.seats))
        if first:
            del self.rows[:first]
        if end == previous_end:
            self.rows[-1] = tick
        else:
            self.rows.append(tick)
        return True


class EquityWindow:
    """One private chart window. Direct series callers always get fresh lists."""

    def __init__(self):
        self.aligned = self.revision = None
        self.points = {}
        self.deferred = None

    def prime(self, revision, comp_id, since, seats, rows, limit, positions):
        if not all(type(seat) is str and seat.isascii() for seat in seats):
            return None
        from itertools import chain
        if not _numeric_column(chain.from_iterable(rows)):
            return None
        chart = _AlignedHistory(seats, rows)
        self.revision, self.comp_id, self.since = revision, comp_id, since
        self.aligned, self.points, self.deferred = chart, {}, None
        return chart.sample(limit, positions)

    def discard_aligned(self):
        self.aligned = self.revision = None

    def advance(self, cursor, revision, comp_id, since, limit, positions, bound):
        chart, previous = self.aligned, self.revision
        self.discard_aligned()
        if (revision.parent is previous.token and self.comp_id == comp_id and since >= self.since
                and chart.advance(cursor, previous, revision, comp_id, since, bound)):
            self.revision, self.since, self.aligned = revision, since, chart
            return chart.sample(limit, positions)
        return None

    def seed(self, revision, comp_id, since, series, deferred):
        # The sample is a private API result. Ordinary series calls never
        # share mutable pairs with a future response.
        if deferred.keys is None or not all(type(k) is str and k.isascii() for k in series):
            return series
        self.revision, self.comp_id, self.since = revision, comp_id, since
        self.aligned = None
        self.points = series
        self.deferred = deferred if deferred.missing else None
        return NumericSeries(series)

    def _dirty_since(self, cursor, revision, comp_id, since):
        if (self.revision is None or self.revision.token is not revision.parent
                or self.comp_id != comp_id or since < self.since):
            return None
        # Re-read the actual SQLite keys, never infer a replacement from the
        # previous MAX(ts). Gaps, duplicates or rowid overflow force a rebuild.
        rows = cursor.execute(
            "SELECT rowid, ts FROM equity_snapshots WHERE rowid>? ORDER BY rowid LIMIT ?",
            (self.revision.last_id, revision.inserted + 1),
        ).fetchall()
        if (len(rows) != revision.inserted or rows[-1][0] != revision.last_id
                or rows[-1][0] != self.revision.last_id + revision.inserted
                or any(type(ts) is not float or not isfinite(ts) for _, ts in rows)):
            return None
        return min(ts for _, ts in rows)

    def read(self, cursor, revision, comp_id, since, counts, limit, query, positions, aligned=None, join=None):
        if self.aligned is not None:
            self.discard_aligned()
        dirty = self._dirty_since(cursor, revision, comp_id, since)
        previous = self.points
        if dirty is not None and self.deferred is not None:
            # A partial history can be expanded only when no old key moved.
            # Replacements and backfills require a full, verified rebuild.
            if dirty <= max(points[-1][0] for points in previous.values()):
                dirty = None
            else:
                previous = self.deferred.expand(cursor, comp_id, since, previous, join)
                if previous is None:
                    return None
        # The reader must see the attested insertion, including when a caller
        # has an open cursor on an earlier WAL snapshot.
        if dirty is None and cursor.execute("SELECT MAX(rowid) FROM equity_snapshots").fetchone()[0] != revision.last_id:
            return None
        start = since if dirty is None else max(since, dirty)
        # On a full rebuild, reuse the database's checked, unsampled join.
        # Equal lengths alone do not prove alignment. The helper checks seat
        # keys and timestamps and reads moved or missing points separately.
        grouped = None
        if start == since and aligned is not None and len(counts) > 1:
            length = counts[0][1]
            if length and all(n == length for _, n in counts):
                grouped = aligned(cursor.connection, comp_id, since, [seat for seat, _ in counts],
                                  length, length, check_column=_numeric_column)

        numeric = True
        series, selected, indices = {}, {}, {}
        for seat, count in counts:
            if not count:
                continue
            if grouped is not None:
                suffix = grouped[seat]
            else:
                suffix = [[ts, eq] for ts, eq in cursor.execute(query, (comp_id, seat, start))]
            numeric = (numeric and type(seat) is str and seat.isascii()
                       and (grouped is not None or numeric_pairs(suffix)))
            if start > since and seat in previous:
                old = previous[seat]
                points = old[bisect_left(old, [since]):bisect_left(old, [start])]
                points.extend(suffix)
            else:
                points = suffix
            if len(points) != count:
                return None
            series[seat] = points
            if count <= limit:
                selected[seat] = points
            else:
                if count not in indices:
                    # The sampler always returns the regular ordinals plus
                    # the final point. Reuse one gather operation per length.
                    indices[count] = itemgetter(*positions(count, limit))
                selected[seat] = list(indices[count](points))
        ordered = sorted(selected.items(), key=lambda item: item[1][0][0])
        if not numeric:
            return dict(ordered)
        self.revision, self.deferred = revision, None
        self.comp_id, self.since, self.points = comp_id, since, series
        return NumericSeries(ordered)
