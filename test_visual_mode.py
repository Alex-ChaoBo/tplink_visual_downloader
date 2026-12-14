import sys
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(sys.platform == "win32", "Windows visual client")
class VisualTests(unittest.TestCase):
    @patch("client.time.sleep")
    @patch("visual_mode.capture")
    def test_stale_zero_after_one_click(self, capture, sleep):
        import numpy as np
        from visual_mode import VisualClient, Templates
        client = VisualClient.__new__(VisualClient)
        client.layout = {"selected": (0,0,8,8)}
        client.dpi = 96
        client.hybrid = False
        client.valid = Mock(return_value=True)
        client.patterns = Templates(":memory:")
        self.addCleanup(client.patterns.db.close)
        image = capture.return_value = np.arange(192,dtype=np.uint8).reshape(8,8,3)
        key = client.patterns.key("selected",96,image)
        for _ in range(2):
            client.patterns.learn(key,0)
        client.cooldown, client.samples = {}, {}
        client.worker = Mock()
        client.worker.read.return_value = 1
        client.click_selection = Mock()
        client.checkbox_is_blue = Mock(side_effect=[False, True])
        client.select(Mock(left=0,top=0),Mock(x=5,y=6),1)
        client.click_selection.assert_called_once_with(5,6)
        client.worker.close.assert_called_once()
        self.assertIsNone(client.patterns.lookup(key))

    def test_selection_worker_restarts_once(self):
        from visual_mode import VisualClient, CounterUnavailable
        client = VisualClient.__new__(VisualClient)
        client.read_number = Mock(side_effect=CounterUnavailable())
        client.recheck_selected = Mock(side_effect=CounterUnavailable())
        with self.assertRaises(CounterUnavailable):
            client.selected()
        client.recheck_selected.assert_called_once_with(None)

    def test_learned_badge_moves_without_worker(self):
        import numpy as np
        from visual_mode import VisualClient, Templates
        client = VisualClient.__new__(VisualClient)
        client.valid = lambda: True
        client.hybrid, client.dpi = True, 96
        client.layout = {"badge": (0,0,40,24)}
        client.samples, client.cooldown = {}, {}
        client.worker = Mock()
        client.patterns = Templates(":memory:")
        self.addCleanup(client.patterns.db.close)
        image = np.zeros((24,40,3),np.uint8)
        image[3:21,4:26,2] = 255
        image[7:16,10:12] = 255
        key = Templates.key("badge",96,image)
        for _ in range(2):
            client.patterns.learn(key,19)
        with patch("visual_mode.capture",return_value=np.roll(image,5,axis=1)):
            self.assertEqual(client.badge(),19)
        client.worker.read.assert_not_called()

    @patch("visual_mode.time.sleep")
    def test_visual_checks_do_not_wait_for_label(self, _):
        from visual_mode import VisualClient
        client = VisualClient.__new__(VisualClient)
        client._observed = True
        client.valid = lambda: True
        client.checkbox_is_blue = Mock(return_value=False)
        client.click_selection = Mock()
        client.confirm_targets = Mock(return_value=True)
        client.wait_selected = Mock()
        rect, card = Mock(left=0,top=0), Mock(x=1,y=2)
        client.select(rect,card,1)
        client.select_cards(rect,[card,card],3)
        client.wait_selected.assert_not_called()
        self.assertEqual(client.confirm_targets.call_count,2)

    def test_cursor_recovery_clears_only_unsubmitted(self):
        from main import recover_cursor
        class Client:
            def recheck_selected(self, expected):
                return 1
        client = Client()
        client.clear_selection = Mock()
        client.selected = Mock(return_value=0)
        anchors = [Mock(start="17:22:58")]
        self.assertEqual(recover_cursor(client,anchors),anchors)
        client.clear_selection.assert_called_once_with(1,backward=True)
        client.selected.return_value = 1
        self.assertFalse(recover_cursor(client,anchors))

    def test_conflict_disables_pattern(self):
        from visual_mode import Templates
        data = Templates(":memory:")
        self.addCleanup(data.db.close)
        data.learn("x", 15)
        self.assertIsNone(data.lookup("x"))
        data.learn("x", 15)
        self.assertEqual(data.lookup("x"), 15)
        data.learn("x", 16)
        self.assertIsNone(data.lookup("x"))

    @patch("client.time.sleep")
    @patch("client.mouse")
    def test_rewind_from_middle_parks_pointer(self, mouse, sleep):
        from client import Client
        client = Mock(dpi=96)
        client.frame.side_effect = [(Mock(right=200, top=10), None, 31), (None, None, 0)]
        client.scroll_thumb.return_value = [10,11,12]
        Client.rewind(client)
        mouse.release.assert_called_once()
        self.assertEqual(client.park_pointer.call_count, 2)

    def test_stale_badge_is_not_trusted(self):
        from visual_mode import VisualClient, Templates
        import numpy as np
        client = Mock()
        client.layout = {"badge": (0,0,32,32)}
        client.patterns = Templates(":memory:")
        self.addCleanup(client.patterns.db.close)
        client.worker.read.return_value = 1
        with patch("visual_mode.capture", return_value=np.zeros((32,32,3), dtype=np.uint8)):
            self.assertIsNone(VisualClient.visual_number(client, "badge"))

    def test_slow_result_discarded_on_visual_hit(self):
        from visual_mode import ReadWorker
        worker = ReadWorker(1)
        worker.process = Mock()
        worker.pipe = Mock()
        worker.pipe.poll.return_value = False
        self.assertEqual(worker.read("selected", lambda: 0), 0)
        self.assertIsNone(worker.process)
        worker.pipe.recv.assert_not_called()

    def test_slow_unknown_keeps_waiting_for_real_result(self):
        from visual_mode import ReadWorker
        worker = ReadWorker(1)
        worker.process = Mock()
        worker.pipe = Mock()
        worker.pipe.poll.side_effect = [False, True]
        worker.pipe.recv.return_value = (17, None)
        self.assertEqual(worker.read("badge", lambda: None), 17)

    def test_fast_counter_skips_capture(self):
        from visual_mode import VisualClient
        client = VisualClient.__new__(VisualClient)
        client.valid = lambda: True
        client.hybrid = True
        client.cooldown = {}
        client.layout = {"selected": (1,2,3,4)}
        client.samples = {"selected": 5}
        client.worker = Mock()
        client.worker.read.return_value = 15
        with patch("visual_mode.capture") as capture:
            self.assertEqual(client.selected(), 15)
            capture.assert_not_called()

    def test_end_badge_conflict_forces_full_check(self):
        import numpy as np
        from visual_mode import VisualClient, Templates
        client = VisualClient.__new__(VisualClient)
        client.valid = lambda: True
        client.hybrid = True
        client.dpi = 96
        client.patterns = Templates(":memory:")
        self.addCleanup(client.patterns.db.close)
        client.cooldown = {}
        client.layout = {"badge": (0,0,32,32)}
        client.samples = {"badge": 4}
        client.worker = Mock()
        client.worker.read.return_value = 1
        with patch("visual_mode.capture", return_value=np.zeros((32,32,3), np.uint8)):
            self.assertIsNone(client.badge())
        self.assertIn("badge", client.cooldown)

    def test_batch_deduplicates_and_maps_lines(self):
        import numpy as np
        from vision import Vision
        vision = Vision.__new__(Vision)
        vision.ocr = Mock()
        vision.batch_ocr = True
        vision.ocr.text_rec.return_value = ([("15s ..", .95), ("08:01:23", .98)], 0)
        vision.cache = None
        vision.labels = {}
        vision.durations = {}
        vision.templates = {}
        patch_image = np.zeros((35, 113, 3), np.uint8)
        vision.prepare_lines([patch_image, patch_image], 1)
        self.assertEqual(vision.recognize_card(patch_image, 1), ("08:01:23", 15))
        vision.ocr.text_rec.assert_called_once()
        self.assertEqual(len(vision.ocr.text_rec.call_args.args[0]), 2)

    def test_background_badge_uses_fresh_worker_not_stale_label(self):
        from visual_mode import VisualClient
        client = VisualClient.__new__(VisualClient)
        client.hybrid = True
        client.layout = {"badge": (0,0,32,32)}
        client.valid = lambda: False
        client.worker = Mock()
        client.worker.read.return_value = 0
        client._badge_label = Mock()
        client._badge_label.window_text.return_value = "1"
        self.assertEqual(client.badge(), 0)
        client.worker.read.assert_called_once_with("badge")
        client._badge_label.window_text.assert_not_called()

    def test_worker_timeout(self):
        from visual_mode import ReadWorker, SelectionMismatch
        worker = ReadWorker(1)
        process = worker.process = Mock()
        worker.pipe = Mock()
        worker.pipe.poll.return_value = False
        with self.assertRaises(SelectionMismatch):
            worker.read("selected")
        process.terminate.assert_called_once()
        self.assertIsNone(worker.process)

    def test_spinner_and_empty_badge(self):
        import cv2
        import numpy as np
        from visual_mode import loading, Templates
        image = np.full((100,100,3), 200, dtype=np.uint8)
        self.assertFalse(loading(image))
        cv2.ellipse(image, (50,50), (20,20), 0, 0, 260, (255,150,50), 2)
        self.assertTrue(loading(image))
        self.assertIsNone(Templates.key("badge", 96, image))

    def test_resize_invalidates(self):
        from visual_mode import VisualClient, SelectionMismatch
        client = VisualClient.__new__(VisualClient)
        client.hwnd = 1
        client.layout = {}
        client.bounds = (0,0,100,100)
        with patch("visual_mode.win32gui.GetWindowRect", return_value=(0,0,200,200)):
            with self.assertRaises(SelectionMismatch):
                client.valid()
        self.assertIsNone(client.layout)
