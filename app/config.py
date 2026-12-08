from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = BASE_DIR / "data"
DEFAULT_RECORDINGS_DIR = BASE_DIR / "recordings"
SETTINGS_FILE = DATA_DIR / "settings.json"
HISTORY_FILE = DATA_DIR / "history.json"


def ensure_directories() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DEFAULT_RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)


def find_ffmpeg() -> str | None:
    """Locate ffmpeg executable from PATH or bundled imageio-ffmpeg."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    return None


def find_ffprobe(ffmpeg_path: str | None = None) -> str | None:
    """Locate ffprobe if available next to ffmpeg or in PATH."""
    system_ffprobe = shutil.which("ffprobe")
    if system_ffprobe:
        return system_ffprobe
    if ffmpeg_path:
        candidate = Path(ffmpeg_path).with_name("ffprobe.exe")
        if candidate.exists():
            return str(candidate)
    return None


DEFAULT_SETTINGS: dict[str, Any] = {
    "output_dir": str(DEFAULT_RECORDINGS_DIR),
    "default_quality": "best",
    "tiktok_cookie": "",
    "douyin_cookie": "",
    "proxy": "",
}


def load_settings() -> dict[str, Any]:
    ensure_directories()
    data = dict(DEFAULT_SETTINGS)
    if SETTINGS_FILE.exists():
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                data.update({k: v for k, v in saved.items() if k in DEFAULT_SETTINGS})
        except Exception:
            pass
    output_path = Path(data["output_dir"])
    try:
        output_path.mkdir(parents=True, exist_ok=True)
    except Exception:
        data["output_dir"] = str(DEFAULT_RECORDINGS_DIR)
        DEFAULT_RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    return data


def save_settings(updates: dict[str, Any]) -> dict[str, Any]:
    current = load_settings()
    for key in DEFAULT_SETTINGS:
        if key in updates and updates[key] is not None:
            current[key] = str(updates[key]).strip()

    if not current["output_dir"]:
        current["output_dir"] = str(DEFAULT_RECORDINGS_DIR)

    output_path = Path(current["output_dir"])
    output_path.mkdir(parents=True, exist_ok=True)

    SETTINGS_FILE.write_text(
        json.dumps(current, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return current
