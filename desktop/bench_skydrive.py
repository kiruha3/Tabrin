import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from itertools import product
from math import isfinite
from pathlib import Path
from statistics import mean, median

import httpx


MAX_SEED = 2**31 - 1
TARGET_COUNTS = (4, 6, 8, 12)
DEFAULT_TARGET_COUNT = 8
LEGACY_TARGET_COUNT = 4
RUN_URL = "/api/skydrive/run"
GROUP_FIELDS = ("model", "scene", "mode", "engine", "planning", "surface")
LEGACY_METRICS = ("execution_ms", "llm_ms", "total_ms", "tokens", "calls", "input_ms")
METRICS = LEGACY_METRICS + ("first_action_ms", "first_step_ms", "first_token_ms", "steps")
STEP_TIMINGS = ("capture_ms", "input_checks_ms", "send_input_ms")
MOTION_METRICS = ("coverage_pct", "exits", "error")
MOTION_SCENES = ("slider", "path")
DIAGNOSTIC_METRICS = STEP_TIMINGS + MOTION_METRICS
GOALS = {
    "buttons": "Нажми зелёные кнопки 1, 2, 3 и 4 по порядку",
    "canvas": "Нажми зелёные кнопки 1, 2, 3 и 4 по порядку",
    "moving": "Нажми движущиеся зелёные кнопки от 1 до {} по порядку, каждую один раз",
    "stream": "Нажми START после перемещения кнопки",
    "slider": "Drag the green slider handle horizontally to the orange target and release it",
    "path": "Drag the green dot along the path to the orange circle",
}
DEFAULT_ENGINES = dict(buttons="uia", canvas="direct", moving="direct", stream="dexter", slider="direct", path="direct")


def number(value):
    return (type(value) is int and value >= 0) or (type(value) is float and isfinite(value) and value >= 0)


def requested_seed(row):
    return row.get("requested_seed", row.get("seed"))


def field_data(row):
    field = row.get("field")
    return field if isinstance(field, dict) else {}


def seed_status(row):
    expected = requested_seed(row)
    if expected is None:
        return None
    actual = field_data(row).get("seed")
    if actual is None:
        return "missing"
    if type(actual) is not int or actual != expected:
        return "mismatch"
    return "matched"


def expected_pointer(row):
    return row.get("requested_pointer", row.get("pointer")) or "locate"


def pointer_status(row):
    actual = row.get("pointer")
    if actual is None:
        return "missing" if row.get("requested_pointer") is not None else None
    if actual not in ("locate", "gesture") or actual != expected_pointer(row):
        return "mismatch"
    if row.get("engine") != "direct":
        return None
    source = "dexter_gesture" if actual == "gesture" else "dexter"
    steps = row.get("steps")
    if not isinstance(steps, list):
        return "missing"
    sources = [step.get("source") if isinstance(step, dict) else None for step in steps]
    if any(value not in (None, source) for value in sources):
        return "mismatch"
    return "matched" if sources and all(sources) else "missing"


def motion_is_local(row):
    return (row.get("scene") not in MOTION_SCENES
            or (row.get("calls") == [] and row.get("tokens") in (None, 0)
                and all(row.get(name) in (None, 0) for name in ("planner_calls", "decision_calls"))))


def run_tokens(row):
    if row.get("scene") in MOTION_SCENES and motion_is_local(row):
        return 0
    return row.get("tokens")


def valid_target_count(count):
    return type(count) is int and count in TARGET_COUNTS


def reported_target_count(row):
    field = field_data(row)
    if "target_count" not in row and "target_count" not in field:
        return LEGACY_TARGET_COUNT
    count, field_count = row.get("target_count"), field.get("target_count")
    if valid_target_count(count) and valid_target_count(field_count) and count == field_count:
        return count
    return None


def expected_target_count(row):
    if row["scene"] != "moving":
        return None
    count = row["requested_target_count"] if "requested_target_count" in row else reported_target_count(row)
    return count if valid_target_count(count) else None


def target_count_matches(row):
    if row["scene"] != "moving":
        return True
    count = reported_target_count(row)
    return count is not None and count == expected_target_count(row)


