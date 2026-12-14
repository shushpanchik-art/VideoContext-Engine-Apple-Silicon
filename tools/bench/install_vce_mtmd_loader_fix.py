#!/usr/bin/env python3
"""Install a venv-scoped resolver fix that keeps llama, ggml and mtmd libraries on one build."""
from __future__ import annotations
import argparse
import json
import os
import fcntl
import stat
import tempfile
import subprocess
import sys
import sysconfig
from pathlib import Path

MODULE_CONTENT = '''"""Prefer the venv-bundled llama.cpp native libraries over Homebrew copies."""
import ctypes.util as _ctypes_util
import os as _os

# These overrides can force a different build than the Python handlers.
_os.environ.pop("MTMD_CPP_LIB", None)
_os.environ.pop("LLAMA_CPP_LIB_PATH", None)

# llama-cpp-python's loader calls ctypes.util.find_library BEFORE checking its
# own package/lib directory. Avoid pairing Homebrew libllama with the venv's
# libmtmd (or mixing ggml versions).
_VCE_BUNDLED_NATIVE_NAMES = {
    "mtmd", "llama", "ggml", "ggml-base", "ggml-metal", "ggml-cpu",
}
_original_find_library = _ctypes_util.find_library
if not getattr(_original_find_library, "_vce_native_library_fix", False):
    def _vce_find_library(name):
        normalized = str(name).lower()
        if normalized.startswith("lib"):
            normalized = normalized[3:]
        if normalized in _VCE_BUNDLED_NATIVE_NAMES:
            return None
        return _original_find_library(name)
    _vce_find_library._vce_native_library_fix = True
    _ctypes_util.find_library = _vce_find_library
'''
PTH_CONTENT = "import vce_mtmd_loader_fix\n"

VERIFY_CODE = r"""
import ctypes.util
import json
import tempfile
from pathlib import Path
import llama_cpp
import llama_cpp.llama_cpp as llama_core

blocked_names = ("mtmd", "llama", "ggml", "ggml-base")
still_resolved = {name: ctypes.util.find_library(name) for name in blocked_names if ctypes.util.find_library(name) is not None}
if still_resolved:
    raise SystemExit("System resolver still exposes core llama.cpp libraries: " + repr(still_resolved))

import llama_cpp.mtmd_cpp as mtmd_cpp
package_lib_dir = (Path(llama_cpp.__file__).resolve().parent / "lib").resolve()
loaded_libraries = {
    "llama": Path(str(llama_core._lib._name)).resolve(),
    "mtmd": Path(str(mtmd_cpp._libmtmd._name)).resolve(),
}
for name, loaded_path in loaded_libraries.items():
    if loaded_path.parent != package_lib_dir:
        raise SystemExit(
            f"Mixed llama.cpp native libraries: {name} loaded from {loaded_path}; "
            f"expected the same venv bundle directory {package_lib_dir}. "
            "Rebuild/reinstall the Qwen3-VL llama-cpp-python fork in this venv."
        )
    if not loaded_path.is_file():
        raise SystemExit(f"Loaded {name} library path is not a file: {loaded_path}")

expected_mtmd = package_lib_dir / "libmtmd.dylib"
if not expected_mtmd.is_file():
    raise SystemExit(f"Bundled mtmd dylib is missing: {expected_mtmd}")
if loaded_libraries["mtmd"] != expected_mtmd.resolve():
    raise SystemExit(f"Wrong mtmd dylib loaded: {loaded_libraries['mtmd']}; expected {expected_mtmd}")
getattr(mtmd_cpp._libmtmd, "mtmd_get_video_config")

from llama_cpp.llama_multimodal import Qwen3VLChatHandler
with tempfile.NamedTemporaryFile(suffix=".gguf") as dummy:
    handler = Qwen3VLChatHandler(mmproj_path=dummy.name, verbose=False)
    try:
        if handler._mtmd_cpp is not mtmd_cpp:
            raise RuntimeError("Qwen3VL loaded a different MTMD shim.")
    finally:
        handler.close()

print(json.dumps({
    "status": "passed",
    "python": __import__("sys").executable,
    "llama_cpp_package": str(Path(llama_cpp.__file__).resolve()),
    "native_library_directory": str(package_lib_dir),
    "native_libraries_loaded": {key: str(value) for key, value in loaded_libraries.items()},
    "required_symbol": "mtmd_get_video_config",
    "qwen3vl_handler_constructor": "passed",
    "note": "This validates a coherent venv-native library pair and Python handler ABI; it does not parse the real mmproj/model weights."
}, ensure_ascii=False))
"""


