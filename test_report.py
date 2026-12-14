import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from download import Ledger
from main import run
from report import collect_report, report
from test_stability import DAY, Replay, clip_at, export


@patch("report.time.sleep")
class Reports(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / "state.sqlite3"
        self.folder = self.root / "reports"
        self.folder.mkdir()
        self.args = SimpleNamespace(date=None, start_date=None, end_date=None, camera="all",
                                    incomplete=False, db_only=False, csv=None, repair=False,
                                    dry_run=True, limit=None, command="report")
        with Ledger(self.db) as ledger:
            c = clip_at(0)
            p = export(self.root, c)
            ledger.success(c, p.name, p.stat().st_size)
            with ledger.connection:
                ledger.register(clip_at(2, "other"))
        self.audit(DAY, "cam", 8, False)
        self.audit(DAY, "cam", 1, True)

    def audit(self, day, camera, total, complete):
        with (self.folder / "run.jsonl").open("a", encoding="utf8") as f:
            print(json.dumps(dict(date=str(day), camera=camera, cloud_total=total,
                                  complete=complete)), file=f)

    def show(self):
        with redirect_stdout(io.StringIO()):
            return report(self.args, self.db, self.root)

    def test_latest_unknown_readonly(self, _):
        before = self.db.read_bytes()
        a,b = collect_report(self.args, self.db, self.root)
        self.assertTrue(a["complete"])
        self.assertEqual(a["local"], 1)
        self.assertIsNone(b["remaining"])
        self.assertEqual(before, self.db.read_bytes())

    def test_csv_filtered_no_overwrite(self, _):
        self.args.csv = self.root / "output.csv"
        self.args.incomplete = True
        self.show()
        with self.args.csv.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual([r["摄像头"] for r in rows], ["other"])
        with self.assertRaises(FileExistsError):
            self.show()

    def test_stale_files_and_duplicate(self, _):
        self.args.camera = "cam"
        self.root.joinpath("moved").mkdir()
        empty = self.root / "moved"
        row, = collect_report(self.args, self.db, empty)
        self.assertEqual((row["missing"], row["complete"]), (1, False))
        export(self.root, clip_at(0), " (1)")
        row, = collect_report(self.args, self.db, self.root)
        self.assertEqual((row["local"], row["verified"], row["review"]), (2,0,1))

    def test_date_camera_pairs_not_cross_product(self, _):
        self.audit(DAY+timedelta(days=1), "cam", 100, False)
        self.args.camera = "other, cam,other"
        self.args.start_date, self.args.end_date = DAY, DAY + timedelta(days=1)
        self.args.repair = True
        self.assertEqual(self.show(), [])
        self.args.dry_run = False
        self.assertEqual(self.show(), [(DAY, ["other"], False), (DAY+timedelta(days=1), ["cam"], False)])

    def test_invalid_selection(self, _):
        self.args.camera = "unknown"
        with self.assertRaises(ValueError):
            self.show()
        self.args.camera = "all"
        self.args.dry_run = False
        with self.assertRaises(ValueError):
            self.show()

    def test_repair_runs_only_missing_camera(self, _):
        self.args.repair, self.args.dry_run = True, False
        self.args.repair_jobs = self.show()
        self.args.command = "run"
        client = Replay(self.root)
        with Ledger(self.db) as ledger:
            run(self.args, dict(download_root=self.root, timeout_seconds=5, retry_limit=3), ledger, client)
        self.assertEqual(set(client.opened), {"other"})
        self.assertEqual(sum(client.submissions), 51)
