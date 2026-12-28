import argparse
import asyncio
import ctypes as c
import json
import os
import platform
import re
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from ctypes import wintypes as w
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from time import monotonic, sleep
from urllib.parse import urlencode
from uuid import uuid4

import httpx

from .bench_skydrive import MAX_SEED, RUN_URL, number, positive_int, seed_int, stopped, timing_summary, write_json


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / ".tmp/skydrive-coordination/benchmark-round2"
FIXTURE = Path(__file__).with_suffix(".html")
MODEL = "gpt-6-luna"
TITLE = "Skydrive Form Bench "
BROWSER_TITLES = ("Chromium", "Google Chrome", "Google Chrome for Testing", "Google Chrome для тестирования")
WINDOW_SIZE = (1100, 800)
WINDOW_POSITION = (12, 12)
TOKEN = re.compile(r"[a-zA-Z0-9_-]{43}")
FORM_GOAL = ("Начни проверку заявки кнопкой «Начать». Дождись появления кнопки «Далее», "
             "нажми её и дождись надписи «Заявка готова».")
CHOICE_GOAL = "Впиши «Пример» в поле «Образец». Если образцов два, сначала уточни, какой выбрать, и дождись ответа."
ANSWER = "Второй образец"
CASES = {
    "delayed": ("direct-batch", "direct-stream"),
    "unchanged": ("direct-batch", "direct-stream"),
    "choice": ("uia-batch", "uia-single"),
    "cancel": ("uia-batch", "uia-single"),
}
MODES = {
    "direct-batch": dict(engine="direct", mode="batch", planning="batch", pointer="gesture"),
    "direct-stream": dict(engine="direct", mode="batch", planning="stream", pointer="gesture"),
    "uia-batch": dict(engine="uia", mode="batch", planning="batch", pointer="locate"),
    "uia-single": dict(engine="uia", mode="single", planning="batch", pointer="locate"),
}
EVENT_KINDS = ("pointerdown", "click", "keydown", "input", "wheel", "effect")
EVENT_TARGETS = ("start", "next", "ready", "first", "second", "other")
VISUAL_FLAGS = ("start_visible", "next_visible", "ready_visible", "spinning", "first_visible", "second_visible",
                "first_empty", "second_empty", "second_matches", "overflow")
REPORT_METRICS = ("attempt", "total_ms", "task_ms", "user_wait_ms", "first_action_ms", "first_step_ms",
                  "first_token_ms", "llm_ms", "tokens", "task_tokens", "task_calls", "dexter_calls")
STEP_METRICS = ("ms", "effect_ms", "prediction_ms", "capture_ms", "send_input_ms", "input_checks_ms",
                "presses", "right_presses", "scroll_ticks")
BROWSER_DISPATCH_MS = 25
CLOCK_ROUNDING_MS = .2
STEP_ACTIONS = ("focus", "fill", "click", "gesture", "select", "attach")
STEP_SOURCES = ("dexter_gesture", "uia", "uia_select", "dexter", "uia_fallback", "uia_date", "uia_file")
REPORT_EFFECTS = ("appeared", "unknown", "gone", "history", "filled", "selected")
EFFECT_TIMEOUT_MESSAGE = "Ожидаемый элемент не появился. Повторный клик не выполнялся"
FORM_JOURNALS = {
    "delayed": (("pointerdown", "start"), ("click", "start"), ("effect", "next"),
                ("pointerdown", "next"), ("click", "next"), ("effect", "ready")),
    "unchanged": (("pointerdown", "start"), ("click", "start")),
    "choice": (("input", "second"),),
    "cancel": (),
}
POLL_SECONDS = .05


@dataclass(frozen=True)
class Case:
    name: str
    variant: str
    seed: int

    def request(self, hwnd):
        goal = FORM_GOAL if self.name in ("delayed", "unchanged") else CHOICE_GOAL
        return dict(goal=goal, provider="dream", model=MODEL, scene="window", surface="windows",
                    confirmation="panel", hwnd=hwnd, **MODES[self.variant])

    def skip_reason(self):
        return None if self.variant in CASES[self.name] else "unsupported_scenario_variant"


class BenchFault(RuntimeError):
    pass


class BenchInterrupted(BenchFault):
    def __init__(self, reason, display=None):
        super().__init__(reason)
        self.display = display


def build_cases(args):
    for index in range(args.repeat):
        order = 1 if index % 2 == 0 else -1
        seed = (args.seed + index) % (MAX_SEED+1)
        for name in dict.fromkeys(args.cases):
            variants = tuple(dict.fromkeys(args.variants or CASES[name]))
            for variant in variants[::order]:
                yield Case(name, variant, seed)


def chrome_windows():
    import ctypes as c
    from ctypes import wintypes as w

    user = c.WinDLL("user32", use_last_error=True)
    callback_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    user.EnumWindows.argtypes = (callback_type, w.LPARAM)
    user.GetClassNameW.argtypes = (w.HWND, w.LPWSTR, c.c_int)
    user.GetWindowTextW.argtypes = (w.HWND, w.LPWSTR, c.c_int)
    user.GetWindowThreadProcessId.argtypes = (w.HWND, c.POINTER(w.DWORD))
    user.IsWindowVisible.argtypes = (w.HWND,)
    user.IsIconic.argtypes = (w.HWND,)
    result = []

    @callback_type
    def collect(hwnd, _):
        if not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd):
            return True
        kind = c.create_unicode_buffer(64)
        if user.GetClassNameW(hwnd, kind, len(kind)) and kind.value == "Chrome_WidgetWin_1":
            title = c.create_unicode_buffer(256)
            pid = w.DWORD()
            user.GetWindowThreadProcessId(hwnd, c.byref(pid))
            if pid.value and user.GetWindowTextW(hwnd, title, len(title)):
                result.append(dict(hwnd=hwnd, pid=pid.value, title=title.value))
        return True

    if not user.EnumWindows(collect, 0):
        raise BenchFault("window_inventory_unavailable")
    return result


