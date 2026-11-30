"""settings.py - small user settings (when registration opens)."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Tuple

SETTINGS_PATH = Path(__file__).resolve().parent / "settings.json"
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@dataclass
class Settings:
    open_weekday: int = 0      # Monday == 0
    open_hour: int = 20
    open_minute: int = 30      # registration opens Monday 20:30 Tehran time
    login_mode: str = "manual"  # manual = you log in (captcha) in a visible browser; auto = the script types the password

    def time_text(self) -> str:
        return f"{self.open_hour:02d}:{self.open_minute:02d}"


def parse_hhmm(text: str) -> Tuple[int, int]:
    t = text.strip().replace(".", ":").replace("h", ":")
    parts = t.split(":")
    if len(parts) != 2 or not all(p.strip().isdigit() for p in parts):
        raise ValueError("Use the form HH:MM, for example 20:30")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError("Hours are 0-23 and minutes 0-59")
    return h, m


def load_settings(path: Path = SETTINGS_PATH) -> Settings:
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        mode = d.get("login_mode", "manual")
        s = Settings(int(d.get("open_weekday", 0)), int(d.get("open_hour", 20)), int(d.get("open_minute", 30)),
                     mode if mode in ("manual", "auto") else "manual")
        if 0 <= s.open_weekday <= 6 and 0 <= s.open_hour <= 23 and 0 <= s.open_minute <= 59:
            return s
    except Exception:
        pass
    return Settings()


def save_settings(s: Settings, path: Path = SETTINGS_PATH) -> None:
    Path(path).write_text(json.dumps(asdict(s), indent=2), encoding="utf-8")
