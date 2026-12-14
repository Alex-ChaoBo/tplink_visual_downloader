"""Visual fast path. Only the main process can issue input."""
import ctypes
import hashlib
import logging
import multiprocessing as mp
import sqlite3
import time

import cv2
import numpy as np
import win32gui
import win32ui
import win32con

from client import Client, Desktop
from download import CounterUnavailable, NotClicked, SelectionMismatch


def loading(image):
    # Qt's shaded busy overlay contains a blue arc on a light grey square.
    b, g, r = cv2.split(image.astype(np.int16))
    blue = ((b-r > 45) & (b-g > 15) & (g-r > 10)).astype(np.uint8)
    for contour in cv2.findContours(blue, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        x, y, w, h = cv2.boundingRect(contour)
        if min(w, h) < 14 or not 0.55 < w/h < 1.8:
            continue
        region = image[y:y+h, x:x+w]
        grey = (region.min(2) > 160) & (np.ptp(region, axis=2) < 16)
        if grey.mean() > 0.60 and blue[y:y+h, x:x+w].mean() > 0.025:
            return True
    return False


class Templates:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=0.3)
        self.db.execute("CREATE TABLE IF NOT EXISTS patterns (id TEXT PRIMARY KEY, value INTEGER, votes INTEGER)")

    @staticmethod
    def key(kind, dpi, image):
        if not image.size or np.ptp(image) < 35:
            return None
        if kind == 'badge':
            b, g, r = cv2.split(image.astype(np.int16))
            ys, xs = np.nonzero((r-b > 65) & (r-g > 65))
            if len(xs) < 12:
                return None
            # Ignore surrounding toolbar pixels and the badge's shifting position.
            if xs.min() > 0 and ys.min() > 0 and xs.max()+1 < image.shape[1] and ys.max()+1 < image.shape[0]:
                image = image[ys.min():ys.max()+1, xs.min():xs.max()+1]
        return hashlib.sha256(str((kind, dpi, image.shape)).encode() + image.tobytes()).hexdigest()

    def lookup(self, key):
        row = self.db.execute("SELECT value FROM patterns WHERE id=? AND votes>=2 AND value>=0",
                              (key,)).fetchone()
        return row[0] if row else None

    def invalidate(self, key):
        with self.db:
            self.db.execute("DELETE FROM patterns WHERE id=?", (key,))

    def learn(self, key, value):
        if not key or value is None or not 0 <= value <= 50:
            return
        with self.db:
            self.db.execute("""INSERT INTO patterns VALUES(?,?,1)
                ON CONFLICT(id) DO UPDATE SET votes=votes+1,
                value=CASE WHEN value=excluded.value THEN value ELSE -1 END""", (key, value))


def reader(pipe, handle):
    ctypes.windll.user32.SetProcessDPIAware()
    proxy = Client.__new__(Client)
    proxy.window = Desktop(backend="uia").window(handle=handle).wrapper_object()
    proxy.ids = {}
    while True:
        try:
            kind = pipe.recv()
        except EOFError:
            return
        try:
            if kind == "badge":
                # Qt can detach the label while its old UIA wrapper still says "1".
                proxy._badge_label = None
                # Keep the stable parent only. Enumerate its current children each time.
                value = proxy.badge()
                if value in (None, 0, 1):
                    proxy._badge_widget = None
            else:
                value = proxy.selected()
            pipe.send((value, None))
        except Exception as exc:
            pipe.send((None, type(exc).__name__))


class ReadWorker:
    def __init__(self, handle):
        self.handle = handle
        self.process = None

    def close(self):
        if self.process is not None:
            self.pipe.close()
            if self.process.is_alive():
                self.process.terminate()
            self.process.join(1)
            self.process = None

    def read(self, kind, fallback=None):
        cold = self.process is None or not self.process.is_alive()
        if cold:
            self.close()
            ctx = mp.get_context("spawn")
            self.pipe, child = ctx.Pipe()
            self.process = ctx.Process(target=reader, args=(child, self.handle), daemon=True)
            self.process.start()
            child.close()
        try:
            self.pipe.send(kind)
            if fallback and not cold and not self.pipe.poll(0.1):
                value = fallback()
                if value is not None:
                    # Discard the outstanding response; never reuse it for another read.
                    self.close()
                    return value
            if self.pipe.poll(12 if cold else 4):
                value, error = self.pipe.recv()
                if not error:
                    return value
                logging.warning("Counter reader failed: %s", error)
        except (EOFError, OSError):
            logging.warning("Counter reader disconnected")
        self.close()
        raise CounterUnavailable(f"Visual {kind} counter fallback unavailable; rebuilding")


def box(rect):
    return rect.left, rect.top, rect.right, rect.bottom


