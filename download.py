import hashlib
from exports import Index, normalized, parse, retry_io, scan
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path


class QueueLimitError(RuntimeError):
    pass


class SelectionMismatch(RuntimeError):
    """A click has not produced the expected selection state."""


class CounterUnavailable(SelectionMismatch):
    """The isolated counter reader did not return a usable response."""


class NotClicked(SelectionMismatch):
    """Submission was cancelled before sending any mouse input."""


@dataclass(frozen=True)
class Clip:
    camera: str
    start: datetime
    end: datetime

    @classmethod
    def from_screen(cls, day: date, camera: str, stamp: str, duration: int):
        start = datetime.fromisoformat(f"{day.isoformat()}T{stamp}")
        return cls(camera, start, start + timedelta(seconds=duration))

    @property
    def key(self):
        camera_id = hashlib.sha256(self.camera.encode("utf-8")).hexdigest()
        return (self.start.date().isoformat(), camera_id,
                self.start.isoformat(), self.end.isoformat())


def batches(items, limit):
    if not 1 <= limit <= 50:
        raise ValueError("Batch size must be in 1..50")
    for index in range(0, len(items), limit):
        yield items[index:index + limit]


def export_times(path: Path, clip: Clip):
    info = parse(path)
    if info and info[0] == normalized(clip.camera) and info[1].date() == clip.start.date():
        return info[1:]
    return None


def export_matches(path: Path, clip: Clip):
    times = export_times(path, clip)
    return bool(times and times[0] == clip.start and abs((times[1] - clip.end).total_seconds()) <= 1)


def export_candidates(clip, candidates):
    return (candidates if isinstance(candidates, Index) else Index(candidates)).matches(clip)


def exports_for_day(root, day):
    return list(retry_io(lambda: scan(root, day)))


