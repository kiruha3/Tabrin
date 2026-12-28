import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from . import bench_skydrive as bench


def report(**updates):
    return dict(dict(model="gpt-synthetic", scene="canvas", mode="batch", engine="direct", ok=True,
                     planning="batch", surface="browser", field=dict(ok=True, misses=0, seed=7, first_ms=19),
                     steps=[dict(verified=True, ms=10)], calls=[{}], total_ms=500, llm_ms=300,
                     first_action_ms=100, first_step_ms=90, first_token_ms=None, tokens=25), **updates)


def gesture_step(**updates):
    return dict(dict(action="gesture", source="dexter_gesture", ms=10, verified=True,
                     capture_ms=30, input_checks_ms=4, send_input_ms=0.126), **updates)


def moving_report(target_count=None):
    count = 4 if target_count is None else target_count
    order = list(range(1, count+1))
    attempts = [dict(button=button, expected=button, ms=button*123, x=40, y=70, distance_px=9.05)
                for button in order]
    row = report(scene="moving", pointer="locate", steps=[dict(source="dexter", ms=10, verified=True)] * count,
                 field=dict(ok=True, misses=0, order=order, diameter_px=18, attempts=attempts))
    if target_count is not None:
        row["target_count"] = row["field"]["target_count"] = target_count
    return row


def completed_moving(buttons, durations):
    row = moving_report(len(buttons))
    hits = [expected for expected, button in enumerate(buttons, 1) if expected == button]
    perfect = len(hits) == len(buttons)
    attempts = [dict(attempt, button=button, distance_px=9.05 if index in hits else 30)
                for index, (attempt, button) in enumerate(zip(row["field"]["attempts"], buttons), 1)]
    row["field"].update(completed=True, ok=perfect, misses=len(buttons)-len(hits), order=hits, attempts=attempts)
    steps = [dict(step, ms=duration, verified=index in hits)
             for index, (step, duration) in enumerate(zip(row["steps"], durations), 1)]
    return dict(row, completed=True, ok=perfect, steps=steps)


def journey_report(kinds, run_id="journey-1", seed=7, off_target_at=(), **updates):
    attempts = []
    steps = []
    progress = off_target = 0
    for index, kind in enumerate(kinds, 1):
        progress += kind == "advance"
        choice = "Другая кнопка" if index in off_target_at else "Элемент"
        off_target += index in off_target_at and kind != "miss"
        attempts.append(dict(label="" if kind == "miss" else "Элемент", kind=kind, progress=progress, ms=index*50))
        steps.append(dict(source="dexter", ms=10, choice=choice, verified=kind != "miss"))
    complete = progress == 5
    first_pass = complete and len(kinds) == 5 and off_target == 0
    field = dict(ok=complete, seed=seed, run_id=run_id, progress=progress, required=5, misses=kinds.count("miss"),
                 wrong_turns=kinds.count("detour"), returns=kinds.count("back"), extra_clicks=len(kinds)-progress,
                 off_target=off_target, first_pass=first_pass, recovered=complete and not first_pass, attempts=attempts)
    row = report(scene="journey", pointer="locate", steps=steps, field=field,
                 ok=complete, verified=complete, completed=complete)
    return dict(row, **updates)