def capture(region):
    x, y, right, bottom = region
    width, height = right-x, bottom-y
    desktop = win32gui.GetDC(0)
    source = win32ui.CreateDCFromHandle(desktop)
    memory = source.CreateCompatibleDC()
    bitmap = win32ui.CreateBitmap()
    try:
        bitmap.CreateCompatibleBitmap(source, width, height)
        previous = memory.SelectObject(bitmap)
        try:
            memory.BitBlt((0, 0), (width, height), source, (x, y), win32con.SRCCOPY)
            pixels = np.frombuffer(bitmap.GetBitmapBits(True), dtype=np.uint8)
            return pixels.reshape(height, width, 4)[:, :, :3].copy()
        finally:
            memory.SelectObject(previous)
    finally:
        memory.DeleteDC()
        del source
        win32gui.ReleaseDC(0, desktop)
        win32gui.DeleteObject(bitmap.GetHandle())


class VisualClient(Client):
    dialog_delay = 1.5
    visual_checks = True

    def __init__(self, executable, debug):
        super().__init__(executable, debug)
        debug.mkdir(parents=True, exist_ok=True)
        self.patterns = Templates(debug / "visual-v2.sqlite3")
        self.hwnd = self.window.handle
        self.worker = ReadWorker(self.hwnd)
        self.hybrid = True
        self.cooldown = {}
        self.samples = {}
        self.layout = None
        self.button_key = None

    def close(self):
        self.worker.close()
        self.patterns.db.close()

    def ready(self):
        l, t, r, b = win32gui.GetWindowRect(self.hwnd)
        x, y = (l+r)//2, (t+b)//2
        radius = round(80*self.dpi/96)
        start = time.monotonic()
        while loading(capture((x-radius, y-radius, x+radius, y+radius))):
            elapsed = time.monotonic()-start
            if elapsed >= 15:
                raise SelectionMismatch("Loading overlay persisted; reopen the camera")
            if elapsed < 0.5 or int(elapsed) % 5 == 0:
                logging.info("Waiting for loading overlay %.1fs", elapsed)
            time.sleep(0.5)
        if win32gui.GetForegroundWindow() != self.hwnd:
            raise SelectionMismatch("TP-LINK lost focus during selection.")

    def open_day(self, day, camera):
        self.layout = None
        self.worker.close()
        self.samples.clear()
        result = super().open_day(day, camera)
        if result:
            self.ready()
            self.calibrate()
        return result

    def calibrate(self):
        self.layout = None
        self.bounds = win32gui.GetWindowRect(self.hwnd)
        button = box(self.control("btnDownloadRecord").rectangle())
        label = box(self.control("labelSelectedNum").rectangle())
        widget = box(self.control("widgetDownload").rectangle())
        grid = self.control("cloudStorageTreeView")
        rect = grid.rectangle()
        scale = self.dpi/96
        # Include room for a second digit and Qt's expanding queue badge.
        count = (max(self.bounds[0], min(label[0], button[0]-round(126*scale))),
                 label[1], button[0], label[3])
        badge = (max(self.bounds[0], widget[0]-round(25*scale)), max(self.bounds[1], widget[1]-round(8*scale)),
                 min(self.bounds[2], widget[2]+round(25*scale)), widget[3])
        if not all(x1 < x2 and y1 < y2 for x1,y1,x2,y2 in (button,count,badge,box(rect))):
            raise SelectionMismatch("Invalid visual control bounds")
        self.layout = dict(selected=count, badge=badge, button=button, grid=rect)
        self.button_key = None
        logging.info("Visual calibration ready: dpi=%d grid=%s", self.dpi, rect)

    def valid(self):
        if self.layout is None:
            return False
        if win32gui.GetWindowRect(self.hwnd) != self.bounds:
            self.layout = None
            self._grid_geometry = None
            raise SelectionMismatch("Window changed; invalidating visual positions")
        return win32gui.GetForegroundWindow() == self.hwnd

    def visual_number(self, kind):
        if not self.valid():
            if kind == "badge" and self.layout is not None:
                logging.info("Background badge: reading live controls without screen cache")
                return self.worker.read(kind)
            return super().badge() if kind == "badge" else super().selected()
        region = self.layout[kind]
        key = self.patterns.key(kind, self.dpi, capture(region))
        value = self.patterns.lookup(key)
        if value is not None:
            logging.info("Visual %s=%d", kind, value)
            return value
        started = time.monotonic()
        value = self.worker.read(kind)
        if kind == "badge" and value is not None and bool(key) != bool(value):
            logging.warning("Badge visibility changed; using download center")
            return None
        if key and self.valid() and key == self.patterns.key(kind, self.dpi, capture(region)):
            self.patterns.learn(key, value)
        logging.info("Counter calibration %s=%s elapsed=%.3fs", kind, value, time.monotonic()-started)
        if kind == 'selected' and value is None:
            raise SelectionMismatch("Could not verify selected count")
        return value

    def read_number(self, kind):
        if not self.hybrid or not self.valid() or time.monotonic() < self.cooldown.get(kind, 0):
            return self.visual_number(kind)
        self.cooldown.pop(kind, None)
        start = time.monotonic()
        region = self.layout[kind]
        # Calibrate initial appearances; subsequent fast reads need no screenshot.
        sampling = kind == "badge" or self.samples.get(kind, 0) < 3
        key = self.patterns.key(kind, self.dpi, capture(region)) if sampling else None
        if kind == "badge" and key:
            cached = self.patterns.lookup(key)
            if cached is not None and 1 < cached <= 50 and self.valid():
                logging.info("Recognized badge from learned pixels: active=%d", cached)
                return cached

        def fallback():
            self.cooldown[kind] = time.monotonic()+60
            result = self.patterns.lookup(self.patterns.key(kind, self.dpi, capture(region)))
            logging.info("Hybrid %s slow; visual for 60s, matched=%s", kind, result is not None)
            return result
        value = self.worker.read(kind, fallback)
        if value is None:
            return self.visual_number(kind)
        if kind == "badge" and value in (0, 1):
            live_key = self.patterns.key(kind, self.dpi, capture(region))
            if bool(live_key) != bool(value):
                logging.warning("End-of-queue badge disagrees with UIA; requesting full counters")
                self.cooldown[kind] = time.monotonic()+60
                return None
        if key and kind not in self.cooldown and key == self.patterns.key(kind, self.dpi, capture(region)):
            if kind != "badge" or value > 0:
                self.patterns.learn(key, value)
        self.samples[kind] = self.samples.get(kind, 0)+1
        logging.info("Hybrid %s=%s elapsed=%.3fs", kind, value, time.monotonic()-start)
        return value

    def selected(self):
        try:
            return self.read_number("selected")
        except CounterUnavailable as exc:
            logging.warning("Selection reader unavailable; retrying once: %s", exc)
            return self.recheck_selected(None)

    def recheck_selected(self, expected):
        # A delayed Qt label can teach the cache that the image for 1 means 0.
        # Re-read in a fresh process without any cached UIA wrappers or templates.
        if not self.valid():
            raise SelectionMismatch("Layout changed during selection count recovery.")
        region = self.layout["selected"]
        key = self.patterns.key("selected", self.dpi, capture(region))
        cached = self.patterns.lookup(key) if key else None
        self.worker.close()
        self.cooldown.pop("selected", None)
        self.samples["selected"] = 0
        value = self.worker.read("selected")
        if value is None or not self.valid():
            raise SelectionMismatch("Cannot confirm live selected count.")
        if key and key == self.patterns.key("selected", self.dpi, capture(region)):
            if cached is not None and (cached != value or (expected is not None and cached != expected)):
                self.patterns.invalidate(key)
                logging.warning("Discarded suspect selection template: cached=%s live=%s expected=%s",
                                cached, value, expected)
        logging.info("Fresh selection count=%s expected=%s", value, expected)
        return value

    def badge(self):
        return self.read_number("badge")

    def frame(self):
        if self.valid():
            self.ready()
            rect = self.layout["grid"]
            image = capture(box(rect))
            position = self.scroll_position(image)
            if position is not None:
                return rect, image, position
        return super().frame()

    def select(self, rect, card, expected):
        if not getattr(self, "_observed", None) or not self.valid():
            return super().select(rect, card, expected)
        x, y = rect.left + card.x, rect.top + card.y
        if self.checkbox_is_blue(x, y):
            raise SelectionMismatch("Checkbox changed before click.")
        self.click_selection(x, y)
        for delay in (.12, .25, .4):
            time.sleep(delay)
            if self.confirm_targets(rect, [card]):
                return
        self.wait_selected(expected)
        if not self.checkbox_is_blue(x, y):
            raise SelectionMismatch("The checkbox appearance was not confirmed.")

    def select_group(self, rect, cards, expected, hour):
        return False

    def click_download(self):
        try:
            self.ready()
        except SelectionMismatch as error:
            raise NotClicked(str(error)) from error
        if not self.valid():
            return super().click_download()
        region = self.layout["button"]
        key = self.patterns.key("button", self.dpi, capture(region))
        if not key or key != self.button_key:
            button = self.control("btnDownloadRecord")
            if not button.is_enabled() or box(button.rectangle()) != region:
                raise NotClicked("Download button moved or disabled")
            # Require the UIA hit test on the first appearance of a new button.
            super().click_download()
            self.button_key = key
            return
        x1,y1,x2,y2 = region
        logging.info("Visual download button matched")
        try:
            self.click_selection((x1+x2)//2, (y1+y2)//2)
        except SelectionMismatch as error:
            # click_selection raises this only in its pre-input checks.
            raise NotClicked(str(error)) from error
