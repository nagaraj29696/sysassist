"""Saved chat memory and query logs, readable only by you."""
import json
import os
import threading

DIR = os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "sysassist")
KEEP = 500
_lock = threading.Lock()


def _write(name, text, mode="w"):
    try:
        os.makedirs(DIR, mode=0o700, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if mode == "a" else os.O_TRUNC)
        with os.fdopen(os.open(os.path.join(DIR, name), flags, 0o600), "w") as f:
            f.write(text)
    except OSError:
        pass


def _read(name):
    try:
        with open(os.path.join(DIR, name), errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def save_chat(messages):
    _write("chat.json", json.dumps(messages))


def load_chat():
    try:
        data = json.loads(_read("chat.json") or "[]")
        return [m for m in data if isinstance(m, dict) and m.get("role") in
                ("user", "assistant", "tool") and isinstance(m.get("content"), str)]
    except ValueError:
        return []


def forget_chat():
    try:
        os.remove(os.path.join(DIR, "chat.json"))
    except OSError:
        pass


def logs():
    """Newest last."""
    out = []
    for line in _read("queries.jsonl").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def add_log(record):
    with _lock:
        _write("queries.jsonl", json.dumps(record) + "\n", "a")
        lines = _read("queries.jsonl").splitlines()
        if len(lines) > 2 * KEEP:
            _write("queries.jsonl", "\n".join(lines[-KEEP:]) + "\n")


def clear_logs():
    with _lock:
        _write("queries.jsonl", "")
