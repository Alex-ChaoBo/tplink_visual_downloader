"""Durable scan checkpoints and per-camera reconciliation summaries."""
import json
import logging
import time
from collections import Counter
from datetime import datetime

from download import Clip


class Progress:
    def __init__(self, ledger, day, camera, report):
        self.ledger, self.day, self.camera = ledger, day, camera
        self.report = report
        self.key = (day.isoformat(), camera)
        self.started = time.monotonic()
        self.seen = set()
        self.total = None
        self.bottom = False
        self.scroll = None
        self.submitted = 0
        self.restored = False
        self.checked_failures = False
        self.reserved_failures = 0
        self.retried = set()

    def save(self, last):
        if self.scroll is None or self.scroll <= 0 or not self.total:
            return
        # Include the exact scanned prefix. A restart must not infer coverage
        # from the largest timestamp or from a historical count in the ledger.
        prefix = sorted((c.start.isoformat(), c.end.isoformat())
                        for c in self.seen if c.start <= last.start)
        if not prefix or prefix[-1] != last.key[2:]:
            return
        db = self.ledger.connection
        with db:
            db.execute("""INSERT OR REPLACE INTO checkpoints
                (date,camera,scroll,anchors,cloud_total) VALUES (?,?,?,?,?)""",
                       (*self.key, float(self.scroll), json.dumps(prefix), self.total))

    def checkpoint(self, index):
        if not self.total:
            return None
        db = self.ledger.connection
        entry = db.execute("""SELECT scroll,anchors FROM checkpoints
            WHERE date=? AND camera=? AND cloud_total=?""", (*self.key, self.total)).fetchone()
        if not entry:
            return None
        scroll, payload = entry
        prefix = [Clip(self.camera, datetime.fromisoformat(start), datetime.fromisoformat(end))
                  for start, end in json.loads(payload)]
        passed = {(start, end): (path, size) for start, end, path, size in db.execute(
            """SELECT start_time,end_time,local_path,file_size FROM recordings
               WHERE date=? AND camera_name=? AND verification_status='passed'""", self.key)}
        if not prefix or len(prefix) > self.total:
            return None
        root = self.ledger.monitor.root
        for clip in prefix:
            path, size = passed.get(clip.key[2:], (None, None))
            matches, ambiguous = self.ledger.resolve(root, clip, index)
            if (not path or not size or index.sizes.get(root / path) != size
                    or ambiguous or matches != [root / path]):
                logging.info("Resume prefix has a gap at %s; scanning from the top", clip.start)
                return None
        return scroll, prefix

    def summarize(self, error=None):
        db = self.ledger.connection
        states = {(start, end): (status, path, size) for start, end, status, path, size in db.execute(
            """SELECT start_time,end_time,verification_status,local_path,file_size
               FROM recordings WHERE date=? AND camera_name=?""", self.key)}
        counts = Counter()
        monitor = self.ledger.monitor
        snapshot = monitor.refresh() if monitor and not error else None
        unresolved = []
        for clip in sorted(self.seen, key=lambda c: c.start):
            status, path, size = states.get(clip.key[2:], ("pending", None, None))
            if status == "passed" and snapshot is not None:
                matches, ambiguous = self.ledger.resolve(monitor.root, clip, snapshot)
                if ambiguous:
                    self.ledger.confirmation(clip)
                    status = "review"
                elif not path or not size or snapshot.sizes.get(monitor.root / path) != size or (
                        matches != [monitor.root / path]):
                    status = "missing"
                    with db:
                        db.execute("""UPDATE recordings SET verification_status='pending',
                            download_status='pending' WHERE (date,camera_id,start_time,end_time)
                            =(?,?,?,?)""", clip.key)
            counts[status] += 1
            if status != "passed":
                unresolved.append([clip.start.isoformat(), status])
        total = self.total
        complete = (not error and self.bottom and total is not None
                    and total == len(self.seen) == counts["passed"])
        if complete:
            with db:
                db.execute("DELETE FROM checkpoints WHERE date=? AND camera=?", self.key)
        row = dict(date=self.key[0], camera=self.camera, cloud_total=total,
                   scanned=len(self.seen), reached_bottom=self.bottom, resumed=self.restored,
                   submitted=self.submitted, verified=counts["passed"], failed=counts["failed"],
                   review=counts["review"], missing=counts["missing"] + counts["pending"],
                   unscanned=max(0, total-len(self.seen)) if total is not None else None,
                   rate=round(counts["passed"]/total, 5) if total and len(self.seen) <= total else None,
                   complete=complete, elapsed_s=round(time.monotonic()-self.started, 2),
                   error=str(error) if error else None)
        logging.log(logging.INFO if complete else logging.WARNING, "Camera audit: %s", row)
        with self.report.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(row, unresolved=unresolved), ensure_ascii=False) + "\n")
        return row

