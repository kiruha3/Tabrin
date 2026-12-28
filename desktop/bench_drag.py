import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from datetime import datetime
from hashlib import sha256
from math import dist
from pathlib import Path
from statistics import median
from threading import local
from unittest.mock import patch

from . import bench_skydrive as bench


OUTPUT_ROOT = Path("output/desktop")
SCENES = ("slider", "path")
INSTRUCTIONS = {
    "slider": {
        "A": bench.GOALS["slider"],
        "B": ("Press and hold the left mouse button on the green slider handle. "
              "Move horizontally to the orange target while holding it. "
              "Stop on the target while still holding. Release in place exactly once."),
    },
    "path": {
        "A": bench.GOALS["path"],
        "B": ("Press and hold the left mouse button on the green dot. "
              "Move along the path to the orange circle while holding it, following every visible bend. "
              "Stop on the target while still holding. Release in place exactly once."),
    },
}


def schedule(seeds, scenes):
    return [(scene, seed, variant) for i, seed in enumerate(seeds) for scene in scenes
            for variant in ("AB" if i % 2 == 0 else "BA")]


def command_data(command):
    return dict(xy=[command.position.x, command.position.y], left=command.left_down,
                right=command.right_down, ticks=command.scroll_ticks)


@contextmanager
def observe_releases(row):
    from vla_client.screen import MousePolicy, norm_to_screen
    from .dexter_stream import GesturePointer, StreamPlayer

    active = local()
    execute = StreamPlayer.execute
    decide = MousePolicy.decide
    apply = GesturePointer.apply

    def track_step(player, intent):
        active.player = player
        active.release = None
        try:
            return execute(player, intent)
        finally:
            active.player = active.release = None

    def track_policy(policy, intent, target):
        decision = decide(policy, intent, target)
        player = getattr(active, "player", None)
        if decision.released and player is not None and policy is player.policy:
            try:
                frame = player.playing_frame
                step = next(s for s in player.steps if s.start <= frame < s.end)
                index = frame - step.start
                raw = step.source.rows[index]
                position = norm_to_screen(raw[0], raw[1], target)
                previous = player.commanded
                active.release = dict(
                    frame_id=frame, read_frame_id=step.source.read_frame_id, row_index=index,
                    display=[target.x, target.y, target.w, target.h],
                    model_row=list(raw), model_xy=[position.x, position.y],
                    intent_xy_norm=[intent.x_norm, intent.y_norm],
                    previous_xy=[previous.x, previous.y] if previous else None,
                    released=sorted(button.value for button in decision.released),
                    policy=command_data(decision.command), sdk=None, acknowledged=False,
                )
                row["releases"].append(active.release)
            except Exception as error:
                row["probe_error"] = type(error).__name__
        return decision

    def track_output(pointer, command):
        release = getattr(active, "release", None)
        if release is None or pointer is not active.player.mouse:
            return apply(pointer, command)
        try:
            release["sdk"] = command_data(command)
            release["shift_px"] = round(dist(release["policy"]["xy"], release["sdk"]["xy"]), 3)
        except Exception as error:
            row["probe_error"] = type(error).__name__
        result = apply(pointer, command)
        release["acknowledged"] = True
        return result

    with (
        patch.object(StreamPlayer, "execute", track_step),
        patch.object(MousePolicy, "decide", track_policy),
        patch.object(GesturePointer, "apply", track_output),
    ):
        yield


def field_matches(row):
    field = bench.field_data(row)
    return (row.get("reported_scene", row["scene"]) == row["scene"] == field.get("mode")
            and bench.seed_status(row) == "matched")


def page_effect(row):
    field = bench.field_data(row)
    if not field_matches(row) or type(field.get("ok")) is not bool:
        return None
    if not field["ok"]:
        return False
    if (field.get("misses") != 0 or not bench.number(field.get("pressed_ms"))
            or not bench.number(field.get("released_ms")) or field["released_ms"] < field["pressed_ms"]):
        return False
    if row["scene"] == "slider":
        return (all(type(field.get(k)) is int and 0 <= field[k] <= 100 for k in ("value", "goal", "error"))
                and abs(field["value"] - field["goal"]) == field["error"] <= 1)
    return all(bench.number(field.get(k)) and 95 <= field[k] <= 100 for k in ("inside_pct", "coverage_pct"))


INTERRUPTION_CODES = {
    "user_takeover", "desktop_unavailable", "display_changed", "foreground_changed", "pinned_window_changed",
}
INTERRUPTION_MESSAGES = (
    "перехват", "курсор был перемещён", "не удалось проверить курсор", "состояние клавиш",
    "отпустите кнопки мыши", "управление остановлено", "остановлено по esc", "управление уже занято",
    "не удалось получить управление", "windows не подтвердила событие мыши", "нет доступа к рабочему столу",
    "потеряло фокус", "нет фокуса стенда", "проверьте окно и фокус", "верните выбранное окно на передний план",
    "окно стенда недоступно", "не найдено единственное новое окно стенда", "окно больше недоступно",
    "окно сменилось или закрыто", "окно не отвечает", "окно перекрыто", "перекрывает другое окно",
    "появился слой поверх окна", "видимость окна", "порядок окон", "форму окна",
    "масштаб окна", "масштаб кадра", "границы окна", "нет границ окна", "размер окна",
    "границы кадра", "размер кадра dexter изменился", "размер снимка не соответствует области",
    "окно изменилось до передачи кадра", "изменились условия захвата окна", "окно вернуло пустой кадр",
    "доступ отозван", "доступ к кадрам отозван", "доступ к потоку отозван",
)


