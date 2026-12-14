import os
import unittest
from queue import Queue
from unittest.mock import patch

import overlay


class OverlayTests(unittest.TestCase):
    def test_snapshot(self):
        q = Queue(1)
        feed = overlay.Feed(q, "test")
        feed.send("OCR", added=10)
        start = feed.data["since"]
        q.get()
        feed.send("OCR", active=8)
        self.assertEqual(q.get()["sent"], 10)
        self.assertEqual(feed.data["since"], start)

    def test_disabled(self):
        with patch("multiprocessing.get_context") as ctx:
            with overlay.session(1, {"overlay_enabled": False}, "test"):
                overlay.update("OCR")
            ctx.assert_not_called()

    def test_bounds(self):
        for scale in (1, 1.25, 1.5, 2):
            w, h = int(1920*scale), int(1080*scale)
            x, y, width, height = overlay.placement((-w, 0, 0, h), scale)
            self.assertLess(x+width, -w/2-80*scale)
            self.assertLess(y+height, h-600*scale)
            self.assertIsNone(overlay.placement((0,0,w,h), scale, 300*scale))
        self.assertIsNone(overlay.placement((0,0,800,600), 1))

    @unittest.skipUnless(os.getenv("TPLINK_OVERLAY_TEST") == "1", "interactive desktop")
    def test_window(self):
        import time
        import ctypes
        import win32gui as g
        import win32ui
        from pywinauto import Desktop
        ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        host = g.GetForegroundWindow()
        windows = [w for w in Desktop(backend="uia").windows()
                   if w.element_info.automation_id == "SurveillanceSystem"]
        print("TP windows", len(windows), "foreground TP", any(w.handle == host for w in windows))
        if os.getenv("TPLINK_OVERLAY_CLIENT") == "1":
            self.assertEqual(len(windows),1)
            previous = host
            host = windows[0].handle
            windows[0].set_focus()
            self.addCleanup(Desktop(backend="uia").window(handle=previous).set_focus)
            time.sleep(.5)
            self.assertEqual(g.GetForegroundWindow(),host)
        bounds = g.GetWindowRect(host)
        scale = ctypes.windll.user32.GetDpiForWindow(host)/96
        print("host", bounds, scale)
        self.assertIsNotNone(overlay.placement(bounds,scale))
        x,y,w,h = overlay.placement(bounds,scale)
        if windows and windows[0].handle == host:
            grids = [e for e in windows[0].descendants() if e.element_info.automation_id == "cloudStorageTreeView"]
            print("grid", [str(grid.rectangle()) for grid in grids])
            for grid in grids:
                if grid.is_visible():
                    self.assertLess(y+h,grid.rectangle().top)
        target = g.WindowFromPoint((x+20,y+20))
        with overlay.session(host, {}, "2.3.0-beta.1"):
            overlay.update("勾选录像", camera="盖1", day="2026-12-11", index="3/8",
                           active=12,failed=0,selected=8,target=20,seen=100,total=200,
                           note="当前片段 12:20:10")
            for _ in range(80):
                hwnd = g.FindWindow(overlay.CLASS,None)
                if hwnd and g.IsWindowVisible(hwnd):
                    break
                time.sleep(.1)
            self.assertTrue(hwnd and g.IsWindowVisible(hwnd))
            self.assertEqual(g.GetForegroundWindow(),host)
            self.assertEqual(g.WindowFromPoint((x+20,y+20)),target)
            self.assertEqual(g.GetWindowRect(hwnd),(x,y,x+w,y+h))
            def shot():
                dc = g.GetDC(hwnd)
                src = win32ui.CreateDCFromHandle(dc)
                dest = src.CreateCompatibleDC()
                bmp = win32ui.CreateBitmap()
                bmp.CreateCompatibleBitmap(src,w,h)
                dest.SelectObject(bmp)
                try:
                    dest.BitBlt((0,0),(w,h),src,(0,0),0x00CC0020)
                    return bmp.GetBitmapBits(True)
                finally:
                    dest.DeleteDC()
                    g.ReleaseDC(hwnd,dc)
                    g.DeleteObject(bmp.GetHandle())
            time.sleep(.4)
            first = shot()
            print("colors",len(set(first)))
            time.sleep(1.6)
            self.assertEqual(g.GetForegroundWindow(),host)
            self.assertTrue(first != shot())
        self.assertFalse(g.IsWindow(hwnd))