def moving_attempt_hits(field, count):
    attempts = field.get("attempts")
    diameter = field.get("diameter_px")
    if (not isinstance(attempts, list) or len(attempts) != count
            or not number(diameter) or not 0 < diameter <= sys.float_info.max):
        return None
    threshold = diameter / 2 + 0.05
    hits = []
    last_ms = 0
    for expected, attempt in enumerate(attempts, 1):
        if (not isinstance(attempt, dict) or "button" not in attempt
                or type(attempt.get("expected")) is not int or attempt["expected"] != expected
                or any(not number(attempt.get(key)) for key in ("ms", "x", "y", "distance_px"))
                or attempt["ms"] < last_ms):
            return None
        button = attempt["button"]
        if button is not None and (type(button) is not int or not 1 <= button <= count):
            return None
        hit = button == expected
        if hit and attempt["distance_px"] > threshold:
            return None
        hits.append(hit)
        last_ms = attempt["ms"]
    return hits


def moving_hits_verified(field, steps, count):
    order = field.get("order")
    if (len(steps) != count or any(step["verified"] is not True for step in steps)
            or order != list(range(1, count+1)) or any(type(button) is not int for button in order)
            or type(field.get("misses")) is not int):
        return False
    hits = moving_attempt_hits(field, count)
    return hits is not None and all(hits)


def verified_run(row):
    field = field_data(row)
    steps = row.get("steps")
    return (row.get("ok") is True and not row.get("benchmark_error") and not stopped(row)
            and seed_status(row) in (None, "matched")
            and pointer_status(row) in (None, "matched") and motion_is_local(row)
            and field.get("ok") is True and field.get("misses") == 0
            and isinstance(steps, list) and all(isinstance(step, dict) and step.get("verified") for step in steps)
            and target_count_matches(row)
            and (row["scene"] != "moving"
                 or (row.get("completed", True) is True and moving_hits_verified(field, steps, expected_target_count(row)))))


def run_metrics(row):
    metrics = {name: row.get(name) for name in METRICS}
    metrics["tokens"] = run_tokens(row)
    for name in ("calls", "steps"):
        items = row.get(name)
        metrics[name] = len(items) if isinstance(items, list) else None
    steps = row.get("steps")
    if isinstance(steps, list):
        durations = [step.get("ms") for step in steps]
        if all(map(number, durations)):
            metrics["input_ms"] = sum(durations)
    return {name: value for name, value in metrics.items() if number(value)}


def diagnostics(row):
    seed = seed_status(row)
    if (row.get("reported") or pointer_status(row) not in (None, "matched")
            or seed == "mismatch" or not motion_is_local(row)):
        return {}
    metrics = {}
    steps = row.get("steps")
    if isinstance(steps, list) and all(isinstance(step, dict) for step in steps):
        for name in STEP_TIMINGS:
            values = [step.get(name) for step in steps]
            if values and all(map(number, values)):
                metrics[name] = sum(values)
    if row["scene"] in MOTION_SCENES and seed in (None, "matched"):
        field = field_data(row)
        metrics.update({name: field[name] for name in MOTION_METRICS if number(field.get(name))})
    return metrics


def p95(values):
    index = (len(values) - 1) * .95
    lower = int(index)
    return values[lower] + (values[min(lower+1, len(values)-1)] - values[lower]) * (index-lower)


def stopped(row):
    flags = ("cancelled", "canceled", "stopped")
    if any(row.get(flag) is True for flag in flags) or row.get("error_code") in flags:
        return True
    message = str(row.get("error", ""))
    if message.startswith(("Пользователь перехватил управление", "Курсор был перемещён")):
        return True
    return (message.startswith(("Остановлено", "Задача остановлена"))
            and not message.startswith(("Остановлено или ", "Задача остановлена или ")))


def failure_reason(row):
    if stopped(row):
        return "stopped"
    if row.get("benchmark_error"):
        return row["benchmark_error"]
    if row.get("ok") is not True:
        return row.get("error_code") or row.get("error") or "run_failed"
    seed_check = seed_status(row)
    if seed_check not in (None, "matched"):
        return "seed_" + seed_check
    pointer_check = pointer_status(row)
    if pointer_check not in (None, "matched"):
        return "pointer_" + pointer_check
    if not motion_is_local(row):
        return "motion_llm_unverified"
    if not target_count_matches(row):
        return "target_count_mismatch"
    return "unverified"


def hit_rate(hits, attempts):
    return dict(hits=hits, attempts=attempts, rate=hits/attempts if attempts else None)


