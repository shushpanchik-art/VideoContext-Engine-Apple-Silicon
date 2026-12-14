"""Opt-in settings relocation; the legacy path remains the default."""
import json
import os
from pathlib import Path
import tempfile


def _require_object(data):
    if not isinstance(json.loads(data), dict):
        raise ValueError("settings must contain a JSON object")


def _check_target(target):
    if target.is_symlink() or not target.is_file():
        raise ValueError("settings target must be a regular file, not a symlink")
    _require_object(target.read_bytes())


def settings_location(engine_file, environ=None):
    env = os.environ if environ is None else environ
    legacy = Path(engine_file).with_name("videocontext_settings.json")
    requested = env.get("VCE_SETTINGS_FILE", "")
    if not requested:
        return legacy
    target = Path(requested).expanduser()
    if not target.is_absolute():
        raise ValueError("VCE_SETTINGS_FILE must be absolute")
    if target.is_symlink():
        raise ValueError("settings target must not be a symlink")
    if target.exists():
        _check_target(target)
        return target
    if env.get("VCE_LEGACY_SETTINGS_FILE"):
        legacy = Path(env["VCE_LEGACY_SETTINGS_FILE"]).expanduser()
        if not legacy.is_absolute():
            raise ValueError("VCE_LEGACY_SETTINGS_FILE must be absolute")
    # Validate and stage before publishing: never expose a partly copied file.
    if not legacy.is_file():
        raise ValueError("settings migration source must be a regular file")
    data = legacy.read_bytes()
    _require_object(data)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".settings-migration-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as staged:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
        try:
            os.link(name, target)
        except FileExistsError:
            # Another starter won the race. Its data is authoritative.
            pass
    finally:
        os.unlink(name)
    _check_target(target)
    return target