def interrupted(row):
    if bench.stopped(row) or row.get("interrupted") is True or row.get("error_code") in INTERRUPTION_CODES:
        return True
    message = str(row.get("error", "")).casefold()
    return message in INTERRUPTION_CODES or any(reason in message for reason in INTERRUPTION_MESSAGES)


def verified(row):
    steps = row.get("steps") or []
    return (not interrupted(row) and not row.get("fatal") and not row.get("error") and page_effect(row) is True
            and row.get("surface") == "windows" and row.get("engine") == "direct"
            and row.get("pointer") == "gesture" and bench.verified_run(row)
            and len(steps) == 1 and steps[0].get("action") == "gesture"
            and steps[0].get("presses") == 1 and steps[0].get("right_presses") == 0
            and steps[0].get("scroll_ticks") == 0)


def distribution(values):
    sample = [v for v in values if bench.number(v)]
    return dict(n=len(sample), median=round(median(sample), 3) if sample else None)


def group(rows):
    fields = [r["field"] for r in rows if field_matches(r)]
    left = [u for r in rows for u in r["releases"] if "left" in u["released"]]
    releases = [u for u in left if "shift_px" in u]
    return dict(
        attempts=len(rows), successes=sum(verified(r) for r in rows),
        page_successes=sum(page_effect(r) is True for r in rows),
        page_unknown=sum(page_effect(r) is None for r in rows),
        interrupted=sum(interrupted(r) for r in rows),
        errors=Counter(r["error"] for r in rows if r.get("error")),
        probe_errors=sum(bool(r.get("probe_error")) for r in rows),
        missing_up=sum(not any("left" in u["released"] for u in r["releases"]) for r in rows),
        left_ups=len(left), sdk_ups=len(releases), acknowledged_ups=sum(u["acknowledged"] for u in left),
        model_to_policy_changed_xy=sum(u["model_xy"] != u["policy"]["xy"] for u in left),
        sdk_changed_xy=sum(u["shift_px"] > 0 for u in releases),
        sdk_reused_previous=sum(u["shift_px"] > 0 and u["sdk"]["xy"] == u["previous_xy"] for u in releases),
        sdk_shift_px=distribution(u["shift_px"] for u in releases),
        metrics={key: distribution(f.get(key) for f in fields)
                 for key in ("error", "coverage_pct", "inside_pct", "exits", "drag_ms")},
    )


def summarize(rows, seeds, scenes):
    indexed = {}
    for row in rows:
        key = row["scene"], row["requested_seed"], row["variant"]
        if key in indexed or key[0] not in scenes or key[1] not in seeds or key[2] not in ("A", "B"):
            raise ValueError("Повтор или посторонняя попытка")
        indexed[key] = row
    summary = {}
    for scene in scenes:
        outcomes = Counter()
        incomplete = []
        untouched = []
        keys = ("initial", "goal") if scene == "slider" else ("amplitude",)
        for seed in seeds:
            pair = [indexed.get((scene, seed, variant)) for variant in "AB"]
            if not any(pair):
                untouched.append(seed)
                continue
            missing = [v for v, r in zip("AB", pair) if r is None or interrupted(r)
                       or r.get("fatal") or page_effect(r) is None]
            if missing:
                incomplete.append(dict(seed=seed, missing_or_interrupted=missing))
                continue
            a, b = pair
            if any(a["field"].get(k) is None or a["field"][k] != b["field"].get(k) for k in keys):
                incomplete.append(dict(seed=seed, layout_mismatch=True))
                continue
            outcome = {(True, True): "both", (True, False): "A_only",
                       (False, True): "B_only", (False, False): "neither"}
            outcomes[outcome[verified(a), verified(b)]] += 1
        summary[scene] = dict(
            planned_pairs=len(seeds), complete_pairs=sum(outcomes.values()), outcomes=outcomes,
            incomplete_count=len(incomplete), incomplete_pairs=incomplete,
            unstarted_count=len(untouched), unstarted_seeds=untouched,
            variants={v: group([r for r in rows if r["scene"] == scene and r["variant"] == v]) for v in "AB"},
        )
    return summary


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