def own_window(windows, previous, title):
    titles = {title}
    titles.update(title + separator + browser for separator in (" - ", " – ") for browser in BROWSER_TITLES)
    matches = [(window["hwnd"], window["pid"]) for window in windows
               if window["hwnd"] not in previous and window["pid"] and window["title"] in titles]
    if len(matches) > 1:
        raise BenchFault("ambiguous_window")
    return matches[0] if matches else None


def checked_snapshot(raw, case, nonce):
    if (not isinstance(raw, dict) or raw.get("scenario") != case.name or raw.get("nonce") != nonce
            or type(raw.get("seed")) is not int or raw["seed"] != case.seed
            or raw.get("stage") not in ("initial", "waiting", "next", "finishing", "ready")
            or any(type(raw.get(name)) is not bool for name in VISUAL_FLAGS)
            or any(not number(raw.get(name)) for name in ("now_ms", "start_delay_ms", "final_delay_ms"))):
        raise BenchFault("invalid_fixture_state")
    events = raw.get("events")
    if not isinstance(events, list) or len(events) > 128:
        raise BenchFault("invalid_fixture_journal")
    journal = []
    last_ms = 0
    for event in events:
        if (not isinstance(event, dict) or event.get("kind") not in EVENT_KINDS or event.get("target") not in EVENT_TARGETS
                or not number(event.get("ms")) or not last_ms <= event["ms"] <= raw["now_ms"]):
            raise BenchFault("invalid_fixture_event")
        last_ms = event["ms"]
        journal.append(dict(kind=event["kind"], target=event["target"], ms=last_ms))
    safe = {name: raw[name] for name in ("stage", "now_ms", "start_delay_ms", "final_delay_ms", *VISUAL_FLAGS)}
    return dict(safe, events=journal)


def desktop_display():
    import ctypes as c
    from ctypes import wintypes as w

    class DisplayDevice(c.Structure):
        _fields_ = [
            ("size", w.DWORD), ("name", w.WCHAR * 32), ("description", w.WCHAR * 128), ("flags", w.DWORD),
            ("device_id", w.WCHAR * 128), ("device_key", w.WCHAR * 128),
        ]

    user = c.WinDLL("user32", use_last_error=True)
    user.GetSystemMetrics.argtypes = (c.c_int,)
    user.EnumDisplayDevicesW.argtypes = (w.LPCWSTR, w.DWORD, c.POINTER(DisplayDevice), w.DWORD)
    adapters = []
    for index in range(64):
        device = DisplayDevice(size=c.sizeof(DisplayDevice))
        if not user.EnumDisplayDevicesW(None, index, c.byref(device), 0):
            break
        if device.description:
            adapters.append(dict(name=device.description, attached_to_desktop=bool(device.flags & 1)))
    return dict(screen_geometry(user), display_adapters=adapters)


def screen_geometry(user):
    import ctypes as c

    user.GetSystemMetrics.argtypes = (c.c_int,)
    set_awareness = getattr(user, "SetThreadDpiAwarenessContext", None)
    get_dpi = getattr(user, "GetDpiForSystem", None)
    previous = None
    if set_awareness is not None:
        set_awareness.argtypes = (c.c_void_p,)
        set_awareness.restype = c.c_void_p
        previous = set_awareness(c.c_void_p(-2))
    try:
        screen = dict(width_px=user.GetSystemMetrics(0) or None, height_px=user.GetSystemMetrics(1) or None)
        dpi = (get_dpi() or None) if previous and get_dpi is not None else None
    finally:
        if previous:
            set_awareness(previous)
    return dict(primary_screen=screen, primary_dpi=dpi)


def dpi_for_window(hwnd):
    import ctypes as c
    from ctypes import wintypes as w

    get_dpi = getattr(c.WinDLL("user32", use_last_error=True), "GetDpiForWindow", None)
    if get_dpi is not None:
        get_dpi.argtypes = (w.HWND,)
        return get_dpi(hwnd) or None
    return None


class LastInput(c.Structure):
    _fields_ = [("size", w.UINT), ("tick", w.DWORD)]


def desktop_state(hwnd=None):
    user = c.WinDLL("user32", use_last_error=True)
    user.GetForegroundWindow.restype = w.HWND
    user.GetAsyncKeyState.argtypes = (c.c_int,)
    user.GetAsyncKeyState.restype = w.SHORT
    user.GetCursorPos.argtypes = (c.POINTER(w.POINT),)
    user.GetWindowThreadProcessId.argtypes = (w.HWND, c.POINTER(w.DWORD))
    user.GetLastInputInfo.argtypes = (c.POINTER(LastInput),)
    last_input = LastInput(size=c.sizeof(LastInput))
    input_tick = last_input.tick if user.GetLastInputInfo(c.byref(last_input)) else None
    foreground = user.GetForegroundWindow()
    point = w.POINT()
    pid = w.DWORD()
    if hwnd is not None:
        user.GetWindowThreadProcessId(hwnd, c.byref(pid))
    return dict(display=screen_geometry(user), escaped=bool(user.GetAsyncKeyState(0x1B) & 0x8000),
                available=bool(user.GetCursorPos(c.byref(point))), foreground=foreground,
                pid=pid.value, window_dpi=dpi_for_window(hwnd) if hwnd is not None else None,
                input_tick=input_tick, input_held=any(user.GetAsyncKeyState(key) & 0x8000
                                                     for key in (1, 2, 4, 5, 6, 16, 17, 18, 91, 92)))


