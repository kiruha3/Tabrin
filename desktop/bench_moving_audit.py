import argparse
import json
from collections import Counter
from hashlib import sha256
from math import isfinite
from pathlib import Path
from statistics import median


TARGET_COUNTS = (4, 6, 8, 12)
TARGET_RADII = (28, 36, 66)
DEFAULT_STREAM_FPS = 10
MAX_STREAM_FPS = 15
OUTCOMES = ("hit", "wrong_button", "miss")
POINTER_SOURCES = {"locate": "dexter", "gesture": "dexter_gesture"}
DIMENSIONS = (
    "scene", "engine", "surface", "model", "provider", "mode", "planning", "pointer", "requested_pointer",
    "stream_fallback", "requested_seed", "revision", "bench_sha256", "server_sha256",
    "dexter_version", "window_width", "window_height", "dpi",
)
STEP_TIMINGS = ("ms", "first_press_ms", "capture_ms", "input_checks_ms", "send_input_ms")
STOP_FLAGS = ("stopped", "cancelled", "canceled")


def nonnegative(value):
    return (type(value) is int and value >= 0
            or type(value) is float and isfinite(value) and value >= 0)


def numeric(value):
    return value if nonnegative(value) else None


def positive_int(value):
    return type(value) is int and value > 0


def target_count(value):
    return value if type(value) is int and value in TARGET_COUNTS else None


def fps_limit(value):
    if type(value) is int and 0 <= value <= MAX_STREAM_FPS:
        return value or DEFAULT_STREAM_FPS
    return None


def as_dict(value):
    return value if isinstance(value, dict) else {}


def target_radius(value):
    return value if type(value) is int and value in TARGET_RADII else None


def radius_conditions(row, diameter):
    requested_present = "requested_target_radius" in row
    actual_present = "target_radius" in row
    if not (requested_present or actual_present):
        return {}

    requested = target_radius(row.get("requested_target_radius"))
    actual = target_radius(row.get("target_radius"))
    field_required = row.get("field") is not None or row.get("completed") is True
    mismatch = (
        requested_present and requested is None
        or actual_present and actual is None
        or requested is not None and actual is not None and requested != actual
        or field_required and (actual is None or diameter != 2 * actual)
    )
    return dict(requested_target_radius=requested, target_radius=actual, target_radius_mismatch=mismatch)


def pointer_configuration_error(row, settings):
    actual, requested = settings["pointer"], settings["requested_pointer"]
    if actual is not None and (actual not in POINTER_SOURCES or requested is not None and actual != requested):
        return "pointer_mismatch"
    if actual is None and requested == "gesture" and settings["surface"] == "browser":
        return "pointer_missing"

    expected_source = POINTER_SOURCES.get(actual or requested)
    steps = row.get("steps")
    if settings["engine"] == "direct" and expected_source and isinstance(steps, list):
        if any(step.get("source") not in (None, expected_source) for step in steps if isinstance(step, dict)):
            return "pointer_source_mismatch"
    return None


def dimensions(row, field):
    reported = as_dict(row.get("reported"))
    settings = {}
    for key in DIMENSIONS:
        value = reported.get(key, row.get(key))
        if type(value) in (str, bool, int) or type(value) is float and isfinite(value):
            settings[key] = value
        else:
            settings[key] = None
    if "requested_pointer" in row and row["requested_pointer"] is None:
        settings["requested_pointer"] = "locate"
    goal = row.get("goal")
    settings["goal_sha256"] = sha256(goal.encode("utf-8", errors="surrogatepass")).hexdigest() if isinstance(goal, str) else None
    requested = target_count(row.get("requested_target_count"))
    reported_count = target_count(row.get("target_count"))
    field_count = target_count(field.get("target_count"))
    actual = reported_count or field_count
    planned = requested or actual
    counts = [target_count(source[key]) for source, key in (
        (row, "requested_target_count"), (row, "target_count"), (field, "target_count"),
    ) if key in source]
    count_mismatch = None in counts or len(set(counts)) > 1

    actual_fps = fps_limit(row.get("stream_fps"))
    requested_fps = fps_limit(row.get("requested_stream_fps"))
    actual_pointer = settings["pointer"]
    requested_pointer = settings["requested_pointer"]
    pointer_error = pointer_configuration_error(row, settings)
    diameter = numeric(field.get("diameter_px"))
    radius = radius_conditions(row, diameter)
    fps_evidence = {}
    if "gesture" in (actual_pointer, requested_pointer):
        expected_fps = actual_fps or requested_fps or DEFAULT_STREAM_FPS
        steps = row.get("steps")
        if isinstance(steps, list):
            limits = [step["fps_limit"] for step in steps if isinstance(step, dict) and "fps_limit" in step]
            if any(type(limit) is not int or limit != expected_fps for limit in limits):
                observed = tuple(sorted({limit for limit in limits if type(limit) is int}))
                fps_evidence = dict(fps_limit_mismatch=True, step_fps_limits=observed,
                                    reported_stream_fps_limit=actual_fps)
    config_mismatch = (
        count_mismatch or radius.get("target_radius_mismatch", False) or pointer_error is not None
        or bool(reported) or row.get("benchmark_error") == "configuration_mismatch"
        or bool(fps_evidence)
        or "stream_fps" in row and actual_fps is None
        or "requested_stream_fps" in row and requested_fps is None
        or actual_fps is not None and requested_fps is not None and actual_fps != requested_fps
    )
    settings.update(
        target_count=actual, planned_target_count=planned, diameter_px=diameter,
        stream_fps_limit=None if fps_evidence else actual_fps, requested_stream_fps_limit=requested_fps,
        configuration_mismatch=config_mismatch,
        **radius,
        **fps_evidence,
    )
    if pointer_error:
        settings["pointer_error"] = pointer_error
    return settings, count_mismatch