class SummaryTests(unittest.TestCase):
    def test_percentiles_use_request_milestones_and_count_failed_run_cost(self):
        rows = [report(requested_seed=7),
                report(requested_seed=7, first_action_ms=300, first_token_ms=80, tokens=15),
                report(requested_seed=7, ok=False, error_code="miss", first_action_ms=499,
                       field=dict(ok=False, misses=1, seed=7), tokens=10)]
        summary, = bench.summarize(rows)
        self.assertEqual((summary["runs"], summary["verified"], summary["failed"]), (3, 2, 1))
        self.assertEqual(summary["success_rate"], 2/3)
        self.assertEqual(summary["errors"], {"miss": 1})
        self.assertEqual((summary["misses"], summary["miss_samples"]), (1, 3))
        self.assertEqual(summary["p50"]["first_action_ms"], 200)
        self.assertEqual(summary["p95"]["first_action_ms"], 290)
        self.assertEqual(summary["p50"]["first_token_ms"], 80)
        self.assertEqual(summary["samples"]["first_token_ms"], 1)
        self.assertEqual(summary["p50"]["first_step_ms"], 90)
        self.assertEqual(summary["p50"]["total_ms"], 500)
        self.assertEqual(summary["attempt_timings"]["first_action_ms"], dict(samples=3, p50=300, p95=479.1))
        self.assertEqual(summary["total_calls"], 3)
        self.assertEqual(summary["p50"]["llm_ms"], 300)
        self.assertEqual(summary["p50"]["steps"], 1)
        self.assertEqual(summary["medians"]["calls"], 1)
        self.assertEqual(summary["medians"]["input_ms"], 10)
        self.assertEqual(summary["total_tokens"], 50)
        self.assertEqual(summary["tokens_per_verified"], 25)
        self.assertEqual(summary["seed_checks"], dict(matched=3, missing=0, mismatch=0))

    def test_missing_and_wrong_seed_and_unverified_field(self):
        rows = [report(requested_seed=7, field=dict(ok=True, misses=0)),
                report(requested_seed=7, field=dict(ok=True, misses=0, seed=8)),
                report(requested_seed=7, field=dict(ok=False, misses=1, seed=7)),
                report(requested_seed=7, steps=[dict(verified=False, ms=0)])]
        summary, = bench.summarize(rows)
        self.assertEqual(summary["verified"], 0)
        self.assertEqual(summary["errors"], dict(seed_missing=1, seed_mismatch=1, unverified=2))
        self.assertEqual(summary["seed_checks"], dict(matched=2, missing=1, mismatch=1))
        self.assertEqual(bench.seed_status(report(requested_seed=0, field=dict(seed=False))), "mismatch")
        self.assertIsNone(summary["p95"]["first_action_ms"])
        self.assertIsNone(summary["tokens_per_verified"])

    def test_groups_by_mode_planning_and_surface_and_preserves_legacy_medians(self):
        baseline = report()
        legacy = {key: value for key, value in baseline.items() if key not in ("planning", "surface")}
        rows = [legacy, report(tokens=None, surface="windows"), report(mode="single"),
                report(planning="stream", stream_fallback=True)]
        windows, single, stream = bench.summarize(rows)
        self.assertEqual((windows["mode"], windows["planning"], windows["surface"]), ("batch", "batch", "windows"))
        self.assertEqual(windows["verified"], 2)
        self.assertIsNone(windows["medians"]["tokens"])
        self.assertEqual(windows["p50"]["tokens"], 25)
        self.assertEqual(windows["known_token_runs"], 1)
        self.assertIsNone(windows["total_tokens"])
        self.assertIsNone(windows["tokens_per_verified"])
        self.assertEqual((single["mode"], single["planning"], single["surface"]), ("single", "batch", "browser"))
        self.assertEqual((stream["planning"], stream["stream_fallbacks"]), ("stream", 1))


    def test_moving_accepts_four_hits_within_rounding_tolerance(self):
        row = moving_report()
        summary, = bench.summarize([row])
        self.assertTrue(bench.verified_run(row))
        self.assertEqual((summary["verified"], summary["failed"], summary["target_count"]), (1, 0, 4))

    def test_moving_summaries_keep_diameters_separate_and_reject_mismatch(self):
        rows = []
        for radius in (28, 36, 66):
            row = dict(moving_report(), target_radius=radius, requested_target_radius=radius)
            row["field"]["diameter_px"] = 2 * radius
            rows.append(row)
        rows.append(dict(rows[0], requested_target_radius=36))
        summary = bench.summarize(rows)
        self.assertEqual([(group["diameter_px"], group["verified"]) for group in summary],
                         [(56, 1), (72, 1), (132, 1)])
        self.assertEqual(summary[1]["errors"], {"target_radius_mismatch": 1})
        self.assertFalse(bench.verified_run(dict(rows[0], field=dict(rows[0]["field"], diameter_px=72))))

    def test_moving_summaries_do_not_pool_target_counts(self):
        rows = [dict(moving_report(), first_action_ms=30)]
        rows.extend(dict(moving_report(count), first_action_ms=count*10) for count in (4, 6, 8, 12))
        summary = bench.summarize(rows)
        self.assertEqual([(group["target_count"], group["verified"], group["p50"]["first_action_ms"])
                          for group in summary], [(4, 2, 35), (6, 1, 60), (8, 1, 80), (12, 1, 120)])

    def test_moving_requires_both_reported_counts_to_agree_with_requested_count(self):
        row = dict(moving_report(8), requested_target_count=8)
        bad_field = dict(row["field"], target_count=6)
        no_field_count = {key: value for key, value in row["field"].items() if key != "target_count"}
        no_report_count = {key: value for key, value in row.items() if key != "target_count"}
        wrong_length = moving_report(4)
        legacy_for_eight = dict(moving_report(), requested_target_count=8)
        variants = [dict(row, field=bad_field), dict(row, field=no_field_count), no_report_count,
                    dict(row, target_count=8.0), dict(row, target_count="8"), dict(row, target_count=None),
                    dict(row, target_count=10, field=dict(row["field"], target_count=10)),
                    dict(wrong_length, requested_target_count=8), legacy_for_eight]
        summary, = bench.summarize([row, *variants])
        self.assertEqual((summary["target_count"], summary["verified"], summary["failed"]), (8, 1, len(variants)))
        self.assertEqual(summary["errors"], {"target_count_mismatch": len(variants)})
        self.assertEqual(summary["known_token_runs"], 1)
        self.assertTrue(bench.verified_run(dict(moving_report(), requested_target_count=4)))
        ambiguous, = bench.summarize([dict(moving_report(8), field=bad_field)])
        self.assertIsNone(ambiguous["target_count"])
        self.assertEqual(ambiguous["verified"], 0)

    def test_moving_rejects_corrupted_evidence_even_when_ok(self):
        row = moving_report()
        field = row["field"]
        first, *remaining = field["attempts"]
        corrupt_fields = (
            dict(order=[1]),
            dict(order=[2, 1, 3, 4]),
            dict(order=[True, 2, 3, 4]),
            dict(attempts=[first, *remaining[:2]]),
            dict(attempts=[first, first, *remaining]),
            dict(attempts=[remaining[0], first, *remaining[1:]]),
            dict(misses=1),
            dict(misses=False),
            dict(diameter_px=None),
            dict(diameter_px=0),
            dict(diameter_px=float("inf")),
        )
        corrupt_attempts = (
            dict(button=2), dict(expected=3), dict(button=True), dict(ms=-1), dict(ms=remaining[0]["ms"]+1),
            dict(x=None), dict(y="70"), dict(distance_px=None), dict(distance_px=-1), dict(distance_px=True),
            dict(distance_px=float("nan")), dict(distance_px=9.0501),
        )
        variants = [dict(row, field=dict(field, **updates)) for updates in corrupt_fields]
        variants.extend(dict(row, field=dict(field, attempts=[dict(first, **updates), *remaining]))
                        for updates in corrupt_attempts)
        variants.extend(dict(row, steps=steps) for steps in
                        (row["steps"][:1], row["steps"][:3], row["steps"] + [row["steps"][0]],
                         [dict(row["steps"][0], verified=False), *row["steps"][1:]],
                         [dict(row["steps"][0], verified=1), *row["steps"][1:]],
                         [None, *row["steps"][1:]]))
        variants.extend((dict(row, field="invalid"), dict(row, field=dict(field, attempts=[None, *remaining])),
                         dict(row, field=dict(field, attempts=[{"button": 1}, *remaining]))))
        for corrupted in variants:
            with self.subTest(field=corrupted["field"], steps=corrupted["steps"]):
                self.assertFalse(bench.verified_run(corrupted))
        groups = bench.summarize(variants)
        self.assertEqual({group["diameter_px"]: group["failed"] for group in groups},
                         {18: len(variants) - 4, None: 4})
        self.assertTrue(all(group["verified"] == 0 for group in groups))

    def test_moving_checks_the_entire_order_for_eight_and_twelve_targets(self):
        for count in (8, 12):
            with self.subTest(count=count):
                row = moving_report(count)
                field = row["field"]
                self.assertTrue(bench.verified_run(row))
                self.assertFalse(bench.verified_run(dict(row, steps=row["steps"][:-1])))
                self.assertFalse(bench.verified_run(dict(row, field=dict(field, order=field["order"][:-1]))))
                attempts = [*field["attempts"][:-1], dict(field["attempts"][-1], expected=count-1)]
                self.assertFalse(bench.verified_run(dict(row, field=dict(field, attempts=attempts))))

    def test_moving_summary_counts_completed_misses_separately_from_perfect_and_partial_runs(self):
        perfect = completed_moving([1, 2, 3, 4], [20, 30, 40, 50])
        missed = completed_moving([None, 2, 1, 4], [100, 5, 15, 25])
        partial = dict(perfect, ok=False, completed=False, steps=perfect["steps"][:2],
                       field=dict(perfect["field"], completed=False, attempts=perfect["field"]["attempts"][:2]))
        invalid = dict(perfect, field=dict(perfect["field"], attempts=perfect["field"]["attempts"][:3]))
        group, = bench.summarize([perfect, missed, partial, invalid])
        self.assertEqual((group["runs"], group["verified"]), (4, 1))
        self.assertTrue(bench.verified_run(perfect))
        self.assertFalse(bench.verified_run(dict(perfect, completed=False)))
        self.assertFalse(bench.verified_run(dict(missed, ok=True)))
        self.assertEqual(group["moving"], dict(
            completed=2, incomplete=1, invalid_completed=1,
            hit_rate=dict(overall=dict(hits=6, attempts=8, rate=.75),
                          first=dict(hits=1, attempts=2, rate=.5),
                          remaining=dict(hits=5, attempts=6, rate=5/6)),
            step_ms=dict(first=dict(mean=60, samples=2), remaining=dict(mean=27.5, samples=6, p50=27.5, p95=47.5)),
        ))

    def test_moving_summary_counts_valid_attempts_with_missing_step_durations(self):
        row = completed_moving([None, 1, None, 3], [None, 0, -1, 50])
        group, = bench.summarize([row])
        self.assertEqual(group["moving"]["completed"], 1)
        self.assertEqual(group["moving"]["hit_rate"]["overall"], dict(hits=0, attempts=4, rate=0))
        self.assertEqual(group["moving"]["step_ms"],
                         dict(first=dict(mean=None, samples=0), remaining=dict(mean=25, samples=2, p50=25, p95=47.5)))

    def test_moving_summary_counts_each_run_id_once_and_preserves_input_rows(self):
        row = completed_moving([1, 2, 3, 4], [10, 20, 30, 40])
        row["field"]["run_id"] = "run-1"
        duplicate = dict(row, steps=[dict(step, ms=100) for step in row["steps"]], tokens=999)
        other_group = dict(duplicate, planning="stream")
        second_run = dict(row, field=dict(row["field"], run_id="run-2"))
        rows = [row, duplicate, other_group, second_run]
        with TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            bench.write_results(output, rows)
            self.assertEqual(json.loads((output / "runs.json").read_text(encoding="utf-8")), rows)
            batch, stream = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual((batch["runs"], batch["verified"], batch["duplicates"], batch["total_tokens"]), (2, 2, 1, 50))
        self.assertEqual(batch["moving"]["completed"], 2)
        self.assertEqual(batch["moving"]["step_ms"]["first"], dict(mean=10, samples=2))
        self.assertEqual(batch["moving"]["hit_rate"]["overall"], dict(hits=8, attempts=8, rate=1))
        self.assertEqual((stream["runs"], stream["duplicates"]), (0, 1))
        self.assertEqual(stream["moving"]["hit_rate"]["overall"], dict(hits=0, attempts=0, rate=None))

    def test_moving_summary_groups_actual_fps_and_retains_planning_failures_without_field(self):
        completed = completed_moving([1, 2, 3, 4], [50, 20, 40, 60])
        completed["field"]["diameter_px"] = 72
        completed["target_radius"] = 36
        gesture = dict(completed, surface="windows", pointer="gesture",
                       steps=[dict(step, source="dexter_gesture") for step in completed["steps"]])
        failure = {key: value for key, value in gesture.items() if key != "field"}
        failure.update(ok=False, completed=False, steps=[], stream_fps=0, error="Не удалось построить план")
        rows = [dict(gesture, stream_fps=0), failure, dict(failure, field=None), gesture,
                dict(gesture, requested_stream_fps=5, stream_fps=15),
                dict(gesture, stream_fps=5), dict(gesture, requested_stream_fps=5)]
        groups = bench.summarize(rows)
        self.assertEqual([(group["target_count"], group["stream_fps"], group["runs"]) for group in groups],
                         [(4, 10, 4), (4, 15, 1), (4, 5, 1), (4, None, 1)])
        baseline = groups[0]
        self.assertEqual(baseline["verified"], 2)
        self.assertEqual(baseline["errors"], {"Не удалось построить план": 2})
        self.assertEqual(baseline["diameter_px"], 72)
        self.assertTrue(bench.radius_matches(failure))
        self.assertTrue(bench.radius_matches(dict(failure, field=None)))
        self.assertFalse(bench.radius_matches(dict(failure, requested_target_radius=28)))
        self.assertFalse(bench.radius_matches(dict(failure, completed=True)))
        early = dict(failure, requested_target_radius=36, calls=[{}], tokens=123, total_ms=555)
        early_summary, = bench.summarize([early])
        self.assertEqual((early_summary["total_calls"], early_summary["total_tokens"]), (1, 123))
        self.assertEqual(early_summary["attempt_timings"]["total_ms"]["p50"], 555)
        legacy = dict(failure)
        del legacy["target_radius"]
        missing, = bench.summarize([legacy])
        self.assertIsNone(missing["diameter_px"])
        self.assertEqual(missing["failed"], 1)
        self.assertEqual((baseline["moving"]["completed"], baseline["moving"]["incomplete"]), (2, 2))
        self.assertEqual(baseline["moving"]["step_ms"]["remaining"], dict(mean=40, samples=6, p50=40, p95=60))

    def test_browser_moving_gesture_summary_splits_pointer_surface_and_fps(self):
        locate = moving_report(4)
        gesture = dict(locate, pointer="gesture", steps=[gesture_step()] * 4)
        rows = [locate, dict(gesture, stream_fps=0), dict(gesture, stream_fps=15),
                dict(gesture, surface="windows", stream_fps=15),
                dict(gesture, requested_stream_fps=5)]
        groups = bench.summarize(rows)
        self.assertEqual([(g["surface"], g["pointer"], g.get("stream_fps")) for g in groups],
                         [("browser", "locate", None), ("browser", "gesture", 10), ("browser", "gesture", 15),
                          ("windows", "gesture", 15), ("browser", "gesture", None)])
        self.assertNotIn("stream_fps", groups[0])
        self.assertEqual([g["verified"] for g in groups], [1, 1, 1, 1, 1])
        self.assertTrue(all(g["seed_policy"] == "random_unpaired" for g in groups))

    def test_api_fps_7_and_12_are_distinct_in_reports_without_step_limits(self):
        gesture = dict(moving_report(4), pointer="gesture", steps=[gesture_step()] * 4)
        groups = bench.summarize([dict(gesture, stream_fps=fps) for fps in (7, 12)])
        self.assertEqual([(g["stream_fps"], g["verified"]) for g in groups], [(7, 1), (12, 1)])
        task = dict(scene="moving", surface="browser", engine="direct", pointer="gesture")
        self.assertIsNone(bench.skip_reason(dict(task, stream_fps=7)))
        self.assertIsNone(bench.skip_reason(dict(task, stream_fps=12)))
        self.assertEqual(bench.skip_reason(dict(task, stream_fps=16)), "invalid_fps")

    def test_reported_fps_disagreement_is_preserved_as_a_failed_attempt(self):
        row = dict(completed_moving([1, 2, 3, 4], [10] * 4), pointer="gesture",
                   steps=[gesture_step(fps_limit=7)] * 4, stream_fps=7, requested_stream_fps=12)
        group, = bench.summarize([row])
        self.assertEqual((group["stream_fps"], group["runs"], group["verified"]), (7, 1, 0))
        self.assertEqual(group["errors"], {"stream_fps_mismatch": 1})
        self.assertEqual(group["configuration_rejected"], 1)

    def test_step_fps_limit_disagreement_does_not_contribute_metrics_or_verified_hits(self):
        baseline = dict(completed_moving([1, 2, 3, 4], [10] * 4), pointer="gesture", stream_fps=0,
                        requested_stream_fps=10, first_action_ms=100, total_ms=200,
                        steps=[gesture_step()] * 4)
        matching = dict(baseline, steps=[gesture_step(fps_limit=10)] * 4)
        invalid_steps = (
            [gesture_step(fps_limit=5)] * 4,
            [gesture_step(fps_limit=5), gesture_step(fps_limit=10), gesture_step(), gesture_step()],
            [gesture_step(fps_limit=10.0), gesture_step(), gesture_step(), gesture_step()],
            [gesture_step(fps_limit=None), gesture_step(), gesture_step(), gesture_step()],
        )
        for steps in invalid_steps:
            with self.subTest(steps=steps):
                mismatched = dict(baseline, steps=steps, first_action_ms=9900, total_ms=9900)
                group, = bench.summarize([baseline, matching, mismatched])
                self.assertEqual((group["stream_fps"], group["runs"], group["verified"]), (10, 3, 2))
                self.assertEqual(group["errors"], {"fps_limit_mismatch": 1})
                self.assertEqual(group["configuration_rejected"], 1)
                self.assertEqual(group["moving"]["completed"], 2)
                self.assertEqual(group["moving"]["invalid_completed"], 1)
                self.assertEqual(group["attempt_timings"]["first_action_ms"]["p50"], 100)
                self.assertEqual(group["attempt_timings"]["total_ms"]["p50"], 200)
                self.assertEqual(group["attempt_timings"]["total_ms"]["samples"], 2)

    def test_archived_surface_override_without_benchmark_error_cannot_count_as_success(self):
        valid = report(first_action_ms=100, total_ms=200)
        invalid = dict(valid, reported={"surface": "windows"}, first_action_ms=9900, total_ms=9900)
        group, = bench.summarize([valid, invalid])
        self.assertFalse(bench.verified_run(invalid))
        self.assertEqual(group["errors"], {"configuration_mismatch": 1})
        self.assertEqual(group["attempt_timings"]["total_ms"]["p50"], 200)

    def test_journey_summary_separates_first_pass_recovery_and_partial_progress(self):
        clean = journey_report(["advance"] * 5, requested_seed=7, first_action_ms=100, total_ms=500)
        recovered = journey_report(["advance", "detour", "back", "miss", *["advance"] * 4],
                                   run_id="journey-2", seed=8, requested_seed=8, first_action_ms=300, total_ms=1100)
        incomplete = journey_report(["advance", "advance", "detour"], run_id="journey-3",
                                    seed=9, requested_seed=9, first_action_ms=1000, total_ms=3000)
        failed_before_page = report(scene="journey", pointer="locate", ok=False, verified=False, completed=False,
                                    field=None, steps=[], tokens=None, first_action_ms=None, total_ms=1200)
        self.assertTrue(bench.verified_run(clean))
        self.assertTrue(bench.verified_run(recovered))
        self.assertFalse(bench.verified_run(incomplete))
        repeated = dict(recovered, field=dict(recovered["field"], misses=30))
        group, = bench.summarize([clean, recovered, incomplete, failed_before_page, repeated])
        self.assertEqual((group["runs"], group["verified"], group["duplicates"]), (4, 2, 1))
        self.assertEqual(group["success_rate"], .5)
        self.assertEqual(group["total_tokens"], None)
        self.assertEqual(group["known_token_runs"], 3)
        self.assertEqual(group["p50"]["first_action_ms"], 200)
        self.assertEqual(group["p50"]["total_ms"], 800)
        journey = group["journey"]
        self.assertEqual(journey["first_pass"], dict(successes=1, runs=4, rate=.25))
        self.assertEqual(journey["recovered"], dict(successes=1, runs=4, rate=.25))
        self.assertEqual(journey["progress"], dict(required=5, samples=3,
                                                   counts={"0": 0, "1": 0, "2": 1, "3": 0, "4": 0, "5": 2}))
        self.assertEqual(journey["returns"], dict(total=1, samples=3))
        self.assertEqual(journey["misses"], dict(total=1, samples=3))
        self.assertEqual(journey["wrong_turns"], dict(total=2, samples=3))
        self.assertEqual(journey["extra_clicks"], dict(total=4, samples=3))

    def test_journey_distinguishes_five_click_deviation_from_recovery_with_extra_clicks(self):
        clean = journey_report(["advance"] * 5, run_id="clean")
        deviated = journey_report(["advance"] * 5, run_id="deviated", off_target_at=(1,))
        deviated["field"].update(first_pass=True, recovered=False)
        corrected = journey_report(["miss", *["advance"] * 5], run_id="corrected", off_target_at=(1,))
        corrected_with_deviation = journey_report(["detour", "back", *["advance"] * 5],
                                                   run_id="corrected-with-deviation", off_target_at=(1, 3))
        partial = journey_report(["advance", "detour"], run_id="partial", off_target_at=(1,))
        invalid = dict(deviated, field=dict(deviated["field"], run_id="invalid", off_target=0))
        group, = bench.summarize([clean, deviated, corrected, corrected_with_deviation, partial, invalid])
        self.assertEqual(group["verified"], 4)
        self.assertEqual(group["journey"]["first_pass"], dict(successes=1, runs=6, rate=1/6))
        self.assertEqual(group["journey"]["recovered"], dict(successes=3, runs=6, rate=.5))
        self.assertEqual(group["journey"]["outcomes"], dict(first_pass=1, off_target_only=1, corrected=1,
                                                           corrected_with_off_target=1))
        self.assertEqual(group["journey"]["off_target"], dict(total=4, samples=5))
        self.assertEqual(group["journey"]["misses"]["total"], 1)

    def test_journey_requires_terminal_evidence_and_all_logged_clicks(self):
        row = journey_report(["miss", *["advance"] * 5], requested_seed=7)
        field = row["field"]
        steps = row["steps"]
        malformed_attempt = dict(field["attempts"][0], kind="advance", label="Элемент")
        malformed_step = dict(steps[0], verified=True)
        for invalid in (
            dict(row, ok=False), dict(row, verified=False), dict(row, completed=False),
            dict(row, field=dict(field, ok=False)), dict(row, field=dict(field, progress=4)),
            dict(row, field=dict(field, required=6)), dict(row, field=dict(field, seed=8)),
            dict(row, field=dict(field, seed=True)), dict(row, field=dict(field, run_id=None)),
            dict(row, field=dict(field, off_target=True)), dict(row, field=dict(field, off_target=1)),
            dict(row, field={key: value for key, value in field.items() if key != "off_target"}),
            dict(row, steps=steps[1:]), dict(row, steps=[malformed_step, *steps[1:]]),
            dict(row, steps=[dict(steps[0], choice="  "), *steps[1:]]),
            dict(row, steps=[{key: value for key, value in steps[0].items() if key != "choice"}, *steps[1:]]),
            dict(row, field=dict(field, attempts=[dict(field["attempts"][0], label="Кнопка"), *field["attempts"][1:]])),
            dict(row, steps=[dict(steps[0], source="different"), *steps[1:]]),
            dict(row, steps=[malformed_step, *steps[1:]],
                 field=dict(field, attempts=[malformed_attempt, *field["attempts"][1:]])),
            dict(row, field=dict(field, attempts=[dict(field["attempts"][0], ms=-1), *field["attempts"][1:]])),
            dict(row, field=dict(field, attempts=[dict(field["attempts"][0], progress=1), *field["attempts"][1:]])),
            journey_report(["detour", *["advance"] * 5]),
            journey_report(["back", *["advance"] * 5]),
            journey_report([*["advance"] * 5, "miss"]),
        ):
            with self.subTest(row=invalid):
                self.assertFalse(bench.verified_run(invalid))

    def test_motion_diagnostics_include_measured_failures_and_split_pointer_modes(self):
        path = report(scene="path", surface="windows", pointer="gesture", requested_pointer="gesture",
                      requested_seed=7, calls=[], tokens=None, steps=[gesture_step()],
                      field=dict(ok=True, misses=0, seed=7, coverage_pct=100, exits=0))
        missed_path = dict(path, ok=False, error="miss", steps=[gesture_step(capture_ms=50, verified=False)],
                           field=dict(ok=False, misses=0, seed=7, coverage_pct=20, exits=3))
        wrong_seed = dict(path, field=dict(ok=True, misses=0, seed=6, coverage_pct=2, exits=9))
        slider = dict(path, scene="slider", ok=False, error="miss",
                      field=dict(ok=False, misses=0, seed=7, error=61))
        locate = report(surface="windows", pointer="locate", steps=[dict(source="dexter", ms=5, verified=True,
                                                                        capture_ms=8)])
        gesture = report(surface="windows", pointer="gesture", steps=[gesture_step(), gesture_step()])
        path_group, slider_group, locate_group, gesture_group = bench.summarize(
            [path, missed_path, wrong_seed, slider, locate, gesture],
        )
        self.assertEqual((path_group["verified"], path_group["failed"]), (1, 2))
        self.assertEqual(path_group["seed_policy"], "seeded")
        self.assertEqual(path_group["errors"], dict(miss=1, seed_mismatch=1))
        self.assertEqual(path_group["p50"]["coverage_pct"], 60)
        self.assertEqual(path_group["p95"]["exits"], 2.85)
        self.assertEqual(path_group["p50"]["capture_ms"], 40)
        self.assertEqual(path_group["p50"]["input_checks_ms"], 4)
        self.assertEqual(path_group["p50"]["send_input_ms"], 0.126)
        self.assertEqual(path_group["samples"]["capture_ms"], 2)
        self.assertEqual(path_group["total_tokens"], 0)
        self.assertEqual(slider_group["verified"], 0)
        self.assertEqual(slider_group["p50"]["error"], 61)
        self.assertEqual((locate_group["pointer"], gesture_group["pointer"]), ("locate", "gesture"))
        self.assertEqual(locate_group["p50"]["capture_ms"], 8)
        self.assertIsNone(locate_group["p50"]["send_input_ms"])
        self.assertEqual(gesture_group["p50"]["capture_ms"], 60)
        self.assertEqual(gesture_group["p50"]["input_checks_ms"], 8)
        self.assertEqual(gesture_group["p50"]["send_input_ms"], 0.252)

    def test_motion_with_planner_calls_is_unverified(self):
        row = report(scene="path", surface="windows", pointer="gesture", calls=[{}],
                     steps=[gesture_step()], field=dict(ok=True, misses=0, coverage_pct=100))
        group, = bench.summarize([row])
        self.assertEqual(group["errors"], {"motion_llm_unverified": 1})
        self.assertEqual(group["total_tokens"], 25)
        self.assertIsNone(group["p50"]["coverage_pct"])