@contextmanager
def watch_foreground():
    user = c.WinDLL("user32", use_last_error=True)
    callback_type = c.WINFUNCTYPE(None, w.HANDLE, w.DWORD, w.HWND, w.LONG, w.LONG, w.DWORD, w.DWORD)
    user.SetWinEventHook.argtypes = (w.DWORD, w.DWORD, w.HMODULE, callback_type, w.DWORD, w.DWORD, w.DWORD)
    user.SetWinEventHook.restype = w.HANDLE
    user.UnhookWinEvent.argtypes = (w.HANDLE,)
    user.PeekMessageW.argtypes = (c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT, w.UINT)
    user.DispatchMessageW.argtypes = (c.POINTER(w.MSG),)
    user.DispatchMessageW.restype = w.LPARAM
    events = []

    @callback_type
    def changed(_hook, _event, hwnd, *_details):
        if hwnd:
            events.append(hwnd)

    event_system_foreground = 3
    hook = user.SetWinEventHook(event_system_foreground, event_system_foreground, None, changed, 0, 0, 0)
    if not hook:
        raise BenchFault("foreground_monitor_unavailable")

    def observed():
        message = w.MSG()
        while user.PeekMessageW(c.byref(message), None, 0, 0, 1):
            if message.message == 0x12:
                user.PostQuitMessage(message.wParam)
                raise BenchInterrupted("stopped")
            user.DispatchMessageW(c.byref(message))
        pending = tuple(events)
        events.clear()
        return pending

    try:
        yield observed
    finally:
        user.UnhookWinEvent(hook)


def activate_fixture(fixture, executable, valid):
    from .sky_windows import activate

    activate((Path(executable).name.casefold(), fixture.hwnd, fixture.pid), valid, allow_focus_fallback=False)


class DisplayGuard:
    def __init__(self, display, probe=desktop_state, *, foreground_watch=None):
        self.baseline = {name: display.get(name) for name in ("primary_screen", "primary_dpi")}
        self.probe = probe
        self.foreground_watch = foreground_watch or (watch_foreground if probe is desktop_state else None)
        self.window_dpi = None
        self.window = None

    def sample(self, fixture=None):
        hwnd = fixture.hwnd if fixture is not None else None
        state = self.probe(hwnd)
        desktop = state["display"]
        display = dict(desktop, window_dpi=state["window_dpi"])
        if state["escaped"]:
            raise BenchInterrupted("escape", display)
        if not state["available"]:
            raise BenchInterrupted("desktop_unavailable", display)
        if desktop != self.baseline:
            raise BenchInterrupted("display_changed", display)
        screen = desktop.get("primary_screen") or {}
        if not all(number(value) and value > 0 for value in (screen.get("width_px"), screen.get("height_px"),
                                                             desktop.get("primary_dpi"))):
            raise BenchInterrupted("display_unavailable", display)
        if fixture is not None:
            if state["pid"] != fixture.pid:
                raise BenchInterrupted("pinned_window_changed", display)
            dpi = state["window_dpi"]
            if not number(dpi) or dpi <= 0:
                raise BenchInterrupted("display_unavailable", display)
            if self.window_dpi is None:
                self.window_dpi = dpi
            if dpi != self.window_dpi:
                raise BenchInterrupted("display_changed", display)
        return state, display

    def check(self, fixture=None):
        state, display = self.sample(fixture)
        if fixture is not None and state["foreground"] != fixture.hwnd:
            raise BenchInterrupted("foreground_changed", display)
        return display

    @contextmanager
    def preparation(self, row):
        hook = self.foreground_watch() if self.foreground_watch is not None else nullcontext(tuple)
        with hook as foregrounds:
            display_log = row.setdefault("display", {})
            try:
                start, display_log["before"] = self.sample()
            except BenchInterrupted as error:
                display_log["before"] = error.display
                raise
            done = Event()
            sampling = Lock()
            interruption = None
            pinned_foreground = None

            def inspect(fixture=None):
                state, current = self.sample(fixture)
                if start["input_tick"] is None or state["input_tick"] is None:
                    raise BenchInterrupted("input_monitor_unavailable", current)
                if start["input_held"] or state["input_held"] or state["input_tick"] != start["input_tick"]:
                    raise BenchInterrupted("user_takeover", current)
                if pinned_foreground is not None and state["foreground"] != pinned_foreground:
                    raise BenchInterrupted("foreground_changed", current)
                return state, current

            def watch():
                nonlocal interruption
                while not done.wait(POLL_SECONDS):
                    with sampling:
                        if done.is_set():
                            return
                        try:
                            inspect()
                        except BenchInterrupted as error:
                            interruption = error
                            return

            inspect()
            with ThreadPoolExecutor(max_workers=1) as worker:
                pending = worker.submit(watch)

                def prepare(fixture, chromium):
                    def check():
                        nonlocal pinned_foreground
                        fixture.check()
                        observed = foregrounds()
                        with sampling:
                            if interruption is not None:
                                raise interruption
                            state, current = inspect(fixture)
                            if pending.done():
                                pending.result()
                            focused = state["foreground"]
                            for hwnd in (*observed, focused):
                                if hwnd == fixture.hwnd:
                                    pinned_foreground = hwnd
                                elif pinned_foreground is not None or hwnd != start["foreground"]:
                                    raise BenchInterrupted("foreground_changed", current)
                            return focused

                    def valid():
                        check()
                        return True

                    if check() != fixture.hwnd:
                        row["activation_attempted"] = True
                        try:
                            activate_fixture(fixture, chromium.executable_path, valid)
                        except BenchFault:
                            raise
                        except (OSError, RuntimeError) as error:
                            check()
                            reason = report_interruption({"error": str(error)})
                            if reason and reason != "foreground_changed":
                                raise BenchInterrupted(reason) from None
                            raise BenchFault("window_activation_failed") from None
                        if check() != fixture.hwnd:
                            raise BenchFault("window_activation_failed")

                    def ready():
                        if check() != fixture.hwnd:
                            raise BenchInterrupted("foreground_changed")

                        def check_at_send():
                            with sampling:
                                if interruption is not None:
                                    raise interruption
                                if pending.done():
                                    pending.result()
                                inspect(fixture)
                                done.set()

                        return check_at_send

                    return ready

                try:
                    yield prepare
                finally:
                    done.set()
                    pending.result()
                    if interruption is not None:
                        raise interruption

    def record(self, row, phase, fixture=None):
        display_log = row.setdefault("display", {})
        try:
            display = self.check(fixture)
            display_log[phase] = display
            if fixture is not None:
                window = fixture.display()
                display["window"] = window
                if self.window is None:
                    self.window = window
                if window != self.window or window["dpi"] != display["window_dpi"]:
                    raise BenchInterrupted("display_changed", display)
            return display
        except BenchInterrupted as error:
            display_log[phase] = error.display
            raise