def summarize_moving(runs, count):
    completed = incomplete = first_hits = remaining_hits = remaining_attempts = 0
    first_ms, remaining_ms = [], []
    for row in runs:
        if row.get("completed") is not True:
            incomplete += 1
            continue
        if (not target_count_matches(row) or row.get("benchmark_error") or row.get("reported")
                or stopped(row) or pointer_status(row) == "mismatch"):
            continue
        hits = moving_attempt_hits(field_data(row), count)
        if hits is None:
            continue
        completed += 1
        first_hits += hits[0]
        remaining_hits += sum(hits[1:])
        remaining_attempts += len(hits)-1
        steps = row.get("steps")
        if isinstance(steps, list) and len(steps) == count:
            for index, step in enumerate(steps):
                if isinstance(step, dict) and number(step.get("ms")):
                    times = first_ms if index == 0 else remaining_ms
                    times.append(step["ms"])
    return dict(completed=completed, incomplete=incomplete, invalid_completed=len(runs)-completed-incomplete,
                hit_rate=dict(overall=hit_rate(first_hits+remaining_hits, completed+remaining_attempts),
                              first=hit_rate(first_hits, completed),
                              remaining=hit_rate(remaining_hits, remaining_attempts)),
                step_ms={group: dict(mean=round(mean(values), 1) if values else None, samples=len(values))
                         for group, values in (("first", first_ms), ("remaining", remaining_ms))})


def summarize(rows):
    groups = {}
    seen_moving = set()
    duplicates = Counter()
    for row in rows:
        key = (row["model"], row["scene"], row["mode"], row["engine"],
               row.get("planning", "batch"), row.get("surface", "windows"), expected_pointer(row),
               expected_target_count(row))
        group = groups.setdefault(key, [])
        if row["scene"] == "moving" and not row.get("skip_reason"):
            run_id = field_data(row).get("run_id")
            if isinstance(run_id, str) and run_id:
                if run_id in seen_moving:
                    duplicates[key] += 1
                    continue
                seen_moving.add(run_id)
        group.append(row)
    result = []
    for key, group in groups.items():
        runs = [row for row in group if not row.get("skip_reason")]
        matching_runs = [row for row in runs if target_count_matches(row)]
        valid = []
        errors = Counter()
        for row in runs:
            if verified_run(row):
                valid.append(row)
            else:
                errors[failure_reason(row)] += 1
        metrics = [run_metrics(row) for row in valid]
        samples = {name: sorted(row[name] for row in metrics if name in row) for name in METRICS}
        medians = {name: round(median(samples[name]), 1) if len(samples[name]) == len(valid) else None
                   for name in LEGACY_METRICS} if valid else {}
        measured = [diagnostics(row) for row in matching_runs]
        samples.update({name: sorted(row[name] for row in measured if name in row) for name in DIAGNOSTIC_METRICS})
        token_samples = [value for value in map(run_tokens, matching_runs) if number(value)]
        total_tokens = sum(token_samples) if runs and len(token_samples) == len(runs) else None
        miss_samples = [field_data(row).get("misses") for row in matching_runs]
        miss_samples = [value for value in miss_samples if number(value)]
        seed_checks = Counter(seed_status(row) for row in runs)
        pointer_checks = Counter(pointer_status(row) for row in runs)
        precision = dict.fromkeys(DIAGNOSTIC_METRICS, 3)
        seeded = {requested_seed(row) is not None for row in group}
        seed_policy = "mixed" if len(seeded) > 1 else "seeded" if True in seeded else "unseeded"
        dimensions = dict(zip(GROUP_FIELDS + ("pointer",), key))
        moving = dimensions["scene"] == "moving"
        if moving:
            seed_policy = "random_unpaired"
            dimensions["target_count"] = key[-1]
        summary = dict(dimensions, runs=len(runs), verified=len(valid),
                           seed_policy=seed_policy,
                           failed=len(runs)-len(valid), errors=dict(errors), skipped=len(group)-len(runs),
                           skip_reasons=dict(Counter(row["skip_reason"] for row in group if row.get("skip_reason"))),
                           success_rate=len(valid)/len(runs) if runs else None,
                           misses=sum(miss_samples) if miss_samples else None, miss_samples=len(miss_samples),
                           seed_checks={status: seed_checks[status] for status in ("matched", "missing", "mismatch")},
                           pointer_checks={status: pointer_checks[status] for status in ("matched", "missing", "mismatch")},
                           stream_fallbacks=sum(row.get("stream_fallback") is True for row in runs),
                           medians=medians,
                           p50={name: round(median(values), precision.get(name, 1)) if values else None
                                for name, values in samples.items()},
                           p95={name: round(p95(values), precision.get(name, 1)) if values else None
                                for name, values in samples.items()},
                           samples={name: len(values) for name, values in samples.items()},
                           total_tokens=total_tokens, known_token_runs=len(token_samples),
                           tokens_per_verified=round(total_tokens/len(valid), 1) if valid and total_tokens is not None
                           else None)
        if moving:
            summary["duplicates"] = duplicates[key]
            summary["moving"] = summarize_moving(runs, key[-1])
        result.append(summary)
    return result


