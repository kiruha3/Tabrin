import argparse
import asyncio
import json
import platform
import subprocess
from collections import Counter
from contextlib import contextmanager
from threading import Event, Thread
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from time import perf_counter, process_time
from uuid import uuid4

from .bench_skydrive import MAX_SEED, positive_int, seed_int, timing_summary


TARGETS = {
    "single": 'Click the green START button',
    "start": 'Click the green START button',
    "menu": 'Right click the green FILES button',
    "double": 'Double click the green OPEN button',
    "scroll": 'Scroll down inside the REPORTS list',
}
VARIANTS = {
    "single": ("release", "status", "locate", "hybrid", "uia"),
    "start": ("locate", "stream", "hybrid", "release"),
    "menu": ("release", "status"),
    "double": ("status",),
    "scroll": ("status", "wheel"),
}
FIXTURE = Path(__file__).with_name("bench_gestures.html")


def cases(scenes, repeat, seed, variants):
    for i in range(repeat):
        for scene in scenes:
            group = variants or VARIANTS[scene]
            for variant in group[::1 if i % 2 == 0 else -1]:
                yield scene, seed + i, variant


def judge(field, scene, seed, run_id):
    if (field.get("mode"), field.get("seed"), field.get("id")) != (scene, seed, run_id):
        raise ValueError("Сцена была заменена")
    events = field["events"]
    downs = [e for e in events if e["kind"] == "pointerdown"]
    ups = [e for e in events if e["kind"] == "pointerup"]
    wheels = [e for e in events if e["kind"] == "wheel"]
    count = Counter(e["kind"] for e in events)
    effect = field["effect"]
    success = effect is not None and not count["pointercancel"]
    if scene == "scroll":
        success = (success and not downs and not ups and bool(wheels) and field["scroll"] > 0
                   and all(e["hit"] and e["dy"] > 0 for e in wheels) and effect >= wheels[0]["ms"])
    else:
        expected = 2 if scene == "double" else 1
        button = 2 if scene == "menu" else 0
        sequence = [e["kind"] for e in events if e["kind"] in ("pointerdown", "pointerup")]
        success = (success and not wheels and sequence == ["pointerdown", "pointerup"] * expected
                   and all(e["hit"] and e["button"] == button for e in downs + ups)
                   and count["contextmenu"] == int(scene == "menu") and count["dblclick"] == int(scene == "double")
                   and count["click"] == (0 if scene == "menu" else expected)
                   and effect >= downs[0]["ms"])
        if scene == "start":
            success = success and field["moved"] is not None and downs[0]["ms"] >= field["moved"]
    early = scene == "start" and any(field["moved"] is None or e["ms"] < field["moved"] for e in downs)
    return dict(effect_ok=bool(success), early=early, presses=len(downs), releases=len(ups), wheel_events=len(wheels),
                misses=sum(not e["hit"] for e in downs + wheels),
                first_ms=(downs or wheels)[0]["ms"] if downs or wheels else None,
                released_ms=ups[-1]["ms"] if ups else None, effect_ms=effect)


def summary(rows):
    groups = {}
    for scene, variant in sorted({(r["scene"], r["variant"]) for r in rows}):
        group = [r for r in rows if (r["scene"], r["variant"]) == (scene, variant)]
        observed = [r for r in group if not r.get("skipped")]
        successful = [r for r in observed if r["ok"]]
        counts = dict(attempts=len(observed), skipped=len(group)-len(observed), success=len(successful),
                      effect=sum(r.get("effect_ok", False) for r in observed),
                      inputs=sum(r.get("presses", 0) + r.get("wheel_events", 0) for r in observed),
                      misses=sum(r.get("misses", 0) for r in observed),
                      early=sum(r.get("early", False) for r in observed),
                      reaimed=sum(bool(r.get("step", {}).get("reaimed") or r.get("step", {}).get("stream_reaimed"))
                                  for r in observed),
                      dexter_calls=sum(e["event"] == "prediction" for r in observed for e in r.get("trace", [])),
                      fallback=sum(r.get("step", {}).get("source") == "uia_fallback" for r in observed),
                      unconfirmed=sum(r.get("effect_ok", False) and not r["ok"] for r in observed),
                      failures=Counter(r["error"] for r in observed if r.get("error")),
                      missing_observations=sum("effect_ok" not in r for r in observed))
        for key in ("first_ms", "effect_ms", "duration_ms", "cpu_ms", "press_frame_age_ms"):
            sample = successful if key == "effect_ms" else observed
            counts[key] = timing_summary([r[key] for r in sample if r.get(key) is not None])
        groups[scene + "/" + variant] = counts
    return groups


