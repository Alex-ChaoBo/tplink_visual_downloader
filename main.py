import argparse
import json
import logging
import os
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path

from download import Clip, Ledger, QueueLimitError, SelectionMismatch, exports_for_day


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
            if client.select_group(rect, [card for _, card in eligible], expected, hour):
                selected.extend(clip for clip, _ in eligible)
                continue
        targets = eligible[:remaining]
        for offset in range(0, len(targets), 8):
            chunk = targets[offset:offset + 8]
            expected = len(selected) + len(chunk)
            logging.info("Selecting %d clips from %s (%d/%d)", len(chunk), chunk[0][1].stamp,
                         expected, limit)
            if len(chunk) > 1 and hasattr(client, "select_cards"):
                client.select_cards(rect, [card for _, card in chunk], expected)
            else:
                for clip, card in chunk:
                    client.select(rect, card, len(selected) + 1)
                    selected.append(clip)
                continue
            selected.extend(clip for clip, card in chunk)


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
        for _ in range(12):
            frame = client.observe(strict=True)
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
        logging.warning("Could not confirm the current recording grid: %s", error)
    return None, set()


def discard_selection(client, anchors, count):
    if not count:
        return anchors
    try:
        client.clear_selection(count, backward=True)
    except RuntimeError as error:
        logging.warning("Could not clear selections in place: %s; reopening the recording list", error)
        return ()
    return anchors


def collect(client, ledger, root, day, camera, limit, retry_limit, dry_run, only_failed,
            excluded=(), *, resume_after=(), wait_for_anchors=False):
    frame, found = find_resume_frame(
        client, day, camera, resume_after, seek_back=not wait_for_anchors
    ) if resume_after else (None, set())
    if frame is None and resume_after:
        if wait_for_anchors:
            raise ResumePositionUnavailable("Previous cards are not visible while the batch downloads.")
        logging.info("Could not confirm the previous scan position; reopening the recording list")
    if frame is None:
        logging.info("%s %s: opening cloud recordings (%s)", day, camera,
                     "dry run" if dry_run else "execute")
        if client.open_day(day, camera) is False:
            return [], 0
    selected = []
    previous = set()
    no_progress = 0
    logging.info("Scanning existing exports for %s", day)
    candidates = exports_for_day(root, day)
    logging.info("Found %d existing file(s) for %s", len(candidates), day)
    while True:
        rect, cards, scroll = frame if frame is not None else client.observe(strict=True)
        frame = None
        identities = [Clip.from_screen(day, camera, card.stamp, card.duration) for card in cards]
        visible = set(identities)
        if len(visible) != len(identities):
            raise RuntimeError("Duplicate clip identities on screen. Download was stopped.")
        if previous and not previous.intersection(visible):
            client.observe(strict=False)
            raise RuntimeError("Scroll lost screen overlap. An unseen row may have been skipped.")
        if any(clip not in selected and card.checked for clip, card in zip(identities, cards)):
            raise RuntimeError("Client has unexpected checked clips.")
        logging.info("Checking this screen for already downloaded clips and new selections")
        pending = set()
        for clip, card in zip(identities, cards):
            if clip in found:
                continue
            found.add(clip)
            if clip in excluded:
                continue
            if not getattr(card, "selectable", True):
                if ledger.done(clip):
                    continue
                raise RuntimeError(f"Recording {card.stamp} has no confirmed checkbox or tracked batch.")
            if not dry_run:
                with ledger.connection:
                    ledger.register(clip)
            attempts = ledger.attempts(clip)
            if only_failed and not attempts:
                continue
            if (not dry_run and ledger.reconcile(root, clip, candidates)) or (
                dry_run and ledger.done(clip)
            ):
                continue
            if attempts >= retry_limit and not only_failed:
                continue
            if dry_run:
                selected.append(clip)
                continue
            matches = ledger.match_exports(root, clip, candidates)
            if len(matches) > 1:
                ledger.confirmation(clip)
                logging.warning("Ambiguous existing exports for %s %s", camera, clip.start)
                continue
            if matches:
                raise RuntimeError("An existing export failed verification. Download stopped to preserve it.")
            pending.add(clip)
        if pending:
            select_screen(client, rect, list(zip(identities, cards)), pending, selected,
                          limit, scroll, not previous)
            if len(selected) == limit:
                return selected, len(found)
        if scroll == -1 or (scroll == 100 and visible == previous):
            return selected, len(found)
        if scroll is None:
            raise RuntimeError("Cannot independently verify the bottom of the cloud list.")
        if previous == visible:
            no_progress += 1
            if no_progress >= 4:
                raise RuntimeError("Scrolling did not reveal another row.")
        else:
            no_progress = 0
        logging.info("Scrolling the recording list (%d unique clips seen)", len(found))
        client.advance(rect)
        previous = visible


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
            sizes = {path: path.stat().st_size for path in exports_for_day(root, day)}
            if sizes == previous_sizes:
                stable = [path for path, size in sizes.items() if size]
                missing = ledger.reconcile_batch(root, clips, stable)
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
    while time.monotonic() < deadline:
        active, _, _ = client.counters()
        if active:
            logging.info("Draining queue: %d active", active)
            previous = None
        else:
            sizes = {p: p.stat().st_size for p in exports_for_day(root, day)}
            if sizes == previous:
                stable = [p for p, size in sizes.items() if size]
                failed = 0
                for batch, (_, clips) in pending.items():
                    missing = ledger.reconcile_batch(root, clips, stable)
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
            candidates = exports_for_day(root, day)
            missing = [clip for clip in clips if not ledger.reconcile(root, clip, candidates)]
        if not missing:
            ledger.recover_batches()
            continue
        if now == before and not now[0]:
            time.sleep(1)
            if client.counters() == before:
                ledger.finish(batch, missing, len(clips) - len(missing), "submission-not-observed")
                continue
        start = time.monotonic()
        counts, missing = wait_for_batch(client, ledger, root, clips, before, timeout)
        verified = len(clips) - len(missing)
        ledger.finish(batch, missing, verified, "partial" if missing else "recovered")
        logging.info("recovered batch=%s expected=%s downloaded=%s failed=%s verified=%s elapsed=%.2fs",
                     batch, len(clips), *counts, verified, time.monotonic() - start)


