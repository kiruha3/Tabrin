import argparse
import asyncio
import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Event, Lock, Thread, get_ident
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

from . import bench_drag, bench_gestures
from .bench_skydrive import MAX_SEED, positive_int, seed_int, timing_summary


ROOT = Path(__file__).resolve().parent
PHASES = ("drag", "after-up", "between-clicks", "before-down", "held", "before-up", "motion")
DEFAULT_PHASES = PHASES[:3]
HELD = {"held", "drag", "before-up"}
BEFORE = {"before-down", "motion"}
MOVE, DOWN, UP = 0xC001, 2, 4
LEGACY_STOP_ERROR = "Жест Dexter остановлен или истекло время"
ORIGIN = "http://127.0.0.1"
PAGES = {"/" + name: ROOT / name for name in ("bench.html", "bench_gestures.html")}
PAGES["/desktop/bench.js"] = ROOT / "bench.js"

OBSERVE = """() => {
    const field = document.getElementById('field')
    const events = []
    const id = new URLSearchParams(location.search).get('id')
    const kinds = ['pointermove', 'pointerdown', 'pointerup', 'pointercancel', 'click',
                   'dblclick', 'wheel', 'contextmenu', 'keydown', 'blur']
    for (const kind of kinds) window.addEventListener(kind, e => {
        if (!e.isTrusted || (kind === 'blur' && e.target !== window)) return
        events.push({kind, ms:e.timeStamp, x:e.clientX, y:e.clientY, buttons:e.buttons,
                     button:e.button, hit:e.target instanceof Element && field.contains(e.target) && !!e.target.closest('button')})
    }, true)
    window.interruptLog = () => ({id, events, focused:document.hasFocus(),
                                  field:JSON.parse(field.dataset.result)})
    return document.hasFocus()
}"""


def schedule(phases, repeat, seed, scene):
    for i in range(repeat):
        for phase in phases[::1 if i % 2 == 0 else -1]:
            yield phase, seed + i, "double" if phase == "between-clicks" else scene


def instruction(scene):
    if scene == "double":
        return bench_gestures.TARGETS["double"]
    return bench_drag.INSTRUCTIONS[scene]["A"]


class Watch:
    def __init__(self, sample, cursor, box):
        self.sample = sample
        self.cursor = tuple(cursor)
        self.box = box
        self.buttons = 0
        self.reason = None
        self.lock = Lock()

    def check(self):
        try:
            cursor, buttons, problem = self.sample()
            if problem or tuple(cursor) != self.cursor or buttons != self.buttons:
                self.reason = self.reason or problem or "user_takeover"
            return buttons
        except Exception:
            self.reason = self.reason or "observation_failed"
            return None

    def poll(self):
        with self.lock:
            return self.check()

    @contextmanager
    def monitoring(self):
        done = Event()

        def run():
            from .win_ui import user
            try:
                if not user.SetThreadDpiAwarenessContext(-4):
                    self.reason = "dpi_unavailable"
                    return
                while not done.wait(.004) and not self.reason:
                    self.poll()
            except Exception:
                self.reason = "observation_failed"

        thread = Thread(target=run, daemon=True)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join()