async def series(folder, seeds, scenes, attempt, stop):
    rows = []
    summary = folder / "summary.json"

    def checkpoint(status, current=None):
        save(summary, dict(status=status, current=current, attempts=len(rows),
                           scenes=summarize(rows, seeds, scenes)))

    checkpoint("running")
    for scene, seed, variant in schedule(seeds, scenes):
        if stop():
            checkpoint("interrupted")
            return 130
        row = dict(scene=scene, requested_seed=seed, requested_pointer="gesture",
                   variant=variant, instruction=INSTRUCTIONS[scene][variant], releases=[])
        checkpoint("running", row)
        try:
            result = await attempt(row)
            row["reported_scene"] = result.get("scene")
            for key in ("ok", "field", "steps", "error", "error_code", "surface", "engine", "pointer", "calls",
                        "tokens", "planner_calls", "decision_calls", "dexter_calls", "total_ms", "input_sent",
                        "task_id", "cancelled", "canceled", "stopped", "interrupted"):
                if key in result:
                    row[key] = result[key]
            row["interrupted"] = interrupted(row) or stop()
        except (KeyboardInterrupt, asyncio.CancelledError):
            row.update(interrupted=True, error="Остановлено вручную")
            raise
        except Exception as error:
            row.update(fatal=type(error).__name__, error=type(error).__name__)
            raise
        finally:
            row.update(effect_ok=page_effect(row), accepted=verified(row))
            rows.append(row)
            with (folder / "rows.jsonl").open("a", encoding="utf-8") as journal:
                print(json.dumps(row, ensure_ascii=False, allow_nan=False), file=journal)
            checkpoint("interrupted" if interrupted(row) else "failed" if row.get("fatal") else "running")
        print(scene, seed, variant, row["accepted"], row["effect_ok"], row.get("error", ""), flush=True)
        if interrupted(row):
            return 130
    checkpoint("finished")
    return 0


async def run(args):
    if os.getenv("TABRIN_DEXTER") != "1":
        raise RuntimeError("Нужен TABRIN_DEXTER=1 и уже запущенный локальный Dexter")
    from playwright.async_api import async_playwright
    from vla_client import screen, session
    from . import sky_gesture, sky_metrics, sky_provider, skydrive, win_ui
    from .bench_gestures import observe_escape

    folder = OUTPUT_ROOT / datetime.now().strftime("drag-%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    root = Path(__file__).parent
    files = [root / name for name in (
        "bench_drag.py", "bench.js", "bench.html", "bench_skydrive.py", "dexter.py", "dexter_stream.py",
        "sky_gesture.py", "sky_frames.py", "sky_frame_access.py", "skydrive.py",
    )] + [Path(screen.__file__), Path(session.__file__)]
    save(folder / "manifest.json", dict(
        python=sys.version, port=args.port, instructions=INSTRUCTIONS, scenes=args.scenes, seeds=args.seeds,
        schedule=schedule(args.seeds, args.scenes),
        coordinates="xy: SDK pixels, display: x/y/w/h, model_row: x_norm/y_norm/left/right/scroll",
        sha256={path.name: sha256(path.read_bytes()).hexdigest() for path in files},
    ))
    origin = f"http://127.0.0.1:{args.port}"
    expected = win_ui.cursor()
    performing = False

    def stop():
        if win_ui.stopped.is_set() or win_ui.user.GetAsyncKeyState(27) & 0x8000:
            return True
        return not performing and (win_ui.cursor() != expected or any(
            win_ui.user.GetAsyncKeyState(key) & 0x8000 for key in (1, 2, 16, 17, 18, 91, 92)
        ))

    async def disconnected():
        return stop()

    async def worker(func, *params):
        nonlocal expected, performing
        gesture = func is sky_gesture.perform
        if gesture:
            if stop():
                win_ui.stopped.set()
                raise RuntimeError("Пользователь перехватил управление")
            performing = True
        future = asyncio.get_running_loop().run_in_executor(pool, copy_context().run, func, *params)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            win_ui.stopped.set()
            await asyncio.gather(future, return_exceptions=True)
            raise
        finally:
            if gesture:
                timeline = sky_metrics.current.get()
                if timeline is not None and timeline.expected_cursor is not None:
                    expected = timeline.expected_cursor
                performing = False

    async def attempt(row):
        task = skydrive.Task(goal=row["instruction"], scene=row["scene"], seed=row["requested_seed"],
                              engine="direct", pointer="gesture", surface="windows")
        with observe_releases(row):
            return await skydrive.run(task, worker, pw.chromium, origin, disconnected)

    with observe_escape(), ThreadPoolExecutor(max_workers=1) as pool:
        async with async_playwright() as pw:
            await sky_provider.startup()
            try:
                return await series(folder, args.seeds, args.scenes, attempt, stop)
            finally:
                await sky_provider.shutdown()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Сравнить инструкции перетаскивания с реальным вводом Windows")
    parser.add_argument("--port", type=int, default=8094)
    parser.add_argument("--seeds", type=bench.seed_int, nargs="+", default=list(range(701, 721)))
    parser.add_argument("--scenes", choices=SCENES, nargs="+", default=list(SCENES))
    parser.add_argument("--dry-run", action="store_true", help="Только показать план, без ввода")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("Неверный порт")
    if len(set(args.seeds)) != len(args.seeds) or len(set(args.scenes)) != len(args.scenes):
        parser.error("Повтор сцены или seed")
    return args


def main():
    args = parse_args()
    if args.dry_run:
        print(json.dumps(dict(instructions=INSTRUCTIONS, schedule=schedule(args.seeds, args.scenes)), indent=2))
        return 0
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