def run(args, config, ledger, client):
    root = Path(config["download_root"]).resolve(strict=True)
    cameras = requested_cameras(args.camera, client.cameras())
    remaining = args.limit
    retry_session_count = set()
    for day in dates(args):
        for camera in cameras:
            batch_ceiling = 50
            selection_failures = 0
            staged = None
            resume_after = ()
            overlap_selection = config.get("overlap_selection", True)
            refill = config.get("refill_size", 12) if overlap_selection and args.command == "run" else 0
            if type(refill) is not int or not 0 <= refill < 50:
                raise ValueError("refill_size must be between 0 and 49")
            pending = {}
            if not args.dry_run:
                resume_queue(client, ledger, root, day, camera, config["timeout_seconds"])
            while remaining is None or remaining > 0:
                if staged is not None and not staged[0]:
                    logging.info("%s %s: reached the end during preselection", day, camera)
                    break
                capacity = 50
                if not args.dry_run:
                    counters = client.counters()
                    if counters[0] and not pending:
                        raise RuntimeError("Wait for existing downloads before starting a batch.")
                    capacity = queue_capacity(counters)
                    if not capacity:
                        raise RuntimeError("Download queue is full, including failed entries.")
                limit = min(capacity, batch_ceiling, remaining or 50)
                if refill and not args.dry_run and not pending and args.limit and args.limit > refill:
                    limit = min(limit, refill)
                using_staged = staged is not None and len(staged[0]) <= limit
                if pending and not using_staged:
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
                        clips, seen = collect(client, ledger, root, day, camera, limit,
                                              config["retry_limit"], args.dry_run,
                                              args.command == "retry", resume_after=resume_after)
                    except SelectionMismatch as error:
                        if selection_failures >= 2:
                            raise
                        selection_failures += 1
                        logging.warning("%s Reopening to rebuild selection (%d/2)", error, selection_failures)
                        staged = None
                        resume_after = ()
                        continue
                staged = None
                if not args.dry_run:
                    ledger.recover_batches()
                logging.info("%s %s visible_unique=%s pending=%s", day, camera, seen, len(clips))
                if args.dry_run or not clips:
                    break
                if any(clip in retry_session_count for clip in clips):
                    raise RuntimeError("A clip selected for retry has already been attempted in this run.")
                # A staged batch already has a fresh queue check from this iteration.
                # A newly collected batch needs another check after scrolling and selection.
                before = counters if using_staged else client.counters()
                if (before[0] and not pending) or queue_capacity(before) < len(clips) or client.selected() != len(clips):
                    raise RuntimeError("Count changed before submission. Download was stopped.")
                start = time.monotonic()
                batch = ledger.start(clips, before)
                logging.info("Submitting batch %s (%d selected, active=%d, failed=%d)",
                             batch, len(clips), before[0], before[2])
                try:
                    client.submit(len(clips))
                except QueueLimitError:
                    time.sleep(1)
                    if client.counters() != before or client.selected() != len(clips):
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
                if args.command == "run":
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
                        excluded = {c for _, group in pending.values() for c in group} if rolling else set(clips)
                        staged = collect(
                            client, ledger, root, day, camera,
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
                            logging.warning("Discarding unsubmitted selection and reopening after reconciliation")
                            stage_error = None
                            resume_after = ()
                if rolling:
                    remaining = left
                    if staged and staged[0]:
                        deadline = time.monotonic() + config["timeout_seconds"]
                        while time.monotonic() < deadline:
                            current = client.counters()
                            if queue_capacity(current) >= len(staged[0]):
                                logging.info("Refill ready: active=%d free=%d", current[0], queue_capacity(current))
                                break
                            if not current[0]:
                                resume_after = discard_selection(client, resume_after, len(staged[0]))
                                staged = None
                                break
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
                if missing:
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml", type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("observe", help="Read the current cloud edit screen without clicking")
    commands.add_parser("status")
    for name in ("run", "retry"):
        command = commands.add_parser(name)
        for flag in ("--date", "--start-date", "--end-date"):
            command.add_argument(flag, type=date.fromisoformat)
        command.add_argument("--camera", default="all")
        command.add_argument("--limit", type=int, help="Cap total submissions during a test")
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
    if args.command in ("run", "retry"):
        log_directory = database.parent / "logs"
        log_directory.mkdir(parents=True, exist_ok=True)
        started = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        session_log = log_directory / f"{args.command}-{started}-{os.getpid()}.log"
        texts.append(logging.FileHandler(session_log, mode="x", encoding="utf-8"))
        texts.append(logging.FileHandler(database.parent / "run.log", encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=texts)
    if session_log is not None:
        logging.info("本次日志文件 %s", session_log)
        logging.info("Run options: command=%s date=%s start_date=%s end_date=%s camera=%s dry_run=%s limit=%s",
                     args.command, args.date, args.start_date, args.end_date, args.camera, args.dry_run, args.limit)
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
    from client import Client
    with desktop_lock(database), Ledger(database) as ledger:
        client = Client(config["client_path"], debug)
        client.dump()
        if args.command == "observe":
            client.window.set_focus()
            _, cards, scroll = client.observe()
            print(json.dumps({"dpi": client.dpi, "scroll": scroll, "cards": [
                {"time": card.stamp, "duration": card.duration, "checked": card.checked}
                for card in cards]}, ensure_ascii=False))
        else:
            run(args, config, ledger, client)
            logging.info("Run finished")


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
