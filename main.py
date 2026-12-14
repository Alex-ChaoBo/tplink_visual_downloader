import argparse
import overlay
import hashlib
import json
import logging
import os
import time
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path

from download import CounterUnavailable, Clip, Ledger, NotClicked, QueueLimitError, SelectionMismatch, exports_for_day
from exports import Index, Monitor, retry_io, scan
from progress import Progress


class QueueReader:
    def __init__(self, client):
        self.client = client
        self.last = None
        self.changed = 0
        self.read_at = 0
        self.full_read = False

    def read(self):
        now = time.monotonic()
        if self.last is not None and now - self.read_at < 1:
            return self.last
        try:
            active = self.client.badge() if self.last is not None else None
        except CounterUnavailable as exc:
            logging.warning("Badge unavailable; checking download center: %s", exc)
            overlay.update("红标异常，核对下载中心")
            active = None
        self.full_read = False
        if self.last is not None:
            logging.info("Badge read: active=%s elapsed=%.3fs", active, time.monotonic()-now)
        if active is None or (active and active == self.last[0] and now - self.changed >= 60):
            self.last = self.client.counters()
            self.full_read = True
            self.changed = time.monotonic()
            logging.info("Download center baseline: %s", self.last)
        else:
            if active != self.last[0]:
                self.changed = now
            self.last = (active, self.last[1], self.last[2])
            logging.info("Queue badge: active=%d reserved_failures=%d", active, self.last[2])
        self.read_at = time.monotonic()
        return self.last


def queue_read(client, ledger):
    reader = getattr(ledger, "queue_reader", None)
    counts = reader.read() if reader else client.counters()
    overlay.update(active=counts[0], failed=counts[2])
    return counts


def refill_target(active):
    return 20 if active <= 10 else 15 if active <= 25 else 10


def select_screen(client, rect, pairs, pending, selected, limit, scroll, first_screen):
    if scroll == -1 and first_screen and not selected and 1 < len(pairs) <= limit and all(
        clip in pending for clip, _ in pairs
    ):
        if client.select_group(rect, [card for _, card in pairs], len(pairs), hour=None):
            selected.extend(clip for clip, _ in pairs)
            return
    groups = [list(group) for _, group in groupby(pairs, key=lambda pair: pair[1].stamp[:2])]
    for index, group in enumerate(groups):
        remaining = limit - len(selected)
        if not remaining:
            return
        eligible = [(clip, card) for clip, card in group if clip in pending]
        complete_hour = (index > 0 or (first_screen and scroll in (0, -1))) and (
            index < len(groups) - 1 or scroll == -1
        )
        if complete_hour and 1 < len(eligible) == len(group) <= remaining:
            expected = len(selected) + len(eligible)
            hour = int(group[0][1].stamp[:2])
            overlay.update("勾选整小时", target=limit, selected=len(selected))
            if client.select_group(rect, [card for _, card in eligible], expected, hour):
                selected.extend(clip for clip, _ in eligible)
                overlay.update(selected=len(selected))
                continue
        targets = eligible[:remaining]
        for offset in range(0, len(targets), 8):
            chunk = targets[offset:offset + 8]
            expected = len(selected) + len(chunk)
            overlay.update("勾选录像", selected=len(selected), target=limit, note=f"当前片段 {chunk[0][1].stamp}")
            logging.info("Selecting %d clips from %s (%d/%d)", len(chunk), chunk[0][1].stamp,
                         expected, limit)
            if (len(chunk) > 1 and hasattr(client, "select_cards")
                    and getattr(client, "individual_only", False) is not True):
                client.select_cards(rect, [card for _, card in chunk], expected)
            else:
                for clip, card in chunk:
                    try:
                        client.select(rect, card, len(selected) + 1)
                    except SelectionMismatch:
                        if getattr(client, "individual_only", False) is True:
                            client.deferred_stamps.add(card.stamp)
                            logging.warning("Deferring unstable checkbox %s until rescan", card.stamp)
                        raise
                    selected.append(clip)
                    overlay.update(selected=len(selected))
                continue
            selected.extend(clip for clip, card in chunk)
            overlay.update(selected=len(selected))


