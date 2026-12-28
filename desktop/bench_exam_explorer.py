import argparse
from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import stat
import sys
from threading import get_ident
from urllib.parse import unquote, urlsplit

from . import bench_exam


TASKS = ("W03", "W04")
VERSIONS = ("baseline", "current")
CLASSES = ("CabinetWClass", "ExploreWClass")
ENGINE = "dexter"
MONITOR_REASONS = frozenset({
    "escape", "input_held", "user_takeover", "stopped", "desktop_unavailable", "display_changed",
    "foreground_changed", "foreground_monitor_unavailable", "physical_input_monitor_unavailable",
    "monitor_thread_changed", "monitor_unavailable", "monitor_not_started", "execution_exception",
    "window_identity_changed", "window_busy", "window_unavailable", "ambiguous_shell_window",
    "window_outside_fixture", "window_location_changed", "invalid_shell_location", "fixture_changed",
    "path_outside_exam", "reparse_point", "untrusted_directory", "untrusted_file", "initial_fixture_mismatch",
})


class CheckDenied(ValueError):
    pass


@dataclass(frozen=True)
class Attempt:
    task: str
    variant: str
    version: str
    goal: str = field(repr=False)
    limit_seconds: int

    def __post_init__(self):
        if self.task not in TASKS or self.variant not in bench_exam.VARIANTS or self.version not in VERSIONS:
            raise CheckDenied("unknown_exam_case")
        if type(self.limit_seconds) is not int or self.limit_seconds <= 0:
            raise CheckDenied("invalid_exam_limit")

    @property
    def relative_folder(self):
        return Path(self.version, self.variant, self.task)

    def metadata(self):
        return dict(task=self.task, variant=self.variant, version=self.version,
                    limit_seconds=self.limit_seconds, engine=ENGINE)


@dataclass(frozen=True)
class Pin:
    hwnd: int
    pid: int

    def __post_init__(self):
        if any(type(value) is not int or not 0 < value <= 0xFFFFFFFF for value in (self.hwnd, self.pid)):
            raise CheckDenied("invalid_window_pin")


@dataclass(frozen=True)
class WindowState:
    pid: int
    foreground: int
    explorer: bool
    escape: bool
    held: bool
    available: bool = True
    enabled: bool = True
    process_created: int | None = None
    thread_id: int | None = None


def checked_path(path, root, *, regular=False, create=False):
    path = path.absolute()
    if (root.drive.casefold() != "e:" or not path.is_relative_to(root)
            or ".." in path.relative_to(root).parts):
        raise CheckDenied("path_outside_exam")
    item = root
    for segment in ("", *path.relative_to(root).parts):
        item /= segment
        file = regular and item == path
        if create and segment:
            item.mkdir(exist_ok=True)
        info = item.lstat()
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT or item.is_symlink():
            raise CheckDenied("reparse_point")
        if file:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CheckDenied("untrusted_file")
        elif not stat.S_ISDIR(info.st_mode):
            raise CheckDenied("untrusted_directory")
    return path


