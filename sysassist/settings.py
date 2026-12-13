"""User preferences, saved in ~/.config/sysassist/settings.json."""
import json
import os

DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "sysassist")
PATH = os.path.join(DIR, "settings.json")
DEFAULTS = {"model": "", "auto_read": True, "remember": True, "persist": False,
            "context": 8192, "logging": True, "cloud_ok": ""}


def load():
    values = dict(DEFAULTS)
    try:
        with open(PATH) as f:
            saved = json.load(f)
        values.update({k: v for k, v in saved.items() if type(v) is type(DEFAULTS.get(k))})
    except (OSError, ValueError, AttributeError):
        try:  # choice saved by version 0.2
            with open(os.path.join(DIR, "model")) as f:
                values["model"] = f.read().strip()
        except OSError:
            pass
    return values


def save(values):
    try:
        os.makedirs(DIR, exist_ok=True)
        with open(PATH, "w") as f:
            json.dump(values, f, indent=2)
    except OSError:
        pass
