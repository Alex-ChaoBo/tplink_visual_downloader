"""Read-only comparison on an open cloud edit page. Never selects or submits."""
import sys
import statistics
import time
from pathlib import Path

import yaml

from client import Client
from visual_mode import VisualClient


def main():
    config = Path(sys.argv[1] if len(sys.argv) > 1 else "config.yaml")
    settings = yaml.safe_load(config.read_text(encoding="utf-8"))
    client = VisualClient(settings["client_path"], config.parent / settings["debug_directory"])
    try:
        client.window.set_focus()
        client.calibrate()
        for name, legacy, visual in (
            ("selected", lambda: Client.selected(client), client.selected),
            ("badge", lambda: Client.badge(client), client.badge),
            ("grid", lambda: Client.frame(client)[2], lambda: client.frame()[2]),
        ):
            samples = [[], [], []]
            for i in range(8):
                values = []
                for j in ((i+k)%3 for k in range(3)):
                    client.hybrid = j == 2
                    start = time.perf_counter()
                    value = (legacy, visual, visual)[j]()
                    elapsed = (time.perf_counter()-start)*1000
                    if i >= 3:
                        samples[j].append(elapsed)
                    values.append(value)
                if len(set(values)) != 1:
                    raise RuntimeError(f"{name} changed: {values}")
            print(name, values[0], "median ms (legacy, visual, hybrid)",
                  [round(statistics.median(s), 2) for s in samples], flush=True)
    finally:
        client.close()


if __name__ == "__main__":
    main()
