"""Read-only validation of an exported recording."""

import argparse
import json
import shutil
import subprocess
from pathlib import Path


def inspect_video(path: Path) -> dict:
    result = {"valid": False, "bytes": 0}
    try:
        result["bytes"] = path.stat().st_size
        if not path.is_file() or not result["bytes"]:
            return result | {"error": "missing or empty file"}
        probe = shutil.which("ffprobe")
        if not probe:
            return result | {"error": "ffprobe is not on PATH"}
        completed = subprocess.run(
            [probe, "-v", "error", "-count_frames", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name,nb_read_frames:format=duration",
             "-of", "json", str(path.resolve())],
            capture_output=True, check=True, text=True, encoding="utf-8", timeout=120,
        )
        data = json.loads(completed.stdout)
        stream = data["streams"][0]
        duration = float(data["format"]["duration"])
        frames = int(stream["nb_read_frames"])
        if frames <= 0 or duration <= 0 or completed.stderr.strip():
            return result | {"error": "video frame or duration validation failed"}
        return result | {
            "valid": True, "codec": stream["codec_name"],
            "seconds": duration, "frames": frames,
        }
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
        return result | {"error": type(error).__name__}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    args = parser.parse_args()
    result = inspect_video(args.file)
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["valid"] else 1)