def execute(window, scene, variant, valid):
    from . import sky_controls, sky_gesture, sky_pointer
    from .dexter import GestureDexter
    from .sky_agent import Action
    from .vision import Vision
    from .win_ui import require, title

    class StatusGesture(GestureDexter):
        def gesture(self, *args, **kwargs):
            kwargs["single_click"] = None
            return super().gesture(*args, **kwargs)

    vision = Vision()
    try:
        if variant in ("hybrid", "uia"):
            source = sky_controls.Accessible()
            buttons = [e for e in sky_controls.observe(window, valid, source)
                       if e.role == "button" and e.public == "START"]
            require(len(buttons) == 1, "Не найдена кнопка задания")
            command = Action(action="click", id=1, target="the green START button")
            return sky_controls.execute(window, valid, source, command, buttons[0],
                                        vision if variant == "hybrid" else None, title(window.hwnd))
        if variant in ("locate", "stream"):
            vision.stream_fps = 15 if variant == "stream" else 0
            return sky_pointer.point(window, vision, "the green START button", valid)
        if variant == "status":
            vision.gestures = StatusGesture()
        instruction = "Scroll down using the mouse wheel over the list of reports" if variant == "wheel" else TARGETS[scene]
        return sky_gesture.perform(window, vision, instruction, valid)
    finally:
        vision.close()


