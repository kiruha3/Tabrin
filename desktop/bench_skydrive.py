import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from itertools import product
from math import isfinite
from pathlib import Path
from statistics import mean, median

import httpx


MAX_SEED = 2**31 - 1
TARGET_COUNTS = (4, 6, 8, 12)
TARGET_RADII = (28, 36, 66)
DEFAULT_TARGET_COUNT = 8
LEGACY_TARGET_COUNT = 4
STREAM_FPS = (5, 10, 15)
DEFAULT_STREAM_FPS = 10
MAX_STREAM_FPS = 15
JOURNEY_REQUIRED = 5
JOURNEY_KINDS = ("advance", "detour", "back", "miss")
JOURNEY_COUNTERS = ("misses", "wrong_turns", "returns", "extra_clicks")
JOURNEY_OUTCOME_LABELS = {
    "first_pass": "С первого раза",
    "off_target_only": "С отклонением",
    "corrected": "С исправлением",
    "corrected_with_off_target": "С исправлением и отклонением от выбора",
}
RUN_URL = "/api/skydrive/run"
GROUP_FIELDS = ("model", "scene", "mode", "engine", "planning", "surface")
LEGACY_METRICS = ("execution_ms", "llm_ms", "total_ms", "tokens", "calls", "input_ms")
BENCH_LATENCIES = ("first_action_ms", "total_ms")
METRICS = LEGACY_METRICS + ("first_action_ms", "first_step_ms", "first_token_ms", "steps")
STEP_TIMINGS = ("capture_ms", "input_checks_ms", "send_input_ms")
MOTION_METRICS = ("coverage_pct", "exits", "error")
MOTION_SCENES = ("slider", "path")
BROWSER_POINTER_SCENES = ("canvas", "moving")
DIAGNOSTIC_METRICS = STEP_TIMINGS + MOTION_METRICS
GOALS = {
    "buttons": "Нажми зелёные кнопки 1, 2, 3 и 4 по порядку",
    "canvas": "Нажми зелёные кнопки 1, 2, 3 и 4 по порядку",
    "journey": "Покажи код для получения оплаченного заказа в пункте выдачи.",
    "moving": "Нажми движущиеся зелёные кнопки от 1 до {} по порядку, каждую один раз",
    "stream": "Нажми START после перемещения кнопки",
    "slider": "Drag the green slider handle horizontally to the orange target and release it",
    "path": "Drag the green dot along the path to the orange circle",
}
DEFAULT_ENGINES = dict(buttons="uia", canvas="direct", journey="direct", moving="direct",
                       stream="dexter", slider="direct", path="direct")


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


def moving_gesture(scene, engine, surface, pointer):
    return (scene, engine, pointer) == ("moving", "direct", "gesture") and surface in ("windows", "browser")


def normalized_fps(value):
    if type(value) is int and 0 <= value <= MAX_STREAM_FPS:
        return value or DEFAULT_STREAM_FPS
    return None


def effective_fps(row):
    if not moving_gesture(row["scene"], row["engine"], row.get("surface", "windows"), expected_pointer(row)):
        return None
    if "stream_fps" not in row:
        return None if "requested_stream_fps" in row else DEFAULT_STREAM_FPS
    return normalized_fps(row["stream_fps"])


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


def configuration_error(row):
    if row.get("reported") or row.get("benchmark_error") == "configuration_mismatch":
        return "configuration_mismatch"
    pointer = pointer_status(row)
    if pointer == "mismatch" or (pointer == "missing" and row.get("ok") is True):
        return "pointer_" + pointer
    if not moving_gesture(row["scene"], row["engine"], row.get("surface", "windows"), expected_pointer(row)):
        return None

    actual = normalized_fps(row.get("stream_fps"))
    requested = normalized_fps(row.get("requested_stream_fps"))
    if ("stream_fps" in row and actual is None or "requested_stream_fps" in row and requested is None
            or actual is not None and requested is not None and actual != requested):
        return "stream_fps_mismatch"
    expected = actual or requested or DEFAULT_STREAM_FPS
    steps = row.get("steps")
    if isinstance(steps, list) and any(
        type(step["fps_limit"]) is not int or step["fps_limit"] != expected
        for step in steps if isinstance(step, dict) and "fps_limit" in step
    ):
        return "fps_limit_mismatch"
    return None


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
    if valid_target_count(count):
        if row.get("field") is None or (valid_target_count(field_count) and count == field_count):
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