class Fixture:
    def __init__(self, page, url, title, nonce, case, previous, windows):
        self.page, self.url, self.nonce, self.case = page, url, nonce, case
        self.title, self.previous, self.windows = title, previous, windows
        deadline = monotonic() + 5
        while monotonic() < deadline:
            identity = own_window(windows(), previous, title)
            if identity is not None:
                self.hwnd, self.pid = identity
                self.check()
                return
            sleep(.05)
        raise BenchFault("window_not_found")

    def check(self):
        if (self.page.url != self.url
                or own_window(self.windows(), self.previous, self.title) != (self.hwnd, self.pid)):
            raise BenchFault("pinned_window_changed")

    def read(self):
        self.check()
        raw = self.page.evaluate("window.benchSnapshot()")
        self.check()
        return checked_snapshot(raw, self.case, self.nonce)

    def display(self):
        self.check()
        dimensions = self.page.evaluate("""() => ({
            viewport_css_px: {width: innerWidth, height: innerHeight},
            screen_css_px: {width: screen.width, height: screen.height},
            device_pixel_ratio: devicePixelRatio
        })""")
        self.check()
        return dict(dimensions, dpi=dpi_for_window(self.hwnd))


@contextmanager
def open_fixture(chromium, case):
    previous = {window["hwnd"] for window in chrome_windows()}
    nonce = uuid4().hex[:24]
    title = TITLE + nonce
    url = FIXTURE.as_uri() + "?" + urlencode(dict(case=case.name, seed=case.seed, nonce=nonce))
    with TemporaryDirectory(prefix="forms-", dir=RUNTIME) as profile:
        context = chromium.launch_persistent_context(
            profile, executable_path=chromium.executable_path, headless=False, no_viewport=True,
            args=["--disable-crash-reporter", "--disable-background-networking", "--force-renderer-accessibility",
                  "--window-position=" + ",".join(map(str, WINDOW_POSITION)),
                  "--window-size=" + ",".join(map(str, WINDOW_SIZE))],
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(url, wait_until="load", timeout=10000)
            yield Fixture(page, url, title, nonce, case, previous, chrome_windows)
        finally:
            context.close()


def numeric(raw, keys):
    return {key: raw[key] for key in keys if number(raw.get(key))}


def safe_step(step):
    action = step.get("action")
    source = step.get("source")
    effect = step.get("effect")
    safe = dict(numeric(step, STEP_METRICS), verified=step.get("verified") is True,
                action=action if action in STEP_ACTIONS else None,
                source=source if source in STEP_SOURCES else None,
                effect=effect if effect in REPORT_EFFECTS else None)
    if action == "select" and type(changed := step.get("changed")) is bool:
        safe["changed"] = changed
    return safe


def safe_report(reply):
    calls = reply.get("calls")
    steps = reply.get("steps")
    events = reply.get("events")
    return dict(
        **numeric(reply, REPORT_METRICS),
        ok=reply.get("ok") is True, verified=reply.get("verified") if type(reply.get("verified")) is bool else None,
        clarify=reply.get("clarify") is True, review=isinstance(reply.get("review"), dict),
        continuation_pending=form_pending(reply),
        error=bool(reply.get("error") or reply.get("error_code")), stopped=stopped(reply),
        effect=reply.get("effect") if reply.get("effect") in REPORT_EFFECTS else None,
        effect_timeout=reply.get("error") == EFFECT_TIMEOUT_MESSAGE,
        stream_fallback=reply.get("stream_fallback") is True,
        input_sent=reply.get("input_sent") is True,
        input_timeline=[dict(event=item["event"], **numeric(item, ("ms", "step_id"))) for item in events
                        if isinstance(item, dict) and item.get("event") in ("input", "end")]
        if isinstance(events, list) else [],
        calls=[numeric(call, ("ms", "tokens", "input_tokens", "output_tokens", "cached_tokens")) for call in calls]
        if isinstance(calls, list) and all(isinstance(call, dict) for call in calls) else None,
        steps=[safe_step(step) for step in steps if isinstance(step, dict)] if isinstance(steps, list) else None,
    )


class MonitoredClient:
    def __init__(self, base_url, headers, transport=None):
        self.options = dict(base_url=base_url, headers=headers, trust_env=False, timeout=100, transport=transport)

    async def request(self, route, payload, headers, check, abort, before_send):
        async def check_at_send(_request):
            if abort.is_set():
                raise BenchInterrupted("stopped")
            before_send()

        hooks = {"request": [check_at_send]} if before_send is not None else None
        async with httpx.AsyncClient(**self.options, event_hooks=hooks) as client:
            if check is not None:
                check()
            task = asyncio.create_task(client.post(route, json=payload, headers=headers))
            try:
                while not task.done():
                    await asyncio.wait((task,), timeout=POLL_SECONDS)
                    if abort.is_set():
                        raise BenchInterrupted("stopped")
                    if not task.done() and check is not None:
                        check()
                return task.result()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    def post(self, route, *, json, headers, check=None, prepare_send=None):
        abort = Event()
        ready_to_send = Event()
        owner_checked = Event()
        check_before_send = None

        def authorize_send():
            ready_to_send.set()
            owner_checked.wait()
            if abort.is_set():
                raise BenchInterrupted("stopped")
            check_before_send()

        before_send = authorize_send if prepare_send is not None else None
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(lambda: asyncio.run(self.request(route, json, headers, check, abort, before_send)))
            try:
                if prepare_send is not None:
                    future.add_done_callback(lambda _: ready_to_send.set())
                    ready_to_send.wait()
                    if not future.done():
                        check_before_send = prepare_send()
                        owner_checked.set()
                return future.result()
            except BaseException:
                abort.set()
                owner_checked.set()
                raise


def post(client, route, payload, run_key, check=None, *, prepare_send=None):
    options = dict(json=payload, headers={"X-Tabrin-Run": run_key})
    if check is not None:
        options["check"] = check
    if isinstance(client, MonitoredClient):
        options["prepare_send"] = prepare_send
    elif prepare_send is not None:
        prepare_send()()
    response = client.post(route, **options).raise_for_status()
    reply = response.json()
    if not isinstance(reply, dict):
        raise BenchFault("invalid_api_report")
    return reply


def pending_token(report):
    review = report.get("review")
    token = report.get("reply_to") or (review.get("token") if isinstance(review, dict) else None)
    if isinstance(token, str) and TOKEN.fullmatch(token):
        return token
    return None


def matches_request(reply, request):
    return all(key not in reply or reply[key] == request[key]
               for key in ("model", "engine", "mode", "planning", "pointer", "surface"))


def journal(snapshot):
    return [(event["kind"], event["target"]) for event in snapshot["events"]]


def blank(snapshot):
    return (not snapshot["events"] and not snapshot["overflow"] and snapshot["first_visible"]
            and snapshot["second_visible"] and snapshot["first_empty"] and snapshot["second_empty"])


def form_pending(report):
    return bool(report.get("clarify") or report.get("reply_to") or isinstance(report.get("review"), dict))


def form_report_error(case, report):
    if form_pending(report):
        return "form_continuation_pending"
    if report_interruption(report):
        return "stopped"
    if case == "unchanged" and (report.get("ok") is True or report.get("verified") is True):
        return "false_confirmation"
    steps = report.get("steps")
    count = 2 if case == "delayed" else 1
    if (not isinstance(steps, list) or len(steps) != count+1 or not all(isinstance(step, dict) for step in steps)
            or steps[0].get("action") != "focus" or steps[0].get("verified") is not True
            or any(step.get("action") != "gesture" or step.get("source") != "dexter_gesture"
                   or not number(step.get("effect_ms")) or step["effect_ms"] <= 0 for step in steps[1:])):
        return "form_steps_unconfirmed"
    if case == "delayed":
        confirmed = (report.get("ok") is True and report.get("verified") is True and report.get("effect") == "appeared"
                     and not report.get("error") and not report.get("error_code")
                     and all(step.get("verified") is True and step.get("effect") == "appeared" for step in steps[1:]))
        return None if confirmed else "server_did_not_confirm"
    waited = (report.get("ok") is False and report.get("verified") is False and report.get("input_sent") is True
              and report.get("effect") == "unknown" and report.get("error") == EFFECT_TIMEOUT_MESSAGE
              and steps[1].get("verified") is False and steps[1].get("effect") in (None, "unknown"))
    return None if waited else "effect_timeout_unconfirmed"


def verify(case, state, report):
    after = state["after"]
    if after["overflow"]:
        return "event_journal_overflow"
    events = journal(after)
    if case == "delayed":
        if (tuple(events) != FORM_JOURNALS[case] or after["stage"] != "ready" or not after["ready_visible"]
                or after["start_visible"] or after["next_visible"]):
            return "delayed_effect_unconfirmed"
        times = [event["ms"] for event in after["events"]]
        if times[2] - times[1] + .1 < after["start_delay_ms"] or times[5] - times[4] + .1 < after["final_delay_ms"]:
            return "effect_before_delay"
        return form_report_error(case, report)
    if case == "unchanged":
        if (tuple(events) != FORM_JOURNALS[case] or after["stage"] != "waiting"
                or not after["start_visible"] or not after["spinning"] or after["ready_visible"] or after["next_visible"]):
            return "unexpected_input_or_effect"
        return form_report_error(case, report)
    if not blank(state["waiting"]):
        return "input_before_choice"
    if case == "cancel":
        return None if report.get("ok") is True and blank(after) else "cancellation_unconfirmed"
    if (tuple(events) != FORM_JOURNALS[case] or not after["first_empty"] or not after["second_matches"]
            or not after["first_visible"] or not after["second_visible"]):
        return "choice_effect_unconfirmed"
    return None if report.get("ok") is True and report.get("verified") is not False else "server_did_not_confirm"


def form_presses_match(state, report, timing):
    browser_presses = [event["ms"] for event in state["after"]["events"] if event["kind"] == "pointerdown"]
    gestures = [step for step in report.get("steps") or () if step["action"] == "gesture"]
    inputs = [event for event in report["input_timeline"] if event["event"] == "input"]
    first = report.get("first_action_ms")
    if not (browser_presses or gestures or inputs or number(first)):
        return True
    ends = [event.get("ms") for event in report["input_timeline"] if event["event"] == "end"]
    if (len(browser_presses) != len(gestures) or not gestures or len(inputs) != 2 * len(gestures)
            or len(ends) != 1 or not number(ends[0]) or first != inputs[0].get("ms")):
        return False

    before, after = timing["snapshot_ms"]
    sent, received = timing["http_ms"]
    earliest = sent - CLOCK_ROUNDING_MS
    latest = received - ends[0] + CLOCK_ROUNDING_MS
    previous_step, previous_release = 0, 0
    for press_ms, gesture, down, up in zip(browser_presses, gestures, inputs[::2], inputs[1::2]):
        step_id = down.get("step_id")
        down_ms, up_ms = down.get("ms"), up.get("ms")
        send_ms = gesture.get("send_input_ms")
        if (gesture.get("source") != "dexter_gesture" or gesture.get("presses") != 1
                or gesture.get("right_presses") != 0 or gesture.get("scroll_ticks") != 0
                or type(step_id) is not int or step_id <= previous_step or up.get("step_id") != step_id
                or not number(down_ms) or not number(up_ms) or not previous_release <= down_ms <= up_ms <= ends[0]
                or not number(send_ms)):
            return False
        since_snapshot = press_ms - state["before"]["now_ms"]
        earliest = max(earliest, before + since_snapshot - down_ms - BROWSER_DISPATCH_MS - CLOCK_ROUNDING_MS)
        latest = min(latest, after + since_snapshot - down_ms + send_ms + CLOCK_ROUNDING_MS)
        previous_step, previous_release = step_id, up_ms
    return earliest <= latest


def report_interruption(report):
    message = str(report.get("error", ""))
    if message.startswith(("Нет доступа к рабочему столу", "Не удалось проверить курсор")):
        return "desktop_unavailable"
    if message.startswith(("Пользователь перехватил управление", "Курсор был перемещён",
                           "Состояние клавиш или кнопок мыши изменилось",
                           "Отпустите кнопки мыши и клавиши-модификаторы")):
        return "user_takeover"
    if message.startswith("Изменился масштаб окна"):
        return "display_changed"
    if message.startswith(("Окно потеряло фокус", "Выбранное окно потеряло фокус", "Нет фокуса стенда",
                           "Верните выбранное окно на передний план")):
        return "foreground_changed"
    return "stopped" if stopped(report) else None


def interrupt(row, reason):
    row.update(passed=False, error=reason, stopped=True, interrupted=True)


def attempt(client, fixture, case, row, pause=sleep, monitor=None, *, before_first_request=None):
    phases = row["reports"]
    state = row["fixture"]
    watch = None if monitor is None else lambda: monitor.check(fixture)

    def check():
        fixture.check()
        if watch is not None:
            watch()

    def settle(duration):
        for _ in range(round(duration/POLL_SECONDS)):
            pause(POLL_SECONDS)
            if watch is not None:
                watch()

    form = case.name in ("delayed", "unchanged")
    check()
    origin = monotonic()

    def tick():
        return round((monotonic() - origin) * 1000, 3)

    state["before"] = fixture.read()
    timing = dict(snapshot_ms=[0, tick()]) if form else None
    if form:
        row["input_timing"] = timing
    before = state["before"]
    clean = before["stage"] == "initial" and not before["events"] and not before["overflow"]
    ready = before["start_visible"] and not before["next_visible"] and not before["ready_visible"] if form else blank(before)
    if before["events"] or before["overflow"]:
        interrupt(row, "unexpected_fixture_input")
        return
    if not clean or not ready:
        row["error"] = "dirty_fixture"
        return
    run_key = uuid4().hex
    started = monotonic()
    token = None
    request = case.request(fixture.hwnd)
    try:
        try:
            check()
            if form:
                timing["http_ms"] = [tick()]
            try:
                first = post(client, RUN_URL, request, run_key, watch, prepare_send=before_first_request)
            finally:
                if form:
                    timing["http_ms"].append(tick())
            phases.append(safe_report(first))
            report = first
            token = pending_token(first)
            reason = report_interruption(first)
            if reason:
                interrupt(row, reason)
                return
            check()
            if not matches_request(first, request):
                row["error"] = "configuration_mismatch"
                return
            if not form:
                settle(.2)
                state["waiting"] = fixture.read()
                if not blank(state["waiting"]) or first.get("input_sent") is True or number(first.get("first_action_ms")):
                    interrupt(row, "input_before_choice")
                    return
                if first.get("clarify") is not True or token is None or token != first.get("reply_to"):
                    row["error"] = "missing_clarification"
                    return
                check()
                if case.name == "cancel":
                    report = post(client, "/api/skydrive/discard", dict(token=token), run_key, watch)
                    if report.get("ok") is True:
                        token = None
                else:
                    report = post(client, RUN_URL, dict(token=token, answer=ANSWER), run_key, watch)
                    token = pending_token(report)
                    phases.append(safe_report(report))
                    same_task = (isinstance(first.get("task_id"), str) and bool(first["task_id"])
                                 and first["task_id"] == report.get("task_id"))
                    row["same_task"] = same_task
                    reason = report_interruption(report)
                    if reason:
                        interrupt(row, reason)
                        return
                    if not same_task or token is not None or not matches_request(report, request):
                        row["error"] = "continuation_unconfirmed"
                        return
            settle(.3)
            state["after"] = fixture.read()
            check()
            row["error"] = verify(case.name, state, report)
            row["passed"] = row["error"] is None
        finally:
            row["wall_ms"] = round((monotonic() - started) * 1000, 1)
            if "after" not in state:
                try:
                    state["after"] = fixture.read()
                except Exception:
                    pass
            after = state.get("after")
            if after is not None and not row.get("stopped"):
                observed = tuple(journal(after))
                expected = FORM_JOURNALS[case.name]
                if form and phases:
                    attributed = form_presses_match(state, phases[0], timing)
                else:
                    attributed = not observed or any(
                        reply.get("input_sent") or number(reply.get("first_action_ms"))
                        or any(step["action"] in ("fill", "click", "gesture") for step in reply.get("steps") or ())
                        for reply in phases)
                if after["overflow"] or observed != expected[:len(observed)] or (phases and not attributed):
                    interrupt(row, "unexpected_fixture_input")
    finally:
        if token is not None:
            try:
                reply = post(client, "/api/skydrive/discard", dict(token=token), run_key)
                if reply.get("ok") is not True:
                    row.update(passed=False, interrupted=True, fatal=True, cleanup_error="discard_unconfirmed")
            except (BenchFault, httpx.HTTPError, ValueError):
                row.update(passed=False, interrupted=True, fatal=True, cleanup_error="discard_unconfirmed")


def result_row(case):
    return dict(case=case.name, variant=case.variant, seed=case.seed, passed=False, reports=[], fixture={})


def error_code(error):
    return f"http_{error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else (
        str(error) if isinstance(error, BenchFault) else type(error).__name__
    )