class CaseTests(unittest.TestCase):
    def test_dry_run_builds_twenty_ab_pairs_for_each_surface(self):
        args = ["--dry-run", "--scene", "canvas", "--surface", "windows", "browser", "--models", "gpt-synthetic",
                "--modes", "single", "--planning", "batch", "stream", "--repeat", "20",
                "--seed", str(bench.MAX_SEED)]
        with patch.object(bench.httpx, "Client") as client, redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(bench.main(args), 0)
        client.assert_not_called()
        cases = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(cases), 80)
        self.assertTrue(all(case["mode"] == "single" and case["engine"] == "direct" for case in cases))
        self.assertTrue(all("pointer" not in case for case in cases))
        for surface in ("windows", "browser"):
            seeds = []
            for index, (seed, pair) in enumerate(groupby(
                (case for case in cases if case["surface"] == surface), key=lambda case: case["seed"],
            )):
                order = ["batch", "stream"]
                self.assertEqual([case["planning"] for case in pair], order if index % 2 == 0 else order[::-1])
                seeds.append(seed)
            self.assertEqual(seeds, [bench.MAX_SEED, *range(19)])

    def test_canvas_pointer_order_on_both_surfaces(self):
        args = bench.parse_args(["--scene", "canvas", "--pointers", "locate", "gesture", "--models", "gpt-synthetic",
                                 "--modes", "batch", "--surfaces", "windows", "browser", "--repeat", "2", "--seed", "7"])
        cases = list(bench.build_cases(args))
        self.assertTrue(all(bench.skip_reason(case) is None for case in cases))
        for surface in ("windows", "browser"):
            self.assertEqual([(case["seed"], case["pointer"]) for case in cases if case["surface"] == surface],
                             [(7, "locate"), (7, "gesture"), (8, "gesture"), (8, "locate")])
        browser = next(case for case in cases if case["surface"] == "browser" and case["pointer"] == "gesture")
        for options in (dict(engine="uia"), dict(scene="buttons"), dict(scene="path"), dict(scene="journey")):
            with self.subTest(options=options):
                self.assertIsNotNone(bench.skip_reason(dict(browser, **options)))

    def test_slider_and_path_default_to_one_direct_gesture_per_seed(self):
        args = bench.parse_args(["--scenes", "slider", "path", "--repeat", "2", "--seed", "7"])
        cases = list(bench.build_cases(args))
        self.assertEqual(len(cases), 4)
        self.assertEqual({(case["scene"], case["seed"]) for case in cases},
                         {("slider", 7), ("path", 7), ("slider", 8), ("path", 8)})
        self.assertTrue(all(not bench.skip_reason(case) for case in cases))
        self.assertEqual({(case["engine"], case["surface"], case["pointer"], case["planning"]) for case in cases},
                         {("direct", "windows", "gesture", "batch")})
        self.assertEqual(cases[0]["goal"], "Drag the green slider handle horizontally to the orange target and release it")
        self.assertEqual(cases[1]["goal"], "Drag the green dot along the path to the orange circle")
        for options, reason in ((dict(pointer="locate"), "motion_requires_windows_direct_gesture"),
                                (dict(engine="uia"), "motion_requires_windows_direct_gesture"),
                                (dict(surface="browser"), "motion_requires_windows_direct_gesture"),
                                (dict(planning="stream"), "motion_requires_batch_planning")):
            self.assertEqual(bench.skip_reason(dict(cases[0], **options)), reason)

    def test_moving_dry_run_uses_both_surfaces_without_seed(self):
        args = ["--scene", "moving", "canvas", "--surfaces", "windows", "browser", "--modes", "batch",
                "--models", "gpt-synthetic", "--planning", "batch", "stream", "--repeat", "2",
                "--seed", "7", "--dry-run"]
        with (patch.object(bench.httpx, "Client") as client, redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO()) as stderr):
            self.assertEqual(bench.main(args), 0)
        client.assert_not_called()
        cases = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertIn("без seed и пар по траекториям", stderr.getvalue())
        moving = [case for case in cases if case["scene"] == "moving"]
        self.assertEqual(len(moving), 8)
        self.assertEqual({case["surface"] for case in moving}, {"windows", "browser"})
        self.assertEqual({case["planning"] for case in moving}, {"batch", "stream"})
        self.assertTrue(all("seed" not in case and "skip_reason" not in case for case in moving))
        self.assertEqual({case["target_count"] for case in moving}, {8})
        self.assertTrue(all(case["engine"] == "direct" and case["goal"] ==
                            "Нажми движущиеся зелёные кнопки от 1 до 8 по порядку, каждую один раз" for case in moving))
        canvas = [case for case in cases if case["scene"] == "canvas"]
        self.assertEqual({case["seed"] for case in canvas}, {7, 8})
        self.assertTrue(all("target_count" not in case for case in canvas))
        self.assertEqual(bench.skip_reason(dict(moving[0], seed=7)), "moving_requires_unseeded")
        group, = bench.summarize([moving_report()])
        self.assertEqual(group["seed_policy"], "random_unpaired")
        self.assertEqual(group["verified"], 1)

    def test_moving_fps_without_pointer_keeps_browser_locate(self):
        args = ["--scene", "moving", "canvas", "--surfaces", "windows", "browser", "--models", "gpt-synthetic",
                "--modes", "batch", "--repeat", "2", "--fps", "5", "10", "15", "--dry-run"]
        with (patch.object(bench.httpx, "Client") as client, redirect_stdout(io.StringIO()) as stdout,
              redirect_stderr(io.StringIO())):
            self.assertEqual(bench.main(args), 0)
        client.assert_not_called()
        cases = [json.loads(line) for line in stdout.getvalue().splitlines()]
        gestures = [case for case in cases if "stream_fps" in case]
        self.assertEqual([case["stream_fps"] for case in gestures], [5, 10, 15, 15, 10, 5])
        self.assertEqual({(case["scene"], case["surface"], case["pointer"]) for case in gestures},
                         {("moving", "windows", "gesture")})
        browser = [case for case in cases if case["scene"] == "moving" and case["surface"] == "browser"]
        self.assertEqual(len(browser), 2)
        self.assertTrue(all("pointer" not in case and "stream_fps" not in case for case in browser))
        self.assertTrue(all("skip_reason" not in case for case in cases))
        self.assertEqual(bench.skip_reason(dict(gestures[0], pointer="locate")), "fps_requires_moving_direct_gesture")

    def test_browser_fps_expands_only_moving_gestures(self):
        args = bench.parse_args(["--scene", "moving", "canvas", "--surface", "browser", "--pointers",
                                 "locate", "gesture", "--fps", "5", "15", "--repeat", "2",
                                 "--modes", "batch", "--models", "gpt-synthetic"])
        cases = list(bench.build_cases(args))
        self.assertTrue(all(bench.skip_reason(case) is None for case in cases))
        self.assertEqual([(case["pointer"], case.get("stream_fps")) for case in cases if case["scene"] == "moving"],
                         [("locate", None), ("gesture", 5), ("gesture", 15),
                          ("gesture", 15), ("gesture", 5), ("locate", None)])
        canvas = [case for case in cases if case["scene"] == "canvas"]
        self.assertEqual([case["pointer"] for case in canvas], ["locate", "gesture", "gesture", "locate"])
        self.assertTrue(all("stream_fps" not in case for case in canvas))
        self.assertTrue(all("seed" not in case for case in cases if case["scene"] == "moving"))
        for case in [*canvas[:2], cases[0]]:
            self.assertEqual(bench.skip_reason(dict(case, stream_fps=0)), "fps_requires_moving_direct_gesture")

    def test_moving_fps_keeps_a_single_locate_variant_and_omits_default_fps(self):
        args = ["--scene", "moving", "--pointers", "locate", "gesture", "--models", "gpt-synthetic", "--modes", "batch"]
        locate, gesture = bench.build_cases(bench.parse_args(args))
        self.assertNotIn("stream_fps", locate)
        self.assertNotIn("stream_fps", gesture)
        cases = list(bench.build_cases(bench.parse_args(args + ["--fps", "15", "5", "15"])))
        self.assertEqual([(case["pointer"], case.get("stream_fps")) for case in cases],
                         [("locate", None), ("gesture", 15), ("gesture", 5)])

    def test_moving_accepts_one_supported_target_count_and_updates_the_goal(self):
        args = ["--scene", "moving", "--modes", "batch", "--models", "gpt-synthetic"]
        for count in (4, 6, 8, 12):
            with self.subTest(count=count):
                case, = bench.build_cases(bench.parse_args(args + ["--target-count", str(count)]))
                self.assertEqual(case["target_count"], count)
                self.assertEqual(case["target_radius"], 28)
                self.assertEqual(case["goal"], f"Нажми движущиеся зелёные кнопки от 1 до {count} по порядку, каждую один раз")
                self.assertIsNone(bench.skip_reason(case))
        custom, = bench.build_cases(bench.parse_args(args + ["--target-count", "6", "--goal", "Произвольная цель"]))
        self.assertEqual((custom["target_count"], custom["goal"]), (6, "Произвольная цель"))
        large, = bench.build_cases(bench.parse_args(args + ["--target-radius", "66"]))
        self.assertEqual(large["target_radius"], 66)
        self.assertIsNone(bench.skip_reason(large))

    def test_journey_dry_run_uses_fixed_goal_and_seed_on_both_surfaces(self):
        args = ["--scene", "journey", "--surface", "windows", "browser", "--models", "gpt-synthetic",
                "--repeat", "2", "--seed", str(bench.MAX_SEED), "--goal", "Пройти по подсказке", "--dry-run"]
        with patch.object(bench.httpx, "Client") as client, redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(bench.main(args), 0)
        client.assert_not_called()
        cases = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(cases), 4)
        self.assertEqual({(case["surface"], case["seed"]) for case in cases},
                         {("windows", bench.MAX_SEED), ("browser", bench.MAX_SEED), ("windows", 0), ("browser", 0)})
        for case in cases:
            self.assertEqual(case["goal"], "Покажи код для получения оплаченного заказа в пункте выдачи.")
            self.assertEqual((case["engine"], case["pointer"], case["mode"], case["planning"]),
                             ("direct", "locate", "batch", "batch"))
            self.assertNotIn("skip_reason", case)
        for options, reason in ((dict(pointer="gesture"), "journey_requires_direct_batch_locate"),
                                (dict(mode="single"), "journey_requires_direct_batch_locate"),
                                (dict(planning="stream"), "journey_requires_direct_batch_locate"),
                                (dict(engine="uia"), "journey_requires_direct_batch_locate"),
                                (dict(goal="Другой запрос"), "journey_requires_fixed_goal"),
                                (dict(seed=True), "journey_requires_seed")):
            self.assertEqual(bench.skip_reason(dict(cases[0], **options)), reason)

    def test_default_and_custom_goals(self):
        args = ["--scene", "canvas", "buttons", "--models", "gpt-synthetic", "--modes", "batch", "--stream"]
        canvas, buttons, moving = bench.build_cases(bench.parse_args(args))
        numbered = "Нажми зелёные кнопки 1, 2, 3 и 4 по порядку"
        self.assertEqual(canvas["goal"], numbered)
        self.assertEqual(buttons["goal"], numbered)
        self.assertEqual(moving["goal"], "Нажми START после перемещения кнопки")
        custom = "Нажми четыре кнопки в порядке возрастания"
        with patch.object(bench.httpx, "Client") as client, redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(bench.main(args + ["--dry-run", "--goal", custom]), 0)
        client.assert_not_called()
        self.assertEqual([json.loads(line)["goal"] for line in stdout.getvalue().splitlines()], [custom] * 3)

    def test_rejects_invalid_args(self):
        for flag, value in (("--repeat", "0"), ("--seed", "-1"), ("--seed", str(bench.MAX_SEED + 1)),
                            ("--target-count", "5"), ("--target-count", "4,6"), ("--fps", "7"),
                            ("--goal", "   "), ("--goal", "x" * 801)):
            with self.subTest(flag=flag, value=value), redirect_stdout(io.StringIO()), patch("sys.stderr"):
                with self.assertRaises(SystemExit) as error:
                    bench.parse_args([flag, value])
                self.assertEqual(error.exception.code, 2)