def moving_diameter(row):
    if row["scene"] != "moving":
        return None
    requested = row.get("requested_target_radius", row.get("target_radius"))
    if type(requested) is int and requested in TARGET_RADII:
        return 2 * requested
    diameter = field_data(row).get("diameter_px")
    return diameter if number(diameter) and 0 < diameter <= sys.float_info.max else None


def radius_matches(row):
    if row["scene"] != "moving" or ("target_radius" not in row and "requested_target_radius" not in row):
        return True
    radius = row.get("target_radius")
    requested = row.get("requested_target_radius", radius)
    if type(requested) is not int or requested not in TARGET_RADII:
        return False
    no_field = row.get("field") is None and row.get("completed") is not True
    if no_field and "target_radius" not in row:
        return True
    return (type(radius) is int and radius == requested
            and (no_field or field_data(row).get("diameter_px") == 2 * radius))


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


def journey_progress(field):
    progress, required = field.get("progress"), field.get("required")
    if type(progress) is int and type(required) is int and required == JOURNEY_REQUIRED and 0 <= progress <= required:
        return progress
    return None


def journey_off_target(field, steps):
    attempts = field.get("attempts")
    reported = field.get("off_target")
    if (type(reported) is not int or reported < 0 or not isinstance(steps, list)
            or not isinstance(attempts, list) or len(steps) != len(attempts)):
        return None
    advances = off_target = 0
    detour = False
    last_ms = 0
    for step, attempt in zip(steps, attempts):
        if not isinstance(step, dict) or not isinstance(attempt, dict):
            return None
        kind, progress, ms = attempt.get("kind"), attempt.get("progress"), attempt.get("ms")
        label, choice = attempt.get("label"), step.get("choice")
        has_label = isinstance(label, str) and bool(label.strip())
        if (kind not in JOURNEY_KINDS or advances == JOURNEY_REQUIRED
                or (detour and kind not in ("back", "miss")) or (not detour and kind == "back")
                or not number(ms) or ms < last_ms or "label" not in attempt
                or not (label is None or isinstance(label, str)) or has_label != (kind != "miss")
                or not isinstance(choice, str) or not choice.strip()
                or step.get("source") != "dexter" or step.get("verified") is not (kind != "miss")):
            return None
        advances += kind == "advance"
        if type(progress) is not int or progress != advances:
            return None
        if kind != "miss":
            off_target += choice != label
            detour = kind == "detour"
        last_ms = ms
    return off_target if advances == journey_progress(field) and off_target == reported else None


def journey_verified(row, field, steps):
    seed, run_id = field.get("seed"), field.get("run_id")
    return (row.get("verified") is True and row.get("completed") is True
            and journey_progress(field) == JOURNEY_REQUIRED
            and type(seed) is int and 0 <= seed <= MAX_SEED
            and isinstance(run_id, str) and bool(run_id)
            and journey_off_target(field, steps) is not None)


def journey_outcome(row):
    off_target = field_data(row)["off_target"] > 0
    if len(row["steps"]) > JOURNEY_REQUIRED:
        return "corrected_with_off_target" if off_target else "corrected"
    return "off_target_only" if off_target else "first_pass"