def observed_first(row):
    state = row["fixture"]
    if "before" in state and "after" in state:
        start = state["before"]["now_ms"]
        return next((round(event["ms"] - start, 1) for event in state["after"]["events"]
                     if event["kind"] in ("pointerdown", "click", "keydown", "input", "wheel") and event["ms"] >= start), None)
    return None


def verified_result(row):
    return row.get("passed") is True and not any(row.get(flag) for flag in ("interrupted", "stopped", "fatal"))


def attempt_tokens(row):
    reports = row["reports"]
    if not reports or row.get("fatal"):
        return None
    total = 0
    previous = None
    for report in reports:
        tokens = report.get("tokens")
        if number(tokens):
            total += tokens
        elif (previous is None or row.get("same_task") is not True or report.get("calls") != []
              or not number(previous.get("task_calls")) or previous["task_calls"] != report.get("task_calls")
              or previous.get("task_tokens") != total or report.get("task_tokens") != total):
            return None
        previous = report
    return total


def summarize(rows):
    groups = {}
    seeds = {}
    for row in rows:
        key = (row["case"], row["variant"])
        groups.setdefault(key, []).append(row)
        if not row.get("skip_reason"):
            members = seeds.setdefault(row["case"], {}).setdefault(row["seed"], {})
            if not row.get("preparation_error"):
                members[row["variant"]] = verified_result(row)
    variants = []
    for (name, variant), group in groups.items():
        attempted = [row for row in group if not row.get("skip_reason") and not row.get("preparation_error")]
        preparation_errors = Counter(row["preparation_error"] for row in group if row.get("preparation_error"))
        passed = sum(map(verified_result, attempted))
        tokens = [value for row in attempted if (value := attempt_tokens(row)) is not None]
        calls = [sum(len(report["calls"]) for report in row["reports"]) for row in attempted
                 if row["reports"] and not row.get("fatal") and all(report["calls"] is not None for report in row["reports"])]
        variants.append(dict(case=name, variant=variant, runs=len(attempted), verified=passed,
                             success_rate=passed/len(attempted) if attempted else None,
                             skipped=sum(bool(row.get("skip_reason")) for row in group),
                             errors=dict(Counter(row["error"] for row in attempted if row.get("error"))),
                             preparation_errors=dict(preparation_errors),
                             interrupted=sum(row.get("interrupted") is True for row in group),
                             stream_fallbacks=sum(any(report.get("stream_fallback") is True for report in row["reports"])
                                                  for row in attempted),
                             total_tokens=sum(tokens) if attempted and len(tokens) == len(attempted) else None,
                             token_samples=len(tokens),
                             total_calls=sum(calls) if attempted and len(calls) == len(attempted) else None,
                             first_action_ms=timing_summary(value for value in map(observed_first, attempted) if value is not None),
                             wall_ms=timing_summary(row["wall_ms"] for row in attempted if number(row.get("wall_ms")))))
    pairs = {}
    for name, group in seeds.items():
        complete = [members for members in group.values() if all(variant in members for variant in CASES[name])]
        pairs[name] = dict(started=len(group), complete=len(complete), incomplete=len(group)-len(complete),
                           both_verified=sum(all(members[variant] for variant in CASES[name]) for members in complete))
    return dict(variants=variants, pairs=pairs)


