"""Replay the three 96 DPI captures in order, without touching the desktop."""
import sys
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import cv2

from download import Clip, Ledger
from main import collect
from vision import Vision


def replay(paths):
    assert len(paths) == 3
    vision = Vision()
    day, camera = date(2026, 12, 11), "replay"
    for index, path in enumerate(paths):
        image = cv2.imread(path)
        vision.labels.clear()
        cards, uncertain = vision.read(image, 96)
        assert not uncertain and len(cards) == 38, (len(cards), uncertain)
        identities = [Clip.from_screen(day, camera, c.stamp, c.duration) for c in cards]
        if index == 0:
            baseline = identities
            anchors = [clip for clip, card in zip(identities, cards) if card.checked]
            assert [(c.stamp, c.duration) for c in cards if c.checked] == [
                ("03:00:06", 19), ("03:00:27", 13), ("03:01:36", 61)]
        assert identities == baseline
        assert sum(not c.selectable for c in cards) == (0, 3, 1)[index]
        with patch.object(vision, "checkboxes", return_value=[]):
            independent, errors = vision.read(image, 96)
            assert not errors and all(not c.selectable for c in independent)
            assert [(c.stamp, c.duration) for c in independent] == [
                (c.stamp, c.duration) for c in cards]
        print(index + 1, "38 identities matched with and without controls", flush=True)
        if index:
            client = Mock(spec=["observe", "select"])
            client.observe.return_value = (None, cards, 53)
            with TemporaryDirectory() as tmp:
                ledger = Ledger(Path(tmp) / "test.sqlite")
                try:
                    selected, _ = collect(client, ledger, Path(tmp), day, camera, 1, 3,
                                          False, False, excluded=anchors,
                                          resume_after=anchors, wait_for_anchors=True)
                finally:
                    ledger.connection.close()
            client.observe.assert_called_once()
            client.select.assert_called_once_with(None, cards[16], 1)
            assert selected == [Clip.from_screen(day, camera, "03:02:37", 44)]
            print("Next selection: 03:02:37, no rewind", flush=True)


if __name__ == "__main__":
    replay(sys.argv[1:])