class Ledger:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.retry_limit = 3
        self.monitor = None
        self.progress = None
        self.connection = sqlite3.connect(path)
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS recordings (
                date TEXT, camera_id TEXT, start_time TEXT, end_time TEXT,
                camera_name TEXT NOT NULL, local_path TEXT, file_size INTEGER,
                download_status TEXT NOT NULL DEFAULT 'pending',
                verification_status TEXT NOT NULL DEFAULT 'pending',
                retry_count INTEGER NOT NULL DEFAULT 0, error_message TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(date, camera_id, start_time, end_time)
            );
            CREATE INDEX IF NOT EXISTS recording_path ON recordings(local_path,verification_status);
            CREATE TABLE IF NOT EXISTS checkpoints (
                date TEXT, camera TEXT, scroll REAL, anchors TEXT, cloud_total INTEGER,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(date,camera)
            );
            CREATE TABLE IF NOT EXISTS batches (
                batch_id INTEGER PRIMARY KEY, date TEXT, camera_id TEXT,
                expected_count INTEGER, selected_count INTEGER,
                success_count INTEGER, failure_count INTEGER,
                before_active INTEGER, before_success INTEGER, before_failure INTEGER,
                batch_status TEXT, started_at TEXT DEFAULT CURRENT_TIMESTAMP, completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS batch_items (
                batch_id INTEGER, date TEXT, camera_id TEXT, start_time TEXT, end_time TEXT,
                PRIMARY KEY(batch_id, date, camera_id, start_time, end_time)
            );
        """)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.close()

    def register(self, clip):
        self.connection.execute(
            "INSERT OR IGNORE INTO recordings(date,camera_id,start_time,end_time,camera_name) "
            "VALUES (?,?,?,?,?)", (*clip.key, clip.camera))

    def start(self, clips, counters):
        with self.connection:
            row = self.connection.execute(
                """INSERT INTO batches(date,camera_id,expected_count,selected_count,
                before_active,before_success,before_failure,batch_status)
                VALUES (?,?,?,?,?,?,?,'submitted')""",
                (*clips[0].key[:2], len(clips), len(clips), *counters))
            for clip in clips:
                self.register(clip)
                self.connection.execute("INSERT INTO batch_items VALUES (?,?,?,?,?)",
                                        (row.lastrowid, *clip.key))
                self.connection.execute(
                    """UPDATE recordings SET download_status='submitted',
                    retry_count=retry_count+1, updated_at=CURRENT_TIMESTAMP
                    WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)""", clip.key)
        return row.lastrowid

    def attempts(self, clip):
        row = self.connection.execute(
            "SELECT retry_count FROM recordings WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)",
            clip.key).fetchone()
        return row[0] if row else 0

    def awaiting_export(self, clip):
        return self.connection.execute(
            """SELECT 1 FROM recordings WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)
            AND download_status='review'""", clip.key).fetchone() is not None

    def failed(self, clip):
        return self.connection.execute(
            """SELECT 1 FROM recordings WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)
            AND download_status='failed'""", clip.key).fetchone() is not None

    def done(self, clip):
        return self.connection.execute(
            """SELECT 1 FROM recordings WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)
            AND verification_status='passed'""", clip.key).fetchone() is not None

    def success(self, clip, path, size):
        with self.connection:
            self._write_success(clip, path, size)

    def _write_success(self, clip, path, size):
        self.register(clip)
        self.connection.execute(
            """UPDATE recordings SET local_path=?,file_size=?,download_status='success',
            verification_status='passed',error_message=NULL,updated_at=CURRENT_TIMESTAMP
            WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)""",
            (str(path), size, *clip.key))

    def recover_batches(self):
        with self.connection:
            self.connection.execute("""
                UPDATE batches SET batch_status='recovered', success_count=expected_count,
                    failure_count=0, completed_at=CURRENT_TIMESTAMP
                WHERE batch_status='submitted' AND expected_count = (
                    SELECT COUNT(*) FROM batch_items AS i
                    JOIN recordings AS r USING(date,camera_id,start_time,end_time)
                    WHERE i.batch_id=batches.batch_id AND r.verification_status='passed'
                )
            """)

    def inflight(self, day, camera):
        rows = self.connection.execute(
            """SELECT b.batch_id,b.before_active,b.before_success,b.before_failure,
            r.camera_name,r.start_time,r.end_time
            FROM batches AS b JOIN batch_items AS i USING(batch_id)
            JOIN recordings AS r ON (i.date,i.camera_id,i.start_time,i.end_time) =
                (r.date,r.camera_id,r.start_time,r.end_time)
            WHERE b.batch_status='submitted' AND b.date=? AND r.camera_name=?
            ORDER BY b.batch_id,r.start_time""", (day.isoformat(), camera)).fetchall()
        grouped = {}
        for batch, active, success, fail, name, start, end in rows:
            counters, clips = grouped.setdefault(batch, ((active, success, fail), []))
            clips.append(Clip(name, datetime.fromisoformat(start), datetime.fromisoformat(end)))
        return grouped

    def finish(self, batch, missing, successful, status):
        with self.connection:
            for clip in missing:
                self.connection.execute(
                    """UPDATE recordings SET download_status='failed',verification_status='failed',
                    error_message=?,updated_at=CURRENT_TIMESTAMP
                    WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)
                    AND verification_status<>'review'""", (status, *clip.key))
            self.connection.execute(
                """UPDATE batches SET success_count=?,failure_count=?,batch_status=?,
                completed_at=CURRENT_TIMESTAMP WHERE batch_id=?""",
                (successful, len(missing), status, batch))

    def confirmation(self, clip, reason="Ambiguous export match"):
        with self.connection:
            self._write_confirmation(clip, reason)

    def _write_confirmation(self, clip, reason="Ambiguous export match"):
        self.register(clip)
        self.connection.execute(
            """UPDATE recordings SET download_status='review', verification_status='review',
            error_message=?, updated_at=CURRENT_TIMESTAMP
            WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)""", (reason, *clip.key))

    def reject(self, batch, clips):
        with self.connection:
            self.connection.execute(
                """UPDATE batches SET batch_status='rejected',success_count=0,failure_count=0,
                completed_at=CURRENT_TIMESTAMP WHERE batch_id=?""", (batch,))
            self.connection.executemany(
                """UPDATE recordings SET download_status='pending',retry_count=retry_count-1,
                updated_at=CURRENT_TIMESTAMP WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)""",
                [clip.key for clip in clips])

    def reconcile(self, root, clip, candidates, stable=False):
        with self.connection:
            return self._reconcile(root, clip, candidates, stable)

    def reconcile_batch(self, root, clips, stable_files):
        index = stable_files if isinstance(stable_files, Index) else Index(stable_files)
        with self.connection:
            for clip in clips:
                self.register(clip)
            return [clip for clip in clips if not self._reconcile(root, clip, index, True)]

    def _reconcile(self, root, clip, candidates, stable):
        matches, ambiguous = self.resolve(root, clip, candidates)
        if ambiguous:
            self._write_confirmation(clip)
            return False
        recorded = self.connection.execute(
            """SELECT local_path,file_size FROM recordings
            WHERE (date,camera_id,start_time,end_time)=(?,?,?,?) AND verification_status='passed'""",
            clip.key).fetchone()
        for path in matches:
            relative = str(path.relative_to(root))
            size = retry_io(lambda: path.stat().st_size)
            if not size:
                continue
            if recorded == (relative, size):
                return True
            sampled = isinstance(candidates, Index) and candidates.stable.get(path) == size
            if stable and isinstance(candidates, Index) and candidates.sizes[path] not in (None, size):
                continue
            if not stable and not sampled:
                time.sleep(0.25)
                if retry_io(lambda: path.stat().st_size) != size:
                    continue
            self._write_success(clip, relative, size)
            return True
        if recorded:
            self.connection.execute(
                """UPDATE recordings SET verification_status='pending'
                WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)""", clip.key)
        return False

    def resolve(self, root, clip, candidates):
        return self.resolve_on(self.connection, root, clip, candidates)

    @staticmethod
    def resolve_on(connection, root, clip, candidates):
        # Reserve exact matches for their real owner before any fuzzy assignment.
        # A file must be unique in both directions, including across batches.
        matches = export_candidates(clip, candidates)
        valid = []
        conflict = False
        for path in matches:
            start = export_times(path, clip)[0]
            lower, upper = (start + timedelta(seconds=i) for i in (-2, 2))
            neighbors = connection.execute(
                """SELECT start_time,end_time FROM recordings WHERE date=? AND camera_id=?
                   AND start_time BETWEEN ? AND ? AND (start_time,end_time)<>(?,?)""",
                (*clip.key[:2], lower.isoformat(), upper.isoformat(), *clip.key[2:])).fetchall()
            exact_owner = any(t == start.isoformat() for t, _ in neighbors)
            if start != clip.start and exact_owner:
                continue
            if exact_owner or (neighbors and start != clip.start):
                conflict = True
            owner = connection.execute(
                """SELECT 1 FROM recordings WHERE local_path=? AND verification_status='passed'
                   AND (date,camera_id,start_time,end_time)<>(?,?,?,?) LIMIT 1""",
                (str(path.relative_to(root)), *clip.key)).fetchone()
            if owner:
                conflict = True
            valid.append(path)
        return valid, conflict or len(valid) > 1

    def match_exports(self, root, clip, candidates):
        return self.resolve(root, clip, candidates)[0]