def manifest(args, window):
    from .bench_revision import working_hash
    from .win_ui import user

    try:
        gpu = subprocess.check_output(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                                      creationflags=subprocess.CREATE_NO_WINDOW, text=True, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        gpu = None
    return dict(**vars(args), gpu=gpu, python=platform.python_version(), desktop=working_hash(),
                fixture_sha256=sha256(FIXTURE.read_bytes()).hexdigest(),
                runner_sha256=sha256(Path(__file__).read_bytes()).hexdigest(),
                screen=[user.GetSystemMetrics(0), user.GetSystemMetrics(1)], dpi=user.GetDpiForWindow(window.hwnd),
                window=window.client_box(), input="windows", planner_calls=0, tokens=0,
                model="Dexter-1-0.8B", sdk="0.1.2", warmup="running server, fresh task per trial")


@contextmanager
def observe_escape():
    from .win_ui import watch_escape

    done = Event()
    watcher = Thread(target=watch_escape, args=(done,), daemon=True)
    watcher.start()
    try:
        yield
    finally:
        done.set()
        watcher.join()


@contextmanager
def record_attempt(output, rows, row):
    try:
        yield
    except (Exception, KeyboardInterrupt, asyncio.CancelledError) as error:
        row.update(ok=False, interrupted=True, fatal=type(error).__name__)
        row.setdefault("error", type(error).__name__)
        raise
    finally:
        rows.append(row)
        with (output / "rows.jsonl").open("a", encoding="utf-8") as file:
            print(json.dumps(row, ensure_ascii=False), file=file)
        (output / "summary.json").write_text(json.dumps(summary(rows), ensure_ascii=False, indent=2), encoding="utf-8")


async def run(args):
    from playwright.async_api import async_playwright

    from . import sky_metrics, skydrive
    from .bench_sky_frames import Memory
    from .server import worker
    from .win_ui import cursor, foreground, guard, require, stopped, title, user
    from .window import windows

    output = Path("output/desktop") / datetime.now().strftime("gestures-%Y%m%d-%H%M%S-%f")
    output.mkdir(parents=True)
    print(output, flush=True)
    rows = []
    seen = set()
    async with async_playwright() as pw:
        before = {w["hwnd"] for w in await worker(windows)}
        browser = await skydrive.launch(pw.chromium, True)
        try:
            page = await browser.new_page(no_viewport=True)
            page.set_default_timeout(4000)
            url = FIXTURE.resolve().as_uri()
            await page.goto(url + "?mode=single&seed=0&id=warmup")
            await asyncio.sleep(.35)
            candidates = [w["hwnd"] for w in await worker(windows)
                          if w["hwnd"] not in before and w["title"].startswith("Проверка жестов")
                          and w["app"] in ("chrome.exe", "chromium.exe")]
            require(len(candidates) == 1, "Не найдено тестовое окно")
            window = await worker(skydrive.prepare_window, candidates[0])
            window.mask_vision = window.allow_client_render = True
            await asyncio.sleep(.25)
            config = await worker(manifest, args, window)
            (output / "manifest.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
            expected = cursor()
            interval = (user.GetDoubleClickTime() + 40) / 1000

            def valid():
                return (not stopped.is_set() and foreground() == window.hwnd
                        and title(window.hwnd).startswith("Проверка жестов"))

            for scene, seed, variant in cases(args.scenes, args.repeat, args.seed, args.variants):
                guard()
                require(valid() and cursor() == expected, "Фокус или курсор изменился между попытками")
                run_id = uuid4().hex
                row = dict(scene=scene, variant=variant, seed=seed, id=run_id, ok=False)
                with record_attempt(output, rows, row):
                    if variant not in VARIANTS[scene]:
                        row["skipped"] = "unsupported"
                    else:
                        await page.goto(f"{url}?mode={scene}&seed={seed}&id={run_id}")
                        await page.locator("#field[data-result]").wait_for()
                        require(valid() and cursor() == expected, "Пользователь перехватил управление")
                        clock = sky_metrics.Timeline()
                        clock.expected_cursor = expected
                        token = sky_metrics.current.set(clock)
                        start = perf_counter()
                        cpu = process_time()
                        try:
                            clock.mark("step")
                            row["step"] = await worker(execute, window, scene, variant, valid)
                            row["press_frame_age_ms"] = row["step"].get("press_frame_age_ms",
                                                                      row["step"].get("decision_age_ms"))
                        except RuntimeError as err:
                            row["error"] = str(err)[:160]
                            if row["error"].startswith(("Остановлено", "Курсор был перемещён", "Пользователь перехватил")):
                                stopped.set()
                        finally:
                            row["duration_ms"] = round((perf_counter() - start) * 1000, 1)
                            row["cpu_ms"] = round((process_time() - cpu) * 1000, 1)
                            sky_metrics.current.reset(token)
                            row["trace"] = clock.events
                            row["memory"] = Memory.read()
                        await asyncio.sleep(max(.32, interval))
                        expected = clock.expected_cursor
                        row["interrupted"] = not valid() or cursor() != expected or any(
                            user.GetAsyncKeyState(k) & 0x8000 for k in (1, 2, 27))
                        if not page.is_closed() and page.url == f"{url}?mode={scene}&seed={seed}&id={run_id}":
                            field = json.loads(await page.locator("#field").get_attribute("data-result"))
                            row["field"] = field
                            row.update(judge(field, scene, seed, run_id))
                            row["ok"] = row["effect_ok"] and not row["interrupted"] and "error" not in row
                            key = (scene, variant, row["ok"])
                            if key not in seen and not row["interrupted"]:
                                await page.screenshot(path=output / f"{scene}-{variant}-{seed}.png")
                                seen.add(key)
                        else:
                            row.update(interrupted=True, error="Закрыта или заменена тестовая страница")
                print(seed, scene, variant, row["ok"], row.get("effect_ok"), row.get("duration_ms"),
                      row.get("error", row.get("skipped", "")), flush=True)
                if row.get("interrupted"):
                    return 130
        finally:
            await browser.close()
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenes", nargs="+", choices=TARGETS, required=True)
    parser.add_argument("--variants", nargs="+", choices=sorted({v for group in VARIANTS.values() for v in group}))
    parser.add_argument("--seed", type=seed_int, default=401)
    parser.add_argument("--repeat", type=positive_int, default=20)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.seed + args.repeat - 1 > MAX_SEED:
        parser.error("Seed вне диапазона")
    for group in (args.scenes, args.variants or []):
        if len(set(group)) != len(group):
            parser.error("Нельзя повторять один вариант")
    if args.dry_run:
        for scene, seed, variant in cases(args.scenes, args.repeat, args.seed, args.variants):
            print(scene, seed, variant, "supported" if variant in VARIANTS[scene] else "unsupported")
        return 0
    with observe_escape():
        return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
