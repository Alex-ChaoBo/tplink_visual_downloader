import sys
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(sys.platform == "win32", "Windows visual client")
class VisualTests(unittest.TestCase):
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
            self.assertIsNone(VisualClient.read_number(client, "badge"))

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
