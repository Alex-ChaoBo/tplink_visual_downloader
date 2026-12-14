import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from download import Clip, Ledger, export_times
from exports import Index, Monitor, retry_io, scan
from main import run, read_grid, settle_queue
from progress import Progress


DAY = date(2026, 12, 11)


def clip_at(second, camera="cam"):
    return Clip.from_screen(DAY, camera, f"10:00:{second:02d}", 15)


def export(root, clip, suffix=""):
    path = root / f"{clip.camera}_{clip.start:%Y%m%d%H%M%S}-{clip.end:%Y%m%d%H%M%S}_0{suffix}.mp4"
    path.write_bytes(b"fake video")
    return path


class Replay:
    def __init__(self, root):
        self.root = root
        self.clicks = []
        self.success = 0
        self.submissions = []
        self.seeks = []
        self.bad = set()
        self.opened = []

    def cameras(self):
        return ["cam", "other"]

    def open_day(self, day, camera):
        self.opened.append(camera)
        self.camera = camera
        self.rewind()
        self.clicks.clear()
        return True

    def cloud_total(self):
        return 51

    def observe(self, strict):
        if self.camera in self.bad:
            raise RuntimeError("Recognition uncertain: 0 recognized, 7 unreadable.")
        times = (range(30), range(22, 51))[self.page]
        cards = [SimpleNamespace(stamp=f"10:00:{i:02d}", duration=15,
                                 checked=i in self.clicks) for i in times]
        return None, cards, self.page*100

    def advance(self, rect):
        self.page = 1

    def rewind(self):
        self.page = 0

    def seek(self, position):
        self.seeks.append(position)
        self.page = 1
        return True

    def select(self, rect, card, count):
        self.clicks.append(int(card.stamp[-2:]))

    def selected(self):
        return len(self.clicks)

    def submit(self, count):
        assert count == len(self.clicks) == len(set(self.clicks))
        self.submissions.append(count)
        for i in self.clicks:
            export(self.root, clip_at(i, self.camera))
        self.success += count
        self.clicks.clear()

    def counters(self):
        return 0, self.success, 0