def verified_run(row):
    field = field_data(row)
    steps = row.get("steps")
    if (row.get("ok") is not True or row.get("benchmark_error") or stopped(row)
            or seed_status(row) not in (None, "matched") or configuration_error(row)
            or field.get("ok") is not True or not isinstance(steps, list)
            or not all(isinstance(step, dict) for step in steps)):
        return False
    if row["scene"] == "journey":
        return journey_verified(row, field, steps)
    return (motion_is_local(row) and field.get("misses") == 0 and all(step.get("verified") for step in steps)
            and target_count_matches(row) and radius_matches(row)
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


def timing_summary(values):
    values = sorted(values)
    return dict(samples=len(values), p50=round(median(values), 1) if values else None,
                p95=round(p95(values), 1) if values else None)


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
    config_error = configuration_error(row)
    if config_error:
        return config_error
    if row.get("field") is not None and not radius_matches(row):
        return "target_radius_mismatch"
    if row.get("ok") is not True:
        error = row.get("error_code") or row.get("error")
        if error:
            return error
        if row["scene"] == "moving" and row.get("completed") is True and target_count_matches(row):
            hits = moving_attempt_hits(field_data(row), expected_target_count(row))
            if hits is not None and not all(hits):
                return f"{sum(hits)}/{len(hits)}"
        return "run_failed"
    seed_check = seed_status(row)
    if seed_check not in (None, "matched"):
        return "seed_" + seed_check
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
        if (not target_count_matches(row) or not radius_matches(row) or row.get("benchmark_error")
                or stopped(row) or configuration_error(row)):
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
    step_ms = {group: dict(mean=round(mean(values), 1) if values else None, samples=len(values))
               for group, values in (("first", first_ms), ("remaining", remaining_ms))}
    remaining_ms.sort()
    step_ms["remaining"].update(p50=round(median(remaining_ms), 1) if remaining_ms else None,
                                p95=round(p95(remaining_ms), 1) if remaining_ms else None)
    return dict(completed=completed, incomplete=incomplete, invalid_completed=len(runs)-completed-incomplete,
                hit_rate=dict(overall=hit_rate(first_hits+remaining_hits, completed+remaining_attempts),
                              first=hit_rate(first_hits, completed),
                              remaining=hit_rate(remaining_hits, remaining_attempts)),
                step_ms=step_ms)


def summarize_journey(runs, verified):
    observed = [row for row in runs if not row.get("reported") and seed_status(row) != "mismatch"]
    fields = [field_data(row) for row in observed]
    progress = Counter(journey_progress(field) for field in fields)
    outcomes = Counter(journey_outcome(row) for row in verified)
    first_pass = outcomes["first_pass"]
    recovered = len(verified)-first_pass
    counters = {}
    for name in JOURNEY_COUNTERS:
        values = [field[name] for field in fields if type(field.get(name)) is int and field[name] >= 0]
        counters[name] = dict(total=sum(values) if values else None, samples=len(values))
    off_target = [count for row in observed
                  if (count := journey_off_target(field_data(row), row.get("steps"))) is not None]
    counters["off_target"] = dict(total=sum(off_target) if off_target else None, samples=len(off_target))
    return dict(progress=dict(required=JOURNEY_REQUIRED, samples=sum(progress[n] for n in range(JOURNEY_REQUIRED+1)),
                              counts={str(n): progress[n] for n in range(JOURNEY_REQUIRED+1)}),
                first_pass=dict(successes=first_pass, runs=len(runs), rate=first_pass/len(runs) if runs else None),
                recovered=dict(successes=recovered, runs=len(runs), rate=recovered/len(runs) if runs else None),
                outcomes={name: outcomes[name] for name in JOURNEY_OUTCOME_LABELS},
                **counters)


def pair_dimensions(row):
    return (row["model"], row["scene"], row["mode"], row["engine"], row.get("surface", "windows"), expected_pointer(row))


def summarize_pairs(rows):
    groups = defaultdict(dict)
    for row in rows:
        if row.get("pair_id") is not None and not row.get("skip_reason"):
            variants = groups[pair_dimensions(row)].setdefault(row["pair_id"], {})
            variants.setdefault(row["planning"], row)
    result = {}
    for key, pairs in groups.items():
        complete = [pair for pair in pairs.values() if {"batch", "stream"} <= pair.keys()]
        verified = [pair for pair in complete if all(verified_run(row) for row in pair.values())]
        deltas = {}
        for name in BENCH_LATENCIES:
            deltas[name] = timing_summary(pair["stream"][name] - pair["batch"][name] for pair in verified
                                          if all(number(row.get(name)) for row in pair.values()))
        result[key] = dict(started=len(pairs), complete=len(complete), incomplete=len(pairs)-len(complete),
                           both_verified=len(verified),
                           batch_first=sum(next(iter(pair)) == "batch" for pair in complete),
                           stream_first=sum(next(iter(pair)) == "stream" for pair in complete),
                           stream_minus_batch_ms=deltas)
    return result


def summarize(rows):
    groups = {}
    pair_rows = []
    seen_runs = set()
    duplicates = Counter()
    for row in rows:
        key = (row["model"], row["scene"], row["mode"], row["engine"],
               row.get("planning", "batch"), row.get("surface", "windows"), expected_pointer(row),
               expected_target_count(row), effective_fps(row), moving_diameter(row))
        group = groups.setdefault(key, [])
        if row["scene"] in ("moving", "journey") and not row.get("skip_reason"):
            run_id = field_data(row).get("run_id")
            if isinstance(run_id, str) and run_id:
                run = (row["scene"], run_id)
                if run in seen_runs:
                    duplicates[key] += 1
                    continue
                seen_runs.add(run)
        group.append(row)
        if row.get("pair_id") is not None:
            pair_rows.append(row)
    comparisons = summarize_pairs(pair_rows)
    result = []
    for key, group in groups.items():
        runs = [row for row in group if not row.get("skip_reason")]
        matching_runs = [row for row in runs if target_count_matches(row) and radius_matches(row)
                         and not configuration_error(row)]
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
        attempt_timings = {
            name: timing_summary(row[name] for row in matching_runs if number(row.get(name)))
            for name in BENCH_LATENCIES
        }
        call_samples = [len(row["calls"]) for row in matching_runs if isinstance(row.get("calls"), list)]
        token_samples = [value for value in map(run_tokens, matching_runs) if number(value)]
        total_tokens = sum(token_samples) if runs and len(token_samples) == len(runs) else None
        miss_samples = [field_data(row).get("misses") for row in matching_runs]
        miss_samples = [value for value in miss_samples if number(value)]
        seed_checks = Counter(seed_status(row) for row in runs)
        pointer_checks = Counter(pointer_status(row) for row in runs)
        precision = dict.fromkeys(DIAGNOSTIC_METRICS, 3)
        seeded = {requested_seed(row) is not None for row in group}
        seed_policy = "mixed" if len(seeded) > 1 else "seeded" if True in seeded else "unseeded"
        dimensions = dict(zip(GROUP_FIELDS + ("pointer", "target_count", "stream_fps", "diameter_px"), key))
        moving = dimensions["scene"] == "moving"
        if moving:
            seed_policy = "random_unpaired"
        else:
            del dimensions["target_count"]
            del dimensions["diameter_px"]
        if not moving_gesture(dimensions["scene"], dimensions["engine"], dimensions["surface"], dimensions["pointer"]):
            del dimensions["stream_fps"]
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
                           attempt_timings=attempt_timings,
                           total_calls=sum(call_samples) if runs and len(call_samples) == len(runs) else None,
                           known_call_runs=len(call_samples), total_tokens=total_tokens, known_token_runs=len(token_samples),
                           tokens_per_verified=round(total_tokens/len(valid), 1) if valid and total_tokens is not None
                           else None)
        rejected = sum(bool(configuration_error(row)) for row in runs)
        if rejected:
            summary["configuration_rejected"] = rejected
        paired = comparisons.get(pair_dimensions(summary))
        if paired is not None:
            summary["pairs"] = paired
        if moving:
            summary["duplicates"] = duplicates[key]
            summary["moving"] = summarize_moving(runs, dimensions["target_count"])
        if dimensions["scene"] == "journey":
            summary["duplicates"] = duplicates[key]
            summary["journey"] = summarize_journey(runs, valid)
        result.append(summary)
    return result