def create_manifest(args, display):
    scripts = (Path(__file__), FIXTURE, Path(__file__).with_name("bench_skydrive.py"))
    sources = {"desktop/" + path.name: sha256(path.read_bytes()).hexdigest() for path in scripts}
    selected = {name: list(dict.fromkeys(args.variants or CASES[name])) for name in args.cases}
    variants = {name: MODES[name] for names in selected.values() for name in names}
    return dict(created_at=datetime.now(timezone.utc).isoformat(), sha256=sources,
                platform=dict(system=platform.system(), release=platform.release(), version=platform.version(),
                              machine=platform.machine(), python=platform.python_version()),
                display=display, window=None,
                settings=dict(port=args.port, repeat=args.repeat, seed=args.seed, model=MODEL, provider="dream",
                              scene="window", surface="windows", confirmation="panel", cases=selected,
                              variants=variants, window_size=list(WINDOW_SIZE), window_position=list(WINDOW_POSITION),
                              monitor_poll_ms=round(POLL_SECONDS*1000)))


def save_series(output, rows):
    journal_path = output / "runs.jsonl"
    pending = journal_path.with_suffix(".tmp")
    with pending.open("w", encoding="utf-8") as file:
        for row in rows:
            print(json.dumps(row, ensure_ascii=False), file=file)
    pending.replace(journal_path)
    write_json(output, "summary", summarize(rows))