@contextmanager
def desktop_lock(database):
    import msvcrt
    database.parent.mkdir(parents=True, exist_ok=True)
    with database.with_suffix(".lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("Another downloader is using this database.") from error
        yield


def dates(args):
    first = args.date or args.start_date or date.today() - timedelta(days=1)
    last = args.date or args.end_date or first
    if last < first or (args.date and (args.start_date or args.end_date)):
        raise ValueError("Use --date or a valid --start-date/--end-date range.")
    return [first + timedelta(days=offset) for offset in range((last - first).days + 1)]


def requested_cameras(value, available):
    if value.strip() == "all":
        return available
    names = list(dict.fromkeys(name.strip() for name in value.split(",")))
    unknown = [name or "(empty)" for name in names if name not in available or name == "all"]
    if unknown:
        raise RuntimeError(f"Unknown camera: {', '.join(unknown)}")
    return names


def queue_capacity(counters):
    active, _, failed = counters
    return max(0, 50 - active - failed)


class ResumePositionUnavailable(RuntimeError):
    pass


def find_resume_frame(client, day, camera, anchors, *, seek_back=True):
    checkpoint = set(anchors)
    last_start = max(clip.start for clip in checkpoint)
    previous = None
    try:
        cached = None
        if not seek_back and hasattr(type(client), "resume_frame"):
            cached = client.resume_frame(last_start)
        for _ in range(12):
            frame = cached if cached is not None else client.observe(strict=True)
            cached = None
            rect, cards, scroll = frame
            visible = [Clip.from_screen(day, camera, card.stamp, card.duration) for card in cards]
            if not visible or len(set(visible)) != len(visible):
                break
            if previous is not None and not previous.intersection(visible):
                break
            boundary = next((i for i in reversed(range(len(visible))) if visible[i] in checkpoint), None)
            if boundary is not None:
                logging.info("%s %s: continuing after visible batch clip %s",
                             day, camera, visible[boundary].start)
                return frame, set(visible[:boundary + 1])
            if not seek_back or scroll in (None, -1, 0) or min(clip.start for clip in visible) <= last_start:
                break
            if previous == set(visible):
                break
            previous = set(visible)
            client.retreat(rect)
    except RuntimeError as error:
        if desktop_lost(error):
            raise
        logging.warning("Could not confirm the current recording grid: %s", error)
    return None, set()


def recover_cursor(client, anchors):
    """Keep the last submitted position only after clearing unsubmitted checks."""
    if not anchors or not hasattr(type(client), "recheck_selected"):
        return ()
    try:
        overlay.update("核对勾选，保留上批位置")
        count = client.recheck_selected(None)
        if count:
            client.clear_selection(count, backward=True)
        if client.selected() == 0:
            logging.info("Selection cleared; retaining cursor at %s", anchors[-1].start)
            return anchors
    except RuntimeError as exc:
        if desktop_lost(exc):
            raise
        logging.warning("Cannot recover selection locally: %s", exc)
    return ()


def discard_selection(client, anchors, count):
    if not count:
        return anchors
    try:
        client.clear_selection(count, backward=True)
    except RuntimeError as error:
        logging.warning("Could not clear selections in place: %s; reopening the recording list", error)
        return ()
    return anchors


class GridError(RuntimeError):
    """Safe to rebuild the selection before submitting."""


def read_grid(client, previous_rect, previous):
    try:
        frame = client.observe(strict=True)
    except RuntimeError as error:
        if not str(error).startswith("Recognition uncertain:"):
            raise
        if not previous or not hasattr(client, "scroll_grid"):
            raise GridError(str(error)) from error
        logging.warning("Moving back a fraction of a row to recover the clipped grid")
        client.scroll_grid(previous_rect, 15)
        frame = client.observe(strict=True)
    return frame


def restore_frame(client, progress, index):
    entry = None if getattr(progress, "full_scan", False) else progress.checkpoint(index)
    if entry:
        position, prefix = entry
        logging.info("Seeking to %.2f%%, checking anchor %s", position, prefix[-1].start)
        if client.seek(position):
            frame, found = find_resume_frame(client, progress.day, progress.camera, prefix[-12:])
            if frame:
                # Never skip a newly visible item preceding a matching anchor.
                if found.issubset(set(prefix)):
                    progress.seen.update(prefix)
                    progress.restored = True
                    return frame, found
        logging.warning("Checkpoint identity could not be confirmed; rewinding")
        client.rewind()
    progress.seen.clear()
    return None, set()


def collect(client, ledger, root, day, camera, limit, retry_limit, dry_run, only_failed,
            excluded=(), *, resume_after=(), wait_for_anchors=False):
    overlay.update("定位录像列表", selected=0, target=limit)
    if wait_for_anchors:
        logging.info("Locating the last submitted clips on the current screen before selecting")
    frame, found = find_resume_frame(
        client, day, camera, resume_after, seek_back=not wait_for_anchors
    ) if resume_after else (None, set())
    if frame is None and resume_after:
        if wait_for_anchors:
            raise ResumePositionUnavailable("Previous cards are not visible while the batch downloads.")
        logging.info("Could not confirm the previous scan position; reopening the recording list")
    progress = ledger.progress
    opened = frame is None
    if opened:
        logging.info("%s %s: opening cloud recordings (%s)", day, camera,
                     "dry run" if dry_run else "execute")
        if client.open_day(day, camera) is False:
            if progress:
                if progress.seen or progress.submitted:
                    raise GridError("Cloud list unexpectedly became empty after a nonempty scan.")
                progress.total, progress.bottom = 0, True
                progress.seen.clear()
            return [], 0
        if progress:
            progress.bottom = False
            if not dry_run and hasattr(type(client), "cloud_total"):
                progress.total = client.cloud_total()
                logging.info("Independent client count: %s", progress.total)
    selected = []
    previous = set()
    no_progress = 0
    overlay.update("索引已有文件")
    logging.info("Scanning existing exports for %s", day)
    candidates = ledger.monitor.current() if ledger.monitor else Index(exports_for_day(root, day))
    logging.info("Found %d existing file(s) for %s", len(candidates), day)
    if opened and progress and not dry_run and not only_failed and ledger.monitor:
        frame, found = restore_frame(client, progress, candidates)
    rect = None
    while True:
        previous_rect = rect
        rect, cards, scroll = frame if frame is not None else read_grid(client, previous_rect, previous)
        frame = None
        identities = [Clip.from_screen(day, camera, card.stamp, card.duration) for card in cards]
        visible = set(identities)
        if len({c.start for c in identities}) != len(identities):
            raise GridError("Duplicate start times on screen; cannot uniquely select.")
        # Keep the first duration when a unique start recurs across overlapping frames.
        known = {c.start: c for c in (progress.seen if progress else found)}
        known.update((c.start, c) for c in selected)
        identities = [known.get(c.start, c) for c in identities]
        visible = set(identities)
        if previous and not previous.intersection(visible):
            if hasattr(client, "scroll_grid"):
                logging.warning("Lost screen overlap; retreating half a scroll step")
                client.scroll_grid(rect, 20)
                rect, cards, scroll = client.observe(strict=True)
                identities = [Clip.from_screen(day, camera, card.stamp, card.duration) for card in cards]
                identities = [known.get(c.start, c) for c in identities]
                visible = set(identities)
            if not previous.intersection(visible) or len({c.start for c in identities}) != len(identities):
                client.observe(strict=False)
                raise GridError("Scroll lost screen overlap. An unseen row may have been skipped.")
        if identities != sorted(identities, key=lambda c: c.start):
            raise GridError("Timestamps are not in chronological order.")
        if progress:
            progress.scroll = scroll
            progress.seen.update(identities)
            overlay.update("筛选录像", seen=len(progress.seen), total=progress.total)
        if not dry_run:
            with ledger.connection:
                for clip in identities:
                    ledger.register(clip)
        unexpected = [card.stamp for clip, card in zip(identities, cards)
                      if clip not in selected and card.checked]
        if unexpected:
            raise SelectionMismatch(f"Unexpected checked clips {unexpected}; rebuilding from clean edit state.")
        logging.info("Checking this screen for already downloaded clips and new selections")
        pending = set()
        for clip, card in zip(identities, cards):
            if clip in found:
                continue
            found.add(clip)
            if card.stamp in vars(client).get("deferred_stamps", ()):
                continue
            if clip in excluded:
                continue
            attempts = ledger.attempts(clip)
            if only_failed and not attempts:
                continue
            if (not dry_run and ledger.reconcile(root, clip, candidates)) or (
                dry_run and ledger.done(clip)
            ):
                continue
            if (attempts and not only_failed and ledger.awaiting_export(clip)
                    and (getattr(progress, "repair_attempted", None) is None
                         or clip in progress.repair_attempted)):
                continue
            if attempts and progress and progress.reserved_failures and ledger.failed(clip):
                logging.info("Keeping failed item reserved until the client queue is clear: %s", clip.start)
                continue
            if attempts >= retry_limit and not only_failed:
                continue
            if not getattr(card, "selectable", True):
                if progress and progress.total is not None and not only_failed:
                    logging.warning("Deferring %s without a confirmed checkbox", card.stamp)
                    client.partial_grid = True
                    continue
                raise GridError(f"Recording {card.stamp} has no confirmed checkbox or tracked batch.")
            if dry_run:
                selected.append(clip)
                continue
            matches, ambiguous = ledger.resolve(root, clip, candidates)
            if ambiguous:
                ledger.confirmation(clip)
                logging.warning("Ambiguous existing exports for %s %s", camera, clip.start)
                continue
            if matches:
                logging.warning("Preserving unstable or empty export for review: %s", clip.start)
                ledger.confirmation(clip, "Empty or unstable export")
                continue
            pending.add(clip)
        if pending:
            select_screen(client, rect, list(zip(identities, cards)), pending, selected,
                          limit, scroll, not previous)
            if len(selected) >= limit:
                return selected, len(found)
        if progress and not selected and not excluded and not dry_run and not only_failed and identities:
            if all(ledger.done(c) for c in identities):
                progress.save(identities[-1])
        if scroll == -1 or (scroll == 100 and visible == previous):
            if progress:
                progress.bottom = True
            return selected, len(found)
        if scroll is None:
            raise RuntimeError("Cannot independently verify the bottom of the cloud list.")
        if previous == visible:
            no_progress += 1
            if no_progress >= 4:
                raise GridError("Scrolling did not reveal another row.")
        else:
            no_progress = 0
        logging.info("Scrolling the recording list (%d unique clips seen)", len(found))
        client.advance(rect)
        previous = visible


def queue_sample(ledger, root, day, clips):
    index = ledger.monitor.refresh() if ledger.monitor else Index(retry_io(lambda: scan(root, day)))
    # Unrelated file changes must not block this queue's settlement.
    return {path: index.sizes[path] for clip in clips for path in index.matches(clip)}


def retry_failures(client, ledger, missing, failed, index):
    if not (missing and len(missing) == failed and hasattr(type(client), "retry_owned")):
        return False
    if any(ledger.attempts(c) >= ledger.retry_limit or index.matches(c) for c in missing):
        return False

    def record():
        with ledger.connection:
            ledger.connection.executemany("""UPDATE recordings SET retry_count=retry_count+1,
                updated_at=CURRENT_TIMESTAMP WHERE (date,camera_id,start_time,end_time)=(?,?,?,?)""",
                [clip.key for clip in missing])

    return client.retry_owned(missing, record)


def wait_for_batch(client, ledger, root, clips, before, timeout):
    end = time.monotonic() + timeout
    day = clips[0].start.date()
    previous_sizes = None
    last_report = None
    file_only = False
    while time.monotonic() < end:
        active, success, failed = client.counters()
        observed = (success - before[1], failed - before[2])
        progress = (active, *observed)
        if progress != last_report:
            logging.info("Download center: active=%d succeeded=%d failed=%d expected=%d",
                         *progress, len(clips))
            last_report = progress
        if not file_only and (min(observed) < 0 or sum(observed) > len(clips)):
            file_only = True
            logging.warning("Download-center counters changed outside this batch (%s). "
                            "Waiting for the queue to empty and checking this batch's files.", observed)
        if active == 0 and (file_only or sum(observed) == len(clips)):
            sizes = queue_sample(ledger, root, day, clips)
            if sizes == previous_sizes:
                stable = Index(sizes, previous_sizes)
                missing = ledger.reconcile_batch(root, clips, stable)
                if retry_failures(client, ledger, missing, failed, stable):
                    previous_sizes = None
                    continue
                if file_only and not missing:
                    return (len(clips), 0), []
                if not file_only and len(missing) <= observed[1]:
                    return observed, missing
            previous_sizes = sizes
        else:
            previous_sizes = None
        time.sleep(1)
    if file_only:
        raise RuntimeError("Queue history changed and some batch files could not be confirmed. "
                           "The outstanding batch was preserved for resume.")
    raise RuntimeError("Batch timed out before download counts and verified files agreed.")


def settle_queue(client, ledger, root, pending, timeout):
    """Shared counters cover all submissions. Attribute results by stable file identity."""
    deadline = time.monotonic() + timeout
    previous = None
    day = next(iter(pending.values()))[1][0].start.date()
    idle = None
    checks = 0
    while time.monotonic() < deadline:
        if idle is None:
            reader = getattr(ledger, "queue_reader", None)
            if reader:
                current = queue_read(client, ledger)
                if current[0]:
                    overlay.update("等待队列结束")
                    logging.info("Waiting for remaining downloads via queue badge")
                    time.sleep(2)
                    continue
                # A fresh download-center fallback already includes failures.
                counters = current if reader.full_read else client.counters()
                reader.last = counters
                reader.full_read = True
                reader.changed = reader.read_at = time.monotonic()
            else:
                counters = client.counters()
            active, success, failures = counters
            overlay.update("等待队列结束" if active else "核对落盘文件", active=active, failed=failures)
            logging.info("Queue counters: active=%d success=%d failed=%d", *counters)
            if not active:
                idle = counters
                checks = 0
        if active:
            logging.info("Draining queue: %d active", active)
            previous = None
        else:
            sizes = queue_sample(ledger, root, day, [c for _, group in pending.values() for c in group])
            if sizes == previous:
                stable = Index(sizes, previous)
                failed = 0
                results = {batch: ledger.reconcile_batch(root, group, stable)
                           for batch, (_, group) in pending.items()}
                missing_all = [c for group in results.values() for c in group]
                if retry_failures(client, ledger, missing_all, failures, stable):
                    previous = idle = None
                    if reader:
                        reader.last = None
                    continue
                if len(missing_all) > failures:
                    checks += 1
                    if checks == 1:
                        for batch, unresolved in results.items():
                            for clip in unresolved:
                                logging.warning("Unmatched export batch=%s camera=%s start=%s end=%s candidates=%d",
                                                batch, clip.camera, clip.start, clip.end, len(stable.matches(clip)))
                    if checks <= 3:
                        logging.info("Queue idle. File-only recheck %d/3 for %d clips", checks, len(missing_all))
                        time.sleep(2)
                        continue
                    for clip in missing_all:
                        ledger.confirmation(clip, "Queue idle; export unconfirmed")
                    logging.warning("Marked %d unresolved clips for review; continuing", len(missing_all))
                for batch, (_, clips) in pending.items():
                    missing = results[batch]
                    verified = len(clips) - len(missing)
                    ledger.finish(batch, missing, verified, "partial" if missing else "complete")
                    failed += len(missing)
                    logging.info("batch=%d expected=%d verified=%d missing=%d",
                                 batch, len(clips), verified, len(missing))
                return failed
            previous = sizes
        time.sleep(1)
    raise RuntimeError("Queue settlement timed out; pending batches preserved for resume.")


def resume_queue(client, ledger, root, day, camera, timeout):
    ledger.recover_batches()
    pending = ledger.inflight(day, camera)
    if len(pending) > 1 or any(before[0] for before, _ in pending.values()):
        settle_queue(client, ledger, root, pending, timeout)
        return
    for batch, (before, clips) in pending.items():
        now = client.counters()
        missing = clips
        if not now[0]:
            candidates = ledger.monitor.refresh() if ledger.monitor else Index(exports_for_day(root, day))
            missing = [clip for clip in clips if not ledger.reconcile(root, clip, candidates)]
        if not missing:
            ledger.recover_batches()
            continue
        if now == before and not now[0]:
            time.sleep(1)
            if client.counters() == before:
                ledger.finish(batch, missing, len(clips) - len(missing), "submission-not-observed")
                continue
        if not now[0]:
            settle_queue(client, ledger, root, pending, timeout)
            return
        start = time.monotonic()
        counts, missing = wait_for_batch(client, ledger, root, clips, before, timeout)
        verified = len(clips) - len(missing)
        ledger.finish(batch, missing, verified, "partial" if missing else "recovered")
        logging.info("recovered batch=%s expected=%s downloaded=%s failed=%s verified=%s elapsed=%.2fs",
                     batch, len(clips), *counts, verified, time.monotonic() - start)


def desktop_lost(error):
    return "no active desktop required for moving mouse cursor" in str(error).lower()


def preselect(client, config, *args, **kwargs):
    for attempt in range(3):
        try:
            return collect(client, *args, **kwargs)
        except RuntimeError as exc:
            if not desktop_lost(exc) or attempt == 2:
                raise
            logging.warning("Preselection interrupted by cursor failure; retaining current downloads")
            client.wait_desktop(config.get("desktop_wait_seconds", 15))
            count = client.selected()
            if count:
                logging.info("Rebuilding %d unsubmitted selections using fresh card identities", count)
                client.clear_selection(count, backward=True)
                client.wait_selected(0)
            # collect revalidates anchors and excludes every in-flight clip.


def recoverable(error):
    return isinstance(error, (SelectionMismatch, GridError)) or str(error).startswith((
        "Recognition uncertain:", "Timed out waiting for btnCloudRecord", "Could not uniquely locate btnCloudRecord.",
        "Could not uniquely locate cloudStorageTreeView.", "The cloud recording list did not",
        "Could not confirm the start of the cloud", "Client has unexpected checked clips.",
        "Duplicate clip identities on screen.", "Could not confirm the selected camera:",
        "Could not read selected count.", "Recording grid moved", "Cannot safely clear all",
    ))


def run(args, config, ledger, client):
    ledger.retry_limit = config['retry_limit']
    storage_wait = config.get("storage_retry_seconds", 45)
    root = retry_io(lambda: Path(config["download_root"]).resolve(strict=True), storage_wait)
    available = client.cameras()
    plan = getattr(args, "repair_jobs", None)
    if plan:
        unknown = {name for _, names, _ in plan for name in names if name not in available}
        if unknown:
            raise RuntimeError(f"Unknown cameras in repair plan: {sorted(unknown)}")
    else:
        cameras = requested_cameras(args.camera, available)
    remaining = args.limit
    reports = ledger.path.parent / "reports"
    reports.mkdir(exist_ok=True)
    report = reports / f"{datetime.now():%Y%m%d-%H%M%S-%f}-{os.getpid()}.jsonl"
    logging.info("Camera reports: %s", report)
    skipped = []
    jobs = list(plan) if plan else [(day, cameras, False) for day in dates(args)]
    repair_attempted = set()
    for day, targets, rescan in jobs:
        for position, camera in enumerate(targets, 1):
            overlay.update("准备摄像头", camera=camera, day=str(day), index=f"{position}/{len(targets)}",
                           seen=0, total=None, selected=0, target="–", submitted=0, grid=None,
                           note="模拟运行" if args.dry_run else "准备对账" if rescan else "读取下载队列")
            client.individual_only = rescan
            client.deferred_stamps = set()
            if rescan:
                logging.info("Final full rescan: %s %s (individual checkboxes)", day, camera)
            with (nullcontext() if args.dry_run else Monitor(root, day, storage_wait)) as monitor:
                ledger.monitor = monitor
                if remaining is not None and remaining <= 0:
                    break
                progress = ledger.progress = Progress(ledger, day, camera, report)
                progress.full_scan = rescan or bool(plan)
                progress.repair_attempted = repair_attempted if plan else None
                error = None
                try:
                    for attempt in range(3):
                        try:
                            budget = None if remaining is None else remaining - progress.submitted
                            run_camera(args, config, ledger, client, root, day, camera, budget)
                            break
                        except RuntimeError as exc:
                            if desktop_lost(exc):
                                client.wait_desktop(config.get("desktop_wait_seconds", 15))
                                if ledger.inflight(day, camera):
                                    raise RuntimeError("Mouse input interrupted an outstanding batch; "
                                                       "resume to reconcile before submitting again.") from exc
                            elif not recoverable(exc):
                                raise
                            logging.warning("Recoverable grid failure %s %s (%d/3): %s",
                                            day, camera, attempt+1, exc)
                            if not args.dry_run:
                                resume_queue(client, ledger, root, day, camera, config["timeout_seconds"])
                                if ledger.inflight(day, camera) or client.counters()[0]:
                                    raise
                            client.individual_only = True
                            if attempt == 2:
                                error = exc
                                logging.error("Leaving camera incomplete after three attempts: %s", exc)
                                break
                            time.sleep(attempt+1)
                except BaseException as exc:
                    error = exc
                    raise
                finally:
                    try:
                        row = progress.summarize(error)
                        overlay.update("摄像头对账", note=f"已核验 {row.get('verified', 0)} 条")
                    except OSError as exc:
                        progress.summarize(exc)
                        raise
                    finally:
                        ledger.progress = None
                if remaining is not None:
                    remaining -= progress.submitted
                full_run = not args.dry_run and args.command == "run" and args.limit is None
                if (full_run and not rescan and (error or not row["complete"])
                        and (error or row["unscanned"] or row["missing"] or row["review"])
                        and config.get("rescan_incomplete", True)):
                    jobs.append((day, [camera], True))
                    logging.warning("Queued one final rescan for %s %s", day, camera)
                elif error or (full_run and not row["complete"]) or (
                        not args.dry_run and (row["failed"] or row["review"])):
                    skipped.append((day.isoformat(), camera))
            ledger.monitor = None
        if remaining is not None and remaining <= 0:
            break
    if skipped:
        raise RuntimeError(f"Incomplete camera(s): {skipped}. See {report}")


def recover_failed_queue(client, ledger, root, day, camera, counts, timeout, remaining):
    # Reconnect to an earlier failed batch only when the entire failure list
    # can be identified. Otherwise leave existing slots reserved.
    if not hasattr(type(client), "retry_owned") or not counts[2] or counts[0]:
        return 0
    rows = ledger.connection.execute("""SELECT start_time,end_time FROM recordings
        WHERE date=? AND camera_name=? AND download_status='failed' AND retry_count<?""",
        (day.isoformat(), camera, ledger.retry_limit)).fetchall()
    if len(rows) != counts[2] or (remaining is not None and len(rows) > remaining):
        return 0
    clips = [Clip(camera, datetime.fromisoformat(start), datetime.fromisoformat(end))
             for start, end in rows]
    index = ledger.monitor.refresh()
    if any(index.matches(clip) for clip in clips):
        return 0
    pending = {}

    def record():
        batch = ledger.start(clips, counts)
        pending[batch] = (counts, clips)
        ledger.progress.seen.update(clips)
        if ledger.queue_reader:
            ledger.queue_reader.read_at = 0
        ledger.progress.submitted += len(clips)
        overlay.update("已提交下载", added=len(clips), submitted=ledger.progress.submitted,
                       selected=0, note=f"最近提交 {len(clips)} 条")
        if getattr(ledger.progress, "repair_attempted", None) is not None:
            ledger.progress.repair_attempted.update(clips)

    if not client.retry_owned(clips, record):
        return 0
    settle_queue(client, ledger, root, pending, timeout)
    return len(clips)


def run_camera(args, config, ledger, client, root, day, camera, remaining):
    retry_session_count = ledger.progress.retried
    batch_ceiling = 50
    selection_failures = 0
    staged = None
    resume_after = ()
    overlap_selection = config.get("overlap_selection", True)
    refill = config.get("refill_size", 12) if overlap_selection and args.command == "run" else 0
    if type(refill) is not int or not 0 <= refill < 50:
        raise ValueError("refill_size must be between 0 and 49")
    ledger.queue_reader = QueueReader(client) if refill and hasattr(type(client), "badge") else None
    ledger.adaptive = bool(refill and config.get("adaptive_refill", refill >= 5))
    continuous = config.get("continuous_batch_size", 15)
    if type(continuous) is not int or not 1 <= continuous <= 50:
        raise ValueError("continuous_batch_size must be between 1 and 50")
    initial = config.get("initial_batch_size", 20)
    if type(initial) is not int or not 1 <= initial <= 50:
        raise ValueError("initial_batch_size must be between 1 and 50")
    if ledger.adaptive:
        logging.info("Continuous selection: first=%d next=%d", initial, continuous)
    ready_counts = None
    pending = {}
    if not args.dry_run:
        if refill:
            ledger.recover_batches()
            pending = ledger.inflight(day, camera)
            if pending:
                logging.info("Resuming %d batches for %s %s; deferring file checks until idle",
                             len(pending), day, camera)
        else:
            resume_queue(client, ledger, root, day, camera, config["timeout_seconds"])
    slot_deadline = None
    while remaining is None or remaining > 0:
        if staged is not None and not staged[0]:
            logging.info("%s %s: reached the end during preselection", day, camera)
            break
        capacity = 50
        if not args.dry_run:
            counters = ready_counts if ready_counts is not None else queue_read(client, ledger)
            ready_counts = None
            if counters[0] and not pending:
                raise RuntimeError("Wait for existing downloads before starting a batch.")
            ledger.progress.reserved_failures = counters[2]
            if counters[2] and not pending and not ledger.progress.checked_failures:
                ledger.progress.checked_failures = True
                recovered = recover_failed_queue(client, ledger, root, day, camera, counters,
                                                 config["timeout_seconds"], remaining)
                if recovered:
                    if remaining is not None:
                        remaining -= recovered
                    continue
            capacity = queue_capacity(counters)
            if not capacity:
                if pending and counters[0]:
                    if slot_deadline is None:
                        slot_deadline = time.monotonic() + config["timeout_seconds"]
                        logging.info("Queue full; waiting for the first free slot")
                    if time.monotonic() >= slot_deadline:
                        raise RuntimeError("Timed out waiting for a free slot; pending batches preserved.")
                    time.sleep(2)
                    continue
                if pending:
                    settle_queue(client, ledger, root, pending, config["timeout_seconds"])
                    pending.clear()
                    continue
                raise RuntimeError("Download queue is full, including failed entries.")
        slot_deadline = None
        limit = min(capacity, batch_ceiling, remaining or 50)
        if pending and staged is None:
            target = refill_target(counters[0]) if ledger.adaptive else refill
            limit = min(limit, target)
            logging.info("Resume refill: active=%d free=%d selecting up to %d", counters[0], capacity, limit)
        elif ledger.adaptive and refill and not args.dry_run and not pending:
            limit = min(limit, initial)
        elif refill and not args.dry_run and not pending and args.limit and args.limit > refill:
            limit = min(limit, refill)
        using_staged = staged is not None and len(staged[0]) <= limit
        if pending and staged is not None and not using_staged:
            failed = settle_queue(client, ledger, root, pending, config["timeout_seconds"])
            pending.clear()
            if failed:
                resume_after = ()
            if staged is not None and resume_after:
                resume_after = discard_selection(client, resume_after, len(staged[0]))
            staged = None
            continue
        if using_staged:
            clips, seen = staged
        else:
            if staged is not None:
                if resume_after:
                    resume_after = discard_selection(client, resume_after, len(staged[0]))
            try:
                excluded = retry_session_count.union(c for _, group in pending.values() for c in group)
                clips, seen = collect(client, ledger, root, day, camera, limit,
                                      config["retry_limit"], args.dry_run,
                                      args.command == "retry", excluded=excluded,
                                      resume_after=resume_after)
            except SelectionMismatch as error:
                client.individual_only = True
                if selection_failures >= 2:
                    raise
                selection_failures += 1
                logging.warning("%s Rebuilding selection (%d/2)", error, selection_failures)
                staged = None
                resume_after = recover_cursor(client, resume_after) if selection_failures == 1 else ()
                continue
        staged = None
        ready_at = time.monotonic()
        if not args.dry_run:
            ledger.recover_batches()
        logging.info("%s %s visible_unique=%s pending=%s", day, camera, seen, len(clips))
        if args.dry_run or not clips:
            if pending:
                settle_queue(client, ledger, root, pending, config["timeout_seconds"])
                pending.clear()
            break
        if any(clip in retry_session_count for clip in clips):
            raise RuntimeError("A clip selected for retry has already been attempted in this run.")
        index = ledger.monitor.current()
        for clip in clips:
            paths, ambiguous = ledger.resolve(root, clip, index)
            if paths or ambiguous:
                raise GridError(f"Export appeared before submission at {clip.start}; rebuilding.")
        checked_at = time.monotonic()
        before = counters if using_staged else queue_read(client, ledger)
        if (before[0] and not pending) or queue_capacity(before) < len(clips):
            raise RuntimeError("Count changed before submission. Download was stopped.")
        overlay.update("核对提交数量", selected=len(clips))
        if client.selected() != len(clips):
            if not hasattr(type(client), "recheck_selected") or client.recheck_selected(len(clips)) != len(clips):
                raise SelectionMismatch("Count changed before submission. Download was stopped.")
        start = time.monotonic()
        overlay.update("提交下载", selected=len(clips), active=before[0], failed=before[2])
        batch = ledger.start(clips, before)
        logging.info("Pre-submit timing: ledger/exports=%.2fs queue/count=%.2fs save=%.2fs",
                     checked_at-ready_at, start-checked_at, time.monotonic()-start)
        logging.info("Submitting batch %s (%d selected, active=%d, failed=%d)",
                     batch, len(clips), before[0], before[2])
        try:
            client.submit(len(clips))
        except NotClicked:
            ledger.reject(batch, clips)
            logging.warning("Batch %d cancelled before click; returning %d clips to pending", batch, len(clips))
            raise
        except QueueLimitError:
            time.sleep(1)
            actual = client.counters()
            if ledger.queue_reader:
                ledger.queue_reader.last = None
            if actual != before or client.selected() != len(clips):
                raise RuntimeError(
                    "Queue limit appeared after a possible partial submission. "
                    f"Batch {batch} was preserved for reconciliation."
                )
            ledger.reject(batch, clips)
            if pending:
                failed = settle_queue(client, ledger, root, pending, config["timeout_seconds"])
                pending.clear()
                if failed:
                    resume_after = ()
            if len(clips) == 1:
                raise RuntimeError("The client rejected even one new clip; queue is full.")
            batch_ceiling = len(clips) // 2
            if resume_after:
                resume_after = discard_selection(client, resume_after, len(clips))
            logging.warning("Queue rejected the entire batch; reducing batch cap to %d",
                            batch_ceiling)
            continue
        if ledger.queue_reader:
            ledger.queue_reader.read_at = 0
        ledger.progress.submitted += len(clips)
        overlay.update("已提交下载", added=len(clips), submitted=ledger.progress.submitted,
                       selected=0, note=f"最近提交 {len(clips)} 条")
        if getattr(ledger.progress, "repair_attempted", None) is not None:
            ledger.progress.repair_attempted.update(clips)
        if args.command == "run":
            ledger.progress.save(clips[-1])
            resume_after = clips
        selection_failures = 0
        left = None if remaining is None else remaining - len(clips)
        rolling = bool(pending) or (refill > 0 and 50 - before[2] > 1)
        if rolling:
            pending[batch] = (before, clips)
        stage_error = None
        if (args.command == "run" and overlap_selection
                and (left is None or left > 0)):
            logging.info("Preparing the next selection while batch %s downloads", batch)
            selection_started = time.monotonic()
            try:
                next_size = min(refill, max(1, 49 - before[2])) if rolling else queue_capacity(before)
                if rolling and ledger.adaptive:
                    # Prepare immediately. Capacity is measured only once the selection is ready.
                    next_size = min(continuous, 50 - before[2])
                    logging.info("Continuing at %s without polling queue; target=%d", clips[-1].start, next_size)
                excluded = {c for _, group in pending.values() for c in group} if rolling else set(clips)
                staged = preselect(
                    client, config, ledger, root, day, camera,
                    min(next_size, batch_ceiling, left or 50),
                    config["retry_limit"], False, False, excluded=excluded,
                    resume_after=clips, wait_for_anchors=True,
                )
                logging.info("Next selection ready: %d clip(s), elapsed=%.2fs",
                             len(staged[0]), time.monotonic() - selection_started)
            except RuntimeError as error:
                stage_error = error
                logging.warning("Next selection stopped; reconciling current batch first: %s", error)
                if isinstance(error, SelectionMismatch):
                    client.individual_only = True
                    stage_error = None
                    resume_after = recover_cursor(client, clips)
                    if rolling and resume_after:
                        # Resume from verified anchors without draining unrelated pending batches.
                        remaining = left
                        continue
        if rolling:
            remaining = left
            if staged and staged[0]:
                deadline = time.monotonic() + config["timeout_seconds"]
                while time.monotonic() < deadline:
                    current = queue_read(client, ledger)
                    if queue_capacity(current) >= len(staged[0]):
                        ready_counts = current
                        logging.info("Refill ready: active=%d free=%d", current[0], queue_capacity(current))
                        break
                    if not current[0]:
                        resume_after = discard_selection(client, resume_after, len(staged[0]))
                        staged = None
                        break
                    overlay.update("等待队列空位")
                    time.sleep(3 if current[0] > 10 else 1)
                else:
                    raise RuntimeError("Timed out waiting for refill capacity.")
                if staged:
                    continue
            failed = settle_queue(client, ledger, root, pending, config["timeout_seconds"])
            pending.clear()
            if failed:
                staged = None
                resume_after = ()
            if isinstance(stage_error, ResumePositionUnavailable):
                logging.info("Queue is idle; checking the recording grid again without reopening")
            elif stage_error is not None and str(stage_error).startswith("Recognition uncertain:"):
                if resume_after:
                    resume_after = discard_selection(client, resume_after, client.selected())
            elif stage_error and "btnCloudRecord" in str(stage_error):
                logging.warning("Cloud page changed; reverting to serial mode for this camera")
                overlap_selection, refill, resume_after = False, 0, ()
                ledger.adaptive = False
            elif stage_error:
                raise stage_error
            continue
        counts, missing = wait_for_batch(
            client, ledger, root, clips, before, config["timeout_seconds"])
        verified = len(clips) - len(missing)
        ledger.finish(batch, missing, verified, "partial" if missing else "complete")
        if missing:
            # The failed clips can be above the current viewport.
            staged = None
            resume_after = ()
        logging.info(
            "batch=%s expected=%s selected=%s downloaded=%s failed=%s verified=%s elapsed=%.2fs",
            batch, len(clips), len(clips), *counts, verified, time.monotonic() - start,
        )
        if args.command == "retry":
            retry_session_count.update(clips)
        if remaining is not None:
            remaining -= len(clips)
        if isinstance(stage_error, ResumePositionUnavailable):
            logging.info("Batch is complete; checking the recording grid again without reopening")
        elif stage_error is not None and "btnCloudRecord" in str(stage_error):
            logging.warning("Returning to serial selection for this camera after the cloud tab changed.")
            overlap_selection = False
            resume_after = ()
        elif stage_error is not None and str(stage_error).startswith("Recognition uncertain:"):
            logging.warning("Checking the saved scan position after transient recognition failure.")
            if resume_after:
                resume_after = discard_selection(client, resume_after, client.selected())
        elif stage_error is not None:
            raise stage_error


VERSION = "2.3.0-beta.3"
RUNTIME_FILES = ("overlay.py", "report.py", "visual_mode.py", "main.py", "client.py", "download.py", "exports.py", "progress.py", "vision.py", "verify.py")


def version_label(root=None):
    root = root or Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for name in RUNTIME_FILES:
        # Git and Windows shares can change line endings during deployment.
        source = (root / name).read_text(encoding="utf-8")
        digest.update(name.encode() + b"\0" + source.encode("utf-8") + b"\0")
    return f"tplink_visual_downloader v{VERSION} (build {digest.hexdigest()[:12]})"


def main():
    parser = argparse.ArgumentParser()
    version = version_label()
    parser.add_argument("--version", "-V", action="version", version=version)
    parser.add_argument("--config", default="config.yaml", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("observe", help="Read the current cloud edit screen without clicking")
    commands.add_parser("status")
    for name in ("run", "retry", "report"):
        command = commands.add_parser(name)
        for flag in ("--date", "--start-date", "--end-date"):
            command.add_argument(flag, type=date.fromisoformat)
        command.add_argument("--camera", default="all")
        command.add_argument("--limit", type=int, help="Cap total submissions during a test")
        if name == "report":
            command.add_argument("--csv", type=Path)
            command.add_argument("--incomplete", "--incomplete-only", action="store_true")
            command.add_argument("--db-only", action="store_true")
            command.add_argument("--repair", action="store_true")
        mode = command.add_mutually_exclusive_group()
        mode.add_argument("--dry-run", action="store_true", default=True)
        mode.add_argument("--execute", action="store_false", dest="dry_run")
    args = parser.parse_args()
    if getattr(args, "limit", None) is not None and args.limit < 1:
        parser.error("--limit must be positive")
    import yaml
    with args.config.open(encoding="utf-8") as stream:
        config = yaml.safe_load(stream)
    base = args.config.resolve().parent
    database = base / config["database"]
    debug = base / config["debug_directory"]
    texts = [logging.StreamHandler()]
    session_log = None
    if args.command in ("run", "retry") or (args.command == "report" and args.repair and not args.dry_run):
        log_directory = database.parent / "logs"
        log_directory.mkdir(parents=True, exist_ok=True)
        started = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        session_log = log_directory / f"{args.command}-{started}-{os.getpid()}.log"
        texts.append(logging.FileHandler(session_log, mode="x", encoding="utf-8"))
        texts.append(logging.FileHandler(database.parent / "run.log", encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=texts)
    logging.info("%s", version)
    if session_log is not None:
        logging.info("本次日志文件 %s", session_log)
        logging.info("Run options: command=%s date=%s start_date=%s end_date=%s camera=%s dry_run=%s limit=%s",
                     args.command, args.date, args.start_date, args.end_date, args.camera, args.dry_run, args.limit)
    if args.command == "report":
        from report import report
        args.repair_jobs = report(args, database, (base / config["download_root"]))
        if not args.repair_jobs:
            return
        args.command = "run"
    if args.command == "status":
        with Ledger(database) as ledger:
            rows = ledger.connection.execute(
                """SELECT date,camera_name,download_status,verification_status,COUNT(*),
                COALESCE(SUM(file_size),0) FROM recordings GROUP BY 1,2,3,4 ORDER BY 1,2"""
            ).fetchall()
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if os.name != "nt":
        parser.error("This command requires a Windows interactive desktop")
    visual = config.get("visual_mode", True)
    if visual:
        from visual_mode import VisualClient as Client
        logging.info("Visual v2 enabled")
    else:
        from client import Client
    with desktop_lock(database), Ledger(database) as ledger:
        client = Client(config["client_path"], debug)
        if visual:
            client.hybrid = config.get("hybrid_mode", True)
            client.vision.batch_ocr = client.hybrid
            logging.info("Hybrid counters and batch OCR: %s", client.hybrid)
        try:
            if not visual or args.command == "observe":
                client.dump()
            if args.command == "observe":
                client.window.set_focus()
                _, cards, scroll = client.observe()
                print(json.dumps({"dpi": client.dpi, "scroll": scroll, "cards": [
                    {"time": card.stamp, "duration": card.duration, "checked": card.checked}
                    for card in cards]}, ensure_ascii=False))
            else:
                with overlay.session(client.window.handle, config, VERSION):
                    run(args, config, ledger, client)
                logging.info("Run finished")
        finally:
            if visual:
                client.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logging.warning("Run interrupted by Ctrl+C")
        raise SystemExit(130) from None
    except (RuntimeError, OSError, ValueError) as error:
        logging.error("%s", error)
        raise SystemExit(1) from error
    except Exception:
        logging.exception("Unexpected error")
        raise SystemExit(1)
