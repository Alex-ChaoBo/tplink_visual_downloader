from datetime import date
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from download import Clip, Ledger, QueueLimitError, export_matches, export_candidates, exports_for_day, batches
from main import collect, dates, select_screen, requested_cameras, queue_capacity, resume_queue, run, wait_for_batch


class DownloadTests(unittest.TestCase):
    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows client")
    def test_camera_autoplay_paused_before_device_refresh(self):
        from client import Client
        client = Client.__new__(Client)
        devices, row, play = Mock(), Mock(), Mock()
        devices.children.return_value = [row]
        row.window_text.return_value = "cam"
        play.get_toggle_state.side_effect = [0, 1, 1]
        def lookup(name, optional):
            if name == "btnPlay":
                return play
            if row.click_input.called:
                play.click_input.assert_called_once()
            return devices
        client.control = lookup
        with patch("client.time.sleep"):
            client.pause_playback()
            play.click_input.assert_not_called()
            client.open_camera("cam")
        row.click_input.assert_called_once()
        play.click_input.assert_called_once()
        self.assertEqual(play.get_toggle_state.call_count, 3)

    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows client")
    def test_manual_pause_during_check_does_not_restart(self):
        from client import Client
        client = Client.__new__(Client)
        client._play_button = Mock()
        client._play_button.get_toggle_state.side_effect = [1, 0]
        client.pause_playback()
        client._play_button.click_input.assert_not_called()

    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows client")
    def test_partial_grid_only_defers_unchecked(self):
        import numpy as np
        from client import Client
        from vision import Vision
        from download import SelectionMismatch
        client = Client.__new__(Client)
        client.dpi = 96
        client.vision = Vision.__new__(Vision)
        client.frame = Mock(return_value=(1, np.ones((478, 600, 3), dtype=np.uint8), 26))
        with tempfile.TemporaryDirectory() as folder:
            client.debug = Path(folder)
            for checked in (False, True):
                controls = [(150, 10, 16, 16, True), (316, 10, 16, 16, checked)]
                client.vision.previous_labels = {}
                with patch.object(client.vision, "checkboxes", return_value=controls), patch.object(
                    client.vision, "read_label", side_effect=[("07:02:17", 25), ("", 0)]
                ):
                    if checked:
                        with self.assertRaises(SelectionMismatch):
                            client.observe(strict=True, retries=0)
                    else:
                        _, cards, _ = client.observe(strict=True, retries=0)
                        self.assertEqual(len(cards), 1)
                        self.assertFalse(client.select_group(None, cards, 1, 7))

    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows client")
    def test_fast_target_check(self):
        import numpy as np
        from client import Client
        from vision import Card
        client = Client.__new__(Client)
        client.dpi = 96
        card = Card(150, 10, False, "01:00:00", 12, (0, 0, 160, 109))
        original = np.zeros((110, 160, 3), dtype=np.uint8)
        original[99, 4] = 255
        client._observed = 1, original, (card,)
        current = original.copy()
        client.frame = Mock(return_value=(1, current, 0))
        self.assertFalse(client.confirm_targets(1, [card]))
        current[5:16, 145:156, 0] = 255
        self.assertTrue(client.confirm_targets(1, [card]))
        current[99, 4] = 0
        self.assertFalse(client.confirm_targets(1, [card]))

    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows client")
    def test_covered_submit_never_clicks(self):
        from client import Client
        client = Mock()
        client.selected.return_value = 15
        client.click_download = lambda: Client.click_download(client)
        with patch("client.Desktop"), patch("client.win32gui.GetForegroundWindow", return_value=client.window.handle):
            with self.assertRaisesRegex(RuntimeError, "covered"):
                Client.submit(client, 15)
        client.control.return_value.click_input.assert_not_called()

    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows vision dependencies")
    def test_scrolled_grid_excludes_clipped_checkbox_row(self):
        import numpy as np
        from vision import Vision
        vision = Vision.__new__(Vision)
        image = np.zeros((478, 1207, 3), dtype=np.uint8)
        controls = [(140 + 172 * i, 0, 16, 14, True) for i in range(7)]
        controls.append((140, 118, 16, 16, True))
        with patch.object(vision, "checkboxes", return_value=controls), patch.object(
            vision, "read_label", return_value=("17:02:09", 15)
        ) as read:
            cards, uncertain = vision.read(image, 96, scrolled=True)
            self.assertEqual((len(cards), len(uncertain), read.call_count), (1, 0, 1))
            self.assertEqual(cards[0].y, 126)

    @unittest.skipUnless(__import__("sys").platform == "win32", "Windows client")
    def test_group_reclicks_only_confirmed_missing_card(self):
        from client import Client
        from download import SelectionMismatch
        from dataclasses import replace
        from vision import Card
        cards = [Card(x, 10, False, f"01:00:0{x}", 10, ()) for x in (1, 2)]
        checked = [replace(card, checked=True) for card in cards]
        client = Mock()
        rect = SimpleNamespace(left=0, top=0)
        client.wait_selected.side_effect = [SelectionMismatch(), None]
        client.selected.return_value = 1
        client.observe.side_effect = [(rect, [checked[0], cards[1]], 0), (rect, checked, 0)]
        with patch("client.time.sleep"):
            Client.select_cards(client, rect, cards, 2)
        self.assertEqual([call.args[0] for call in client.click_selection.call_args_list], [1, 2, 2])

    def test_preselection_mismatch_rebuilds_after_partial_batch(self):
        from download import SelectionMismatch
        day = date(2026, 12, 11)
        clips = [Clip.from_screen(day, "camera", f"00:00:0{i}", 2) for i in range(3)]
        client = Mock()
        client.cameras.return_value = ["camera"]
        client.counters.return_value = (0, 0, 0)
        client.selected.side_effect = [2, 1]
        args = SimpleNamespace(camera="camera", limit=3, command="run", dry_run=False,
                               date=day, start_date=None, end_date=None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = dict(download_root=root, timeout_seconds=5, retry_limit=3, refill_size=2)
            with Ledger(root / "state.db") as ledger, patch(
                "main.collect", side_effect=[(clips[:2], 2), SelectionMismatch("19/20"), (clips[2:], 1)]
            ) as scan, patch("main.settle_queue", side_effect=[1, 0]):
                run(args, config, ledger, client)
                self.assertEqual(scan.call_args.kwargs["resume_after"], ())
                self.assertEqual([c.args[0] for c in client.submit.call_args_list], [2, 1])

    def test_manual_retry_does_not_abort_or_count_other_batches_files(self):
        day = date(2026, 12, 9)
        clip = Clip.from_screen(day, "camera", "00:00:10", 20)
        client = Mock()
        client.counters.side_effect = [(41, 34, 0), (0, 49, 0), (0, 49, 0)]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "camera_20261209000010-20261209000030_0.mp4"
            path.write_bytes(b"completed test export")
            with Ledger(root / "state.db") as ledger, patch("main.time.sleep"):
                self.assertEqual(wait_for_batch(client, ledger, root, [clip], (0, 25, 18), 5),
                                 ((1, 0), []))
                self.assertTrue(ledger.done(clip))
                client.submit.assert_not_called()

    def test_requested_cameras_preserve_order_and_validate_every_name(self):
        self.assertEqual(requested_cameras(" b, a,b ", ["a", "b"]), ["b", "a"])
        self.assertEqual(requested_cameras("all", ["a", "b"]), ["a", "b"])
        with self.assertRaisesRegex(RuntimeError, "unknown"):
            requested_cameras("a,unknown", ["a", "b"])

    def test_failed_entries_reserve_queue_capacity(self):
        self.assertEqual(queue_capacity((0, 900, 2)), 48)
        self.assertEqual(queue_capacity((2, 900, 2)), 46)
        self.assertEqual(queue_capacity((0, 900, 55)), 0)

    def test_rejected_batch_does_not_consume_recording_attempt(self):
        clip = Clip.from_screen(date(2026, 12, 9), "camera", "00:00:10", 20)
        with tempfile.TemporaryDirectory() as folder:
            with Ledger(Path(folder) / "state.db") as ledger:
                batch = ledger.start([clip], (0, 50, 2))
                self.assertEqual(ledger.attempts(clip), 1)
                ledger.reject(batch, [clip])
                self.assertEqual(ledger.attempts(clip), 0)
                self.assertEqual(ledger.inflight(clip.start.date(), clip.camera), {})

    def test_queue_popup_reduces_batch_after_complete_rejection(self):
        day = date(2026, 12, 9)
        clips = [Clip.from_screen(day, "camera", f"00:00:{second:02}", 10) for second in range(4)]
        client = Mock()
        client.cameras.return_value = ["camera"]
        client.counters.return_value = (0, 25, 2)
        client.selected.side_effect = (4, 4, 2)
        client.submit.side_effect = (QueueLimitError(), None)
        args = SimpleNamespace(camera="all", limit=4, command="run", dry_run=False,
                               date=day, start_date=None, end_date=None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = dict(download_root=root, timeout_seconds=5, retry_limit=3, overlap_selection=False)
            with Ledger(root / "state.db") as ledger, patch(
                "main.collect", side_effect=[(clips, 4), (clips[:2], 2), ([], 4)]
            ) as scan, patch("main.wait_for_batch", return_value=((2, 0), [])):
                run(args, config, ledger, client)
                self.assertEqual([call.args[5] for call in scan.call_args_list], [4, 2, 2])
                self.assertEqual(ledger.attempts(clips[2]), 0)

    def test_default_run_selects_next_batch_before_waiting_and_skips_inflight(self):
        day = date(2026, 12, 9)
        first, second = [Clip.from_screen(day, "camera", f"00:00:{second:02}", 10)
                         for second in (10, 20)]
        client = Mock()
        client.cameras.return_value = ["camera"]
        client.counters.side_effect = [(0, 25, 49)] * 3
        client.selected.return_value = 1
        events = []
        client.submit.side_effect = lambda count: events.append("submit")
        args = SimpleNamespace(camera="camera", limit=2, command="run", dry_run=False,
                               date=day, start_date=None, end_date=None)

        def scan(*_args, excluded=(), resume_after=(), wait_for_anchors=False):
            events.append("scan")
            self.assertEqual(list(resume_after), [first] if excluded else [])
            return ([second] if first in excluded else [first]), 1

        def wait(*_args):
            events.append("wait")
            return (1, 0), []

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = dict(download_root=root, timeout_seconds=5, retry_limit=3)
            with Ledger(root / "state.db") as ledger, patch(
                "main.collect", side_effect=scan
            ), patch("main.wait_for_batch", side_effect=wait):
                run(args, config, ledger, client)
        self.assertEqual(events, ["scan", "submit", "scan", "wait", "submit", "wait"])
        self.assertEqual(client.counters.call_count, 3)

    def test_refill_waits_for_slots_including_failures_and_tracks_both_batches(self):
        day = date(2026, 12, 7)
        clips = [Clip.from_screen(day, "camera", f"00:00:{i:02}", 3) for i in range(4)]
        client = Mock()
        client.cameras.return_value = ["camera"]
        client.selected.return_value = 2
        client.counters.side_effect = [(0, 0, 47), (0, 0, 47), (2, 0, 47),
                                       (1, 1, 47), (1, 1, 47)]
        args = SimpleNamespace(camera="camera", limit=4, command="run", dry_run=False,
                               date=day, start_date=None, end_date=None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = dict(download_root=root, timeout_seconds=5, retry_limit=3, refill_size=2)
            with Ledger(root / "state.db") as ledger, patch(
                "main.collect", side_effect=[(clips[:2], 2), (clips[2:], 2)]
            ), patch("main.time.sleep"), patch("main.settle_queue", return_value=0):
                run(args, config, ledger, client)
                self.assertEqual(client.submit.call_count, 2)
                self.assertEqual(ledger.inflight(day, "camera")[2], ((1, 1, 47), clips[2:]))

    def test_rolling_batch_preserves_resume_position_when_refill_no_longer_fits(self):
        day = date(2026, 12, 7)
        clips = [Clip.from_screen(day, "camera", f"15:00:{i:02}", 3) for i in range(4)]
        client = Mock()
        client.cameras.return_value = ["camera"]
        client.selected.return_value = 2
        client.counters.side_effect = [(0, 0, 47), (0, 0, 47), (0, 2, 49), (0, 2, 49)]
        args = SimpleNamespace(camera="camera", limit=4, command="run", dry_run=False,
                               date=day, start_date=None, end_date=None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = dict(download_root=root, timeout_seconds=5, retry_limit=3, refill_size=2)
            with Ledger(root / "state.db") as ledger, patch(
                "main.collect", side_effect=[(clips[:2], 2), (clips[2:], 2), ([], 2)]
            ) as scan, patch("main.settle_queue", return_value=0):
                run(args, config, ledger, client)
                self.assertEqual(scan.call_args.kwargs["resume_after"], clips[:2])
                client.clear_selection.assert_called_once_with(2, backward=True)

    def test_preselection_without_visible_previous_cards_does_not_reopen(self):
        from main import ResumePositionUnavailable
        day = date(2026, 12, 7)
        anchor = Clip.from_screen(day, "camera", "13:12:53", 3)
        client = Mock()
        client.observe.return_value = (
            None, [SimpleNamespace(stamp="13:15:00", duration=3)], 54
        )
        with self.assertRaises(ResumePositionUnavailable):
            collect(client, None, None, day, "camera", 30, 3, False, False,
                    resume_after=[anchor], wait_for_anchors=True)
        client.open_day.assert_not_called()
        client.retreat.assert_not_called()

    def test_queue_popup_with_possible_partial_submission_keeps_batch(self):
        day = date(2026, 12, 9)
        clips = [Clip.from_screen(day, "camera", f"00:00:{second:02}", 10) for second in range(2)]
        client = Mock()
        client.cameras.return_value = ["camera"]
        client.counters.side_effect = [(0, 25, 2), (0, 25, 2), (1, 25, 2)]
        client.selected.return_value = 2
        client.submit.side_effect = QueueLimitError()
        args = SimpleNamespace(camera="all", limit=2, command="run", dry_run=False,
                               date=day, start_date=None, end_date=None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = dict(download_root=root, timeout_seconds=5, retry_limit=3)
            with Ledger(root / "state.db") as ledger, patch(
                "main.collect", return_value=(clips, 2)
            ) as scan, patch("main.time.sleep"):
                with self.assertRaisesRegex(RuntimeError, "possible partial submission"):
                    run(args, config, ledger, client)
                scan.assert_called_once()
                client.submit.assert_called_once_with(2)
                self.assertEqual(ledger.inflight(day, "camera"), {1: ((0, 25, 2), clips)})

    def test_capacity_checked_again_after_selecting(self):
        day = date(2026, 12, 9)
        clips = [Clip.from_screen(day, "camera", f"00:00:{second:02}", 10) for second in range(2)]
        client = Mock()
        client.cameras.return_value = ["camera"]
        client.counters.side_effect = [(0, 25, 48), (0, 25, 49)]
        args = SimpleNamespace(camera="camera", limit=2, command="run", dry_run=False,
                               date=day, start_date=None, end_date=None)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = dict(download_root=root, timeout_seconds=5, retry_limit=3)
            with Ledger(root / "state.db") as ledger, patch("main.collect", return_value=(clips, 2)):
                with self.assertRaisesRegex(RuntimeError, "Count changed before submission"):
                    run(args, config, ledger, client)
                client.submit.assert_not_called()
                self.assertEqual(ledger.inflight(day, "camera"), {})

    def test_resume_waits_for_active_job_and_stable_export_without_resubmitting(self):
        day = date(2026, 12, 9)
        clip = Clip.from_screen(day, "camera", "00:00:10", 20)
        client = Mock()
        client.counters.side_effect = [(1, 25, 2), (1, 25, 2)] + [(0, 26, 2)] * 3
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = root / "camera_20261209000010-20261209000030_0.mp4"
            path.touch()
            database = root / "state.db"
            with Ledger(database) as ledger:
                ledger.start([clip], (0, 25, 2))
            with Ledger(database) as ledger, patch(
                "main.time.sleep", side_effect=lambda _: path.write_bytes(b"completed test export")
            ):
                resume_queue(client, ledger, root, day, "camera", 5)
                self.assertTrue(ledger.done(clip))
                self.assertEqual(ledger.inflight(day, "camera"), {})
                self.assertGreaterEqual(client.counters.call_count, 4)
                client.submit.assert_not_called()

    def test_automatic_run_leaves_exhausted_failure_for_manual_retry(self):
        day = date(2026, 12, 9)
        clip = Clip.from_screen(day, "camera", "00:00:10", 20)
        client = Mock()
        client.observe.return_value = (None, [
            SimpleNamespace(stamp="00:00:10", duration=20, checked=False)
        ], -1)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with Ledger(root / "state.db") as ledger:
                for failed in (0, 1, 2):
                    batch = ledger.start([clip], (0, 25, failed))
                    ledger.finish(batch, [clip], 0, "partial")
                self.assertEqual(collect(client, ledger, root, day, clip.camera, 50, 3, False, False),
                                 ([], 1))
                client.select.assert_not_called()
                self.assertEqual(collect(client, ledger, root, day, clip.camera, 50, 3, False, True),
                                 ([clip], 1))
                client.select.assert_called_once()

    def test_export_prefers_exact_start_and_flags_ambiguous_nearby_files(self):
        clip = Clip.from_screen(date(2026, 12, 9), "camera", "00:00:10", 20)
        exact = Path("camera_20261209000010-20261209000034_0.mp4")
        nearby = [Path(f"camera_202612090000{second}-20261209000032_0.mp4")
                  for second in (11, 12)]
        self.assertEqual(export_candidates(clip, [*nearby, exact]), [exact])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            paths = [root / path for path in nearby]
            for path in paths:
                path.write_bytes(b"video")
            with Ledger(root / "state.db") as ledger:
                self.assertFalse(ledger.reconcile(root, clip, paths, stable=True))
                row = ledger.connection.execute("SELECT verification_status FROM recordings").fetchone()
                self.assertEqual(row, ("review",))
    def test_complete_hour_uses_one_click_and_partial_hour_uses_single_clicks(self):
        class Replay:
            def __init__(self):
                self.clicks = []

            def select_group(self, rect, cards, expected, hour):
                self.clicks.append((hour, len(cards), expected))
                return True

            def select(self, rect, card, expected):
                self.clicks.append((card.stamp, expected))

        pairs = [(index, SimpleNamespace(stamp=stamp)) for index, stamp in enumerate(
            ("00:59:59", "01:00:01", "01:20:01", "02:00:01", "02:20:01")
        )]
        replay, selected = Replay(), []
        select_screen(replay, None, pairs, {1, 2, 3, 4}, selected, 3, 25, False)
        self.assertEqual(replay.clicks, [(1, 2, 2), ("02:00:01", 3)])
        self.assertEqual(selected, [1, 2, 3])

    def test_select_all_requires_full_list_and_fits_batch(self):
        from unittest.mock import Mock
        replay = Mock()
        pairs = [(i, SimpleNamespace(stamp=f"00:00:{i:02}")) for i in range(3)]
        selected = []
        select_screen(replay, None, pairs, {0, 1, 2}, selected, 3, -1, True)
        replay.select_group.assert_called_once_with(None, [card for _, card in pairs], 3, hour=None)
        self.assertEqual(selected, [0, 1, 2])
    def test_date_range_is_inclusive(self):
        args = SimpleNamespace(date=None, start_date=date(2026, 12, 8), end_date=date(2026, 12, 9))
        self.assertEqual(dates(args), [date(2026, 12, 8), date(2026, 12, 9)])

    def test_limit_and_tail(self):
        self.assertEqual([len(batch) for batch in batches(list(range(51)), 50)], [50, 1])

    def test_file_identity_requires_camera_start_and_end(self):
        clip = Clip.from_screen(date(2026, 12, 9), "盖1", "23:59:50", 20)
        self.assertTrue(export_matches(Path("盖1_20261209235950-20261210000010_0.mp4"), clip))
        self.assertFalse(export_matches(Path("盖2_20261209235950-20261210000010_0.mp4"), clip))
        self.assertFalse(export_matches(Path("盖1_20261209235950-20261210000100_0.mp4"), clip))

    def test_export_folder_date_may_differ_from_clip_date(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            destination = root / "20261209" / "盖1_20261208000001-20261208000020_0.mp4"
            destination.parent.mkdir()
            destination.touch()
            self.assertEqual(exports_for_day(root, date(2026, 12, 8)), [destination])

    def test_interrupted_batch_can_be_reconciled(self):
        clip = Clip.from_screen(date(2026, 12, 9), "盖1", "00:00:51", 51)
        with tempfile.TemporaryDirectory() as folder:
            db = Path(folder) / "state.db"
            path = Path(folder) / "export.mp4"
            with Ledger(db) as ledger:
                batch = ledger.start([clip], (0, 5, 0))
                self.assertFalse(ledger.done(clip))
            with Ledger(db) as ledger:
                ledger.success(clip, path, 10)
                self.assertTrue(ledger.done(clip))
                ledger.recover_batches()
                self.assertEqual(ledger.connection.execute(
                    "SELECT batch_status FROM batches WHERE batch_id=?", (batch,)
                ).fetchone()[0], "recovered")

    def test_selection_deduplicates_scroll_overlap(self):
        day = date(2026, 12, 9)
        camera = "盖1"

        class Replay:
            def __init__(self):
                self.page = 0
                self.clicks = []
                self.opened = 0
                self.queued = set()

            def open_day(self, *_):
                self.opened += 1
                self.page = 0

            def observe(self, strict):
                times = (range(35), range(25, 51))[self.page]
                cards = [SimpleNamespace(stamp=f"00:59:{number:02d}", duration=15,
                                         checked=number in self.clicks,
                                         selectable=number not in self.queued) for number in times]
                return None, cards, self.page * 100

            def advance(self, _):
                self.page += 1

            def select(self, _rect, card, _count):
                self.clicks.append(int(card.stamp[-2:]))

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            replay = Replay()
            with Ledger(root / "state.db") as ledger:
                first, _ = collect(replay, ledger, root, day, camera, 50, 3, False, False)
                self.assertEqual(replay.clicks, list(range(50)))
                for clip in first:
                    destination = root / day.strftime("%Y%m%d") / (
                        f"{camera}_{clip.start:%Y%m%d%H%M%S}-{clip.end:%Y%m%d%H%M%S}_0.mp4"
                    )
                    destination.parent.mkdir(exist_ok=True)
                    destination.write_bytes(b"already verified")
                    ledger.success(clip, destination.relative_to(root), destination.stat().st_size)
                replay.clicks.clear()
                with patch.object(ledger, "attempts", wraps=ledger.attempts) as attempts:
                    tail, _ = collect(replay, ledger, root, day, camera, 1, 3, False, False,
                                      resume_after=first)
                    attempts.assert_called_once_with(tail[0])
                self.assertEqual(replay.clicks, [50])
                self.assertEqual(len(tail), 1)
                self.assertEqual(replay.opened, 1)

                replay.clicks.clear()
                replay.page = 0  # Earlier clips are visible, but the last clip is off-screen.
                replay.queued = set(range(50))
                tail, _ = collect(replay, ledger, root, day, camera, 1, 3, False, False,
                                  excluded=set(first), resume_after=first)
                self.assertEqual(replay.opened, 1)
                self.assertEqual(replay.clicks, [50])

                replay.clicks.clear()
                replay.page = 0
                tail, _ = collect(replay, ledger, root, day, camera, 1, 3, False, False,
                                  excluded=set(first), resume_after=first[40:])
                self.assertEqual(replay.opened, 2)
                self.assertEqual(replay.clicks, [50])

    def test_selection_stops_when_scroll_skips_a_screen(self):
        class Replay:
            page = 0

            def open_day(self, *_):
                return True

            def observe(self, strict):
                card = SimpleNamespace(stamp=f"00:00:{self.page:02d}", duration=15, checked=False)
                return None, [card], self.page * 100

            def advance(self, _):
                self.page += 1

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with Ledger(root / "state.db") as ledger:
                with self.assertRaisesRegex(RuntimeError, "lost screen overlap"):
                    collect(Replay(), ledger, root, date(2026, 12, 9), "test", 50, 3, True, False)