def build_cases(args):
    moving_goal = GOALS["moving"].format(args.target_count)
    fps_choices = tuple(dict.fromkeys(args.fps or ()))
    groups = []
    for scene in args.scenes:
        motion = scene in MOTION_SCENES
        default_engine = "direct" if scene == "buttons" and args.pointers else DEFAULT_ENGINES[scene]
        engines = ("dexter",) if args.dexter else args.engines or (default_engine,)
        default_pointer = "gesture" if motion else "locate" if scene == "journey" else None
        pointers = tuple(dict.fromkeys(args.pointers)) if args.pointers else (default_pointer,)
        models = args.models[:1] if motion else args.models
        modes = args.modes[:1] if motion else args.modes
        if scene == "journey" and "batch" in modes:
            modes = ("batch",)
        for model, mode, engine, surface, pointer in product(models, modes, engines, args.surfaces, pointers):
            rates = (None,)
            fps_pointer = "gesture" if pointer is None and surface == "windows" else pointer
            if fps_choices and moving_gesture(scene, engine, surface, fps_pointer):
                pointer = fps_pointer
                rates = fps_choices
            groups.extend((scene, model, mode, engine, surface, pointer, fps) for fps in rates)
    for index in range(args.repeat):
        order = 1 if index % 2 == 0 else -1
        seed = (args.seed + index) % (MAX_SEED + 1)
        for scene, model, mode, engine, surface, pointer, fps in groups[::order]:
            plannings = ("batch",) if scene == "journey" and "batch" in args.plannings else args.plannings
            for planning in plannings[::order]:
                goal = moving_goal if scene == "moving" else GOALS[scene]
                task = dict(goal=goal if scene == "journey" else args.goal or goal,
                            model=model, scene=scene, mode=mode, engine=engine,
                            surface=surface, planning=planning)
                if scene == "moving":
                    task["target_count"] = args.target_count
                    task["target_radius"] = args.target_radius
                else:
                    task["seed"] = seed
                if pointer is not None:
                    task["pointer"] = pointer
                if fps is not None:
                    task["stream_fps"] = fps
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
    if scene == "journey":
        if (engine, task.get("mode", "batch"), task.get("planning", "batch"), pointer) != (
            "direct", "batch", "batch", "locate"
        ) or surface not in ("windows", "browser"):
            return "journey_requires_direct_batch_locate"
        if task.get("goal") != GOALS["journey"]:
            return "journey_requires_fixed_goal"
        seed = task.get("seed")
        if type(seed) is not int or not 0 <= seed <= MAX_SEED:
            return "journey_requires_seed"
    elif pointer is not None and (engine != "direct" or (surface != "windows"
                                  and (surface != "browser" or scene not in BROWSER_POINTER_SCENES))):
        return "pointer_requires_windows_direct"
    if surface == "browser" and scene not in (*BROWSER_POINTER_SCENES, "journey"):
        return "browser_requires_canvas"
    if scene == "canvas" and engine != "direct":
        return "canvas_requires_direct"
    if "stream_fps" in task:
        fps = task["stream_fps"]
        if normalized_fps(fps) is None:
            return "invalid_fps"
        if not moving_gesture(scene, engine, surface, pointer):
            return "fps_requires_moving_direct_gesture"
    if "target_radius" in task:
        if scene != "moving":
            return "target_radius_requires_moving"
        if type(task["target_radius"]) is not int or task["target_radius"] not in TARGET_RADII:
            return "invalid_target_radius"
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


