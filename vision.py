import re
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
    def __init__(self):
        self.ocr = RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
        self.labels = OrderedDict()
        self.cache_hits = 0

    @staticmethod
    def duration(text):
        match = re.fullmatch(r"\s*(?:(\d+)\s*分\s*)?(\d{1,4})\s*(?:秒|s)?\s*", text, re.I)
        return (int(match[1] or 0) * 60 + int(match[2])) if match else 0

    def recognize_card(self, patch, scale, offset=0):
        # The two labels are on separate lines. Recognize them independently to
        # avoid the detector joining neighboring lines in low-contrast cards.
        split = round((17 + offset) * scale)
        duration = patch[:split, :round(62 * scale)]
        timestamp = patch[split:, :round(63 * scale)]
        crops = [cv2.resize(line, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
                 for line in (duration, timestamp) if line.size]
        if len(crops) != 2:
            return "", 0
        results, _ = self.ocr.text_rec(crops)
        (length_text, length_score), (time_text, time_score) = results
        stamp = re.match(STAMP + r"(?!\d)", time_text.strip())
        if stamp and min(length_score, time_score) >= 0.72:
            return stamp[0], self.duration(length_text)
        return "", 0

    def read_label(self, patch, scale):
        key = (scale, patch.shape, patch.tobytes())
        if key in self.labels:
            self.labels.move_to_end(key)
            self.cache_hits += 1
            return self.labels[key]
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
            if len(self.labels) > 4096:
                self.labels.popitem(last=False)
        return stamp, length

    def read(self, image, dpi, at_bottom=False):
        self.cache_hits = 0
        scale = dpi / 96
        h, w = image.shape[:2]
        # The hour controls are left of the first card; exclude that gutter.
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        mask = cv2.inRange(gray, 99, 255)
        contours, _ = cv2.findContours(mask, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        candidates = []
        for contour in contours:
            x, y, cw, ch = cv2.boundingRect(contour)
            # Queued cards replace the trailing checkbox with a white clock
            # at the leading edge. Keep their identities for scroll overlap.
            if (14 * scale <= cw <= 18 * scale and 14 * scale <= ch <= 18 * scale
                    and 0.13 < cv2.contourArea(contour) / (cw * ch) < 0.24):
                clock = gray[y:y+ch, x:x+cw]
                if 0.22 < (clock > 200).mean() < 0.38 and np.median(clock) < 80:
                    candidates.append((x + round(137 * scale), y, cw, ch, None))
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
        cards = []
        uncertain = []
        for x, y, cw, ch, checked in sorted(unique, key=lambda item: (round(item[1] / 6), item[0])):
            # infer the thumbnail from its trailing checkbox and its aspect ratio
            right = min(w, x + cw + round(4 * scale))
            left = max(0, right - round(161 * scale))
            top = max(0, y - round(4 * scale))
            label_y = top + round(91 * scale)
            if label_y + round((13 if at_bottom else 19) * scale) > h:
                continue  # partially visible row, picked up by the overlap
            patch = image[label_y-round(16*scale):label_y+round(19*scale),
                          left:min(right, left+round(113*scale))]
            box = (left, top, right, label_y + round(18 * scale))
            stamp, length = self.read_label(patch, scale)
            if not stamp or not length:
                if checked is not None:
                    uncertain.append(box)
                continue
            cards.append(Card(x + cw//2, y + ch//2, bool(checked), stamp, length, box,
                              selectable=checked is not None))
        return cards, uncertain


def annotate(image, cards, uncertain, path):
    image = image.copy()
    for card in cards:
        x, y, right, bottom = card.box
        color = (0, 210, 0) if card.checked else (255, 170, 0)
        cv2.rectangle(image, (x, y), (right, bottom), color, 2)
        cv2.circle(image, (card.x, card.y), 7, color, 2)
        cv2.putText(image, f"{card.stamp} {card.duration}s {'on' if card.checked else 'off'}",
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
