"""Install the signed macOS bundle. All inference and app state belong to the engine."""
import contextlib
import fcntl
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time


APP = Path("/Applications/VideoContext Engine.app")
POINTER = Path.home() / "Library/Application Support/VideoContext Engine/project_path"
ENGINE = "VideoContextEngine_v3.19.py"
UI = "videocontext_web_ui.html"
BUNDLE = "patches/vce-recognition-languages-patcher.tar.gz"
OVERLAY = ".vce-language-overlay.tar.gz"
RECOVERY = ".vce-install-recovery"
PORT = 7555


def output(*args):
    return subprocess.check_output(args, text=True).strip()


def carry_overlay(old, project):
    explicit = os.environ.get("VCE_LANGUAGE_BUNDLE")
    old_overlay = old / OVERLAY
    # Do not install retired language overlays into the integrated Apple Vision-only source.
    # A custom overlay may contain unrelated work; keep the original and require explicit migration.
    if explicit:
        raise ValueError("VCE_LANGUAGE_BUNDLE больше не применяется. Сохраните пользовательский патч для отдельного переноса.")
    if old_overlay.is_file():
        stock = project / BUNDLE
        if not stock.is_file() or old_overlay.read_bytes() != stock.read_bytes():
            raise ValueError(f"Пользовательский языковой патч {old_overlay} требует отдельного переноса. Старый проект не изменён.")
    if not (old / ".git").exists():
        return
    git = ["git", "-C", old]
    # Recognise the previous installer's generated edits by content. A marker
    # in a file is insufficient: it can coexist with unrelated local edits.
    changed = set(output(*git, "diff", "--name-only", "HEAD").splitlines())
    if BUNDLE in changed and old_overlay.is_file() and (old / BUNDLE).is_file():
        if old_overlay.read_bytes() == (old / BUNDLE).read_bytes():
            changed.remove(BUNDLE)
    if not changed:
        return
    if changed - {ENGINE, UI}:
        raise ValueError(f"Локальные изменения в {old}. Сохраните их перед обновлением.")
    with tempfile.TemporaryDirectory() as tmp:
        archive = (old_overlay.read_bytes() if old_overlay.is_file() else
                   subprocess.check_output([*git, "show", "HEAD:" + BUNDLE]))
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            source = tar.extractfile("patch_vce_recognition_languages.py").read()
        patch = Path(tmp) / "language.py"
        patch.write_bytes(source)
        language = load_module(patch)
        stop_path = "patches/patch_vce_stop_and_mps.py"
        stop_blob = subprocess.run([*git, "show", "HEAD:" + stop_path],
                                   capture_output=True, check=False)
        stop = None
        if stop_blob.returncode == 0:
            stop_file = Path(tmp) / "stop.py"
            stop_file.write_bytes(stop_blob.stdout)
            stop = load_module(stop_file)
        for name, lang_fn in ((ENGINE, language.patch_engine), (UI, language.patch_ui)):
            if name in changed:
                base = subprocess.check_output([*git, "show", "HEAD:" + name]).decode()
                generated = lang_fn(base)
                actual = (old / name).read_text()
                if actual == generated:
                    continue
                stop_fn = (stop.patch_engine if name == ENGINE else stop.patch_ui) if stop else None
                if stop_fn is None or actual != stop_fn(generated):
                    raise ValueError(f"Локальная версия {old / name} отличается от языкового патча.")


def load_module(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def listener():
    result = subprocess.run(["/usr/sbin/lsof", "-nP", "-t", f"-iTCP:{PORT}", "-sTCP:LISTEN"],
                            capture_output=True, text=True)
    if result.returncode == 1 and not result.stderr and not result.stdout:
        return set()
    result.check_returncode()
    return {int(pid) for pid in result.stdout.split()}


def require_stopped():
    status = subprocess.run(["/usr/bin/pgrep", "-x", "VideoContextStatusBar"],
                            stdout=subprocess.DEVNULL).returncode
    if status != 1 or listener():
        raise RuntimeError("Закройте приложение и остановите сервер.")


def verify(process, project, native, check, timeout=120):
    expected = (project / UI).read_text().encode()
    def owned():
        pids = listener()
        if len(pids) != 1:
            return False
        pid, = pids
        if not native:
            return pid == process.pid
        try:
            return (os.getsid(pid) == process.pid and
                    output("/bin/ps", "-p", str(pid), "-o", "ppid=") == str(process.pid))
        except (ProcessLookupError, subprocess.CalledProcessError):
            return False

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        check()
        if process.poll() is not None:
            raise RuntimeError(f"Новый процесс завершился: {process.returncode}")
        if owned():
            conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=1)
            try:
                conn.request("GET", "/ui")
                response = conn.getresponse()
                if response.status == 200 and response.read(len(expected) + 1) == expected and owned():
                    return
            except (OSError, http.client.HTTPException):
                pass
            finally:
                conn.close()
        time.sleep(.2)
    raise RuntimeError(f"Новый процесс {process.pid} не подтвердил готовность /ui. PID слушателей: {sorted(listener())}")


