"""Persist GUI settings as JSON in %APPDATA%\\HumanTyper."""
import json
import os
from . import plat

DEFAULTS = {
    "wpm": 60,
    "typo_rate": 2.0,          # percent
    "revise_mode": "random",   # "random" | "end"
    "locate_mode": "auto",     # "auto" | "clipboard" | "count"
    "always_on_top": False,
    "overlay": True,           # always-on-top mini stats window
    "animation": True,         # animated ASCII galaxy / banner / face
    "keyboard_guard": False,   # block keys while typing, erase what was typed while paused
    "review_mode": "hands-free",   # F10: "hands-free" (no window, F10 again applies) | "window"
    "type_source": "paste box",    # what F8 / START types: "paste box" | "clipboard"
    "overlay_x": None,
    "overlay_y": None,
    "last_text": "",
}


def config_path() -> str:
    return os.path.join(plat.config_dir(), "settings.json")


def load(path: str = None) -> dict:
    data = dict(DEFAULTS)
    try:
        with open(path or config_path(), "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            for k in DEFAULTS:
                if k in loaded:
                    data[k] = loaded[k]
    except Exception:
        pass
    return data


def save(data: dict, path: str = None) -> None:
    try:
        p = path or config_path()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
