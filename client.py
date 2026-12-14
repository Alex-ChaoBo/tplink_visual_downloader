import ctypes
import overlay
from dataclasses import replace
from _ctypes import COMError
import logging
import re
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import win32api
import win32con
import win32gui
from PIL import ImageGrab
from pywinauto import Desktop, mouse
from pywinauto.controls.uiawrapper import UIAWrapper
from pywinauto.uia_defines import IUIA, NoPatternInterfaceError
from pywinauto.uia_element_info import UIAElementInfo

from download import QueueLimitError, SelectionMismatch
from vision import Vision, annotate

COUNTER_IDS = ("btnDownloading", "btnDownloadSuccess", "btnDownloadFail")

class Client:
    def __init__(self, executable, debug):
        if not Path(executable).is_file():
            raise RuntimeError(f"Configured TP-LINK executable does not exist: {executable}")
        ctypes.windll.user32.SetProcessDPIAware()
        self.debug = debug
        windows = [w for w in Desktop(backend="uia").windows()
                   if w.element_info.automation_id == "SurveillanceSystem"]
        if len(windows) != 1:
            raise RuntimeError(f"Open one signed-in TP-LINK client at {executable} on this desktop.")
        self.window = windows[0]
        self.dpi = ctypes.windll.user32.GetDpiForWindow(self.window.handle)
        self.vision = Vision(debug / 'ocr-v2.sqlite3')
        self.ids = {
            name: f"SurveillanceSystem.VideoDownloadWidget.mainWidget.widget.{name}"
            for name in COUNTER_IDS
        }

    def control(self, suffix, optional=False):
        known = self.ids.get(suffix)
        if known:
            uia = IUIA()
            condition = uia.iuia.CreatePropertyCondition(uia.UIA_dll.UIA_AutomationIdPropertyId, known)
            matches = self.window.element_info.element.FindAll(uia.tree_scope["descendants"], condition)
            search = [UIAWrapper(UIAElementInfo(matches.GetElement(i))) for i in range(matches.Length)]
        else:
            search = self.window.descendants()
        items = [item for item in search
                 if (item.element_info.automation_id or "").rsplit(".", 1)[-1] == suffix
                 and item.is_visible()]
        if not items and suffix in COUNTER_IDS:
            # Qt may expose the download popup as a separate top-level window.
            roots = Desktop(backend="uia").windows(process=self.window.process_id())
            items = [item for root in roots for item in root.descendants()
                     if (item.element_info.automation_id or "").rsplit(".", 1)[-1] == suffix
                     and item.is_visible()]
        # A Qt popup can be exposed through overlapping providers.
        unique = {tuple((r.left, r.top, r.right, r.bottom)): item
                  for item in items for r in [item.rectangle()]}
        if not unique and optional:
            return None
        if len(unique) != 1:
            raise RuntimeError(f"Could not uniquely locate {suffix}. Open the cloud playback page.")
        item = next(iter(unique.values()))
        self.ids[suffix] = item.element_info.automation_id
        return item

    def dump(self):
        self.debug.mkdir(parents=True, exist_ok=True)
        lines = [f"Window: {self.window.rectangle()}  DPI: {self.dpi}"]
        for item in self.window.descendants():
            info = item.element_info
            if info.automation_id:
                self.ids.setdefault(info.automation_id.rsplit(".", 1)[-1], info.automation_id)
            name = re.sub(r"(?<!\d)\d{11}(?!\d)", "[redacted]", info.name or "")
            if info.control_type == "Edit" or (info.automation_id or "").endswith("btnLogin"):
                name = "[redacted]"
            lines.append(f"{info.control_type}\t{info.automation_id}\t{name}\t{item.rectangle()}")
        (self.debug / "controls.tsv").write_text("\n".join(lines), encoding="utf-8")

    def cameras(self):
        self.show_device_list()
        names = [row.window_text() for row in self.control("deviceListWidget").children()
                 if row.element_info.control_type == "ListItem"]
        if not names or any(not name for name in names) or len(set(names)) != len(names):
            raise RuntimeError("Camera list is empty or names are ambiguous.")
        return names

    def open_day(self, day, camera):
        overlay.update("打开云录像")
        self._grid_tree = None
        self._grid_geometry = None
        self._observed = None
        self._selection_label = None
        self.window.set_focus()
        self._play_button = None
        self.pause_playback()
        if self.control("btnComplete", optional=True):
            self.control("btnComplete").click_input()
        self.show_device_list()
        for key, value in zip(("etYear", "etMonth", "etDay"), (day.year, day.month, day.day)):
            field = self.control(key)
            if int(field.get_value()) != value:
                field.click_input()
                field.type_keys(f"^a{value}{{ENTER}}")
        actual = tuple(int(self.control(key).get_value()) for key in ("etYear", "etMonth", "etDay"))
        if actual != (day.year, day.month, day.day):
            raise RuntimeError(f"Date was not accepted: {actual}")
        logging.info("Date confirmed: %s; selecting camera %s", day, camera)
        self.open_camera(camera)
        logging.info("Camera confirmed; checking playback before cloud tab lookup")
        self.pause_playback()
        cloud = self.wait_control("btnCloudRecord", 10)
        if not cloud.is_selected():
            cloud.click_input()
        logging.info("Cloud tab ready; checking autoplay before edit lookup")
        switched = time.monotonic()
        deadline = switched + 25
        empty_since = None
        while time.monotonic() < deadline:
            self.pause_playback()
            if time.monotonic() - switched < 2:
                time.sleep(0.25)
                continue
            logging.info("Locating Edit and cloud grid (%.1fs since tab ready)", time.monotonic()-switched)
            edit = self.control("btnBatchEdit", optional=True)
            tree = self.control("cloudStorageTreeView", optional=True)
            if edit and edit.is_enabled() and tree:
                self.pause_playback()
                logging.info("Clicking Edit")
                edit.click_input()
                break
            logging.info("Edit not ready; checking for empty recording list")
            if self.cloud_empty():
                empty_since = empty_since or time.monotonic()
                if time.monotonic() - empty_since >= 4:
                    return False
            else:
                empty_since = None
            time.sleep(0.4)
        else:
            raise RuntimeError("The cloud recording list did not become ready.")
        logging.info("Edit clicked. Waiting for the cloud recording grid")
        self.pause_playback()
        tree = self.wait_control("cloudStorageTreeView", 25)
        logging.info("Recording grid ready: %s, DPI=%d", tree.rectangle(), self.dpi)
        if tree.rectangle().height() < 295 * self.dpi / 96:
            logging.info("Expanding the recording grid")
            self.control("btnExpand").click_input()
            time.sleep(0.5)
            if self.control("cloudStorageTreeView").rectangle().height() < 230 * self.dpi / 96:
                raise RuntimeError("Expand the cloud list to show at least two complete rows.")
        logging.info("Returning to the top of the recording list")
        self.rewind()
        logging.info("Checking for existing selections")
        selected = self.selected()
        if selected:
            logging.info("Clearing %d existing selections", selected)
            self.clear_selection(selected)
            self.rewind()
        return True

    def pause_playback(self):
        overlay.update("检查回放状态")
        play = getattr(self, "_play_button", None)
        for attempt in range(2):
            try:
                if play is None or not play.is_visible():
                    play = self.control("btnPlay", optional=True)
                    self._play_button = play
                if play is None or not play.is_enabled():
                    return
                state = play.get_toggle_state()
                break
            except NoPatternInterfaceError:
                logging.warning("Playback toggle unavailable; skipping blind click")
                return
            except (COMError, RuntimeError, OSError):
                self._play_button = play = None
                if attempt:
                    raise
        if state != 1:
            return
        logging.info("Active playback detected; pausing")
        if play.get_toggle_state() != 1:
            return
        play.click_input()
        for _ in range(15):
            try:
                if play.get_toggle_state() == 0:
                    logging.info("Paused active playback")
                    return
            except (COMError, RuntimeError, OSError):
                self._play_button = play = self.control("btnPlay")
            time.sleep(0.1)
        raise RuntimeError("Could not confirm that playback paused.")

    def open_camera(self, camera):
        overlay.update("切换摄像头")
        deadline = time.monotonic() + 12
        next_click = 0
        attempts = 0
        while time.monotonic() < deadline:
            if attempts:
                self.pause_playback()
            devices = self.control("deviceListWidget", optional=True)
            rows = [] if devices is None else [
                row for row in devices.children() if row.window_text() == camera
            ]
            if len(rows) > 1:
                raise RuntimeError(f"Camera name is ambiguous: {camera}")
            if rows:
                row = rows[0]
                if attempts and self.camera_is_selected(row):
                    return
                if attempts < 3 and time.monotonic() >= next_click:
                    logging.info("Clicking camera %s (attempt %d)", camera, attempts+1)
                    row.click_input()
                    time.sleep(0.15)
                    logging.info("Camera clicked; checking autoplay before refreshing device list")
                    self.pause_playback()
                    attempts += 1
                    next_click = time.monotonic() + 2
            time.sleep(0.2)
        raise RuntimeError(f"Could not confirm the selected camera: {camera}")

    def show_device_list(self):
        grid = self.control("cloudStorageTreeView", optional=True)
        expand = self.control("btnExpand", optional=True)
        if grid is not None and expand is not None and grid.rectangle().height() >= 295 * self.dpi / 96:
            logging.info("Reducing recording grid height to expose device rows")
            expand.click_input()

    def camera_is_selected(self, row):
        try:
            if row.is_selected():
                return True
        except NoPatternInterfaceError:
            pass
        rect = row.rectangle()
        x, y = rect.mid_point().x, rect.mid_point().y
        dc = win32gui.GetDC(0)
        try:
            pixel = win32gui.GetPixel(dc, x, y)
        finally:
            win32gui.ReleaseDC(0, dc)
        return ((pixel >> 16) & 255) - (pixel & 255) >= 20

    def cloud_empty(self):
        page = self.control("cloudRecordPage", optional=True)
        if page is None:
            return False
        return any(re.fullmatch(r"暂无(?:云)?录像[。！!]?|当天无(?:云)?录像[。！!]?|没有(?:云)?录像[。！!]?",
                                item.window_text().strip())
                   for item in page.descendants(control_type="Text"))

    def rewind(self):
        self.park_pointer()
        rect, image, scroll = self.frame()
        if scroll is not None and scroll > 0:
            thumb = self.scroll_thumb(image)
            if thumb is not None:
                x = rect.right - max(4, round(5 * self.dpi / 96))
                y = rect.top + (thumb[0] + thumb[-1]) // 2
                mouse.press(coords=(x, y))
                try:
                    mouse.move(coords=(x, rect.top + 1))
                    time.sleep(0.25)
                finally:
                    mouse.release(coords=(x, rect.top + 1))
            else:
                mouse.scroll(coords=(rect.mid_point().x, rect.mid_point().y), wheel_dist=20)
            self.park_pointer()
            time.sleep(0.5)
            _, _, scroll = self.frame()
            if scroll is None or scroll > 0:
                self.observe(strict=False)
                raise RuntimeError("Could not confirm the start of the cloud recording list.")

    def seek(self, percent):
        rect, image, scroll = self.frame()
        thumb = self.scroll_thumb(image)
        if thumb is None or scroll is None or scroll < 0 or not 0 < percent <= 100:
            return False
        x = rect.right - max(4, round(5 * self.dpi / 96))
        y = rect.top + int(thumb[0]) + len(thumb) // 2
        target = rect.top + round((len(image) - len(thumb)) * percent / 100) + len(thumb) // 2
        mouse.press(coords=(x, y))
        try:
            mouse.move(coords=(x, target))
            time.sleep(0.25)
        finally:
            mouse.release(coords=(x, target))
        self.park_pointer()
        time.sleep(0.5)
        return True

    def park_pointer(self):
        bounds = win32gui.GetWindowRect(self.window.handle)
        cached = getattr(self, "_logo_position", None)
        if not cached or cached[0] != bounds:
            point = self.control("labelLogo").rectangle().mid_point()
            self._logo_position = bounds, point
        else:
            point = cached[1]
        mouse.move(coords=(point.x, point.y))

    def cloud_total(self):
        # Read the independent client count only on an idle, clean edit page.
        toggle = self.control("btnSelectAllRecord", optional=True)
        if not toggle or not toggle.is_enabled() or self.selected():
            return None
        toggle.click_input()
        try:
            deadline = time.monotonic() + 5
            last = 0
            while time.monotonic() < deadline:
                time.sleep(0.35)
                count = self.selected()
                if count and count == last:
                    return count
                last = count
            return None
        finally:
            if self.selected():
                toggle.click_input()
            self.wait_selected(0)

    def clear_selection(self, remaining, *, backward=False):
        previous_position = None
        while remaining:
            rect, cards, position = self.observe(strict=True, clearing=True)
            for card in [*cards, *self.vision.unreadable_controls]:
                if card.checked:
                    if remaining <= 0:
                        raise SelectionMismatch("More checked boxes than reported.")
                    remaining -= 1
                    self.toggle_card(rect, card, remaining, checked=False)
            if not remaining:
                return
            boundary = 0 if backward else 100
            if position is None or position in (-1, boundary) or position == previous_position:
                raise RuntimeError("Cannot safely clear all previous selections.")
            previous_position = position
            if backward:
                self.retreat(rect)
            else:
                self.advance(rect)

    def wait_control(self, name, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            item = self.control(name, optional=True)
            if item is not None and item.is_enabled():
                return item
            time.sleep(0.4)
        raise RuntimeError(f"Timed out waiting for {name}")

    def selected(self):
        label = getattr(self, "_selection_label", None)
        try:
            value = label.window_text() if label is not None else ""
        except (OSError, RuntimeError):
            value = ""
        if not value:
            self._selection_label = self.control("labelSelectedNum")
            value = self._selection_label.window_text()
        match = re.search(r"\d+", value)
        if not match:
            raise RuntimeError("Could not read selected count.")
        return int(match[0])

    def frame(self):
        started = time.monotonic()
        tree = getattr(self, "_grid_tree", None)
        bounds = win32gui.GetWindowRect(self.window.handle)
        cached = getattr(self, "_grid_geometry", None)
        if (tree is not None and cached and cached[0] == bounds
                and win32gui.GetForegroundWindow() == self.window.handle):
            rect = cached[1]
            image = cv2.cvtColor(np.array(ImageGrab.grab(
                (rect.left, rect.top, rect.right, rect.bottom), all_screens=True)), cv2.COLOR_RGB2BGR)
            top = self.scroll_position(image)
            if top is not None:
                logging.info("Cached grid capture and scroll: %.3fs", time.monotonic()-started)
                return rect, image, top
        self._grid_geometry = None
        if tree is not None:
            try:
                rect = tree.rectangle()
                if rect.width() <= 0 or rect.height() <= 0 or not tree.is_visible():
                    tree = None
            except (COMError, RuntimeError, OSError):
                tree = None
        if tree is None:
            tree = self.control("cloudStorageTreeView")
            self._grid_tree = tree
            self._grid_scroll = None
            rect = tree.rectangle()
        located = time.monotonic()
        image = cv2.cvtColor(np.array(ImageGrab.grab(
            (rect.left, rect.top, rect.right, rect.bottom), all_screens=True)), cv2.COLOR_RGB2BGR)
        captured = time.monotonic()
        top = None
        if self._grid_scroll is not False:
            try:
                if self._grid_scroll is None:
                    self._grid_scroll = tree.iface_scroll
                top = self._grid_scroll.CurrentVerticalScrollPercent
            except (AttributeError, RuntimeError, NotImplementedError, NoPatternInterfaceError, COMError):
                self._grid_scroll = False
        if top is None:
            top = self.scroll_position(image)
            if top is not None:
                self._grid_geometry = bounds, rect
        logging.info("Grid timing: locate=%.3fs capture=%.3fs scroll=%.3fs",
                     located-started, captured-located, time.monotonic()-captured)
        return rect, image, top

    def scroll_position(self, image):
        thumb = self.scroll_thumb(image)
        if thumb is None:
            return None
        if len(image) - 1 - thumb[-1] <= 3:
            return 100
        if thumb[0] <= 2:
            return 0
        return float(thumb[0]) / max(1, len(image) - len(thumb)) * 100

    def scroll_thumb(self, image):
        # The Qt tree has a drawn scrollbar but exposes no Scroll pattern.
        strip = image[:, -max(4, round(10 * self.dpi / 96)):]
        gray = cv2.cvtColor(strip, cv2.COLOR_BGR2GRAY)
        neutral = strip.max(axis=2) - strip.min(axis=2) <= 12
        rows = np.flatnonzero(np.count_nonzero(neutral & (gray >= 48) & (gray <= 115), axis=1) >= 4)
        groups = [group for group in np.split(rows, np.flatnonzero(np.diff(rows) != 1) + 1)
                  if len(group) >= 8]
        return groups[0] if len(groups) == 1 else None

    def observe(self, strict=False, *, retries=2, clearing=False):
        overlay.update("截取录像列表")
        logging.info("Capturing the cloud recording grid")
        rect, image, scroll = self.frame()
        if not image.any():
            path = self.debug / "screenshots" / f"{datetime.now():%Y%m%d-%H%M%S-%f}-black.png"
            annotate(image, [], [], path)
            raise RuntimeError(
                f"The recording grid capture is entirely black. Restore the unlocked desktop "
                f"and foreground client before resuming. Screenshot: {path}"
            )
        start = time.monotonic()
        if overlay.enabled():
            overlay.update("识别录像时间", grid=rect.top-win32gui.GetWindowRect(self.window.handle)[1])
        logging.info("Running card OCR on %dx%d pixels (DPI=%d, scroll=%s)",
                     image.shape[1], image.shape[0], self.dpi, scroll)
        cards, uncertain = self.vision.read(image, self.dpi, at_bottom=scroll in (-1, 100),
                                            scrolled=scroll is not None and scroll > 0)
        logging.info("OCR finished in %.1fs: %d recognized (%d reused, %d template times), %d unreadable",
                     time.monotonic() - start, len(cards), self.vision.cache_hits,
                     self.vision.template_hits, len(uncertain))
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        if not strict or uncertain or not cards:
            path = self.debug / "screenshots" / f"{stamp}.png"
            annotate(image, cards, uncertain, path)
            logging.info("Debug screenshot: %s", path)
        self.partial_grid = bool(uncertain)
        if strict and (uncertain or not cards) and not (clearing and uncertain):
            if retries:
                logging.warning("Uncertain grid, recapturing before any further clicks")
                self._grid_tree = None
                self.park_pointer()
                time.sleep(0.65 if retries > 1 else 1.3)
                return self.observe(strict=True, retries=retries - 1, clearing=clearing)
            if not cards:
                raise RuntimeError(f"Recognition uncertain: 0 recognized, {len(uncertain)} unreadable.")
            if any(c.checked for c in self.vision.unreadable_controls):
                raise SelectionMismatch("Unreadable selected card; rebuild selection before submission.")
            logging.warning("Deferring unreadable targets: scroll=%s boxes=%s screenshot=%s",
                            scroll, uncertain, path)
        self._observed = rect, image, tuple(cards)
        return rect, cards, scroll

    def resume_frame(self, last):
        previous = getattr(self, "_observed", None)
        if not previous or self.partial_grid or self.selected() != 0:
            return None
        old_rect, old_image, cards = previous
        indices = [i for i, c in enumerate(cards) if c.stamp == last.strftime("%H:%M:%S")]
        if len(indices) != 1 or win32gui.GetForegroundWindow() != self.window.handle:
            return None
        rect, image, scroll = self.frame()
        if rect != old_rect or old_image.shape != image.shape:
            return None
        scale = self.dpi / 96
        mask = cv2.inRange(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), 99, 255)
        controls = {(x+w//2, y+h//2): checked for x, y, w, h, checked
                    in self.vision.checkboxes(image, mask, scale)}
        for i, card in enumerate(cards):
            left, top, right, _ = card.box
            y = top + round(91 * scale)
            region = np.s_[y:y+round(17*scale), left:min(right, left+round(63*scale))]
            if not np.array_equal(image[region], old_image[region]):
                return None
            if i > indices[0] and (not card.selectable or controls.get((card.x, card.y)) is not False):
                return None
        refreshed = [replace(c, checked=False) for c in cards]
        self._observed = rect, image, tuple(refreshed)
        logging.info("Cursor reused after %s: %d remaining on screen, no OCR",
                     last, len(cards)-indices[0]-1)
        return rect, refreshed, scroll

    def confirm_targets(self, rect, cards):
        previous = getattr(self, "_observed", None)
        if not previous or previous[0] != rect or any(c not in previous[2] for c in cards):
            return False
        current, image, _ = self.frame()
        if current != rect or image.shape != previous[1].shape:
            return False
        scale = self.dpi / 96
        for card in cards:
            left, top, right, _ = card.box
            y = top + round(91 * scale)
            region = np.s_[y-round(16*scale):y+round(19*scale), left:min(right, left+round(63*scale))]
            if not image[region].size or not np.array_equal(image[region], previous[1][region]):
                return False
            step = max(1, round(2 * scale))
            x, y = card.x, card.y
            pixels = image[y-2*step:y+2*step+1:step, x-2*step:x+2*step+1:step]
            if pixels.shape != (5, 5, 3):
                return False
            blue = pixels[:, :, 0].astype(int)
            if np.count_nonzero((blue > 145) & (blue - pixels[:, :, 2] > 75)) < 9:
                return False
        return True

    def select(self, rect, card, expected):
        self.toggle_card(rect, card, expected, checked=True)

    def select_cards(self, rect, cards, expected):
        remaining = cards
        for attempt in range(2):
            for card in remaining:
                self.click_selection(rect.left + card.x, rect.top + card.y)
                time.sleep(0.12)
            if not attempt and getattr(self, "visual_checks", False) is True and self.confirm_targets(rect, cards):
                logging.info("Visible timestamps and checks confirmed; batch count due before submit")
                return
            try:
                self.wait_selected(expected)
                count_confirmed = True
            except SelectionMismatch:
                count_confirmed = False
                if attempt:
                    raise
            if count_confirmed and not attempt:
                check = time.monotonic()
                if self.confirm_targets(rect, cards):
                    logging.info("Selection confirmed: selected=%d targets=%d check=%.2fs",
                                 expected, len(cards), time.monotonic()-check)
                    return
                logging.info("Target check uncertain; rechecking full grid")
            current_rect, visible, _ = self.observe(strict=True)
            if current_rect != rect:
                raise SelectionMismatch("Recording grid moved during selection.")
            missing = []
            for original in cards:
                matches = [c for c in visible if c.stamp == original.stamp and c.selectable]
                tolerance = round(4 * vars(self).get("dpi", 96) / 96)
                if len(matches) != 1 or max(abs(matches[0].x-original.x),
                                            abs(matches[0].y-original.y)) > tolerance:
                    raise SelectionMismatch(f"Recording identity changed: expected={original} matches={matches}")
                current = matches[0]
                if current.duration != original.duration:
                    logging.warning("Duration drift at %s: %s -> %s; unique start confirmed",
                                    original.stamp, original.duration, current.duration)
                if not current.checked:
                    missing.append(current)
            if not missing:
                if not count_confirmed:
                    self.wait_selected(expected)
                return
            if attempt or self.selected() != expected - len(missing):
                raise SelectionMismatch("Checkbox states disagree with the selection count.")
            logging.warning("Retrying %d confirmed unchecked cards", len(missing))
            remaining = missing

    def select_group(self, rect, cards, expected, hour):
        if getattr(self, "partial_grid", False) or getattr(self, "individual_only", False):
            return False
        if hour is None:
            target = self.control("btnSelectAllRecord", optional=True)
        else:
            group = self.control("timeIndicatorWidget", optional=True)
            names = {f"{hour}:00", f"{hour:02d}:00"}
            matches = [] if group is None else [
                control for control in group.descendants(control_type="CheckBox")
                if control.is_visible() and control.window_text().strip() in names
            ]
            target = matches[0] if len(matches) == 1 else None
        if target is None or not target.is_enabled():
            return False
        if any(self.checkbox_is_blue(rect.left + card.x, rect.top + card.y) for card in cards):
            raise SelectionMismatch("Group selection changed before click. Download was stopped.")
        logging.info("Selecting %d clips with %s", len(cards), "Select All" if hour is None else f"{hour}:00")
        point = target.rectangle().mid_point()
        self.click_selection(point.x, point.y)
        self.wait_selected(expected)
        if not all(self.checkbox_is_blue(rect.left + card.x, rect.top + card.y) for card in cards):
            raise SelectionMismatch("Not all intended group checkboxes were checked. Download was stopped.")
        return True

    def wait_desktop(self, timeout):
        overlay.update("等待桌面恢复")
        # Probe at the current pointer position without clicking or unlocking.
        started = time.monotonic()
        deadline = started + timeout
        previous = None
        stationary_since = started
        logging.warning("Mouse input unavailable; waiting up to %ss for the Windows desktop", timeout)
        while time.monotonic() < deadline:
            try:
                pos = win32api.GetCursorPos()
                now = time.monotonic()
                if pos != previous:
                    previous, stationary_since = pos, now
                elif (now - stationary_since >= 0.3 and win32gui.GetForegroundWindow() == self.window.handle
                      and not self.window.is_minimized() and not any(
                          win32api.GetAsyncKeyState(key) & 0x8000 for key in (1, 2, 4))):
                    win32api.SetCursorPos(pos)
                    self._selection_label = None
                    logging.info("Mouse input restored after %.2fs", time.monotonic() - started)
                    return
            except (win32api.error, OSError):
                pass
            time.sleep(min(0.15, max(0, deadline - time.monotonic())))
        raise RuntimeError("Desktop recovery timed out. Unlock Windows and foreground TP-LINK, then resume.")

    def click_selection(self, x, y):
        # Adjacent targets are distinct. Avoid waiting a system double-click
        # interval for every thumbnail, but keep that guard on repeated clicks.
        now = time.monotonic()
        previous = getattr(self, "_last_selection", None)
        if previous and previous[:2] == (x, y):
            delay = win32gui.GetDoubleClickTime() / 1000 - (now - previous[2])
            if delay > 0:
                time.sleep(delay)
        if win32gui.GetForegroundWindow() != self.window.handle:
            raise SelectionMismatch("TP-LINK lost focus during selection.")
        try:
            win32api.SetCursorPos((x, y))
            if win32api.GetCursorPos() != (x, y):
                raise SelectionMismatch("Pointer moved during selection.")
        except win32api.error as error:
            raise RuntimeError("There is no active desktop required for moving mouse cursor!") from error
        target = win32gui.WindowFromPoint((x, y))
        if target != self.window.handle and not win32gui.IsChild(self.window.handle, target):
            raise SelectionMismatch("Another window is covering the selection target.")
        win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN | win32con.MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
        self._last_selection = (x, y, time.monotonic())

    def wait_selected(self, expected):
        deadline = time.monotonic() + 8
        actual = self.selected()
        if actual == expected:
            return
        logging.warning("Waiting for selection count: actual=%d expected=%d", actual, expected)
        # Even the first UIA read can take several seconds on a busy VM.
        for attempt in range(40):
            time.sleep(0.2)
            if attempt == 2 and hasattr(type(self), "recheck_selected"):
                actual = self.recheck_selected(expected)
            else:
                actual = self.selected()
            if actual == expected or time.monotonic() >= deadline:
                break
        if actual != expected:
            raise SelectionMismatch(f"Selected count was {actual}, expected {expected}.")

    def toggle_card(self, rect, card, expected, checked):
        x, y = rect.left + card.x, rect.top + card.y
        if self.checkbox_is_blue(x, y) == checked:
            raise SelectionMismatch("Checkbox changed before click. Download was stopped.")
        self.click_selection(x, y)
        self.wait_selected(expected)
        if self.checkbox_is_blue(x, y) != checked:
            raise SelectionMismatch("The checkbox appearance was not confirmed.")

    def checkbox_is_blue(self, x, y):
        step = max(1, round(2 * self.dpi / 96))
        dc = win32gui.GetDC(0)
        try:
            pixels = [win32gui.GetPixel(dc, x + dx * step, y + dy * step)
                      for dx in range(-2, 3) for dy in range(-2, 3)]
        finally:
            win32gui.ReleaseDC(0, dc)
        if any(pixel in (-1, 0xffffffff) for pixel in pixels):
            raise RuntimeError("Could not sample the checkbox on the interactive desktop.")
        blue = [(pixel >> 16) & 255 for pixel in pixels]
        red = [pixel & 255 for pixel in pixels]
        return sum(b > 145 and b - r > 75 for b, r in zip(blue, red)) >= 9

    def advance(self, rect):
        self.scroll_grid(rect, -40)

    def retreat(self, rect):
        self.scroll_grid(rect, 40)

    def scroll_grid(self, rect, distance):
        overlay.update("滚动录像列表")
        mouse.move(coords=(rect.mid_point().x, rect.mid_point().y))
        # Qt maps a full wheel notch to several rows. A third of a notch
        # leaves enough overlap even when an hour group ends mid-screen.
        win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, distance, 0)
        self.park_pointer()
        time.sleep(0.35)

    def badge(self):
        # The Qt toolbar contracts to the icon width when the badge disappears.
        try:
            label = getattr(self, "_badge_label", None)
            if label is not None:
                try:
                    value = label.window_text().strip()
                    if value.isdecimal() and 1 <= int(value) <= 50 and label.is_visible():
                        return int(value)
                except (COMError, RuntimeError, OSError, AttributeError):
                    pass
                self._badge_label = None
            widget = getattr(self, "_badge_widget", None)
            if widget is None or not widget.is_visible():
                self._badge_widget = widget = self.control("widgetDownload")
            children = {item.element_info.automation_id.split(".")[-1]: item
                        for item in widget.children() if item.is_visible()}
            label = children.get("labelDownloadNum")
            if label is not None:
                value = label.window_text().strip()
                if value.isdecimal() and 0 <= int(value) <= 50:
                    self._badge_label = label
                    return int(value)
            elif "btnDownload" in children:
                width = widget.rectangle().width()
                if 0 < width == children["btnDownload"].rectangle().width():
                    return 0
        except (COMError, RuntimeError, OSError, AttributeError) as error:
            self._badge_widget = None
            logging.warning("Queue badge unavailable: %s", error)
        return None

    def counters(self):
        last_error = None
        for attempt in range(1, 4):
            try:
                return self.read_counters()
            except RuntimeError as error:
                logging.warning("Download center attempt %d/3: %s", attempt, error)
                last_error = error
                if attempt < 3:
                    time.sleep(1)
        raise RuntimeError(f"Could not read download-center counters after 3 attempts: {last_error}") from last_error

    def read_counters(self):
        self.window.set_focus()
        button = self.control("btnDownload")
        if self.control("btnDownloading", optional=True) is None:
            logging.info("Opening the download center")
            button.click_input()
        result = []
        try:
            for name in COUNTER_IDS:
                logging.info("Waiting for download-center control %s", name)
                label = self.wait_control(name, 5).window_text()
                match = re.search(r"\((\d+)\)", label)
                if not match:
                    raise RuntimeError(f"Unreadable download-center counter: {name}")
                result.append(int(match[1]))
        finally:
            if self.control("btnDownloading", optional=True) is not None:
                self.close_center()
        return tuple(result)

    def close_center(self):
        self.dismiss_center()
        deadline = time.monotonic() + 3
        time.sleep(0.2)
        while self.control("btnDownloading", optional=True) is not None:
            if time.monotonic() >= deadline:
                raise RuntimeError("Download center remained open after dismissal.")
            time.sleep(0.15)

    def dismiss_center(self):
        # Re-clicking btnDownload can reopen the Qt popup. Stay off the title bar.
        label = self.control("labelTime", optional=True)
        if label and label.rectangle().width() > 0:
            point = label.rectangle().mid_point()
            x, y = point.x, point.y
        else:
            bar = self.control("controlMenuWidget")
            rect = bar.rectangle()
            x, y = rect.mid_point().x, rect.mid_point().y
            if any(r.left <= x < r.right and r.top <= y < r.bottom
                   for child in bar.descendants() if child.is_visible()
                   and child.element_info.control_type in ("Button", "CheckBox", "Slider", "ComboBox", "Edit")
                   for r in [child.rectangle()]):
                raise RuntimeError("Cannot confirm a clear playback toolbar area.")
        win = self.window.rectangle()
        if not (win.left < x < win.right and win.top < y < win.bottom):
            raise RuntimeError("Playback toolbar is outside the client.")
        logging.info("Dismissing download center with one click on playback toolbar")
        mouse.click(coords=(x, y))

    def failed_names(self, count):
        tree = self.control("failedTreeView")
        rows = [r for r in tree.children() if r.element_info.control_type == "TreeItem"]
        if len(rows) != count:
            return []
        area = tree.rectangle()
        crops = []
        for row in rows:
            rect = row.rectangle()
            if not row.is_visible() or rect.top < area.top or rect.bottom > area.bottom:
                return []
            # The failure list draws the filename inside the item. Exclude
            # the thumbnail, progress line, retry and remove icons.
            width, height = rect.width(), rect.height()
            region = (rect.left + round(width*.195), rect.top + round(height*.14),
                      rect.left + round(width*.815), rect.top + round(height*.44))
            crop = cv2.cvtColor(np.array(ImageGrab.grab(region, all_screens=True)), cv2.COLOR_RGB2BGR)
            crops.append(cv2.resize(crop, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC))
        results, _ = self.vision.ocr.text_rec(crops)
        return [text.strip() for text, score in results if score >= 0.95]

    def retry_owned(self, clips, record_attempt):
        overlay.update("重试失败下载")
        # "Retry all" is safe only if every failed row belongs to this exact set.
        from exports import normalized
        expected = {f"{normalized(c.camera)}_{c.start:%Y%m%d%H%M%S}-" for c in clips}
        if not expected or len(expected) != len(clips):
            return False
        if self.control("btnDownloading", optional=True) is None:
            self.control("btnDownload").click_input()
        try:
            fail = self.wait_control("btnDownloadFail", 5)
            fail.click_input()
            time.sleep(0.4)
            names = self.failed_names(len(clips))
            if len(names) != len(expected) or not all(
                    sum(name.casefold().startswith(prefix) for name in names) == 1 for prefix in expected):
                logging.warning("Cannot prove ownership of every failed row; leaving retry button untouched")
                return False
            button = self.control("btnStartAllFailed")
            if (not button.is_enabled() or f"({len(clips)})" not in fail.window_text()
                    or "(0)" not in self.control("btnDownloading").window_text()):
                return False
            record_attempt()
            button.click_input()
            logging.warning("Retried %d confirmed failure(s) in place", len(clips))
            time.sleep(1)
            return True
        finally:
            if self.control("btnDownloading", optional=True) is not None:
                self.close_center()

    def click_download(self):
        button = self.control("btnDownloadRecord")
        point = button.rectangle().mid_point()
        # Hit-test the actual button instead of enumerating all popup descendants.
        hit = Desktop(backend="uia").from_point(point.x, point.y)
        if (win32gui.GetForegroundWindow() != self.window.handle
                or hit.element_info.automation_id != button.element_info.automation_id
                or hit.process_id() != self.window.process_id()):
            raise RuntimeError("Download button covered or client not foreground. Submission stopped.")
        button.click_input()

    def submit(self, expected):
        if not 1 <= expected <= 50 or self.selected() != expected:
            raise RuntimeError("Selection mismatch. Download was stopped.")
        started = time.monotonic()
        self.click_download()
        logging.info("Download clicked; confirming selection reset and checking for queue limit")
        clicked = time.monotonic()
        deadline = clicked + 3
        while True:
            if self.selected() == 0 and win32gui.GetForegroundWindow() == self.window.handle:
                logging.info("Submission confirmed: button=%.2fs reset=%.2fs",
                             clicked - started, time.monotonic() - clicked)
                return
            if time.monotonic() - clicked >= getattr(self, "dialog_delay", 0.4):
                if self.dismiss_queue_limit():
                    raise QueueLimitError("Client reported the download queue limit.")
                if time.monotonic() >= deadline:
                    if self.selected() == 0 and win32gui.GetForegroundWindow() == self.window.handle:
                        return
                    raise RuntimeError("Could not confirm selection reset on foreground client.")
            time.sleep(0.1)

    def dismiss_queue_limit(self):
        windows = Desktop(backend="uia").windows(process=self.window.process_id())
        dialogs = [window for window in windows if window.handle != self.window.handle and window.is_visible()]
        dialogs.extend(self.window.descendants(control_type="Window"))
        for dialog in dialogs:
            if not dialog.is_visible():
                continue
            labels = [dialog.window_text()] + [
                item.window_text() for item in dialog.descendants(control_type="Text")
            ]
            message = " ".join(labels)
            if not ("下载" in message and re.search(r"(?<!\d)50(?!\d)", message)
                    and re.search(r"超过|上限|最多|已满|不能", message)):
                continue
            buttons = [item for item in dialog.descendants(control_type="Button")
                       if item.window_text().strip().replace("&", "") in {"确定", "知道了", "OK"}
                       and item.is_visible() and item.is_enabled()]
            if len(buttons) != 1:
                raise RuntimeError("Download-limit dialog needs manual dismissal; batch state preserved.")
            buttons[0].click_input()
            logging.warning("Dismissed explicit 50-item download-limit dialog")
            return True
        return False