class CompareTests(unittest.TestCase):
    def task(self, **updates):
        task = {name: report()[name] for name in bench.GROUP_FIELDS}
        return dict(dict(task, goal=bench.GOALS["canvas"], seed=7), **updates)

    def test_skips_unsupported_continues_after_failure_checks_response_and_honors_stop(self):
        requests = []
        responses = iter([report(ok=False, error_code="model_error", field=None),
                          report(planning="batch"),
                          report(field=dict(ok=True, misses=0, seed=8)),
                          report(), dict(cancelled=True)])

        def handle(request):
            self.assertEqual(request.url.path, bench.RUN_URL)
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=next(responses))

        tasks = [self.task(engine="uia"), self.task(), self.task(planning="stream"),
                 self.task(), self.task(), self.task(), self.task()]
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                rows = bench.compare(client, tasks, output)
            self.assertEqual(rows, json.loads((output / "runs.json").read_text(encoding="utf-8")))
            skipped, batch, stream = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(requests, tasks[1:6])
        self.assertEqual(skipped["skipped"], 1)
        self.assertEqual(skipped["runs"], 0)
        self.assertEqual(skipped["skip_reasons"], {"canvas_requires_direct": 1})
        self.assertEqual(batch["verified"], 1)
        self.assertEqual(batch["errors"], dict(model_error=1, seed_mismatch=1, stopped=1))
        self.assertEqual(stream["errors"], dict(configuration_mismatch=1))
        self.assertEqual(rows[2]["reported"], dict(planning="batch"))

    def test_dexter_timeout_continues_and_explicit_stop_ends_series(self):
        message = "Остановлено или истекло время подключения к Dexter"
        responses = iter((report(ok=False, error=message), report(), report(ok=False, error=message, error_code="stopped")))
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=next(responses)))
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=transport) as client:
                rows = bench.compare(client, [self.task()] * 4, output)
            summary, = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(len(rows), 3)
        self.assertEqual(summary["verified"], 1)
        self.assertEqual(summary["errors"], {message: 1, "stopped": 1})
        self.assertFalse(bench.stopped(dict(error="Остановлено или истекло время потока Dexter")))

    def test_report_must_confirm_requested_pointer_and_actual_executor(self):
        raw = report(surface="windows", steps=[gesture_step()])
        responses = iter((raw, dict(raw, pointer="locate"),
                          dict(raw, pointer="gesture", steps=[dict(source="dexter", verified=True, ms=10)]),
                          dict(raw, pointer="gesture")))
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=next(responses))

        task = self.task(surface="windows", pointer="gesture")
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                rows = bench.compare(client, [task] * 4, output)
            group, = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(requests, [task] * 4)
        self.assertEqual([bench.pointer_status(row) for row in rows], ["missing", "mismatch", "mismatch", "matched"])
        self.assertEqual(group["pointer"], "gesture")
        self.assertEqual(group["pointer_checks"], dict(matched=1, missing=1, mismatch=2))
        self.assertEqual(group["errors"], dict(pointer_missing=1, pointer_mismatch=2))
        self.assertEqual(group["samples"]["capture_ms"], 1)

    def test_browser_canvas_gesture_posts_and_distinguishes_reported_physical_surface(self):
        raw = report(pointer="gesture", steps=[gesture_step()], first_action_ms=100, total_ms=200)
        slow = dict(raw, first_action_ms=9900, total_ms=9900)
        responses = iter((raw, dict(slow, surface="windows"),
                          dict(slow, pointer="locate", steps=[dict(source="dexter", ms=10, verified=True)])))
        task = self.task(pointer="gesture")
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=next(responses))

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                rows = bench.compare(client, [task] * 3, Path(temp_dir))
        self.assertEqual(requests, [task] * 3)
        self.assertTrue(all("stream_fps" not in row for row in rows))
        self.assertEqual(rows[1]["reported"], {"surface": "windows"})
        group, = bench.summarize(rows)
        self.assertEqual((group["surface"], group["pointer"], group["verified"]), ("browser", "gesture", 1))
        self.assertEqual(group["errors"], {"configuration_mismatch": 1, "pointer_mismatch": 1})
        self.assertEqual((group["runs"], group["configuration_rejected"]), (3, 2))
        self.assertEqual(group["attempt_timings"], {
            "first_action_ms": dict(samples=1, p50=100, p95=100),
            "total_ms": dict(samples=1, p50=200, p95=200),
        })

    def test_gesture_failure_continues_and_operator_takeover_stops_without_retry(self):
        motion = report(scene="path", surface="windows", pointer="gesture", calls=[], tokens=None)
        outcomes = [
            dict(motion, ok=False, error="Стенд не подтвердил результат", steps=[gesture_step(verified=False)],
                 field=dict(ok=False, misses=0, seed=7, coverage_pct=10, exits=3)),
            dict(motion, ok=False, error="Пользователь перехватил управление", steps=[], field=None),
        ]
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=outcomes[len(requests)-1])

        cases = [self.task(scene="path", surface="windows", pointer="gesture", seed=seed) for seed in range(7, 10)]
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                bench.compare(client, cases, output)
            group, = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(requests, cases[:2])
        self.assertEqual(group["errors"], {"Стенд не подтвердил результат": 1, "stopped": 1})
        self.assertEqual(group["p50"]["coverage_pct"], 10)

    def test_moving_count_mismatch_stays_in_requested_group(self):
        raw = moving_report(4)
        raw["steps"] = [dict(step, capture_ms=42) for step in raw["steps"]]
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=raw)

        task = self.task(scene="moving", target_count=8)
        del task["seed"]
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                row, = bench.compare(client, [task], output)
            group, = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(requests, [task])
        self.assertEqual((row["requested_target_count"], row["target_count"]), (8, 4))
        self.assertEqual((group["target_count"], group["verified"]), (8, 0))
        self.assertEqual(group["errors"], {"target_count_mismatch": 1})
        self.assertEqual(group["samples"]["capture_ms"], 0)

    def test_moving_fps_uses_reported_setting_and_prints_score_for_completed_misses(self):
        raw = completed_moving([1, None, 3, 4], [30, 20, 25, 30])
        raw.update(surface="windows", pointer="gesture", stream_fps=15,
                   steps=[dict(step, source="dexter_gesture") for step in raw["steps"]])
        task = self.task(scene="moving", surface="windows", pointer="gesture", target_count=4, stream_fps=15)
        del task["seed"]
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=raw)

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()) as stdout:
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                row, = bench.compare(client, [task], output)
            group, = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(requests, [task])
        self.assertEqual((row["requested_stream_fps"], row["stream_fps"], group["stream_fps"]), (15, 15, 15))
        self.assertEqual(group["errors"], {"3/4": 1})
        self.assertEqual(group["verified"], 0)
        self.assertEqual(group["moving"]["completed"], 1)
        self.assertIn("gesture@15fps 3/4", stdout.getvalue())

    def test_pair_summary_keeps_failures_and_saves_the_last_open_pair(self):
        args = bench.parse_args(["--scene", "canvas", "--surface", "browser", "--models", "gpt-synthetic",
                                 "--modes", "batch", "--planning", "batch", "stream", "--repeat", "3", "--seed", "7"])
        cases = list(bench.build_cases(args))
        requests = []
        answers = iter([
            report(first_action_ms=200, total_ms=700),
            report(planning="stream", first_action_ms=100, total_ms=600),
            report(planning="stream", ok=False, error_code="provider_error", first_action_ms=None, total_ms=1000),
            report(field=dict(ok=True, misses=0, seed=8)),
            dict(cancelled=True),
        ])

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=next(answers))

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            metadata_path = output / "metadata.json"
            metadata_path.write_text('{"gpu":"synthetic","warmup":"cold"}', encoding="utf-8")
            metadata = bench.parse_args(["--metadata", str(metadata_path)]).metadata
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                rows = bench.compare(client, cases, output, paired=True, metadata=metadata)
            self.assertEqual(rows, json.loads((output / "runs.json").read_text(encoding="utf-8")))
            batch, stream = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(requests, cases[:5])
        self.assertEqual([row["pair_id"] for row in rows], [1, 1, 2, 2, 3])
        self.assertEqual(batch["metadata"], dict(gpu="synthetic", warmup="cold"))
        self.assertEqual((batch["runs"], batch["verified"], stream["runs"], stream["verified"]), (3, 2, 2, 1))
        self.assertEqual(stream["attempt_timings"]["total_ms"], dict(samples=2, p50=800, p95=980))
        self.assertIsNone(batch["total_calls"])
        self.assertEqual(stream["total_calls"], 2)
        self.assertEqual(batch["pairs"], stream["pairs"])
        self.assertEqual(stream["pairs"], dict(
            started=3, complete=2, incomplete=1, both_verified=1, batch_first=1, stream_first=1,
            stream_minus_batch_ms={name: dict(samples=1, p50=-100, p95=-100) for name in bench.BENCH_LATENCIES},
        ))

    def test_pairing_requires_the_same_goal_and_seed(self):
        cases = [self.task(), self.task(planning="stream", goal="Другая команда"),
                 self.task(planning="stream", seed=8)]
        answers = iter((report(), report(planning="stream"),
                        report(planning="stream", field=dict(ok=True, misses=0, seed=8))))
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=next(answers)))
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=transport) as client:
                rows = bench.compare(client, cases, output, paired=True)
        self.assertEqual([row["pair_id"] for row in rows], [1, 2, 3])
        batch, stream = bench.summarize(rows)
        self.assertEqual(batch["pairs"]["incomplete"], 3)
        self.assertEqual(stream["pairs"]["both_verified"], 0)
        self.assertIsNone(stream["pairs"]["stream_minus_batch_ms"]["first_action_ms"]["p95"])

    def test_write_results_saves_raw_run_before_summarizing(self):
        rows = [report()]
        with TemporaryDirectory() as temp_dir:
            output = Path(temp_dir)
            with patch.object(bench, "summarize", side_effect=ValueError("summary failed")):
                with self.assertRaisesRegex(ValueError, "summary failed"):
                    bench.write_results(output, rows)
            self.assertEqual(rows, json.loads((output / "runs.json").read_text(encoding="utf-8")))

    def test_compare_persists_a_recovered_journey_and_its_counters(self):
        response = journey_report(["miss", "detour", "back", *["advance"] * 5])
        task = self.task(scene="journey", goal=bench.GOALS["journey"], pointer="locate")
        requests = []

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json=response)

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.test", transport=httpx.MockTransport(handle)) as client:
                rows = bench.compare(client, [task], output)
            group, = json.loads((output / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(json.loads((output / "runs.json").read_text(encoding="utf-8")), rows)
        self.assertEqual(requests, [task])
        self.assertEqual((group["verified"], group["total_tokens"]), (1, 25))
        self.assertEqual(group["journey"]["recovered"]["rate"], 1)
        self.assertEqual(group["journey"]["returns"]["total"], 1)

    def test_compare_labels_journey_deviation_with_and_without_extra_clicks(self):
        responses = iter((journey_report(["advance"] * 5, off_target_at=(1,)),
                          journey_report(["miss", *["advance"] * 5], run_id="extra", off_target_at=(2,))))
        transport = httpx.MockTransport(lambda _: httpx.Response(200, json=next(responses)))
        task = self.task(scene="journey", goal=bench.GOALS["journey"], pointer="locate")
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()) as stdout:
            with httpx.Client(base_url="http://bench.test", transport=transport) as client:
                bench.compare(client, [task, task], Path(temp_dir))
        first, second = stdout.getvalue().splitlines()
        self.assertIn("locate С отклонением ", first)
        self.assertIn("locate С исправлением и отклонением от выбора ", second)

    def test_legacy_manual_stop_messages(self):
        for message in ("Остановлено", "Остановлено по Esc", "Остановлено. Проверьте последнее действие",
                        "Задача остановлена", "Задача остановлена. Проверьте последнее действие"):
            with self.subTest(message=message):
                self.assertTrue(bench.stopped(dict(error=message)))

    def test_http_failure_saves_partial_results_before_stopping(self):
        transport = httpx.MockTransport(lambda _: httpx.Response(422, text="unexpected body"))
        with TemporaryDirectory() as temp_dir, httpx.Client(base_url="http://bench.test", transport=transport) as client:
            output = Path(temp_dir)
            with self.assertRaisesRegex(RuntimeError, "http_422"):
                bench.compare(client, [self.task(), self.task()], output)
            row, = json.loads((output / "runs.json").read_text(encoding="utf-8"))
            self.assertEqual(row["benchmark_error"], "http_422")

    def test_local_interrupt_saves_partial_results(self):
        def interrupt(_):
            raise KeyboardInterrupt

        with TemporaryDirectory() as temp_dir, httpx.Client(
            base_url="http://bench.test", transport=httpx.MockTransport(interrupt),
        ) as client:
            output = Path(temp_dir)
            with self.assertRaises(KeyboardInterrupt):
                bench.compare(client, [self.task()], output)
            row, = json.loads((output / "runs.json").read_text(encoding="utf-8"))
            self.assertTrue(row["stopped"])


if __name__ == "__main__":
    unittest.main()