def load_pair(source, series, task, variant):
    if task not in TASKS or variant not in bench_exam.VARIANTS:
        raise CheckDenied("unknown_exam_case")
    root = bench_exam.ROOT
    source, series = source.absolute(), series.absolute()
    if (not source.is_relative_to(root / "outputs") or series.parent != bench_exam.OUT
            or not series.name.startswith("series-")):
        raise CheckDenied("path_outside_exam")
    source = checked_path(source, root)
    series = checked_path(series, root)
    for name in bench_exam.SOURCE:
        checked_path(source / name, source, regular=True)
    data = bench_exam.source_material(source)
    goal = bench_exam.goals(data["Tabrin-Benchmark.xlsx"])[task]
    manifest_path = checked_path(series / "manifest.json", series, regular=True)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("sources") != bench_exam.SOURCE:
        raise CheckDenied("source_fingerprint_mismatch")
    schedule = [row for row in manifest["attempts"] if row.get("task") == task and row.get("variant") == variant]
    parity = bench_exam.TASKS.index(task) * len(bench_exam.VARIANTS) + bench_exam.VARIANTS.index(variant)
    versions = VERSIONS if parity % 2 == 0 else VERSIONS[::-1]
    if [row.get("version") for row in schedule] != list(versions):
        raise CheckDenied("invalid_pair_order")
    attempts = [Attempt(task, variant, version, **goal) for version in versions]
    for row, attempt in zip(schedule, attempts):
        if (row.get("goal") != attempt.goal or type(row.get("limit_seconds")) is not int
                or row["limit_seconds"] != attempt.limit_seconds or row.get("status") != "not_run"
                or row.get("folder") != attempt.relative_folder.as_posix()):
            raise CheckDenied("invalid_attempt_manifest")
        copy = checked_path(series / attempt.version / "Tabrin-Benchmark.xlsx", series, regular=True)
        if sha256(copy.read_bytes()).hexdigest() != bench_exam.SOURCE["Tabrin-Benchmark.xlsx"]:
            raise CheckDenied("workbook_copy_mismatch")
    return series, attempts, data["Tabrin-inputs.zip"]


def fixture_snapshot(folder):
    dirs, files = bench_exam.inventory(folder)
    hashes = {
        name: sha256(checked_path(path, folder, regular=True).read_bytes()).hexdigest()
        for name, path in files.items()
    }
    return dirs, hashes


def check_initial(series, attempt, archive):
    folder = checked_path(series / attempt.relative_folder, series)
    expected = bench_exam.inputs(archive, attempt.task, attempt.variant)
    parents = {parent.as_posix() for name in expected for parent in Path(name).parents if parent != Path(".")}
    dirs, files = bench_exam.inventory(folder)
    if dirs != parents or files.keys() != expected.keys():
        raise CheckDenied("initial_fixture_mismatch")
    for name, path in files.items():
        path = checked_path(path, folder, regular=True)
        if path.stat().st_size != len(expected[name]) or path.read_bytes() != expected[name]:
            raise CheckDenied("initial_fixture_mismatch")
    return folder


def explorer_path(url):
    if type(url) is not str or any(ord(char) < 32 for char in url):
        raise CheckDenied("invalid_shell_location")
    try:
        parts = urlsplit(url)
        path = unquote(parts.path, errors="strict")
    except ValueError:
        raise CheckDenied("invalid_shell_location") from None
    if (parts.scheme != "file" or parts.netloc or parts.query or parts.fragment
            or not path[:4].casefold() == "/e:/"):
        raise CheckDenied("invalid_shell_location")
    names = path[4:].removesuffix("/").split("/")
    if any(not name or name.endswith((".", " "))
           or any(ord(char) < 32 or char in '\\:<>"|?*' for char in name) for name in names):
        raise CheckDenied("invalid_shell_location")
    return PureWindowsPath("E:/", *names)


def require_pin(state, pin, *, allow_held=False):
    if state.escape:
        raise CheckDenied("escape")
    if not state.available or not state.foreground:
        raise CheckDenied("desktop_unavailable")
    if state.held and not allow_held:
        raise CheckDenied("input_held")
    if not state.explorer or state.pid != pin.pid:
        raise CheckDenied("window_identity_changed")
    if state.foreground != pin.hwnd:
        raise CheckDenied("foreground_changed")
    if not state.enabled:
        raise CheckDenied("window_busy")


def check_window(pin, folder, *, identity, location, allow_subfolders=False, allow_held=False):
    expected = PureWindowsPath(folder)

    def observe():
        observed = explorer_path(location(pin.hwnd))
        if observed != expected and not (allow_subfolders and observed.is_relative_to(expected)):
            raise CheckDenied("window_outside_fixture")
        seen = checked_path(Path(observed), bench_exam.ROOT)
        levels = len(observed.relative_to(expected).parts)
        seen_root = seen.parents[levels-1] if levels else seen
        if not seen_root.samefile(folder):
            raise CheckDenied("window_outside_fixture")
        info = seen.stat()
        return observed, info.st_dev, info.st_ino

    before = identity(pin.hwnd)
    require_pin(before, pin, allow_held=allow_held)
    if observe() != observe():
        raise CheckDenied("window_location_changed")
    after = identity(pin.hwnd)
    require_pin(after, pin, allow_held=allow_held)
    if (after.process_created, after.thread_id) != (before.process_created, before.thread_id):
        raise CheckDenied("window_identity_changed")


