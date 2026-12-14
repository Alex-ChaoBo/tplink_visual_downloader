"""Read-only file index. The worker never touches SQLite or the UI."""
import logging
import os
import re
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
    days = day if isinstance(day, set) else {day}
    markers = {d.strftime("%Y%m%d") for d in days}
    sizes = {}
    folders = [root]
    while folders:
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if not getattr(entry, "is_junction", lambda: False)():
                        folders.append(entry.path)
                elif (entry.name.lower().endswith(".mp4") and (match := NAME.fullmatch(entry.name))
                      and match[2][:8] in markers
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
    """Cache a camera's export inventory until explicit reconciliation."""
    def __init__(self, root, day, timeout=45):
        self.root, self.day = root, day
        self.timeout = timeout
        self.index = None
        self.sample_time = 0

    def __enter__(self):
        self.refresh()
        return self

    def __exit__(self, *_):
        self.index = None

    def refresh(self):
        sizes = retry_io(lambda: scan(self.root, self.day), self.timeout)
        old = self.index
        previous = old.sizes if old and time.monotonic() - self.sample_time >= 0.25 else None
        self.index = Index(sizes, previous, old.parsed if old else None)
        self.sample_time = time.monotonic()
        return self.index

    def current(self):
        return self.index if self.index is not None else self.refresh()