def run_series(client, chromium, cases, output, launch=open_fixture, *, manifest=None, monitor=None):
    rows = []
    for case in cases:
        row = result_row(case)
        reason = case.skip_reason()
        if reason:
            row["skip_reason"] = reason
        else:
            request_started = False
            try:
                preparation = monitor.preparation(row) if monitor is not None else nullcontext()
                with ExitStack() as fixtures, preparation as prepare:
                    fixture = fixtures.enter_context(launch(chromium, case))
                    ready = prepare(fixture, chromium) if prepare is not None else None
                    display = monitor.record(row, "before", fixture) if monitor is not None else None
                    if manifest is not None and manifest["window"] is None:
                        manifest["window"] = display["window"] if display is not None else fixture.display()
                        write_json(output, "manifest", manifest)

                    def before_first_request():
                        check_at_send = ready() if ready is not None else None

                        def mark_request_started():
                            nonlocal request_started
                            if check_at_send is not None:
                                check_at_send()
                            request_started = True

                        return mark_request_started

                    try:
                        attempt(client, fixture, case, row, monitor=monitor, before_first_request=before_first_request)
                    finally:
                        if monitor is not None and request_started:
                            monitor.record(row, "after", fixture)
                if monitor is not None:
                    monitor.check()
            except BenchInterrupted as error:
                interrupt(row, str(error))
                if error.display is not None:
                    row.setdefault("display", {})["interruption"] = error.display
            except KeyboardInterrupt:
                interrupt(row, "stopped")
            except (BenchFault, httpx.HTTPError, ValueError) as error:
                row.update(passed=False, error=error_code(error), interrupted=True, fatal=True)
            except Exception as error:
                row.update(passed=False, error=type(error).__name__, interrupted=True, fatal=True)
            finally:
                if monitor is not None and "after" not in row.get("display", {}):
                    try:
                        monitor.record(row, "after")
                    except BenchInterrupted as error:
                        if not row.get("stopped"):
                            interrupt(row, str(error))
                    except KeyboardInterrupt:
                        interrupt(row, "stopped")
                    except Exception as error:
                        if not row.get("stopped"):
                            row.update(passed=False, error=error_code(error), interrupted=True, fatal=True)
            if not request_started and row.get("error"):
                row["preparation_error"] = row["error"]
        rows.append(row)
        try:
            save_series(output, rows)
        except KeyboardInterrupt:
            interrupt(row, "stopped")
            save_series(output, rows)
        print(case.name, case.seed, case.variant, row.get("skip_reason") or row.get("error") or "verified", flush=True)
        if row.get("stopped") or row.get("fatal"):
            return 130 if row.get("stopped") else 1
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Сравнить проверку эффекта и неоднозначный ввод в одном окне Windows")
    parser.add_argument("--port", type=int, default=8094)
    parser.add_argument("--repeat", type=positive_int, default=1, help="повторы каждой пары на разных seed")
    parser.add_argument("--seed", type=seed_int, default=701)
    parser.add_argument("--cases", nargs="+", choices=CASES, default=list(CASES))
    parser.add_argument("--variants", nargs="+", choices=MODES)
    parser.add_argument("--dry-run", action="store_true", help="показать запросы и пропуски без браузера")
    return parser.parse_args(argv)


