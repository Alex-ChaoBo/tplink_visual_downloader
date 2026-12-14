import hashlib
import re
import sqlite3
import logging
from collections import OrderedDict
from dataclasses import dataclass

import cv2
import numpy as np
from rapidocr_onnxruntime import RapidOCR

STAMP = r"(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d"


@dataclass(frozen=True)
class Card:
    x: int
    y: int
    checked: bool
    stamp: str
    duration: int
    box: tuple
    selectable: bool = True


class Vision:
    def __init__(self, cache=None):
        self.ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
        self.labels = OrderedDict()
        self.previous_labels = {}
        self.templates = {}
        self.durations = {}
        self.template_hits = 0
        self.cache = None
        if cache:
            try:
                cache.parent.mkdir(exist_ok=True, parents=True)
                self.cache = sqlite3.connect(cache, timeout=0.2)
                self.cache.execute("CREATE TABLE IF NOT EXISTS labels "
                                   "(digest BLOB PRIMARY KEY, stamp TEXT, duration INTEGER)")
                self.cache.execute("CREATE TABLE IF NOT EXISTS time_digits_v2 ("
                                   "glyph BLOB, digit TEXT, stamp TEXT, PRIMARY KEY(glyph,digit,stamp))")
                for glyph, digit, stamp in self.cache.execute("SELECT * FROM time_digits_v2"):
                    self.templates.setdefault(glyph, {}).setdefault(digit, set()).add(stamp)
            except (OSError, sqlite3.Error) as exc:
                logging.warning("OCR disk cache disabled: %s", exc)
                self.cache = None
        self.cache_hits = 0

    @staticmethod
    def duration(text):
        match = re.fullmatch(r"\s*(?:(\d+)\s*分\s*)?(\d{1,4})\s*(?:秒|s)?\s*", text, re.I)
        return (int(match[1] or 0) * 60 + int(match[2])) if match else 0

    @staticmethod
    def glyphs(line, scale):
        # TP-LINK's HH:MM:SS has six tabular digits. Only reuse identical
        # binary glyphs, including their side bearings. Unknown layouts use OCR.
        if line.shape[1] < round(48 * scale):
            return ()
        binary = cv2.inRange(cv2.cvtColor(line[:, :round(48*scale)], cv2.COLOR_BGR2GRAY), 99, 255)
        rows = np.flatnonzero(np.count_nonzero(binary, axis=1) >= 4 * scale)
        if not len(rows) or not 8 * scale <= rows[-1] - rows[0] + 1 <= 11 * scale:
            return ()
        binary = binary[rows[0]:rows[-1]+1]
        pieces = [binary[:, round(x*scale):round((x+7)*scale)] for x in (0, 7, 17, 24, 34, 41)]
        if any(np.count_nonzero(piece) < 6 * scale for piece in pieces):
            return ()
        return tuple(hashlib.sha256(str((scale, piece.shape)).encode()+piece.tobytes()).digest()
                     for piece in pieces)

    def template_time(self, glyphs):
        if not glyphs:
            return ""
        digits = []
        for key in glyphs:
            votes = self.templates.get(key, {})
            if len(votes) != 1 or len(next(iter(votes.values()))) < 2:
                return ""
            digits.append(next(iter(votes)))
        text = "{}{}:{}{}:{}{}".format(*digits)
        return text if re.fullmatch(STAMP, text) else ""

    def learn(self, glyphs, stamp):
        for key, digit in zip(glyphs, stamp.replace(":", "")):
            samples = self.templates.setdefault(key, {}).setdefault(digit, set())
            if len(samples) < 2 and stamp not in samples:
                samples.add(stamp)
                if getattr(self, "cache", None) and isinstance(key, bytes):
                    try:
                        self.cache.execute("INSERT OR IGNORE INTO time_digits_v2 VALUES (?,?,?)",
                                           (key, digit, stamp))
                    except sqlite3.Error as exc:
                        logging.warning("Skipping digit cache update: %s", exc)

    @staticmethod
    def line_key(line):
        return line.shape, line.tobytes()

    def prepare_lines(self, patches, scale):
        self.line_results = {}
        lines = {}
        for patch in patches:
            digest = hashlib.sha256(str((scale, patch.shape)).encode()+patch.tobytes()).digest()
            if digest in self.labels:
                continue
            if self.cache:
                try:
                    if self.cache.execute("SELECT 1 FROM labels WHERE digest=?", (digest,)).fetchone():
                        continue
                except sqlite3.Error:
                    return
            split = round(17*scale)
            duration = patch[:split, :round(62*scale)]
            stamp = patch[split:, :round(49*scale)]
            if not duration.size or not stamp.size:
                continue
            if (scale, duration.shape, duration.tobytes()) not in self.durations:
                lines[self.line_key(duration)] = duration
            if not self.template_time(self.glyphs(stamp, scale)):
                lines[self.line_key(stamp)] = stamp
        if lines:
            crops = [cv2.resize(line, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                     for line in lines.values()]
            results, _ = self.ocr.text_rec(crops)
            if len(results) == len(lines):
                self.line_results = dict(zip(lines, results))
                logging.info("Batch OCR: %d distinct text lines", len(lines))

    def recognize_card(self, patch, scale, offset=0):
        # The two labels are on separate lines. Recognize them independently to
        # avoid the detector joining neighboring lines in low-contrast cards.
        split = round((17 + offset) * scale)
        duration = patch[:split, :round(62 * scale)]
        timestamp = patch[split:, :round((49 if getattr(self, "batch_ocr", False) else 63) * scale)]
        if not duration.size or not timestamp.size:
            return "", 0
        glyphs = self.glyphs(timestamp, scale) if offset == 0 else ()
        stamp = self.template_time(glyphs)
        if stamp:
            self.template_hits += 1
        length_key = (scale, duration.shape, duration.tobytes())
        length = self.durations.get(length_key)
        lines = ([] if length else [duration]) + ([] if stamp else [timestamp])
        if lines:
            cache = getattr(self, "line_results", {})
            results = [cache.get(self.line_key(line)) for line in lines]
            if any(result is None for result in results):
                crops = [cv2.resize(line, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                         for line in lines]
                results, _ = self.ocr.text_rec(crops)
            if not stamp:
                text, score = results[-1]
                match = re.match(STAMP + r"(?!\d)", text.strip())
                if not match or score < 0.72:
                    return "", 0
                stamp = match[0]
                if score >= 0.97:
                    self.learn(glyphs, stamp)
            if not length:
                text, score = results[0]
                # Dots next to the duration on TP-LINK thumbnails can join the OCR text.
                if getattr(self, "batch_ocr", False):
                    text = text.rstrip(" .")
                length = self.duration(text) if score >= 0.72 else 0
                if length and score >= 0.97 and len(self.durations) < 1024:
                    self.durations[length_key] = length
        return stamp, length

    def read_label(self, patch, scale):
        key = hashlib.sha256(str((scale, patch.shape)).encode() + patch.tobytes()).digest()
        if key in self.labels:
            self.labels.move_to_end(key)
            self.cache_hits += 1
            return self.labels[key]
        if self.cache:
            try:
                row = self.cache.execute("SELECT stamp,duration FROM labels WHERE digest=?", (key,)).fetchone()
                if row and re.fullmatch(STAMP, row[0]) and row[1] > 0:
                    self.cache_hits += 1
                    return row
            except sqlite3.Error as exc:
                logging.warning("OCR disk cache disabled: %s", exc)
                self.cache = None
        stamp, length = self.recognize_card(patch, scale)
        if not stamp or not length:
            up = cv2.resize(patch, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
            words, _ = self.ocr(up)
            strings = [str(word[1]).strip() for word in words or [] if word[2] >= 0.70]
            stamps = [m for text in strings for m in re.findall(r"\b" + STAMP + r"\b", text)]
            lengths = [length for text in strings if (length := self.duration(text))]
            if len(stamps) == 1 and len(lengths) == 1:
                stamp, length = stamps[0], lengths[0]
        if not stamp or not length:
            for offset in (-5, 4):
                stamp, length = self.recognize_card(patch, scale, offset)
                if stamp and length:
                    break
        if stamp and length:
            self.labels[key] = (stamp, length)
            if self.cache:
                try:
                    self.cache.execute("INSERT OR REPLACE INTO labels VALUES (?,?,?)", (key, stamp, length))
                except sqlite3.Error as exc:
                    logging.warning("OCR disk cache disabled: %s", exc)
                    self.cache.close()
                    self.cache = None
            if len(self.labels) > 4096:
                self.labels.popitem(last=False)
        return stamp, length

    @staticmethod
    def checkboxes(image, mask, scale):
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            x, y, cw, ch = cv2.boundingRect(contour)
            if x < 62 * scale or not (12 * scale <= cw <= 21 * scale and
                                      12 * scale <= ch <= 21 * scale and abs(cw - ch) <= 2):
                continue
            quad = cv2.approxPolyDP(contour, 0.045 * cv2.arcLength(contour, True), True)
            if len(quad) != 4 or cv2.contourArea(contour) < 0.68 * cw * ch:
                continue
            crop = image[y+2:y+ch-2, x+2:x+cw-2].astype(np.int16)
            blue = (crop[:, :, 0] > 145) & (crop[:, :, 0] - crop[:, :, 2] > 75)
            neutral = crop.max(axis=2) - crop.min(axis=2) < 26
            if blue.mean() > 0.42:
                checked = True
            elif neutral.mean() > 0.70 and 30 < np.median(crop) < 130:
                checked = False
            else:
                continue
            candidates.append((x, y, cw, ch, checked))
        # Large contours first so inner and outer edges yield a single candidate.
        unique = []
        for item in sorted(candidates, key=lambda item: -item[2]):
            x, y, cw, ch, _ = item
            if all(abs(x - other[0]) > 4 or abs(y - other[1]) > 4 for other in unique):
                unique.append(item)
        return unique

    @staticmethod
    def timestamp_origins(mask, scale):
        # Join HH:MM:SS glyphs without joining the duration on the line above.
        radius = max(1, round(2 * scale))
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (2 * radius + 1, 1))
        lines = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(lines, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if (x >= 40 * scale and 43 * scale <= w <= 51 * scale
                    and 8 * scale <= h <= 11 * scale and y >= 95 * scale):
                yield x - round(scale), y - round(95 * scale)

    def read(self, image, dpi, at_bottom=False, *, scrolled=False):
        self.cache_hits = 0
        self.template_hits = 0
        scale = dpi / 96
        h, w = image.shape[:2]
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        mask = cv2.inRange(gray, 99, 255)
        origins = dict.fromkeys(self.timestamp_origins(mask, scale))
        # Attach click targets separately. Keep unmatched controls as a fallback
        # so an unreadable timestamp on a selectable card cannot silently vanish.
        for x, y, cw, ch, checked in self.checkboxes(image, mask, scale):
            # The checkbox starts four pixels below the thumbnail. Clamping a
            # clipped row to zero shifts both OCR crops into the next line.
            # The caller verifies overlap using the remaining complete rows.
            if scrolled and y < round(4 * scale):
                continue
            pos = (max(0, x + cw - round(157 * scale)), max(0, y - round(4 * scale)))
            origin = next((p for p in origins if abs(p[0]-pos[0]) <= 4*scale
                           and abs(p[1]-pos[1]) <= 4*scale), pos)
            origins[origin] = (x + cw//2, y + ch//2, checked)
        cards = []
        uncertain = []
        self.unreadable_controls = []
        current_labels = {}
        pending = []
        for left, top in sorted(origins, key=lambda p: (round(p[1] / 6), p[0])):
            control = origins[left, top]
            x, y, checked = control or (-1, -1, False)
            right = min(w, left + round(161 * scale))
            label_y = top + round(91 * scale)
            if label_y + round((13 if at_bottom else 19) * scale) > h:
                continue  # partially visible row, picked up by the overlap
            patch = image[label_y-round(16*scale):label_y+round(19*scale),
                          left:min(right, left+round(113*scale))]
            box = (left, top, right, label_y + round(18 * scale))
            # Reuse only when both text lines at this position are identical.
            # Checkbox states still come from the new screenshot.
            key = (dpi, left, top, patch.shape, patch[:, :round(63*scale)].tobytes())
            cached = getattr(self, "previous_labels", {}).get(key)
            pending.append((key, cached, patch, control, box, x, y, checked))
        if getattr(self, "batch_ocr", False):
            self.prepare_lines((p[2] for p in pending if not p[1]), scale)
        for key, cached, patch, control, box, x, y, checked in pending:
            if cached:
                self.cache_hits += 1
                stamp, length = cached
            else:
                stamp, length = self.read_label(patch, scale)
            if not stamp or not length:
                if control is not None:
                    uncertain.append(box)
                    self.unreadable_controls.append(Card(x, y, checked, "", 0, box))
                continue
            current_labels[key] = (stamp, length)
            cards.append(Card(x, y, checked, stamp, length, box,
                              selectable=control is not None))
        if getattr(self, "cache", None):
            try:
                self.cache.commit()
            except sqlite3.Error as exc:
                logging.warning("OCR disk cache disabled: %s", exc)
                self.cache.close()
                self.cache = None
        self.previous_labels = current_labels
        return cards, uncertain


def annotate(image, cards, uncertain, path):
    image = image.copy()
    for card in cards:
        x, y, right, bottom = card.box
        color = (0, 210, 0) if card.checked else (255, 170, 0)
        cv2.rectangle(image, (x, y), (right, bottom), color, 2)
        state = "anchor"
        if card.selectable:
            cv2.circle(image, (card.x, card.y), 7, color, 2)
            state = "on" if card.checked else "off"
        cv2.putText(image, f"{card.stamp} {card.duration}s {state}",
                    (x + 3, y + 22), cv2.FONT_HERSHEY_SIMPLEX, 0.43, color, 1)
    for x, y, right, bottom in uncertain:
        cv2.rectangle(image, (x, y), (right, bottom), (0, 0, 255), 2)
    cv2.putText(image, f"recognized={len(cards)} uncertain={len(uncertain)}", (8, 18),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)
    path.parent.mkdir(parents=True, exist_ok=True)
    success, data = cv2.imencode(".png", image)
    if not success:
        raise RuntimeError("Debug screenshot could not be encoded")
    path.write_bytes(data.tobytes())