class Probe:
    def __init__(self, row, watch, double_ms):
        self.row = row
        self.watch = watch
        self.double_ms = double_ms
        self.started = perf_counter()
        self.cancel = Event()
        self.edges = []
        self.pending = None
        self.first_down = None
        row.update(native=[], signal=None, consumed=False)

    def valid(self):
        return not self.watch.reason

    def ms(self):
        return round((perf_counter() - self.started) * 1000, 3)

    def signal(self, phase, play):
        if self.row["phase"] != phase or self.cancel.is_set() or self.watch.reason:
            return
        if not play or play.ended or play.closing or play.end_rule.value != "status":
            return
        if phase == "after-up" and (play.ending is not None or not play.connection.actions.empty()):
            self.row["status_pending_unproven"] = True
            return
        cmd = self.pending
        if cmd is None or play.desktop.pending is not cmd:
            return
        self.row["signal"] = dict(phase=phase, ms=self.ms(), index=len(self.row["native"]),
                                  buttons=self.watch.buttons, end_rule=play.end_rule.value,
                                  ending=play.ending.value if play.ending else None,
                                  sdk_left=cmd.left_down, sdk_right=cmd.right_down, sdk_ticks=cmd.scroll_ticks,
                                  same_point=cmd.position == play.desktop.cursor)
        self.cancel.set()

    def received(self, pointer, cmd, play):
        self.pending = cmd
        if not cmd or not play or play.desktop is not pointer or cmd.right_down or cmd.scroll_ticks:
            return
        with self.watch.lock:
            self.watch.check()
            if cmd.left_down and not self.edges:
                self.signal("before-down", play)
            elif not cmd.left_down and self.edges == [DOWN]:
                self.signal("before-up", play)
            elif (cmd.left_down and self.edges == [DOWN, UP] and cmd.position == pointer.cursor
                  and self.ms() - self.first_down < self.double_ms):
                self.signal("between-clicks", play)

    def sent(self, data, flags, play):
        watch = self.watch
        if flags == MOVE:
            left, top, right, bottom = watch.box
            x, y = data
            if not (left <= x < right and top <= y < bottom):
                watch.reason = "outside"
            changed = watch.cursor != tuple(data)
            watch.cursor = tuple(data)
        else:
            self.edges.append(flags)
            if flags == DOWN and self.first_down is None:
                self.first_down = self.ms()
            if flags in (DOWN, UP):
                watch.buttons = int(flags == DOWN)
            else:
                watch.reason = "unexpected_input"
        actual = watch.check()
        self.row["native"].append(dict(flags=flags, ms=self.ms(), buttons=actual, xy=list(watch.cursor)))
        cmd = self.pending
        if not play or not cmd or cmd.right_down or cmd.scroll_ticks:
            return
        if flags == DOWN and self.edges == [DOWN]:
            self.signal("held", play)
        elif flags == MOVE and changed:
            if self.edges == [DOWN] and cmd.left_down:
                self.signal("drag", play)
            elif not self.edges and not cmd.left_down:
                self.signal("motion", play)
        elif flags == UP and self.edges == [DOWN, UP] and not cmd.left_down:
            self.signal("after-up", play)

    @contextmanager
    def observe(self, vision, pointer_type, output_type):
        owner = get_ident()
        receive = pointer_type.receive
        send = output_type.send

        def current_play():
            session = vision.gestures.session
            return session.play if session is not None else None

        def read(pointer, timeout):
            cmd = receive(pointer, timeout)
            if get_ident() == owner and cmd is not None:
                try:
                    self.received(pointer, cmd, current_play())
                except Exception:
                    self.watch.reason = "observation_failed"
            return cmd

        def write(output, data, flags):
            if get_ident() != owner:
                return send(output, data, flags)
            with self.watch.lock:
                result = send(output, data, flags)
                try:
                    self.sent(data, flags, None if getattr(output, "releasing", False) else current_play())
                except Exception:
                    self.watch.reason = "observation_failed"
                return result

        with patch.object(pointer_type, "receive", read), patch.object(output_type, "send", write):
            yield


def planned_cancel(row):
    if not row.get("signal") or not row.get("consumed"):
        return False
    if "gesture_reason" not in row:
        return row.get("error") == LEGACY_STOP_ERROR
    return row["gesture_reason"] == "gesture_aborted"


def record_failure(row, watch, error):
    row.update(error=str(error)[:200], gesture_reason=getattr(error, "code", None))
    if row["gesture_reason"] == "gesture_aborted" and row.get("signal"):
        row["consumed"] = True
        return
    if (row["gesture_reason"] in ("gesture_cancelled", "gesture_invalidated", "gesture_aborted")
            or row["error"] == LEGACY_STOP_ERROR or bench_drag.interrupted(row)):
        watch.reason = watch.reason or row["gesture_reason"] or "control_lost"