class RecoveryError(RuntimeError):
    """The candidate may still be in use; retain its files for recovery."""


def stop_session(process):
    try:
        reap_session(process)
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        raise RecoveryError(f"Не удалось подтвердить остановку сеанса {process.pid}") from error


def reap_session(process):
    # Foundation can put its Process child in a separate process group.
    # The session, created exclusively for this launch, also covers that case.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            process.poll()
            members = []
            for entry in output("/bin/ps", "-axo", "pid=").split():
                pid = int(entry)
                try:
                    if os.getsid(pid) == process.pid:
                        members.append(pid)
                        os.kill(pid, sig)
                except ProcessLookupError:
                    pass
            if not members:
                return
            time.sleep(.1)
    raise RuntimeError("Проверьте процесс установки: отдельный сеанс не завершился.")


def start(args, project, env=None):
    return subprocess.Popen(args, env={**(env if env is not None else os.environ), "VCE_PROJECT_DIR": str(project)},
                            start_new_session=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def probe_direct_project(project, scratch, timing):
    """Test staged patch bytes before writing to an existing manually prepared project."""
    view = scratch / "project"
    view.mkdir()
    for name in (ENGINE, UI, "videocontext_settings.json"):
        source = scratch / name
        if not source.exists():
            source = project / name
        if source.exists():
            shutil.copy2(source, view / name)
    for name in (".venv", "vce_core"):
        (view / name).symlink_to(project / name)
    env = os.environ.copy()
    if (scratch / timing.name).exists():
        package = view / "whisper"
        package.mkdir()
        for source in timing.parent.iterdir():
            if source.name != "__pycache__":
                replacement = scratch / timing.name if source == timing else source
                (package / source.name).symlink_to(replacement)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(view), env.get("PYTHONPATH"))))
    return view, env


def probe_launcher(signed, view, env, check):
    probe = start(["/bin/bash", signed / "Contents/Resources/start_server.command"], view, env)
    try:
        verify(probe, view, False, check)
    finally:
        stop_session(probe)
    check()


def replace_file(source, dest):
    fd, name = tempfile.mkstemp(dir=dest.parent)
    os.close(fd)
    try:
        shutil.copy2(source, name)
        os.replace(name, dest)
    finally:
        Path(name).unlink(missing_ok=True)


def privileged(*args):
    subprocess.run(["sudo", *args], check=True)


def restore_bundle(previous):
    if os.path.lexists(APP):
        raise RuntimeError(f"Путь приложения занят. Предыдущая копия сохранена: {previous}")
    privileged("/bin/mv", previous, APP)