def write_json(output, name, data):
    target = output / (name + ".json")
    pending = target.with_suffix(".tmp")
    pending.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(target)


def write_results(output, rows, metadata=None):
    write_json(output, "runs", rows)
    summary = summarize(rows)
    if metadata is not None:
        for group in summary:
            group["metadata"] = metadata
    write_json(output, "summary", summary)


def compare(client, cases, output, *, paired=False, metadata=None):
    rows = []
    pair_ids = {}
    defaults = dict(scene="buttons", engine="uia", mode="batch", planning="batch", surface="windows")
    for index, task in enumerate(cases, 1):
        key = {name: task.get(name, defaults.get(name)) for name in GROUP_FIELDS}
        details = dict(key, run_index=index, requested_seed=task.get("seed"), requested_pointer=task.get("pointer"))
        if task.get("scene") == "moving" and "target_count" in task:
            details["requested_target_count"] = task["target_count"]
        if "target_radius" in task:
            details["requested_target_radius"] = task["target_radius"]
        if "stream_fps" in task:
            details["requested_stream_fps"] = task["stream_fps"]
        reason = skip_reason(task)
        if (paired and not reason and details["scene"] in ("buttons", "canvas")
                and details["engine"] == "direct" and details["requested_seed"] is not None):
            pair = (*pair_dimensions(details), details["requested_seed"], task["goal"])
            details["pair_id"] = pair_ids.setdefault(pair, len(pair_ids)+1)
        if reason:
            row = dict(details, ok=False, skip_reason=reason)
        else:
            try:
                response = client.post(RUN_URL, json=task).raise_for_status().json()
                if not isinstance(response, dict) or (type(response.get("ok")) is not bool and not stopped(response)):
                    raise ValueError("Invalid benchmark response")
            except KeyboardInterrupt:
                rows.append(dict(details, ok=False, stopped=True))
                write_results(output, rows, metadata)
                raise
            except (httpx.HTTPError, ValueError) as error:
                reason = (f"http_{error.response.status_code}" if isinstance(error, httpx.HTTPStatusError)
                          else type(error).__name__)
                rows.append(dict(details, ok=False, benchmark_error=reason))
                write_results(output, rows, metadata)
                raise RuntimeError(f"Замер прерван ({reason}). Результаты сохранены") from None
            row = dict(response, **details)
            mismatches = {name: response.get(name, defaults.get(name)) for name in key
                          if response.get(name, defaults.get(name)) != key[name]}
            if mismatches:
                row["reported"] = mismatches
                if response.get("ok") is True:
                    row["benchmark_error"] = "configuration_mismatch"
        rows.append(row)
        write_results(output, rows, metadata)
        verified = verified_run(row)
        status = row.get("skip_reason") or ("verified" if verified else failure_reason(row))
        if verified and row["scene"] == "journey":
            status = JOURNEY_OUTCOME_LABELS[journey_outcome(row)]
        pointer = expected_pointer(row)
        fps = effective_fps(row)
        if fps is not None:
            pointer = f"{pointer}@{fps}fps"
        print(index, row["model"], row["scene"], row["mode"], row["planning"], row["surface"], pointer,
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
    parser.add_argument("--target-radius", type=int, choices=TARGET_RADII, default=28,
                        help="радиус движущейся кнопки в CSS-пикселях (по умолчанию %(default)s)")
    parser.add_argument("--fps", type=int, nargs="+", choices=STREAM_FPS,
                        help="частоты кадров для moving с жестами, во вкладке требуется --pointers gesture")
    parser.add_argument("--goal", help="текст задания для всех запросов серии кроме journey")
    engines = parser.add_mutually_exclusive_group()
    engines.add_argument("--engines", "--engine", nargs="+", choices=["uia", "dexter", "direct"])
    engines.add_argument("--dexter", action="store_true", help="сокращение для --engines dexter")
    parser.add_argument("--surfaces", "--surface", nargs="+", choices=["windows", "browser"], default=["windows"])
    parser.add_argument("--pointers", nargs="+", choices=["locate", "gesture"],
                        help="прямой ввод Windows или вкладки canvas/moving, для slider и path используется gesture")
    parser.add_argument("--stream", action="store_true", help="добавить один замер сцены с перемещением START")
    parser.add_argument("--dry-run", action="store_true", help="вывести список запросов без запуска")
    parser.add_argument("--metadata", type=Path, help="JSON-файл с версиями, оборудованием и режимом прогрева")
    args = parser.parse_args(argv)
    if args.metadata is not None:
        try:
            args.metadata = json.loads(args.metadata.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as error:
            parser.error(f"--metadata: {error}")
        if not isinstance(args.metadata, dict):
            parser.error("--metadata должен содержать JSON-объект")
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
            paired = set(args.plannings) == {"batch", "stream"}
            rows = compare(client, cases, output, paired=paired, metadata=args.metadata)
    except KeyboardInterrupt:
        return 130
    except RuntimeError as error:
        print(error, flush=True)
        return 1
    return 130 if rows and stopped(rows[-1]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
