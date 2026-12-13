"""Read-only file index. The worker never touches SQLite or the UI."""
import logging
import os
import re
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

NAME = re.compile(r"(.+)_(\d{14})-(\d{14})(?:_\d+)?(?:\s*\(\d+\))?\.mp4", re.I)


def normalized(camera):
    return re.sub(r'[<>:"/\\|?*]', "_", camera).casefold()


def parse(path):
    match = NAME.fullmatch(path.name)
    if match:
        try:
            return (match[1].casefold(), datetime.strptime(match[2], "%Y%m%d%H%M%S"),
                    datetime.strptime(match[3], "%Y%m%d%H%M%S"))
        except ValueError:
            pass
    return None


def retry_io(action, timeout=45):
    deadline = time.monotonic() + timeout
    delay = 1
    while True:
        try:
            return action()
        except OSError as exc:
            left = deadline - time.monotonic()
            if left <= 0:
                raise OSError(f"Export storage unavailable; no new submission: {exc}") from exc
            logging.warning("Export storage unavailable, retrying in %.1fs: %s", min(left, delay), exc)
            time.sleep(min(left, delay))
            delay = min(delay * 2, 8)


def scan(root, day):
    # DirEntry reuses the Windows directory listing's file sizes, avoiding a
    # separate SMB stat round trip per video. Propagate all listing failures.
    marker = f"_{day:%Y%m%d}"
    sizes = {}
    folders = [root]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if not getattr(entry, "is_junction", lambda: False)():
                        folders.append(entry.path)
                elif (marker in entry.name and entry.name.lower().endswith(".mp4")
                      and entry.is_file(follow_symlinks=False)):
                    sizes[Path(entry.path)] = entry.stat(follow_symlinks=False).st_size
    return sizes


class Index:
    def __init__(self, paths, previous=None, parsed=None):
        self.sizes = paths if isinstance(paths, dict) else dict.fromkeys(paths)
        self.keys = defaultdict(list)
        self.parsed = {}
        self.stable = {}
        for path, size in self.sizes.items():
            info = (parsed or {}).get(path) or parse(path)
            if info:
                self.parsed[path] = info
                self.keys[info[:2]].append(path)
                if size and previous is not None and previous.get(path) == size:
                    self.stable[path] = size

    def __len__(self):
        return len(self.sizes)

    def matches(self, clip):
        name = normalized(clip.camera)
        exact = self.keys.get((name, clip.start))
        if exact:
            return list(exact)
        return [p for offset in (-2, -1, 1, 2)
                for stamp in [clip.start + timedelta(seconds=offset)]
                if stamp.date() == clip.start.date()
                for p in self.keys.get((name, stamp), ())]


class Monitor:
    """Publish immutable snapshots. Two distinct samples are required for stability."""
    def __init__(self, root, day, timeout=45, interval=4):
        self.root, self.day = root, day
        self.timeout, self.interval = timeout, interval
        self.tracked = {}
        self.ready = {}
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.index = None
        self.error = None
        self.sample_time = 0
        self.worker = threading.Thread(target=self._poll, daemon=True, name="mp4-index")

    def __enter__(self):
        self.refresh()
        self.worker.start()
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.worker.join(timeout=2)

    def _sample(self):
        with self.lock:
            try:
                sizes = scan(self.root, self.day)
            except OSError as exc:
                self.error = exc
                self.sample_time = 0
                raise
            old = self.index
            prev = old.sizes if old and self.sample_time and time.monotonic()-self.sample_time >= 0.25 else None
            self.index = Index(sizes, prev, old.parsed if old else None)
            self.error = None
            self.sample_time = time.monotonic()
            return self.index

    def track(self, batch, clips):
        with self.lock:
            self.tracked[batch] = tuple(clips)

    def forget(self, batch):
        with self.lock:
            self.tracked.pop(batch, None)
            self.ready.pop(batch, None)

    def _check_files(self):
        with self.lock:
            for batch, clips in self.tracked.items():
                # Provisional only. The UI thread confirms ownership and idle
                # counters before it commits any result to SQLite.
                ready = {paths[0] for clip in clips for paths in [self.index.matches(clip)]
                         if len(paths) == 1 and paths[0] in self.index.stable}
                if self.ready.get(batch) != ready:
                    logging.info("Background check batch=%s stable_candidates=%d/%d",
                                 batch, len(ready), len(clips))
                    self.ready[batch] = ready

    def _poll(self):
        while not self.stop.wait(self.interval):
            try:
                index = self._sample()
                self._check_files()
                logging.debug("Background export check: %d/%d stable", len(index.stable), len(index))
            except OSError as exc:
                logging.warning("Background export scan unavailable: %s", exc)

    def refresh(self):
        return retry_io(self._sample, self.timeout)

    def current(self):
        if self.error or self.index is None or time.monotonic() - self.sample_time > 2 * self.interval:
            return self.refresh()
        return self.index