def classify(attempt, position, count, diameter):
    if (not isinstance(attempt, dict)
            or type(attempt.get("expected")) is not int or attempt["expected"] != position
            or "button" not in attempt or not diameter
            or any(not nonnegative(attempt.get(key)) for key in ("x", "y", "distance_px"))):
        return None
    distance = attempt["distance_px"]
    radius = diameter / 2
    button = attempt["button"]
    if button is None:
        return "miss" if distance >= radius - 0.05 else None
    if not positive_int(button) or button > count:
        return None
    if button != position:
        return "wrong_button"
    return "hit" if distance <= radius + 0.05 else None


def match_gestures(row, settings, outcomes):
    if (settings["surface"] == "browser"
            and (settings["scene"], settings["engine"], settings["pointer"]) != ("moving", "direct", "gesture")):
        return []
    steps = row.get("steps")
    if (not outcomes or None in outcomes or not isinstance(steps, list)
            or len(steps) != len(outcomes)):
        return []
    for outcome, step in zip(outcomes, steps):
        if (not isinstance(step, dict) or step.get("source") != "dexter_gesture"
                or step.get("verified") is not (outcome == "hit")
                or type(step.get("presses")) is not int or step["presses"] != 1
                or any(type(step.get(key)) is not int or step[key] != 0
                       for key in ("right_presses", "scroll_ticks"))):
            return []
    return steps


def decision_frame(step):
    frame = step.get("press_frame_number")
    if not positive_int(frame):
        return None
    if "stream_frame_number" in step:
        last = step["stream_frame_number"]
        if not positive_int(last) or frame > last:
            return None
    return frame


def was_stopped(row):
    if any(row.get(flag) is True for flag in STOP_FLAGS) or row.get("error_code") in STOP_FLAGS:
        return True
    message = str(row.get("error", ""))
    return (message.startswith(("Пользователь перехватил управление", "Курсор был перемещён"))
            or message.startswith(("Остановлено", "Задача остановлена"))
            and not message.startswith(("Остановлено или ", "Задача остановлена или ")))


def read_run(row, settings, count_mismatch):
    field = as_dict(row.get("field"))
    count = settings["planned_target_count"]
    journal = field.get("attempts")
    attempts = journal if isinstance(journal, list) else []
    positions = attempts[:count] if count else []
    extra = len(attempts) - len(positions)
    field_mismatch = field.get("mode") not in (None, "moving")
    outcomes, times = [], []
    latest = 0
    for index, attempt in enumerate(positions, 1):
        current = numeric(as_dict(attempt).get("ms"))
        time_valid = current is not None and current >= latest
        if time_valid:
            latest = current
        outcome = None
        if time_valid and not count_mismatch and not field_mismatch:
            outcome = classify(attempt, index, count, settings["diameter_px"])
        outcomes.append(outcome)
        times.append(current if outcome is not None else None)
    completed = bool(count and len(attempts) == count and None not in outcomes and field.get("completed") is True)
    damaged = (count_mismatch or field_mismatch or count is not None and extra > 0 or None in outcomes
               or row.get("field") is not None and not isinstance(row["field"], dict)
               or journal is not None and not isinstance(journal, list)
               or field.get("completed") is True and not completed)
    steps = []
    if not (extra or settings.get("fps_limit_mismatch") or settings.get("pointer_error")):
        steps = match_gestures(row, settings, outcomes)
    clicks = []
    for index, outcome in enumerate(outcomes):
        previous = times[index - 1] if index else None
        current = times[index]
        interval = current - previous if current is not None and previous is not None and current >= previous else None
        step = steps[index] if steps else None
        clicks.append((outcome, current if index == 0 else None, interval, step))
    run_id = field.get("run_id")
    return dict(
        count=count, clicks=clicks, recorded=len(attempts), extra=extra, completed=completed, damaged=damaged,
        stopped=was_stopped(row), has_run_id=isinstance(run_id, str) and bool(run_id),
        first_action_ms=numeric(row.get("first_action_ms")), total_ms=numeric(row.get("total_ms")),
    )


