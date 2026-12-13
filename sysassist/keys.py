"""API keys: kept in the Ubuntu keyring, or a private file if there is no keyring."""
import json
import os

from . import settings

PROVIDERS = ("claude", "gemini")
FILE = os.path.join(settings.DIR, "keys.json")
USE_KEYRING = True

try:
    import gi
    gi.require_version("Secret", "1")
    from gi.repository import GLib, Secret
    SCHEMA = Secret.Schema.new("io.github.sysassist.ApiKey", Secret.SchemaFlags.NONE,
                               {"provider": Secret.SchemaAttributeType.STRING})
except (ImportError, ValueError):
    Secret = None


def _file():
    try:
        with open(FILE) as f:
            return dict(json.load(f))
    except (OSError, ValueError, TypeError):
        return {}


def _write(values):
    os.makedirs(settings.DIR, exist_ok=True)
    with os.fdopen(os.open(FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(values, f)


def get(provider):
    if Secret and USE_KEYRING:
        try:
            if key := Secret.password_lookup_sync(SCHEMA, {"provider": provider}, None):
                return key
        except GLib.Error:
            pass
    return _file().get(provider, "")


def put(provider, key):
    """Save, or remove when key is empty. Returns where it went."""
    values = _file()
    values.pop(provider, None)
    if Secret and USE_KEYRING:
        try:
            if key:
                Secret.password_store_sync(SCHEMA, {"provider": provider}, Secret.COLLECTION_DEFAULT,
                                           f"System Assistant {provider} API key", key, None)
                if os.path.exists(FILE):
                    _write(values)
                return "the Ubuntu keyring"
            Secret.password_clear_sync(SCHEMA, {"provider": provider}, None)
        except GLib.Error:
            pass
    if key:
        values[provider] = key
    if key or os.path.exists(FILE):
        _write(values)
    return f"{FILE} (readable only by you)"
