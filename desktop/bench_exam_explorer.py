import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import stat
import sys
from urllib.parse import unquote, urlsplit

from . import bench_exam


TASKS = ("W03", "W04")
VERSIONS = ("baseline", "current")
CLASSES = ("CabinetWClass", "ExploreWClass")
ENGINE = "dexter"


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
    parts = urlsplit(url)
    path = unquote(parts.path, errors="strict")
    if (parts.scheme != "file" or parts.netloc or parts.query or parts.fragment
            or not path[:4].casefold() == "/e:/"):
        raise CheckDenied("invalid_shell_location")
    names = path[4:].removesuffix("/").split("/")
    if any(not name or name.endswith((".", " "))
           or any(ord(char) < 32 or char in '\\:<>"|?*' for char in name) for name in names):
        raise CheckDenied("invalid_shell_location")
    return PureWindowsPath("E:/", *names)


def require_pin(state, pin):
    if state.escape:
        raise CheckDenied("escape")
    if state.held:
        raise CheckDenied("input_held")
    if not state.explorer or state.pid != pin.pid or state.foreground != pin.hwnd:
        raise CheckDenied("window_identity_changed")


def check_window(pin, folder, *, identity, location, allow_subfolders=False):
    before = identity(pin.hwnd)
    require_pin(before, pin)
    observed = explorer_path(location(pin.hwnd))
    expected = PureWindowsPath(folder)
    if observed != expected and not (allow_subfolders and observed.is_relative_to(expected)):
        raise CheckDenied("window_outside_fixture")
    seen = checked_path(Path(observed), bench_exam.ROOT)
    levels = len(observed.relative_to(expected).parts)
    seen_root = seen.parents[levels-1] if levels else seen
    if not seen_root.samefile(folder):
        raise CheckDenied("window_outside_fixture")
    if explorer_path(location(pin.hwnd)) != observed:
        raise CheckDenied("window_location_changed")
    after = identity(pin.hwnd)
    require_pin(after, pin)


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
    pid = dword()
    title = ctypes.create_unicode_buffer(64)
    explorer = False
    if window_pid(hwnd, ctypes.byref(pid)) and class_name(hwnd, title, len(title)) and title.value in CLASSES:
        process = open_process(0x1000, False, pid.value)
        if process:
            try:
                image = ctypes.create_unicode_buffer(32768)
                size = dword(len(image))
                base = ctypes.create_unicode_buffer(32768)
                if image_name(process, 0, image, ctypes.byref(size)) and 0 < windows_dir(base, len(base)) < len(base):
                    explorer = PureWindowsPath(image.value) == PureWindowsPath(base.value, "explorer.exe")
            finally:
                close_handle(process)
    return WindowState(
        pid.value, foreground(), explorer, bool(key_state(0x1B) & 0x8000),
        any(key_state(key) & 0x8000 for key in (0x01, 0x02, 0x04, 0x05, 0x06, 0x10, 0x11, 0x12, 0x5B, 0x5C)),
    )


def shell_location(hwnd):
    from comtypes.client import CreateObject

    windows = CreateObject("Shell.Application", dynamic=True).Windows()
    matching = []
    for index in range(windows.Count):
        item = windows.Item(index)
        if item is not None and item.HWND == hwnd:
            matching.append(item)
    if len(matching) != 1 or matching[0].Busy:
        raise CheckDenied("ambiguous_shell_window")
    return matching[0].LocationURL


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