def distribution(values):
    values = sorted(value for value in values if value is not None)
    if not values:
        return dict(samples=0, p50=None, p95=None)
    rank = (len(values)-1)*0.95
    lower = int(rank)
    upper = min(lower+1, len(values)-1)
    p95 = values[lower] + (values[upper]-values[lower])*(rank-lower)
    return dict(samples=len(values), p50=round(median(values), 3), p95=round(p95, 3))


def ratio(numerator, denominator):
    return dict(numerator=numerator, denominator=denominator,
                rate=numerator / denominator if denominator else None)


def attempt_counts(planned, recorded, clicks):
    counts = Counter(click[0] for click in clicks)
    return dict(
        planned_positions=planned, recorded_attempts=recorded, recorded_in_plan=len(clicks),
        hits=counts["hit"], wrong_button=counts["wrong_button"], misses=counts["miss"],
        unclassified_attempts=counts[None]+recorded-len(clicks), unrecorded_positions=planned-len(clicks),
        hits_per_recorded_attempt=ratio(counts["hit"], recorded),
        hits_per_planned_position=ratio(counts["hit"], planned),
    )


def frame_metrics(clicks):
    pairs = [(click[0], click[3]) for click in clicks if click[3] is not None]
    frames = [(outcome, step, decision_frame(step)) for outcome, step in pairs]
    later = sum(number > 1 for _, _, number in frames if number is not None)
    known = sum(number is not None for _, _, number in frames)
    age_by_outcome = {outcome: [] for outcome in OUTCOMES}
    for outcome, step, number in frames:
        age = numeric(step.get("press_frame_age_ms"))
        if age is not None and (step.get("press_frame_number") is None or number is not None):
            age_by_outcome[outcome].append(age)

    sampled_fps = []
    single_frame = 0
    for _, step in pairs:
        observed = step.get("stream_frames")
        if positive_int(observed):
            if observed == 1:
                single_frame += 1
            elif numeric(step.get("stream_fps")) and step["stream_fps"] > 0:
                sampled_fps.append(step["stream_fps"])

    return dict(
        matched_gestures=len(pairs), frame_number_samples=known,
        first_frame_decisions=known-later, later_frame_decisions=ratio(later, known),
        recorded_press_frame_age_ms=distribution(age for ages in age_by_outcome.values() for age in ages),
        recorded_press_frame_age_ms_by_outcome={
            outcome: distribution(ages) for outcome, ages in age_by_outcome.items()
        },
        gestures_with_one_observed_frame=single_frame, observed_stream_fps=distribution(sampled_fps),
        gesture_timings={
            key: distribution(numeric(step.get(key)) for _, step in pairs) for key in STEP_TIMINGS
        },
    )