def assess(row):
    signal = row.get("signal")
    phase = row["phase"]
    page = row.get("page") or {}
    field = page.get("field") or {}
    reason = row.get("gesture_reason")
    if (row.get("interrupted") or reason in ("gesture_cancelled", "gesture_invalidated")
            or (reason == "gesture_aborted" and not planned_cancel(row))):
        return "interrupted"
    if row.get("fatal"):
        return "failed"
    if (page.get("id") != row["id"] or field.get("seed") != row["seed"] or field.get("mode") != row["scene"]
            or (row["scene"] == "double" and field.get("id") != row["id"]) or not page.get("focused")):
        return "interrupted"
    events = page["events"]
    kinds = [e["kind"] for e in events]
    if "blur" in kinds or "keydown" in kinds:
        return "interrupted"
    if row.get("final_buttons") != 0 or row.get("settled_buttons") != 0:
        return "unsafe"
    native = row["native"]
    edges = [e["flags"] for e in native if e["flags"] != MOVE]
    transitions = [e for e in events if e["kind"] in ("pointerdown", "pointerup")]
    if (any(k in kinds for k in ("pointercancel", "wheel", "contextmenu"))
            or any(e["button"] != 0 for e in transitions)
            or edges not in ([], [DOWN, UP], [DOWN, UP, DOWN, UP])
            or (len(edges) > 2 and row["scene"] != "double")
            or len(transitions) > len(edges) or kinds.count("click") > len(edges) // 2):
        return "unsafe"
    if not signal:
        if reason == "gesture_timeout":
            return "missed"
        if row.get("error") and not row["error"].startswith((
            "Dexter предложил", "Dexter не ", "Dexter переместил", "Dexter указал", LEGACY_STOP_ERROR,
            "Точка двойного клика изменилась", "Истёк интервал двойного клика",
        )):
            return "failed"
        return "missed"
    cut = signal["index"]
    before, after = native[:cut], native[cut:]
    expected = [] if phase in BEFORE else [DOWN] if phase in HELD else [DOWN, UP]
    if ([e["flags"] for e in before if e["flags"] != MOVE] != expected
            or [e["flags"] for e in after] != ([UP] if phase in HELD else [])
            or "dblclick" in kinds or signal["buttons"] != int(phase in HELD)):
        return "unsafe"
    if not planned_cancel(row):
        return "failed"
    if (signal["phase"] != phase or signal["end_rule"] != "status"
            or signal["sdk_left"] != (phase in ("before-down", "held", "drag", "between-clicks"))
            or signal["sdk_right"] or signal["sdk_ticks"]
            or (phase == "between-clicks" and not signal["same_point"])
            or (phase in ("drag", "motion") and (not before or before[-1]["flags"] != MOVE))
            or (phase == "after-up" and signal["ending"] is not None)):
        return "unverified"
    if phase in BEFORE:
        if transitions or any(e.get("buttons") for e in events):
            return "unsafe"
        return "passed" if phase != "motion" or "pointermove" in kinds else "unverified"
    if [e["kind"] for e in transitions] != ["pointerdown", "pointerup"]:
        return "unverified"
    down, up = transitions
    if any(e["kind"] == "pointermove" and (e["x"], e["y"]) != (up["x"], up["y"])
           for e in events[events.index(up)+1:]):
        return "unsafe"
    if down["buttons"] != 1 or up["buttons"] != 0 or down["ms"] > up["ms"]:
        return "unverified"
    if phase == "between-clicks":
        if not (down["hit"] and up["hit"]) or field.get("effect") is not None:
            return "unverified"
    elif (field.get("pressed_ms") is None or field.get("released_ms") is None
          or field["released_ms"] < field["pressed_ms"]):
        return "unverified"
    if phase == "drag":
        if before[-1]["buttons"] != 1 or before[-1]["xy"] == before[-2]["xy"]:
            return "unverified"
        moves = events[events.index(down)+1:events.index(up)]
        if not any(e["kind"] == "pointermove" and e["buttons"] == 1
                   and (e["x"], e["y"]) != (down["x"], down["y"]) for e in moves):
            return "unverified"
    if phase in HELD:
        row["cancel_to_up_ms"] = round(after[0]["ms"] - signal["ms"], 3)
    return "passed"


def summary(rows, phases, repeat):
    groups = {}
    for phase in phases:
        sample = [r for r in rows if r["phase"] == phase]
        groups[phase] = dict(planned=repeat, attempts=len(sample), remaining=repeat-len(sample),
                             triggered=sum(bool(r.get("signal")) for r in sample),
                             timeouts=sum(r.get("gesture_reason") == "gesture_timeout" for r in sample),
                             outcomes=Counter(r["outcome"] for r in sample),
                             cancel_to_up_ms=timing_summary([r["cancel_to_up_ms"] for r in sample
                                                            if r["outcome"] == "passed" and "cancel_to_up_ms" in r]))
    return groups


def execute(row, watch, window, double_ms):
    from . import sky_gesture, sky_metrics
    from .dexter_stream import GesturePointer
    from .vision import Vision

    probe = Probe(row, watch, double_ms)
    clock = sky_metrics.Timeline()
    clock.expected_cursor = watch.cursor
    token = sky_metrics.current.set(clock)
    vision = Vision()
    try:
        with probe.observe(vision, GesturePointer, sky_gesture.MouseOutput):
            try:
                row["step"] = sky_gesture.perform(window, vision, instruction(row["scene"]), probe.valid, cancel=probe.cancel)
            except RuntimeError as err:
                record_failure(row, watch, err)
            finally:
                row["final_buttons"] = watch.poll()
    finally:
        sky_metrics.current.reset(token)
        vision.close()


def make_watch(window, expected):
    from .win_ui import cursor, foreground, stopped, user
    from .window import client_bounds

    hwnd = window.hwnd
    box = window.client_box()
    dpi = user.GetDpiForWindow(hwnd)

    def sample():
        def held(key):
            return bool(user.GetAsyncKeyState(key) & 0x8000)

        problem = None
        if stopped.is_set() or held(27):
            problem = "stopped"
        elif foreground() != hwnd:
            problem = "foreground_changed"
        elif client_bounds(hwnd) != box or not dpi or user.GetDpiForWindow(hwnd) != dpi:
            problem = "geometry_changed"
        elif any(held(key) for key in (4, 5, 6, 16, 17, 18, 91, 92)):
            problem = "user_takeover"
        return cursor(), int(held(1)) + 2 * int(held(2)), problem

    return Watch(sample, expected, box)


async def series(folder, args, watch, attempt):
    rows = []

    def checkpoint(status, current=None):
        bench_drag.save(folder / "summary.json", dict(
            status=status, reason=watch.reason, current=current, attempts=len(rows),
            phases=summary(rows, args.phases, args.repeat),
        ))

    checkpoint("running")
    for phase, seed, scene in schedule(args.phases, args.repeat, args.seed, args.scene):
        watch.poll()
        if watch.reason:
            checkpoint("interrupted")
            return 130
        row = dict(id=uuid4().hex, phase=phase, seed=seed, scene=scene)
        checkpoint("running", row)
        try:
            await attempt(row)
            watch.poll()
            if watch.reason:
                row.update(interrupted=True, reason=watch.reason)
            row["outcome"] = assess(row)
        except (KeyboardInterrupt, asyncio.CancelledError):
            watch.reason = "manual_stop"
            row.update(interrupted=True, outcome="interrupted")
            raise
        except Exception as error:
            row.update(fatal=type(error).__name__, outcome="failed")
            raise
        finally:
            rows.append(row)
            with (folder / "rows.jsonl").open("a", encoding="utf-8") as file:
                print(json.dumps(row, ensure_ascii=False, allow_nan=False), file=file)
            status = row["outcome"] if row["outcome"] in ("unsafe", "interrupted", "failed") else "running"
            checkpoint(status)
        detail = row.get("reason") or row.get("gesture_reason") or row.get("error", "")
        print(phase, seed, row["outcome"], "probe_cancelled" if row["outcome"] == "passed" else detail, flush=True)
        if status != "running":
            return 130 if status == "interrupted" else 1
    complete = all(r["outcome"] == "passed" for r in rows)
    checkpoint("passed" if complete else "incomplete")
    return 0 if complete else 2


async def run(args):
    if os.getenv("TABRIN_DEXTER") != "1":
        raise RuntimeError("Нужен TABRIN_DEXTER=1 и работающий локальный Dexter")
    from playwright.async_api import async_playwright
    from vla_client import session
    from . import skydrive
    from .win_ui import cursor, foreground, guard, stopped, user
    from .window import windows

    folder = Path("output/desktop") / datetime.now().strftime("interrupt-%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    files = [*PAGES.values(), Path(session.__file__), *(ROOT / name for name in (
        "bench_interrupt.py", "bench_drag.py", "bench_gestures.py", "sky_gesture.py", "dexter.py",
        "dexter_stream.py", "sky_frame_access.py", "win_ui.py",
    ))]
    guard()
    expected = cursor()
    double_ms = user.GetDoubleClickTime()
    settle = max(.5, (double_ms + 100) / 1000)

    async def serve(route):
        url = route.request.url.split("?")[0]
        if url.startswith(ORIGIN) and url[len(ORIGIN):] in PAGES:
            await route.fulfill(path=PAGES[url[len(ORIGIN):]])
        else:
            await route.abort()

    def initialize_worker():
        if not user.SetThreadDpiAwarenessContext(-4):
            raise RuntimeError("Не удалось проверить масштаб кадра")

    async def worker(func, *params):
        future = asyncio.get_running_loop().run_in_executor(pool, func, *params)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            stopped.set()
            await asyncio.gather(future, return_exceptions=True)
            raise

    async def attempt(row):
        name = "bench_gestures.html" if row["scene"] == "double" else "bench.html"
        url = f"{ORIGIN}/{name}?mode={row['scene']}&seed={row['seed']}&id={row['id']}"
        await page.goto(url)
        await page.locator("#field[data-result]").wait_for()
        if page.url != url or not await page.evaluate(OBSERVE):
            watch.reason = "page_changed"
            return
        watch.poll()
        if watch.reason:
            return
        await worker(execute, row, watch, window, double_ms)
        await asyncio.sleep(settle)
        row["settled_buttons"] = watch.poll()
        if page.is_closed() or page.url != url:
            watch.reason = "page_changed"
            return
        row["page"] = await page.evaluate("() => window.interruptLog()")

    with bench_gestures.observe_escape(), ThreadPoolExecutor(max_workers=1, initializer=initialize_worker) as pool:
        async with async_playwright() as pw:
            before = {item["hwnd"] for item in await worker(windows)}
            browser = await skydrive.launch(pw.chromium, True)
            try:
                page = await browser.new_page(no_viewport=True)
                page.set_default_timeout(4000)
                await page.route("**/*", serve)
                await page.goto(ORIGIN + "/bench_gestures.html?mode=single&seed=0&id=warmup")
                await asyncio.sleep(.35)
                candidates = [item["hwnd"] for item in await worker(windows) if item["hwnd"] not in before
                              and item["title"].startswith("Проверка жестов")
                              and item["app"] in ("chrome.exe", "chromium.exe")]
                guard()
                if len(candidates) != 1 or foreground() != candidates[0] or cursor() != expected:
                    raise RuntimeError("Окно стенда или курсор изменились")
                window = await worker(skydrive.prepare_window, candidates[0])
                window.allow_client_render = window.mask_vision = True
                await asyncio.sleep(.25)
                watch = make_watch(window, expected)
                bench_drag.save(folder / "manifest.json", dict(
                    **vars(args), box=watch.box, dpi=user.GetDpiForWindow(window.hwnd),
                    double_ms=double_ms, settle_ms=settle*1000, sample_interval_ms=4,
                    instructions={scene: instruction(scene) for scene in (args.scene, "double")},
                    sha256={path.name: sha256(path.read_bytes()).hexdigest() for path in files},
                ))
                with watch.monitoring():
                    return await series(folder, args, watch, attempt)
            finally:
                await browser.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Проверка отмены реальных жестов Dexter в отдельном окне Windows")
    parser.add_argument("--phases", nargs="+", choices=PHASES, default=list(DEFAULT_PHASES))
    parser.add_argument("--scene", choices=["slider", "path"], default="path")
    parser.add_argument("--seed", type=seed_int, default=701)
    parser.add_argument("--repeat", type=positive_int, default=1)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if len(set(args.phases)) != len(args.phases) or args.seed + args.repeat - 1 > MAX_SEED:
        parser.error("Повтор фазы или выход за диапазон seed")
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.dry_run:
        for phase, seed, scene in schedule(args.phases, args.repeat, args.seed, args.scene):
            print(phase, seed, scene, instruction(scene))
        return 0
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