def build_cases(args):
    moving_goal = GOALS["moving"].format(args.target_count)
    groups = []
    for scene in args.scenes:
        motion = scene in MOTION_SCENES
        default_engine = "direct" if scene == "buttons" and args.pointers else DEFAULT_ENGINES[scene]
        engines = ("dexter",) if args.dexter else args.engines or (default_engine,)
        pointers = tuple(dict.fromkeys(args.pointers)) if args.pointers else ("gesture" if motion else None,)
        models = args.models[:1] if motion else args.models
        modes = args.modes[:1] if motion else args.modes
        groups.extend((scene, *group) for group in product(models, modes, engines, args.surfaces, pointers))
    for index in range(args.repeat):
        order = 1 if index % 2 == 0 else -1
        seed = (args.seed + index) % (MAX_SEED + 1)
        for scene, model, mode, engine, surface, pointer in groups[::order]:
            for planning in args.plannings[::order]:
                goal = moving_goal if scene == "moving" else GOALS[scene]
                task = dict(goal=args.goal or goal, model=model, scene=scene, mode=mode, engine=engine,
                            surface=surface, planning=planning)
                if scene == "moving":
                    task["target_count"] = args.target_count
                else:
                    task["seed"] = seed
                if pointer is not None:
                    task["pointer"] = pointer
                yield task
    if args.stream:
        yield dict(goal=args.goal or GOALS["stream"], model=args.models[0], scene="stream", mode="batch",
                   engine="dexter", surface="windows", planning="batch", seed=args.seed)


def skip_reason(task):
    scene, engine = task.get("scene", "buttons"), task.get("engine", "uia")
    surface, pointer = task.get("surface", "windows"), task.get("pointer")
    if scene in MOTION_SCENES:
        if (engine, surface, pointer) != ("direct", "windows", "gesture"):
            return "motion_requires_windows_direct_gesture"
        if task.get("planning") == "stream":
            return "motion_requires_batch_planning"
    if pointer is not None and (engine != "direct" or surface != "windows"):
        return "pointer_requires_windows_direct"
    if surface == "browser" and scene not in ("canvas", "moving"):
        return "browser_requires_canvas"
    if scene == "canvas" and engine != "direct":
        return "canvas_requires_direct"
    if "target_count" in task:
        if scene != "moving":
            return "target_count_requires_moving"
        if not valid_target_count(task["target_count"]):
            return "invalid_target_count"
    if scene == "moving":
        if engine != "direct":
            return "moving_requires_direct"
        if task.get("seed") is not None:
            return "moving_requires_unseeded"
    if scene == "stream" and engine != "dexter":
        return "moving_target_requires_dexter"
    if task.get("planning") == "stream" and engine != "direct":
        return "stream_planning_requires_direct"
    return None


def write_results(output, rows):
    for name, data in (("runs", rows), ("summary", summarize(rows))):
        target = output / (name + ".json")
        pending = target.with_suffix(".tmp")
        pending.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(target)


