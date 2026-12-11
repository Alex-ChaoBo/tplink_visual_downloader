from datetime import date
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace

from download import Clip, Ledger, export_matches, exports_for_day, batches
from main import collect, dates


class DownloadTests(unittest.TestCase):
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

            def open_day(self, *_):
                self.page = 0

            def observe(self, strict):
                times = (range(35), range(25, 51))[self.page]
                cards = [SimpleNamespace(stamp=f"00:59:{number:02d}", duration=15,
                                         checked=number in self.clicks) for number in times]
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
                tail, _ = collect(replay, ledger, root, day, camera, 1, 3, False, False)
                self.assertEqual(replay.clicks, [50])
                self.assertEqual(len(tail), 1)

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