def native_identity(hwnd):
    user = ctypes.WinDLL("user32")
    kernel = ctypes.WinDLL("kernel32")

    def function(library, name, result, *arguments):
        method = getattr(library, name)
        method.restype = result
        method.argtypes = arguments
        return method

    handle, dword, boolean, string = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPWSTR
    window_pid = function(user, "GetWindowThreadProcessId", dword, handle, ctypes.POINTER(dword))
    foreground = function(user, "GetForegroundWindow", handle)
    class_name = function(user, "GetClassNameW", ctypes.c_int, handle, string, ctypes.c_int)
    key_state = function(user, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
    open_process = function(kernel, "OpenProcess", handle, dword, boolean, dword)
    close_handle = function(kernel, "CloseHandle", boolean, handle)
    image_name = function(kernel, "QueryFullProcessImageNameW", boolean, handle, dword, string, ctypes.POINTER(dword))
    windows_dir = function(kernel, "GetWindowsDirectoryW", ctypes.c_uint, string, ctypes.c_uint)
    filetime_ptr = ctypes.POINTER(wintypes.FILETIME)
    process_times = function(kernel, "GetProcessTimes", boolean, handle, *([filetime_ptr] * 4))
    cursor = function(user, "GetCursorPos", boolean, ctypes.POINTER(wintypes.POINT))
    visible = function(user, "IsWindowVisible", boolean, handle)
    enabled = function(user, "IsWindowEnabled", boolean, handle)
    hung = function(user, "IsHungAppWindow", boolean, handle)
    pid = dword()
    title = ctypes.create_unicode_buffer(64)
    explorer = False
    born = None
    thread = window_pid(hwnd, ctypes.byref(pid))
    if thread and visible(hwnd) and class_name(hwnd, title, len(title)) and title.value in CLASSES:
        process = open_process(0x1000, False, pid.value)
        if process:
            try:
                image = ctypes.create_unicode_buffer(32768)
                size = dword(len(image))
                base = ctypes.create_unicode_buffer(32768)
                if image_name(process, 0, image, ctypes.byref(size)) and 0 < windows_dir(base, len(base)) < len(base):
                    explorer = PureWindowsPath(image.value) == PureWindowsPath(base.value, "explorer.exe")
                if explorer:
                    times = [wintypes.FILETIME() for _ in range(4)]
                    if process_times(process, *(ctypes.byref(value) for value in times)):
                        born = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
            finally:
                close_handle(process)
    return WindowState(
        pid.value, foreground(), explorer, bool(key_state(0x1B) & 0x8000),
        any(key_state(key) & 0x8000 for key in (0x01, 0x02, 0x04, 0x05, 0x06, 0x10, 0x11, 0x12, 0x5B, 0x5C)),
        available=bool(cursor(ctypes.byref(wintypes.POINT()))), enabled=bool(enabled(hwnd)) and not hung(hwnd),
        process_created=born, thread_id=thread or None,
    )


def shell_location(hwnd):
    from comtypes.client import CreateObject

    windows = CreateObject("Shell.Application", dynamic=True).Windows()
    matching = []
    for index in range(windows.Count):
        item = windows.Item(index)
        if item is not None and item.HWND == hwnd:
            matching.append(item)
    if not matching:
        raise CheckDenied("window_unavailable")
    if len(matching) != 1:
        raise CheckDenied("ambiguous_shell_window")
    if matching[0].Busy:
        raise CheckDenied("window_busy")
    return matching[0].LocationURL


def physical_input_reason(flags, *, keyboard, escape=False):
    if flags & (0x12 if keyboard else 0x03):
        return None
    return "escape" if escape else "user_takeover"


@contextmanager
def watch_physical_input():
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    hook_proc = ctypes.WINFUNCTYPE(wintypes.LPARAM, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    user.SetWindowsHookExW.argtypes = (ctypes.c_int, hook_proc, wintypes.HMODULE, wintypes.DWORD)
    user.SetWindowsHookExW.restype = wintypes.HANDLE
    user.CallNextHookEx.argtypes = (wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    user.CallNextHookEx.restype = wintypes.LPARAM
    user.UnhookWindowsHookEx.argtypes = (wintypes.HANDLE,)
    kernel.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
    kernel.GetModuleHandleW.restype = wintypes.HMODULE

    class KeyEvent(ctypes.Structure):
        _fields_ = [("vk", wintypes.DWORD), ("scan", wintypes.DWORD), ("flags", wintypes.DWORD)]

    class MouseEvent(ctypes.Structure):
        _fields_ = [("point", wintypes.POINT), ("data", wintypes.DWORD), ("flags", wintypes.DWORD)]

    reason = None

    def callback(event_type, keyboard):
        @hook_proc
        def observe(code, message, data):
            nonlocal reason
            if code == 0 and reason is None:
                if not data:
                    reason = "physical_input_monitor_unavailable"
                else:
                    event = ctypes.cast(data, ctypes.POINTER(event_type)).contents
                    reason = physical_input_reason(event.flags, keyboard=keyboard,
                                                   escape=keyboard and event.vk == 0x1B)
            return user.CallNextHookEx(None, code, message, data)

        return observe

    keyboard = callback(KeyEvent, True)
    mouse = callback(MouseEvent, False)
    module = kernel.GetModuleHandleW(None)
    hooks = []
    try:
        for kind, proc in ((13, keyboard), (14, mouse)):
            handle = user.SetWindowsHookExW(kind, proc, module, 0)
            if not handle:
                raise CheckDenied("physical_input_monitor_unavailable")
            hooks.append(handle)
        yield lambda: reason
    finally:
        for handle in reversed(hooks):
            user.UnhookWindowsHookEx(handle)


class ExplorerMonitor:
    def __init__(self, pin, folder, *, initial, identity, location, foregrounds, physical_input, cancelled):
        self._pin = pin
        self._folder = folder
        self._initial = initial
        self._identity = identity
        self._location = location
        self._foregrounds = foregrounds
        self._physical_input = physical_input
        self._cancelled = cancelled
        self._owner = get_ident()
        self._phase = "preparation"
        self._details = None
        self._window_key = None
        self._folder_key = None

    @property
    def details(self):
        return None if self._details is None else dict(self._details)

    def _deny(self, reason):
        if self._details is None:
            code = reason if reason in MONITOR_REASONS else "monitor_unavailable"
            self._details = dict(reason=code, phase=self._phase)
        return False

    def _poll_events(self):
        if get_ident() != self._owner:
            raise CheckDenied("monitor_thread_changed")
        if self._cancelled():
            raise CheckDenied("stopped")
        pending = tuple(self._foregrounds())
        physical = self._physical_input()
        if self._cancelled():
            raise CheckDenied("stopped")
        if physical:
            raise CheckDenied(physical)
        if any(hwnd != self._pin.hwnd for hwnd in pending):
            raise CheckDenied("foreground_changed")

    def _identity_for_check(self, hwnd):
        state = self._identity(hwnd)
        require_pin(state, self._pin, allow_held=self._phase == "running")
        key = state.process_created, state.thread_id
        if not all(type(value) is int and value > 0 for value in key):
            raise CheckDenied("window_unavailable")
        if self._window_key is None:
            self._window_key = key
        elif key != self._window_key:
            raise CheckDenied("window_identity_changed")
        return state

    def _check_folder_identity(self):
        try:
            path = checked_path(self._folder, bench_exam.ROOT)
            info = path.stat()
        except OSError:
            raise CheckDenied("fixture_changed") from None
        key = info.st_dev, info.st_ino
        if not info.st_ino or (self._folder_key is not None and key != self._folder_key):
            raise CheckDenied("fixture_changed")
        self._folder_key = key

    def _check(self):
        if self._details is not None:
            return False
        try:
            self._poll_events()
            self._check_folder_identity()
            check_window(self._pin, self._folder, identity=self._identity_for_check, location=self._location,
                         allow_subfolders=self._phase in ("running", "finish"), allow_held=self._phase == "running")
            self._check_folder_identity()
            self._poll_events()
        except KeyboardInterrupt:
            return self._deny("stopped")
        except Exception as error:
            return self._deny(str(error))
        return True

    def _admit(self):
        if not self._check():
            return False
        try:
            self._initial()
        except CheckDenied as error:
            return self._deny(str(error))
        except KeyboardInterrupt:
            return self._deny("stopped")
        except Exception:
            return self._deny("initial_fixture_mismatch")
        return self._check()

    def before_start(self):
        if self._phase != "preparation":
            return False
        self._phase = "start"
        if not self._admit():
            return False
        self._phase = "running"
        return True

    async def interrupted(self):
        if self._details is not None:
            return True
        if self._phase != "running":
            self._deny("monitor_not_started")
            return True
        return not self._check()

    def finish(self, reply=None):
        if self._details is not None:
            return False
        if self._phase == "finished":
            return True
        if self._phase != "running":
            return self._deny("monitor_not_started")
        self._phase = "finish"
        if not self._check():
            return False
        if reply is not None:
            from .bench_forms import report_interruption

            reason = report_interruption(reply)
            if reason:
                return self._deny(reason)
        self._phase = "finished"
        return True


@contextmanager
def watch_attempt(series, attempt, archive, pin, *, identity=native_identity, location=shell_location,
                  foreground_watch=None, input_watch=watch_physical_input, cancelled=lambda: False):
    series = series.absolute()
    if series.parent != bench_exam.OUT or not series.name.startswith("series-"):
        raise CheckDenied("path_outside_exam")
    series = checked_path(series, bench_exam.ROOT)
    if foreground_watch is None:
        from .bench_forms import watch_foreground

        foreground_watch = watch_foreground
    with ExitStack() as stack:
        try:
            foregrounds = stack.enter_context(foreground_watch())
            physical_input = stack.enter_context(input_watch())
        except Exception as error:
            reason = str(error) if str(error) in MONITOR_REASONS else "monitor_unavailable"
            raise CheckDenied(reason) from None
        monitor = ExplorerMonitor(pin, series / attempt.relative_folder,
                                  initial=lambda: check_initial(series, attempt, archive),
                                  identity=identity, location=location, foregrounds=foregrounds,
                                  physical_input=physical_input, cancelled=cancelled)
        monitor._admit()
        try:
            yield monitor
        except KeyboardInterrupt:
            monitor._deny("stopped")
            raise
        except BaseException:
            monitor._deny("execution_exception")
            raise
        finally:
            if monitor._phase == "running":
                monitor.finish()
            elif monitor._phase == "preparation":
                monitor._deny("monitor_not_started")


def verify_artifacts(series, attempt, archive):
    folder = checked_path(series / attempt.relative_folder, series)
    before = fixture_snapshot(folder)
    checked = bench_exam.verify_files(folder, attempt.task, attempt.variant, archive)
    after = fixture_snapshot(checked_path(folder, series))
    stable = before == after
    preserved = all(after[1].get(name) == sha256(body).hexdigest()
                    for name, body in bench_exam.inputs(archive, attempt.task, attempt.variant).items())
    return dict(stable=stable, preserved=preserved and checked["preserved"],
                artifact_ok=stable and preserved and checked["preserved"] and checked["artifact_ok"])


def score_result(attempt, artifact, reply, seconds, *, interrupted):
    from .bench_skydrive import stopped

    if type(seconds) not in (int, float) or not 0 <= seconds < float("inf"):
        raise CheckDenied("invalid_elapsed_time")
    was_stopped = interrupted or stopped(reply)
    over_limit = seconds > attempt.limit_seconds
    stable = artifact.get("stable") is True
    observed = stable and artifact.get("artifact_ok") is True and artifact.get("preserved") is True
    review = reply.get("review")
    pending = bool(review or isinstance(review, dict) or reply.get("clarify") or reply.get("reply_to"))
    claimed = reply.get("ok") is True and not (pending or was_stopped or reply.get("error") or reply.get("error_code"))
    tokens = reply.get("tokens")
    calls = reply.get("calls")
    return dict(passed=observed and not (was_stopped or over_limit or pending), claimed=claimed,
                false_success=claimed and stable and not observed, artifact_ok=observed,
                stopped=was_stopped, over_limit=over_limit, pending=pending, seconds=round(seconds, 3),
                tokens=tokens if type(tokens) is int and tokens >= 0 else None,
                calls=len(calls) if isinstance(calls, list) else None)


def archive_audit(series, attempt, artifact):
    series = checked_path(series, bench_exam.ROOT)
    folder = checked_path(series / "proof" / attempt.task / attempt.variant / attempt.version,
                          series, create=True)
    result = dict(kind="offline_artifact_audit", **attempt.metadata(),
                  **{key: artifact.get(key) is True for key in ("stable", "preserved", "artifact_ok")})
    data = (json.dumps(result, indent=2) + "\n").encode()
    with (folder / "explorer-audit.json").open("xb") as file:
        file.write(data)
    return sha256(data).hexdigest()


def main(argv=None):
    parser = argparse.ArgumentParser(description="W03/W04 Explorer exam checks. No execution or navigation.")
    subcommands = parser.add_subparsers(dest="command", required=True)
    for command in ("preflight", "admit", "verify"):
        sub = subcommands.add_parser(command)
        sub.add_argument("source", type=Path)
        sub.add_argument("series", type=Path)
        sub.add_argument("--task", choices=TASKS, required=True)
        sub.add_argument("--variant", choices=bench_exam.VARIANTS, required=True)
        if command != "preflight":
            sub.add_argument("--version", choices=VERSIONS, required=True)
        if command == "admit":
            sub.add_argument("--hwnd", type=lambda value: int(value, 0), required=True)
            sub.add_argument("--pid", type=int, required=True)
        if command == "verify":
            sub.add_argument("--archive", action="store_true")
    args = parser.parse_args(argv)
    try:
        series, pair, archive = load_pair(args.source, args.series, args.task, args.variant)
        if args.command == "preflight":
            for attempt in pair:
                check_initial(series, attempt, archive)
            result = dict(pair=[attempt.metadata() for attempt in pair], initial_ok=True, live_run_supported=False)
        else:
            attempt = next(attempt for attempt in pair if attempt.version == args.version)
            if args.command == "admit":
                folder = check_initial(series, attempt, archive)
                if sys.platform != "win32":
                    raise CheckDenied("windows_unavailable")
                check_window(Pin(args.hwnd, args.pid), folder, identity=native_identity, location=shell_location)
                result = dict(**attempt.metadata(), window_checked=True, live_run_supported=False)
            else:
                result = dict(**attempt.metadata(), kind="offline_artifact_audit",
                              **verify_artifacts(series, attempt, archive))
                if args.archive:
                    result["audit_sha256"] = archive_audit(series, attempt, result)
    except KeyboardInterrupt:
        print(json.dumps(dict(error="operator_stop")))
        return 130
    except CheckDenied as error:
        print(json.dumps(dict(error=str(error), stage=args.command)))
        return 2
    except Exception:
        print(json.dumps(dict(error="exam_check_failed", stage=args.command)))
        return 2
    print(json.dumps(result, ensure_ascii=True))
    return int(args.command == "verify" and not result["artifact_ok"])


if __name__ == "__main__":
    raise SystemExit(main())