def venv_site_packages(prefix, base_prefix, purelib):
    prefix, base_prefix = Path(prefix).resolve(), Path(base_prefix).resolve()
    configured = Path(purelib)
    site = configured.resolve(strict=True)
    if (prefix == base_prefix or not (prefix / "pyvenv.cfg").is_file()
            or not site.is_dir() or not site.is_relative_to(prefix)
            or configured.absolute() != site):
        raise ValueError("Для MTMD требуется настоящий venv с собственным site-packages.")
    return site


def file_state(path):
    if path.is_symlink() or path.exists() and not path.is_file():
        raise ValueError(f"Неожиданный файл hook: {path}")
    if path.is_file():
        return path.read_bytes(), stat.S_IMODE(path.stat().st_mode)
    return None


def atomic_write(path, content, mode):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".vce-mtmd-")
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def verify_hook():
    result = subprocess.run([sys.executable, "-c", VERIFY_CODE], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"exit={result.returncode}")
    try:
        receipt = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as error:
        raise RuntimeError("Отсутствует валидная квитанция MTMD.") from error
    if not isinstance(receipt, dict) or receipt.get("status") != "passed":
        raise RuntimeError("MTMD не подтвердил проверку native libraries.")
    return receipt


def install_hook(site, backup_root, *, verify_only=False):
    if verify_only:
        return {**verify_hook(), "purelib": str(site), "backups": {}}
    lock = os.open(site, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        requested = {site / "vce_mtmd_loader_fix.py": MODULE_CONTENT.encode(),
                     site / "vce_mtmd_loader_fix.pth": PTH_CONTENT.encode()}
        original = {path: file_state(path) for path in requested}
        changed = {path: value for path, value in requested.items()
                   if original[path] is None or original[path][0] != value}
        backups = {}
        if any(original[path] is not None for path in changed):
            backup_root.mkdir(parents=True, exist_ok=True)
            directory = Path(tempfile.mkdtemp(prefix="mtmd-", dir=backup_root))
            for path in changed:
                if original[path] is not None:
                    backup = directory / path.name
                    backup.write_bytes(original[path][0])
                    backup.chmod(original[path][1])
                    backups[path.name] = str(backup)

        written = []
        try:
            for path, value in changed.items():
                mode = original[path][1] if original[path] is not None else 0o644
                atomic_write(path, value, mode)
                written.append(path)
            receipt = verify_hook()
        except BaseException:
            problems = []
            for path in reversed(written):
                try:
                    state = file_state(path)
                    if state is None or state[0] != requested[path]:
                        raise RuntimeError(f"Hook изменён другим процессом: {path}")
                    if original[path] is None:
                        path.unlink()
                    else:
                        atomic_write(path, *original[path])
                except (OSError, RuntimeError, ValueError) as error:
                    problems.append(str(error))
            if problems:
                raise RuntimeError("Не удалось вернуть прежний hook: " + ", ".join(problems))
            raise
        return {**receipt, "purelib": str(site), "backups": backups}
    finally:
        os.close(lock)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup-dir", type=Path, default=Path.home() / "Downloads/VCE_mtmd_fix_backups")
    parser.add_argument("--report", type=Path)
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    if sys.platform != "darwin":
        print("STOP: this installer is for macOS.", file=sys.stderr)
        return 2
    try:
        site = venv_site_packages(sys.prefix, sys.base_prefix, sysconfig.get_paths()["purelib"])
        receipt = install_hook(site, args.backup_dir.expanduser(), verify_only=args.verify_only)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        receipt = {"status": "failed", "python": sys.executable, "error": str(error)}
    if args.report:
        report_path = args.report.expanduser()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["status"] == "passed" else 3


if __name__ == "__main__":
    raise SystemExit(main())