def compare(client, cases, output):
    rows = []
    defaults = dict(scene="buttons", engine="uia", mode="batch", planning="batch", surface="windows")
    for index, task in enumerate(cases, 1):
        key = {name: task.get(name, defaults.get(name)) for name in GROUP_FIELDS}
        details = dict(key, run_index=index, requested_seed=task.get("seed"), requested_pointer=task.get("pointer"))
        if task.get("scene") == "moving" and "target_count" in task:
            details["requested_target_count"] = task["target_count"]
        reason = skip_reason(task)
        if reason:
            row = dict(details, ok=False, skip_reason=reason)
        else:
            try:
                response = client.post(RUN_URL, json=task).raise_for_status().json()
                if not isinstance(response, dict) or (type(response.get("ok")) is not bool and not stopped(response)):
                    raise ValueError("Invalid benchmark response")
            except KeyboardInterrupt:
                rows.append(dict(details, ok=False, stopped=True))
                write_results(output, rows)
                raise
            except (httpx.HTTPError, ValueError) as error:
                reason = (f"http_{error.response.status_code}" if isinstance(error, httpx.HTTPStatusError)
                          else type(error).__name__)
                rows.append(dict(details, ok=False, benchmark_error=reason))
                write_results(output, rows)
                raise RuntimeError(f"Замер прерван ({reason}). Результаты сохранены") from None
            row = dict(response, **details)
            mismatches = {name: response.get(name, defaults.get(name)) for name in key
                          if response.get(name, defaults.get(name)) != key[name]}
            if mismatches:
                row["reported"] = mismatches
                if response.get("ok") is True:
                    row["benchmark_error"] = "configuration_mismatch"
        rows.append(row)
        write_results(output, rows)
        verified = verified_run(row)
        status = row.get("skip_reason") or ("verified" if verified else failure_reason(row))
        print(index, row["model"], row["scene"], row["mode"], row["planning"], row["surface"], expected_pointer(row),
              status, row.get("first_action_ms"), run_tokens(row), flush=True)
        if stopped(row):
            break
    return rows


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("должно быть положительным целым")
    return value


def seed_int(text):
    value = int(text)
    if not 0 <= value <= MAX_SEED:
        raise argparse.ArgumentTypeError(f"seed должен быть в диапазоне 0..{MAX_SEED}")
    return value


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Сравнение планирования и ввода Skydrive на тестовых сценах")
    parser.add_argument("--port", type=int, default=8094)
    parser.add_argument("--repeat", type=positive_int, default=1, help="число повторов каждой комбинации")
    parser.add_argument("--seed", type=seed_int, default=0, help="первый seed раскладки (по умолчанию 0)")
    parser.add_argument("--models", nargs="+", default=["gpt-6-luna", "gpt-6.2-sol"])
    parser.add_argument("--modes", nargs="+", choices=["single", "batch"], default=["batch", "single"])
    parser.add_argument("--plannings", "--planning", nargs="+", choices=["batch", "stream"], default=["batch"])
    parser.add_argument("--scenes", "--scene", nargs="+", choices=GOALS, default=["buttons"])
    parser.add_argument("--target-count", type=int, choices=TARGET_COUNTS, default=DEFAULT_TARGET_COUNT,
                        help="число целей для moving (по умолчанию %(default)s)")
    parser.add_argument("--goal", help="текст задания для всех запросов серии")
    engines = parser.add_mutually_exclusive_group()
    engines.add_argument("--engines", "--engine", nargs="+", choices=["uia", "dexter", "direct"])
    engines.add_argument("--dexter", action="store_true", help="сокращение для --engines dexter")
    parser.add_argument("--surfaces", "--surface", nargs="+", choices=["windows", "browser"], default=["windows"])
    parser.add_argument("--pointers", nargs="+", choices=["locate", "gesture"],
                        help="режимы прямого ввода Windows, для slider и path используется gesture")
    parser.add_argument("--stream", action="store_true", help="добавить один замер сцены с перемещением START")
    parser.add_argument("--dry-run", action="store_true", help="вывести список запросов без запуска")
    args = parser.parse_args(argv)
    if args.goal is not None:
        args.goal = args.goal.strip()
        if not 1 <= len(args.goal) <= 800:
            parser.error("--goal должен содержать от 1 до 800 символов")
    return args


def main(argv=None):
    args = parse_args(argv)
    cases = build_cases(args)
    if "moving" in args.scenes:
        print("moving: случайные траектории для каждой попытки, без seed и пар по траекториям", file=sys.stderr)
    if args.dry_run:
        for task in cases:
            reason = skip_reason(task)
            print(json.dumps(dict(task, skip_reason=reason) if reason else task, ensure_ascii=False))
        return 0
    base = f"http://127.0.0.1:{args.port}"
    output = Path("output/desktop") / datetime.now().strftime("skydrive-%Y%m%d-%H%M%S-%f")
    output.mkdir(parents=True)
    print(output, flush=True)
    headers = {"Origin": base, "Sec-Fetch-Site": "same-origin", "X-Tabrin-Panel": "desktop"}
    try:
        with httpx.Client(base_url=base, headers=headers, trust_env=False, timeout=100) as client:
            rows = compare(client, cases, output)
    except KeyboardInterrupt:
        return 130
    except RuntimeError as error:
        print(error, flush=True)
        return 1
    return 130 if rows and stopped(rows[-1]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