@contextlib.contextmanager
def pending_changes(project, backup, scratch):
    marker = project / RECOVERY
    recovery = POINTER.parent / RECOVERY
    previous_pointer = scratch / "previous-project_path"
    if POINTER.is_file():
        shutil.copy2(POINTER, previous_pointer)
    with marker.open("x") as file:
        print(backup, file=file)
    try:
        fd = os.open(recovery, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w") as file:
                json.dump({"project": str(project), "application": str(APP), "application_stage": str(backup),
                           "scratch": str(scratch), "project_path": str(POINTER),
                           "previous_project_path": str(previous_pointer) if previous_pointer.is_file() else None}, file)
                file.flush()
                os.fsync(file.fileno())
        except BaseException:
            recovery.unlink()
            raise
    except BaseException:
        marker.unlink()
        raise

    def clear():
        marker.unlink()
        recovery.unlink()

    undo = contextlib.ExitStack()
    try:
        yield undo
    except RecoveryError:
        # A live candidate may still use the installed bundle, project or probe.
        # Keep their paths stable along with all inputs needed to restore them.
        undo.pop_all()
        raise
    except BaseException:
        try:
            undo.close()
            clear()
        except (OSError, subprocess.SubprocessError, RuntimeError) as error:
            raise RecoveryError(f"Откат не завершён. Отметка восстановления: {recovery}") from error
        raise
    else:
        undo.pop_all()
        try:
            clear()
        except OSError as error:
            print(f"Установлено. Сохранена отметка восстановления: {error}", file=sys.stderr)


def activate(project, signed, mode):
    project = project.resolve(strict=True)
    if POINTER.parent.is_symlink():
        raise ValueError(f"Ожидалась папка настроек: {POINTER.parent}")
    POINTER.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.ExitStack() as rollback:
        lock = os.open(POINTER.parent, os.O_RDONLY)
        rollback.callback(os.close, lock)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        recovery = POINTER.parent / RECOVERY
        if os.path.lexists(recovery):
            raise RecoveryError(f"Сначала завершите восстановление: {recovery}")
        scratch = Path(tempfile.mkdtemp(prefix=".vce-install-state.", dir=POINTER.parent))
        try:
            activate_locked(project, signed, mode, scratch)
        finally:
            if os.path.lexists(recovery):
                print(f"Отметка восстановления: {recovery}", file=sys.stderr)
            else:
                try:
                    shutil.rmtree(scratch)
                except OSError as error:
                    print(f"Не удалось убрать служебную папку: {error}", file=sys.stderr)


def activate_locked(project, signed, mode, scratch):
    cancelled = []
    def interrupt(signum, frame):
        cancelled.append(signum)
    def check():
        if cancelled:
            raise InterruptedError("Установка прервана.")
    with contextlib.ExitStack() as scope:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            previous = signal.signal(sig, interrupt)
            scope.callback(signal.signal, sig, previous)
        if APP.is_symlink():
            raise ValueError(f"Неизвестное приложение: {APP}")
        if APP.exists():
            info = plistlib.loads((APP / "Contents/Info.plist").read_bytes())
            if info.get("CFBundleIdentifier") != "local.videocontext.engine.launcher":
                raise ValueError(f"Неизвестное приложение: {APP}")
            if (APP / "Contents/Resources/runtime").is_dir():
                raise ValueError("Установлен автономный VCE. Обновите его автономным пакетом.")
        subprocess.run([project / ".venv/bin/python", project / "patches/patch_vce_stop_and_mps.py",
                        "--stage", scratch], check=True)
        check()
        require_stopped()
        # Verify that this Terminal can enumerate its process session before launching anything.
        output("/bin/ps", "-axo", "pid=")
        # Copy and verify on the destination volume before moving the installed bundle.
        stage = Path(output("sudo", "/usr/bin/mktemp", "-d", str(APP.parent / ".vce-install.XXXXXX")))
        incoming = stage / APP.name
        previous = stage / "previous.app"
        keep_backup = False
        def put_back_bundle():
            nonlocal keep_backup
            restore_bundle(previous)
            keep_backup = False

        try:
            privileged("/usr/bin/ditto", signed, incoming)
            privileged("/usr/bin/codesign", "--verify", "--strict", "--deep", incoming)
            check()
            with pending_changes(project, stage, scratch) as undo:
                # The shell owns its build directory and may remove it on exit.
                # Run probes from a stable copy owned by this transaction.
                probe_bundle = scratch / signed.name
                shutil.copytree(signed, probe_bundle, symlinks=True)
                timing = Path((scratch / "timing-path").read_text())
                if (scratch / timing.name).exists() and not timing.is_relative_to((project / ".venv").resolve()):
                    raise ValueError(f"Whisper для исправления находится вне venv проекта: {timing}")
                if mode == "direct":
                    view, env = probe_direct_project(project, scratch, timing)
                    probe_launcher(probe_bundle, view, env, check)
                    require_stopped()
                for dest in (project / ENGINE, project / UI, timing):
                    staged = scratch / dest.name
                    if staged.exists():
                        backup = scratch / (dest.name + ".previous")
                        shutil.copy2(dest, backup)
                        shutil.copymode(dest, staged)
                        replace_file(staged, dest)
                        undo.callback(replace_file, backup, dest)
                if mode != "direct":
                    probe_launcher(probe_bundle, project, os.environ, check)
                    require_stopped()
                if APP.exists():
                    if POINTER.is_file():
                        privileged("/bin/cp", "-p", POINTER, stage / "project_path")
                    privileged("/bin/mv", APP, previous)
                    keep_backup = True
                    undo.callback(put_back_bundle)
                privileged("/bin/mv", incoming, APP)
                undo.callback(privileged, "/bin/mv", APP, incoming)
                child = start([APP / "Contents/MacOS/VideoContextStatusBar", "--verify-install"], project)
                stopped = False
                try:
                    verify(child, project, True, check)
                    if mode == "clean":
                        stop_session(child)
                        stopped = True
                    next_pointer = scratch / "project_path"
                    next_pointer.write_text(str(project) + "\n")
                    next_pointer.chmod(0o600)
                    check()
                    replace_file(next_pointer, POINTER)
                except RecoveryError:
                    raise
                except BaseException:
                    if not stopped:
                        stop_session(child)
                    raise
        except RecoveryError:
            keep_backup = True
            raise
        finally:
            # Never discard a previous bundle if a rollback move itself failed.
            if not keep_backup:
                try:
                    privileged("/bin/rm", "-rf", stage)
                except subprocess.CalledProcessError:
                    print(f"Не удалось убрать служебную папку: {stage}", file=sys.stderr)
            else:
                print(f"Каталог восстановления: {stage}", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "overlay":
        carry_overlay(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        activate(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