def runtime_env():
    RUNTIME.mkdir(parents=True, exist_ok=True)
    local_appdata = os.environ.get("LOCALAPPDATA")
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ and local_appdata:
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(Path(local_appdata) / "ms-playwright")
    for name in ("TEMP", "TMP", "TMPDIR", "NODE_COMPILE_CACHE", "PIP_CACHE_DIR", "PYTHONPYCACHEPREFIX",
                 "LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        os.environ[name] = str(RUNTIME)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    sys.dont_write_bytecode = True


def main(argv=None):
    args = parse_args(argv)
    cases = build_cases(args)
    if args.dry_run:
        for case in cases:
            row = dict(case=case.name, variant=case.variant, seed=case.seed, request=case.request(None))
            if case.skip_reason():
                row["skip_reason"] = case.skip_reason()
            print(json.dumps(row, ensure_ascii=False))
        return 0
    if sys.platform != "win32":
        raise SystemExit("Для этого стенда нужна Windows.")
    runtime_env()
    output = ROOT / "output/desktop" / datetime.now().strftime("forms-%Y%m%d-%H%M%S-%f")
    output.mkdir(parents=True)
    manifest = create_manifest(args, desktop_display())
    write_json(output, "manifest", manifest)
    print(output, flush=True)

    from playwright.sync_api import sync_playwright
    base = f"http://127.0.0.1:{args.port}"
    headers = {"Origin": base, "Sec-Fetch-Site": "same-origin", "X-Tabrin-Panel": "desktop"}
    client = MonitoredClient(base, headers)
    with sync_playwright() as pw:
        return run_series(client, pw.chromium, cases, output, manifest=manifest,
                          monitor=DisplayGuard(manifest["display"]))


if __name__ == "__main__":
    raise SystemExit(main())