def summarize_group(settings, sources, runs, skipped):
    planned = [run["count"] or 0 for run in runs]
    first = [click for run in runs for click in run["clicks"][:1]]
    subsequent = [click for run in runs for click in run["clicks"][1:]]
    recorded = sum(run["recorded"] for run in runs)
    recorded_first = sum(run["recorded"] > 0 for run in runs)
    buckets = (
        ("all", sum(planned), recorded, first + subsequent),
        ("first", sum(count > 0 for count in planned), recorded_first, first),
        ("subsequent", sum(max(0, count-1) for count in planned), recorded-recorded_first, subsequent),
    )
    completed = sum(run["completed"] for run in runs)
    perfect = sum(
        not settings["configuration_mismatch"] and run["completed"]
        and all(click[0] == "hit" for click in run["clicks"]) for run in runs
    )
    result = dict(
        conditions=settings, sources=list(sources),
        series=dict(
            started=len(runs), completed=completed, incomplete=len(runs)-completed,
            perfect=perfect, stopped=sum(run["stopped"] for run in runs),
            skipped=skipped, with_damaged_journal=sum(run["damaged"] for run in runs),
            without_run_id=sum(not run["has_run_id"] for run in runs),
            unknown_plan_size=sum(not count for count in planned),
            entries_outside_plan=sum(run["extra"] for run in runs if run["count"] is not None),
            entries_without_known_plan=sum(run["recorded"] for run in runs if run["count"] is None),
        ),
        timings=dict(
            first_action_ms=distribution(run["first_action_ms"] for run in runs),
            total_ms=distribution(run["total_ms"] for run in runs),
            scene_to_first_click_ms=distribution(click[1] for click in first),
            between_clicks_ms=distribution(click[2] for click in subsequent),
        ),
    )
    result["attempts"] = {
        name: attempt_counts(plan, observed, clicks) for name, plan, observed, clicks in buckets
    }
    result["gestures"] = {name: frame_metrics(clicks) for name, _, _, clicks in buckets}
    return result


def summarize(archives, *, pool=False, frame_age_basis="unknown"):
    groups = {}
    counts = Counter()
    accepted = []
    signatures = {}
    occurrences = Counter()
    conflicts = set()
    for source, rows in archives:
        for row in rows:
            counts["input_rows"] += 1
            if not isinstance(row, dict):
                counts["invalid_rows"] += 1
                continue
            if row.get("scene") != "moving":
                counts["other_scenes"] += 1
                continue
            field = as_dict(row.get("field"))
            settings, count_mismatch = dimensions(row, field)
            key = (None if pool else source, tuple(settings.items()))
            skipped = bool(row.get("skip_reason"))
            run = None if skipped else read_run(row, settings, count_mismatch)
            run_id = field["run_id"] if run and run["has_run_id"] else None
            if run_id is not None:
                occurrences[run_id] += 1
                signature = (key[1], run, field, row.get("steps"))
                if run_id in signatures:
                    counts["duplicate_run_rows"] += 1
                    if signatures[run_id] != signature:
                        conflicts.add(run_id)
                    continue
                signatures[run_id] = signature
            accepted.append((source, key, settings, run_id, run))

    for source, key, settings, run_id, run in accepted:
        if run_id in conflicts:
            continue
        group = groups.setdefault(key, dict(settings=settings, sources={}, runs=[], skipped=0))
        group["sources"][source] = None
        if run is None:
            group["skipped"] += 1
        else:
            group["runs"].append(run)
    return dict(
        pooled_archives=pool, frame_age_basis=frame_age_basis,
        input_rows=counts["input_rows"], non_moving_rows=counts["other_scenes"],
        invalid_rows=counts["invalid_rows"], duplicate_run_rows=counts["duplicate_run_rows"],
        conflicting_duplicate_run_rows=sum(occurrences[run_id]-1 for run_id in conflicts),
        conflicting_run_ids=len(conflicts),
        notes=[
            "Trajectories are independently randomized. Compare groups descriptively.",
            "Copies of the same evidence count once. All rows for conflicting run IDs are excluded.",
            "Rows without a run ID cannot be deduplicated.",
            "A later decision frame has press_frame_number > 1. This does not establish that it was the newest frame.",
            "Frame age is the archived measurement. Before-click-check values are a proxy for age at physical press.",
            "FPS samples require at least two observed frames and a positive reported FPS.",
            "Matched gestures require one verified-outcome match per attempt with a single press and no right press or scroll.",
            "Recorded attempts include unclassified entries beyond or without a known plan. Skips are excluded.",
        ],
        groups=[summarize_group(**group) for group in groups.values()],
    )


def read_archive(path):
    rows = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(rows, list):
        raise ValueError(f"{path}: expected an array of runs")
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description="Audit archived Skydrive moving runs without executing them.")
    parser.add_argument("archives", type=Path, nargs="+", metavar="runs.json")
    parser.add_argument("--pool", action="store_true",
                        help="combine matching conditions across archives from the same setup and instrumentation")
    parser.add_argument("--frame-age-basis", choices=("unknown", "before-click-check", "before-down"),
                        default="unknown", help="documented endpoint of the age measurement in the supplied archives")
    args = parser.parse_args(argv)
    try:
        archives = [(str(path), read_archive(path)) for path in args.archives]
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(summarize(archives, pool=args.pool, frame_age_basis=args.frame_age_basis),
                     ensure_ascii=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