class Stability(unittest.TestCase):
    @patch("main.time.sleep")
    def test_preclick_failure_does_not_spend_retry_or_leave_review(self, _):
        from download import NotClicked
        class LostFocus(Replay):
            interrupted = False
            def submit(self, count):
                if not self.interrupted:
                    self.interrupted = True
                    raise NotClicked("focus lost before click")
                super().submit(count)
        client = LostFocus(self.root)
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
            self.assertEqual(ledger.attempts(clip_at(0)), 1)
            self.assertFalse(ledger.inflight(DAY, "cam"))
        self.assertEqual(sum(client.submissions), 51)
        self.assertTrue(self.reports()[-1]["complete"])

    @patch("main.time.sleep")
    def test_no_queue_query_before_next_selection(self, _):
        events = []
        class Trace(Replay):
            def submit(self, count):
                events.append("submit")
                super().submit(count)
            def select(self, *args):
                events.append("select")
                super().select(*args)
            def badge(self):
                events.append("badge")
                return 0
            def counters(self):
                events.append("center")
                return super().counters()
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, Trace(self.root))
        first = events.index("submit")
        self.assertEqual(events[first+1:first+16], ["select"]*15)
        self.assertEqual(events[first+16], "badge")

    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows client")
    def test_cached_cursor_requires_unchanged_labels_and_unchecked_target(self):
        import numpy as np
        from client import Client
        from vision import Card
        c = Client.__new__(Client)
        c.window = Mock(handle=123)
        c.selected = lambda: 0
        c.partial_grid = False
        c.dpi = 96
        c.vision = Mock()
        cards = (Card(150, 10, False, "10:00:00", 15, (0,0,161,109)),
                 Card(316, 10, False, "10:00:01", 15, (166,0,327,109)))
        image = np.ones((120, 350, 3), dtype=np.uint8)
        image[98, 171] = 240
        c._observed = 1, image, cards
        c.frame = lambda: (1, image.copy(), 35)
        with patch("client.win32gui.GetForegroundWindow", return_value=123):
            c.vision.checkboxes.return_value = [(308,2,16,16,True)]
            self.assertIsNone(c.resume_frame(clip_at(0).start))
            c.vision.checkboxes.return_value = [(308,2,16,16,False)]
            self.assertEqual(c.resume_frame(clip_at(0).start)[1], list(cards))
            image[98,171] = 0
            self.assertIsNone(c.resume_frame(clip_at(0).start))

    @patch("main.time.sleep")
    def test_final_scan_only_downloads_deferred_card(self, _):
        class Gap(Replay):
            def retreat(self, rect):
                self.page = 0

            def observe(self, strict):
                rect, cards, pos = super().observe(strict)
                if not self.individual_only:
                    cards = [c for c in cards if c.stamp != "10:00:09"]
                return rect, cards, pos
        client = Gap(self.root)
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
        first, final = self.reports()
        self.assertEqual((first["verified"], final["submitted"], final["verified"]), (50, 1, 51))
        self.assertTrue(final["complete"])

    @patch("main.time.sleep")
    def test_unexpected_checked_reopens_before_submit(self, _):
        class Stale(Replay):
            def observe(self, strict):
                rect, cards, pos = super().observe(strict)
                if len(self.opened) == 1:
                    cards[0].checked = True
                return rect, cards, pos
        client = Stale(self.root)
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
        self.assertGreaterEqual(len(client.opened), 2)
        self.assertEqual(sum(client.submissions), 51)

    def test_version_tracks_runtime_changes_across_windows_copies(self):
        from main import RUNTIME_FILES, version_label
        for name in RUNTIME_FILES:
            (self.root / name).write_bytes(b"source\n")
        original = version_label(self.root)
        (self.root / "client.py").write_bytes(b"source\r\n")
        self.assertEqual(version_label(self.root), original)
        (self.root / "client.py").write_bytes(b"changed\n")
        self.assertNotEqual(version_label(self.root), original)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "state.sqlite3"
        self.config = dict(download_root=self.root, retry_limit=3, timeout_seconds=5)
        self.args = SimpleNamespace(dry_run=False, command="run", limit=None, date=DAY,
                                    camera="cam", start_date=None, end_date=None)

    def reports(self):
        return [json.loads(line) for p in sorted((self.root / "reports").glob("*.jsonl"))
                for line in p.read_text(encoding="utf-8").splitlines()]

    def test_exact_match_wins_in_both_orders(self):
        early, later = clip_at(10), clip_at(12)
        path = export(self.root, later)
        for order in ([early, later], [later, early]):
            with Ledger(self.root / f"{order[0].start.second}.db") as ledger:
                self.assertEqual(ledger.reconcile_batch(self.root, order, [path]), [early])
                self.assertTrue(ledger.done(later))
                self.assertFalse(ledger.done(early))

    def test_fuzzy_match_must_be_unique_in_both_directions(self):
        early, later = clip_at(10), clip_at(12)
        path = export(self.root, clip_at(11))
        with Ledger(self.db) as ledger:
            self.assertEqual(ledger.reconcile_batch(self.root, [early, later], [path]), [early, later])
            self.assertEqual(ledger.connection.execute(
                "SELECT count(*) FROM recordings WHERE verification_status='review'").fetchone()[0], 2)

    def test_duplicate_export_is_review_not_a_new_download(self):
        clip = clip_at(5)
        paths = [export(self.root, clip, suffix) for suffix in ("", "(1)")]
        self.assertEqual(export_times(paths[1], clip), (clip.start, clip.end))
        with Ledger(self.db) as ledger:
            self.assertEqual(ledger.reconcile_batch(self.root, [clip], paths), [clip])
            self.assertFalse(ledger.done(clip))

    def test_retry_io_does_not_treat_offline_folder_as_empty(self):
        with self.assertRaises(OSError):
            scan(self.root / "offline", DAY)
        with patch("exports.time.sleep") as sleep:
            action = Mock(side_effect=[OSError("unreachable"), OSError("busy"), 4])
            self.assertEqual(retry_io(action), 4)
            self.assertEqual(sleep.call_count, 2)
            with self.assertRaisesRegex(OSError, "no new submission"):
                retry_io(Mock(side_effect=OSError()), timeout=0)

    def test_camera_index_only_refreshes_at_reconciliation(self):
        with Monitor(self.root, DAY) as monitor:
            path = export(self.root, clip_at(8))
            monitor.sample_time -= 600
            self.assertNotIn(path, monitor.current().sizes)
            self.assertNotIn(path, monitor.refresh().stable)
            monitor.sample_time -= 1
            self.assertIn(path, monitor.refresh().stable)
            path.write_bytes(b"new size")
            self.assertNotIn(path, monitor.refresh().stable)

    def test_badge_caches_failures_and_checks_stalls(self):
        from main import QueueReader
        client = Mock()
        client.counters.side_effect = [(0, 4, 2), (5, 9, 3), (0, 14, 3)]
        client.badge.side_effect = [5, 5, None]
        reader = QueueReader(client)
        with patch("main.time.monotonic") as now:
            now.return_value = 1
            self.assertEqual(reader.read(), (0, 4, 2))
            now.return_value = 3
            self.assertEqual(reader.read(), (5, 4, 2))
            self.assertEqual(reader.read(), (5, 4, 2))
            client.counters.assert_called_once()
            now.return_value = 65
            self.assertEqual(reader.read(), (5, 9, 3))
            now.return_value = 67
            self.assertEqual(reader.read(), (0, 14, 3))

    def test_partial_screen_recovery_does_not_click(self):
        client = Mock()
        frame = ("rect", ["visible"], 33)
        client.observe.side_effect = [RuntimeError("Recognition uncertain: 7"), frame]
        self.assertEqual(read_grid(client, "rect", {"previous"}), frame)
        client.scroll_grid.assert_called_once_with("rect", 15)
        client.select.assert_not_called()

    @patch("main.time.sleep")
    def test_rolling_queue_50_plus_1_and_audit(self, _):
        self.config["adaptive_refill"] = False
        client = Replay(self.root)
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
            self.assertFalse(ledger.inflight(DAY, "cam"))
        self.assertEqual(client.submissions, [50, 1])
        report, = self.reports()
        self.assertTrue(report["complete"])
        self.assertEqual((report["cloud_total"], report["verified"], report["missing"]), (51, 51, 0))

    @patch("main.time.sleep")
    def test_restart_seeks_and_submits_only_the_last_clip(self, _):
        client = Replay(self.root)
        self.config["refill_size"] = 0
        self.args.limit = 50
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
        self.args.limit = None
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
        self.assertEqual(client.seeks, [100])
        self.assertEqual(client.submissions, [50, 1])
        partial, complete = self.reports()
        self.assertFalse(partial["complete"])
        self.assertTrue(complete["complete"] and complete["resumed"])

    def test_missing_file_or_changed_total_disables_seek(self):
        clip = clip_at(12)
        path = export(self.root, clip)
        with Ledger(self.db) as ledger, Monitor(self.root, DAY) as ledger.monitor:
            progress = Progress(ledger, DAY, "cam", self.root / "audit.jsonl")
            progress.total, progress.seen, progress.scroll = 51, {clip}, 65
            progress.save(clip)
            ledger.success(clip, path.name, path.stat().st_size)
            self.assertIsNotNone(progress.checkpoint(ledger.monitor.current()))
            self.assertIsNone(progress.checkpoint(Index([])))
            progress.total += 1
            self.assertIsNone(progress.checkpoint(ledger.monitor.current()))

    @patch("main.time.sleep")
    def test_bad_camera_does_not_prevent_next_camera_or_return_success(self, _):
        client = Replay(self.root)
        client.bad.add("cam")
        self.args.camera = "cam,other"
        with Ledger(self.db) as ledger, self.assertRaisesRegex(RuntimeError, "Incomplete camera"):
            run(self.args, self.config, ledger, client)
        self.assertEqual(client.opened, ["cam"]*3 + ["other"] + ["cam"]*3)
        first, second, final = self.reports()
        self.assertFalse(final["complete"])
        self.assertEqual((first["complete"], second["complete"]), (False, True))
        self.assertEqual(first["unscanned"], 51)

    @patch("main.time.sleep")
    def test_badge_timeout_during_repair_reconciles_once(self, _):
        from main import QueueReader, resume_queue
        from download import CounterUnavailable
        client = Mock()
        client.badge.side_effect = CounterUnavailable("badge timeout")
        client.counters.return_value = (0, 90, 2)
        with Ledger(self.db) as ledger:
            reader = ledger.queue_reader = QueueReader(client)
            reader.last = (15, 75, 1)
            for i in (1, 2):
                clip = clip_at(i)
                ledger.start([clip], (1, 75, 1))
                export(self.root, clip)
            resume_queue(client, ledger, self.root, DAY, "cam", 10)
            self.assertFalse(ledger.inflight(DAY, "cam"))
            self.assertTrue(all(ledger.done(clip_at(i)) for i in (1,2)))
            self.assertEqual(reader.last, (0,90,2))
            client.counters.assert_called_once()
            client.badge.assert_called_once()

    def test_badge_failure_never_assumes_free_slots(self):
        from main import QueueReader
        from download import CounterUnavailable
        client = Mock()
        reader = QueueReader(client)
        reader.last = (49, 100, 1)
        client.badge.side_effect = CounterUnavailable()
        client.counters.side_effect = RuntimeError("center unavailable")
        with self.assertRaisesRegex(RuntimeError, "center unavailable"):
            reader.read()

    @patch("main.time.sleep")
    def test_preselection_mismatch_keeps_anchor_and_does_not_reopen(self, _):
        from download import SelectionMismatch
        class Recover(Replay):
            interrupted = False
            def select(self, rect, card, count):
                super().select(rect, card, count)
                if self.success == 20 and not self.interrupted:
                    self.interrupted = True
                    raise SelectionMismatch("stale zero")
            def recheck_selected(self, expected):
                return self.selected()
            def clear_selection(self, remaining, backward):
                assert remaining == 1 and backward
                self.clicks.clear()
        client = Recover(self.root)
        self.args.limit = 25
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
            self.assertTrue(all(ledger.done(clip_at(i)) for i in range(25)))
        self.assertEqual(client.opened, ["cam"])
        self.assertEqual(client.submissions, [20,5])
        self.assertTrue(client.interrupted)

    def test_unknown_cloud_total_is_not_complete(self):
        with Ledger(self.db) as ledger:
            progress = Progress(ledger, DAY, "cam", self.root / "audit.jsonl")
            progress.bottom = True
            self.assertFalse(progress.summarize()["complete"])

    def test_template_requires_two_distinct_examples_and_rejects_conflict(self):
        from vision import Vision
        vision = Vision.__new__(Vision)
        vision.templates = {}
        keys = tuple("123456")
        vision.learn(keys, "12:34:56")
        self.assertEqual(vision.template_time(keys), "")
        vision.learn(tuple("123455"), "12:34:55")
        vision.learn(tuple("123456"), "12:34:56")
        self.assertEqual(vision.template_time(keys), "")
        vision.learn(tuple("123446"), "12:34:46")
        self.assertEqual(vision.template_time(keys), "12:34:56")
        vision.learn(keys, "12:34:55")
        self.assertEqual(vision.template_time(keys), "")


    def test_retry_only_when_all_failed_items_are_owned(self):
        from client import Client
        client = Client.__new__(Client)
        client.control = Mock()
        client.control.return_value.window_text.return_value = "active(0)"
        client.wait_control = Mock()
        client.wait_control.return_value.window_text.return_value = "failed(1)"
        client.close_center = Mock()
        client.failed_names = Mock(return_value=["other_20261211100010-202612..."])
        record = Mock()
        with patch("client.time.sleep"):
            self.assertFalse(client.retry_owned([clip_at(10)], record))
            record.assert_not_called()
            client.control.return_value.click_input.assert_not_called()
            client.failed_names.return_value = ["cam_20261211100010-202612..."]
            self.assertTrue(client.retry_owned([clip_at(10)], record))
            record.assert_called_once()
            client.control.return_value.click_input.assert_called_once()

    @patch("main.time.sleep")
    def test_network_failure_retries_twice_and_returns_failure_even_with_limit(self, _):
        class Failing(Replay):
            retries = 0
            failed = 0

            def counters(self):
                return (0, 0, self.failed)

            def submit(self, count):
                self.failed = count
                self.clicks.clear()

            def retry_owned(self, clips, record):
                record()
                self.retries += 1
                return True

        client = Failing(self.root)
        self.args.limit = 1
        with Ledger(self.db) as ledger:
            with self.assertRaisesRegex(RuntimeError, "Incomplete camera"):
                run(self.args, self.config, ledger, client)
            self.assertEqual(client.retries, 2)
            self.assertEqual(ledger.attempts(clip_at(0)), 3)
            self.assertFalse(ledger.done(clip_at(0)))
        self.assertEqual(self.reports()[0]["failed"], 1)

    @patch("main.time.sleep")
    def test_single_click_dismissal_never_toggles_download_button_twice(self, _):
        from client import Client
        client = Client.__new__(Client)
        button, label = Mock(), Mock()
        label.rectangle.return_value.width.return_value = 90
        label.rectangle.return_value.mid_point.return_value = SimpleNamespace(x=60, y=90)
        client.window = Mock()
        client.window.rectangle.return_value = SimpleNamespace(left=0, top=0, right=400, bottom=400)
        popup = iter([None, Mock(), None])
        def control(name, **kwargs):
            if name == "btnDownloading":
                return next(popup)
            return {"btnDownload": button, "labelTime": label}[name]
        client.control = control
        client.wait_control = Mock()
        client.wait_control.return_value.window_text.side_effect = ["active(0)", "success(100)", "fail(1)"]
        with patch("client.mouse.click") as click:
            self.assertEqual(client.read_counters(), (0, 100, 1))
            click.assert_called_once_with(coords=(60, 90))
        button.click_input.assert_called_once()

    @patch("main.time.sleep")
    def test_occupied_failures_do_not_get_a_second_queue_slot(self, _):
        client = Replay(self.root)
        client.counters = lambda: (0, client.success, 2)
        self.args.limit = 1
        with Ledger(self.db) as ledger:
            first = clip_at(0)
            batch = ledger.start([first], (0, 0, 1))
            ledger.finish(batch, [first], 0, "partial")
            with self.assertRaisesRegex(RuntimeError, "Incomplete camera"):
                run(self.args, self.config, ledger, client)
            self.assertEqual(ledger.attempts(first), 1)
            self.assertTrue(ledger.done(clip_at(1)))
        self.assertEqual(client.submissions, [1])

    def test_empty_queue_waits_for_late_file(self):
        clip = clip_at(9)
        client = Replay(self.root)
        with Ledger(self.db) as ledger:
            batch = ledger.start([clip], (0, 0, 0))
            calls = []
            def delayed_write(_):
                calls.append(1)
                if len(calls) == 2:
                    export(self.root, clip)
            with patch("main.time.sleep", side_effect=delayed_write):
                self.assertEqual(settle_queue(client, ledger, self.root,
                    {batch: ((0, 0, 0), [clip])}, 5), 0)
            self.assertTrue(ledger.done(clip))
            self.assertEqual(ledger.attempts(clip), 1)

    def test_cursor_recovery_rebuilds_before_queue_drains(self):
        from main import preselect
        client = Mock()
        client.selected.return_value = 1
        exc = RuntimeError("There is no active desktop required for moving mouse cursor!")
        with patch("main.collect", side_effect=[exc, ([clip_at(4)], 2)]) as collect:
            result = preselect(client, {}, excluded={clip_at(3)}, resume_after=[clip_at(3)])
        self.assertEqual(result, ([clip_at(4)], 2))
        self.assertEqual(collect.call_args_list[0], collect.call_args_list[1])
        client.wait_desktop.assert_called_once_with(15)
        client.clear_selection.assert_called_once_with(1, backward=True)
        client.wait_selected.assert_called_once_with(0)
        client.submit.assert_not_called()

    def test_desktop_timeout_never_clicks(self):
        from main import preselect
        client = Mock()
        client.wait_desktop.side_effect = RuntimeError("timeout")
        with patch("main.collect", side_effect=RuntimeError(
                "There is no active desktop required for moving mouse cursor!")):
            with self.assertRaisesRegex(RuntimeError, "timeout"):
                preselect(client, {})
        client.clear_selection.assert_not_called()
        client.submit.assert_not_called()

    def test_mouse_recovery_waits_for_still_pointer_then_retries_quickly(self):
        from client import Client
        client = Client.__new__(Client)
        client.window = Mock(handle=22)
        client.window.is_minimized.return_value = False
        clock = [0.0]
        def tick(delay):
            clock[0] += delay
        with patch("client.time.monotonic", side_effect=lambda: clock[0]), patch(
            "client.time.sleep", side_effect=tick), patch("client.win32api") as api, patch(
            "client.win32gui.GetForegroundWindow", return_value=22):
            api.error = OSError
            api.GetCursorPos.side_effect = [(1, 2), (2, 3)] + [(4, 5)] * 10
            api.GetAsyncKeyState.return_value = 0
            api.SetCursorPos.side_effect = [OSError(), None]
            client.wait_desktop(15)
            self.assertEqual(api.SetCursorPos.call_count, 2)
            self.assertGreaterEqual(clock[0], 0.75)
            self.assertLess(clock[0], 1)

    @patch("main.time.sleep")
    def test_adaptive_fast_downloads(self, _):
        client = Replay(self.root)
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
        self.assertEqual(client.submissions, [20, 15, 15, 1])
        self.assertTrue(self.reports()[0]["complete"])

    def test_refill_boundaries(self):
        from main import refill_target
        self.assertEqual([refill_target(n) for n in (0,10,11,25,26,49)], [20,20,15,15,10,10])

    @patch("main.time.sleep")
    def test_idle_recovery_checks_center_once_and_defers_unmatched(self, _):
        from main import QueueReader, resume_queue
        client = Mock()
        client.counters.return_value = (0, 1248, 0)
        with Ledger(self.db) as ledger:
            ledger.queue_reader = QueueReader(client)
            clips = [clip_at(i) for i in (3, 8, 14)]
            ledger.start(clips[:2], (0, 1245, 0))
            ledger.start(clips[2:], (2, 1245, 0))
            resume_queue(client, ledger, self.root, DAY, "cam", 60)
            client.counters.assert_called_once()
            self.assertFalse(ledger.inflight(DAY, "cam"))
            self.assertTrue(all(ledger.awaiting_export(c) for c in clips))
            path = export(self.root, clips[0])
            self.assertTrue(ledger.reconcile(self.root, clips[0], [path]))
            self.assertFalse(ledger.awaiting_export(clips[0]))

    @patch("main.time.sleep")
    def test_restart_refills_first_free_slot_before_settling_old_batch(self, _):
        client = Replay(self.root)
        client.counters = Mock(side_effect=[(50, 0, 0), (49, 1, 0), (49, 1, 0),
                                            (0, 51, 0), (0, 51, 0)])
        previous = [clip_at(i) for i in range(50)]
        with Ledger(self.db) as ledger:
            ledger.start(previous, (0, 0, 0))
        original = client.submit
        def submit(count):
            self.assertEqual(client.clicks, [50])
            self.assertEqual(client.counters.call_count, 3)
            for clip in previous:
                export(self.root, clip)
            original(count)
        client.submit = submit
        self.args.limit = 1
        with Ledger(self.db) as ledger:
            run(self.args, self.config, ledger, client)
            self.assertFalse(ledger.inflight(DAY, "cam"))
            self.assertTrue(all(ledger.done(c) for c in previous))
        self.assertEqual(client.submissions, [1])

    @patch("main.time.sleep")
    def test_restart_idle_missing_does_not_delay_new_submission(self, _):
        client = Replay(self.root)
        self.args.limit = 1
        with Ledger(self.db) as ledger:
            ledger.start([clip_at(0)], (0, 0, 0))
            with self.assertRaisesRegex(RuntimeError, "Incomplete camera"):
                run(self.args, self.config, ledger, client)
            self.assertTrue(ledger.awaiting_export(clip_at(0)))
            self.assertTrue(ledger.done(clip_at(1)))
            self.assertEqual(ledger.attempts(clip_at(0)), 1)
