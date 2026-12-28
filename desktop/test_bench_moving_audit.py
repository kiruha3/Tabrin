import io
import json
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import httpx

from desktop import bench_moving_audit as audit, bench_skydrive


def moving_row(count=8, *, fps=10, run_id="field-a", recorded=None):
    if recorded is None:
        recorded = count
    attempts = [
        dict(expected=position, button=position, ms=1000 + position*100,
             x=40, y=50, distance_px=27)
        for position in range(1, recorded+1)
    ]
    steps = [
        dict(source="dexter_gesture", presses=1, right_presses=0, scroll_ticks=0, verified=True,
             ms=100 + index*10, first_press_ms=80 + index*10,
             capture_ms=15, input_checks_ms=20, send_input_ms=8, stream_frames=3,
             stream_fps=8.5, press_frame_number=2, press_frame_age_ms=30 + index*10)
        for index in range(recorded)
    ]
    return dict(
        scene="moving", engine="direct", surface="windows", planning="batch", mode="batch",
        pointer="gesture", model="model-a", provider="provider-a", requested_pointer="gesture",
        target_count=count, requested_target_count=count, stream_fps=fps, requested_stream_fps=fps,
        completed=False, ok=False, verified=False, steps=steps, first_action_ms=1050, total_ms=1900,
        field=dict(run_id=run_id, mode="moving", target_count=count, diameter_px=56,
                   attempts=attempts, completed=recorded == count),
    )


def moving_reply(pointer, run_id, elapsed):
    row = moving_row(run_id=run_id)
    row.update(surface="browser", pointer=pointer, completed=True, ok=True, first_action_ms=elapsed,
               total_ms=elapsed)
    row["field"].update(ok=True, order=list(range(1, 9)), misses=0)
    del row["requested_pointer"], row["requested_stream_fps"]
    if pointer == "locate":
        del row["stream_fps"]
        row["steps"] = [dict(source="dexter", ms=10, verified=True) for _ in row["steps"]]
    return row


def compare_replies(requested_pointer, *replies):
    task = dict(scene="moving", engine="direct", surface="browser", mode="batch", planning="batch",
                model="model-a", goal="Fixture", target_count=8)
    if requested_pointer is not None:
        task["pointer"] = requested_pointer
    outcomes = iter(replies)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=next(outcomes)))
    with (httpx.Client(base_url="http://bench.test", transport=transport) as client,
          patch.object(bench_skydrive, "write_results"), redirect_stdout(io.StringIO())):
        return bench_skydrive.compare(client, [task] * len(replies), Path("."))


def group(*rows):
    return audit.summarize([("runs.json", rows)])["groups"][0]


class MovingAuditTests(unittest.TestCase):
    def test_eight_and_twelve_remain_separate_and_use_entire_circle(self):
        eight = moving_row()
        eight["field"]["attempts"][0]["distance_px"] = 28.05
        eight["field"]["order"] = []
        eight["field"]["misses"] = 8
        twelve = moving_row(12, run_id="field-b")
        data = audit.summarize([("runs.json", [eight, twelve])])
        first, second = data["groups"]
        for count, result in ((8, first), (12, second)):
            with self.subTest(count=count):
                self.assertEqual(result["series"]["completed"], 1)
                self.assertEqual(result["series"]["perfect"], 1)
                self.assertEqual(result["attempts"]["all"]["hits"], count)
                self.assertEqual(result["attempts"]["subsequent"]["planned_positions"], count-1)
                self.assertEqual(result["attempts"]["first"]["hits_per_recorded_attempt"]["rate"], 1)

    def test_miss_wrong_button_and_inconsistent_hit_are_distinct(self):
        row = moving_row()
        first, second, third = row["field"]["attempts"][:3]
        first.update(button=None, distance_px=35)
        second.update(button=1, distance_px=50)
        third.update(distance_px=28.1)
        result = group(row)
        counts = result["attempts"]["all"]
        self.assertEqual(
            [counts[key] for key in ("recorded_attempts", "hits", "wrong_button", "misses", "unclassified_attempts")],
            [8, 5, 1, 1, 1],
        )
        self.assertEqual(counts["hits_per_recorded_attempt"]["rate"], 5/8)
        self.assertEqual(result["series"]["completed"], 0)
        self.assertEqual(result["series"]["with_damaged_journal"], 1)
        self.assertEqual(result["gestures"]["all"]["matched_gestures"], 0)

    def test_attempt_geometry_and_timestamp_must_be_valid(self):
        for key, value in (("x", None), ("y", -1), ("ms", None), ("ms", 1000), ("ms", float("inf"))):
            with self.subTest(key=key, value=value):
                row = moving_row()
                attempt = row["field"]["attempts"][1]
                if value is None:
                    attempt.pop(key)
                else:
                    attempt[key] = value
                result = group(row)
                self.assertEqual(result["series"]["completed"], 0)
                self.assertEqual(result["series"]["perfect"], 0)
                self.assertEqual(result["series"]["with_damaged_journal"], 1)
                self.assertEqual(result["attempts"]["all"]["unclassified_attempts"], 1)
                self.assertEqual(result["gestures"]["all"]["matched_gestures"], 0)

    def test_complete_series_with_wrong_button_and_miss_stays_complete(self):
        row = moving_row(12)
        row["field"]["attempts"][3].update(button=10, distance_px=45)
        row["field"]["attempts"][9].update(button=None, distance_px=85)
        row["steps"][3]["verified"] = row["steps"][9]["verified"] = False
        result = group(row)
        self.assertEqual(result["series"]["completed"], 1)
        self.assertEqual(result["series"]["perfect"], 0)
        self.assertEqual(result["attempts"]["all"]["hits"], 10)
        self.assertEqual(result["gestures"]["all"]["matched_gestures"], 12)

    def test_partial_run_keeps_real_attempts_separate_from_missing_positions(self):
        row = moving_row(recorded=3)
        row["stopped"] = True
        row["field"]["attempts"][0].update(button=None, distance_px=32)
        row["steps"][0]["verified"] = False
        result = group(row)
        counts = result["attempts"]["all"]
        self.assertEqual(result["series"]["incomplete"], 1)
        self.assertEqual(result["series"]["stopped"], 1)
        self.assertEqual((counts["hits"], counts["misses"], counts["unrecorded_positions"]), (2, 1, 5))
        self.assertEqual((counts["hits_per_recorded_attempt"]["rate"], counts["hits_per_planned_position"]["rate"]),
                         (2/3, 2/8))
        self.assertEqual(result["gestures"]["all"]["matched_gestures"], 3)
        self.assertEqual(result["timings"]["between_clicks_ms"], dict(samples=2, p50=100, p95=100))

    def test_no_field_keeps_known_plan_and_skips_do_not_count_as_launched(self):
        failed = moving_row(12, recorded=0)
        del failed["field"]
        failed["benchmark_error"] = "ReadTimeout"
        failed["error"] = "Остановлено или истекло время подключения"
        skipped = deepcopy(failed)
        skipped["skip_reason"] = "unsupported"
        result = group(failed, skipped)
        self.assertEqual(result["series"]["started"], 1)
        self.assertEqual(result["series"]["skipped"], 1)
        self.assertEqual(result["series"]["incomplete"], 1)
        self.assertEqual(result["series"]["stopped"], 0)
        counts = result["attempts"]["all"]
        self.assertEqual((counts["planned_positions"], counts["unrecorded_positions"]), (12, 12))
        self.assertIsNone(counts["hits_per_recorded_attempt"]["rate"])
        self.assertEqual(counts["hits_per_planned_position"]["rate"], 0)

    def test_unknown_plan_is_visible_without_an_invented_length(self):
        row = moving_row(recorded=0)
        for key in ("field", "target_count", "requested_target_count"):
            del row[key]
        result = group(row)
        self.assertEqual(result["series"]["unknown_plan_size"], 1)
        self.assertIsNone(result["attempts"]["all"]["hits_per_planned_position"]["rate"])
        self.assertIsNone(result["conditions"]["planned_target_count"])

    def test_attempt_entries_without_a_known_plan_still_count(self):
        row = moving_row(recorded=3)
        for key in ("target_count", "requested_target_count"):
            row.pop(key)
        row["field"].pop("target_count")
        result = group(row)
        self.assertEqual(result["series"]["entries_without_known_plan"], 3)
        self.assertEqual(result["series"]["entries_outside_plan"], 0)
        self.assertEqual(result["attempts"]["first"]["recorded_attempts"], 1)
        self.assertEqual(result["attempts"]["subsequent"]["recorded_attempts"], 2)
        totals = result["attempts"]["all"]
        self.assertEqual((totals["recorded_attempts"], totals["recorded_in_plan"]), (3, 0))
        self.assertEqual(totals["unclassified_attempts"], 3)
        self.assertEqual(totals["unrecorded_positions"], 0)
        self.assertEqual(totals["hits_per_recorded_attempt"]["denominator"], 3)
        self.assertIsNone(totals["hits_per_planned_position"]["rate"])

    def test_ninth_entry_stays_in_recorded_denominator_for_eight_targets(self):
        row = moving_row()
        row["field"]["attempts"].append(dict(expected=9, button=None, ms=1900, x=1, y=1, distance_px=42))
        result = group(row)
        self.assertEqual(result["series"]["entries_outside_plan"], 1)
        self.assertEqual(result["series"]["perfect"], 0)
        self.assertEqual(result["attempts"]["subsequent"]["recorded_attempts"], 8)
        totals = result["attempts"]["all"]
        self.assertEqual((totals["recorded_attempts"], totals["recorded_in_plan"]), (9, 8))
        self.assertEqual(totals["unclassified_attempts"], 1)
        self.assertEqual(totals["unrecorded_positions"], 0)
        self.assertEqual(totals["hits_per_recorded_attempt"]["rate"], 8/9)

    def test_duplicate_run_ids_count_once_even_across_archives(self):
        original = moving_row()
        duplicate = deepcopy(original)
        duplicate["run_index"] = 2
        data = audit.summarize([("first", [original]), ("second", [duplicate])], pool=True)
        self.assertEqual(data["duplicate_run_rows"], 1)
        self.assertEqual(data["conflicting_run_ids"], 0)
        self.assertEqual(data["groups"][0]["series"]["started"], 1)
        self.assertEqual(data["groups"][0]["attempts"]["all"]["hits"], 8)

    def test_conflicting_duplicates_are_excluded_in_both_archive_orders(self):
        original = moving_row()
        conflict = deepcopy(original)
        conflict["field"]["attempts"][0]["x"] += 1
        duplicate = deepcopy(original)
        duplicate["run_index"] = 2
        independent = moving_row(run_id="independent", recorded=2)
        archives = [("a", [original, duplicate, independent]), ("b", [conflict])]
        for pool in (False, True):
            for ordered in (archives, list(reversed(archives))):
                with self.subTest(pool=pool, first=ordered[0][0]):
                    data = audit.summarize(ordered, pool=pool)
                    self.assertEqual(data["duplicate_run_rows"], 2)
                    self.assertEqual(data["conflicting_duplicate_run_rows"], 2)
                    self.assertEqual(data["conflicting_run_ids"], 1)
                    self.assertEqual(len(data["groups"]), 1)
                    result = data["groups"][0]
                    self.assertEqual(result["series"]["started"], 1)
                    self.assertEqual(result["series"]["completed"], 0)
                    self.assertEqual(result["series"]["perfect"], 0)
                    self.assertEqual(result["attempts"]["all"]["hits"], 2)
                    self.assertEqual(result["gestures"]["all"]["matched_gestures"], 2)

    def test_pool_only_combines_matching_conditions(self):
        first = moving_row(fps=10)
        default = moving_row(fps=0, run_id="field-b")
        high = moving_row(fps=15, run_id="field-c")
        other = moving_row(run_id="field-d")
        other["provider"] = "provider-b"
        unknown_fps = moving_row(run_id="field-e")
        del unknown_fps["stream_fps"]
        other_goal = moving_row(run_id="field-f")
        other_goal["goal"] = "custom goal"
        archives = [("a", [first]), ("b", [default, high, other, unknown_fps, other_goal])]
        self.assertEqual(len(audit.summarize(archives)["groups"]), 6)
        result = audit.summarize(archives, pool=True)["groups"]
        self.assertEqual(len(result), 5)
        self.assertEqual([item["conditions"]["stream_fps_limit"] for item in result], [10, 15, 10, None, 10])
        self.assertEqual(result[0]["sources"], ["a", "b"])
        self.assertEqual(result[0]["series"]["started"], 2)
        self.assertTrue(result[-1]["conditions"]["goal_sha256"])

    def test_browser_moving_gesture_keeps_its_surface_pointer_and_fps(self):
        windows = moving_row(run_id="windows")
        browser = dict(moving_row(run_id="browser-10", fps=0), surface="browser")
        high_fps = dict(moving_row(run_id="browser-15", fps=15), surface="browser")
        locate = dict(moving_row(run_id="browser-locate"), surface="browser", pointer="locate")
        locate.pop("requested_pointer")
        locate.pop("stream_fps")
        locate.pop("requested_stream_fps")
        locate["steps"] = [dict(source="dexter", ms=10, verified=True) for _ in locate["steps"]]
        groups = audit.summarize([("a", [windows]), ("b", [browser, high_fps, locate])], pool=True)["groups"]
        self.assertEqual([(g["conditions"]["surface"], g["conditions"]["pointer"],
                           g["conditions"]["stream_fps_limit"]) for g in groups],
                         [("windows", "gesture", 10), ("browser", "gesture", 10),
                          ("browser", "gesture", 15), ("browser", "locate", None)])
        self.assertEqual([g["gestures"]["all"]["matched_gestures"] for g in groups], [8, 8, 8, 0])
        self.assertEqual([g["series"]["perfect"] for g in groups], [1, 1, 1, 1])

    def test_compare_disagreement_between_pointer_and_step_source_is_separate(self):
        for pointer, wrong_source in (("gesture", "dexter"), ("locate", "dexter_gesture")):
            with self.subTest(pointer=pointer):
                accepted = moving_reply(pointer, "accepted", 100)
                rejected = moving_reply(pointer, "rejected", 9900)
                rejected["steps"][0]["source"] = wrong_source
                first, second = compare_replies(pointer, accepted, rejected)
                self.assertTrue(bench_skydrive.verified_run(first))
                self.assertFalse(bench_skydrive.verified_run(second))
                summary = audit.summarize([("a", [first]), ("b", [second])], pool=True)
                good, bad = summary["groups"]
                self.assertEqual(good["series"]["perfect"], 1)
                self.assertEqual(good["timings"]["first_action_ms"], dict(samples=1, p50=100, p95=100))
                self.assertEqual(good["timings"]["total_ms"]["p50"], 100)
                self.assertEqual(bad["series"]["perfect"], 0)
                self.assertTrue(bad["conditions"]["configuration_mismatch"])
                self.assertEqual(bad["conditions"]["pointer_error"], "pointer_source_mismatch")
                self.assertEqual(bad["attempts"]["all"]["recorded_attempts"], 8)
                self.assertEqual(bad["gestures"]["all"]["matched_gestures"], 0)
                self.assertEqual(bad["timings"]["first_action_ms"]["p50"], 9900)

    def test_compare_default_locate_and_missing_legacy_request_are_distinct(self):
        locate = moving_reply("locate", "default-locate", 100)
        unexpected_gesture = moving_reply("gesture", "default-gesture", 9900)
        first, second = compare_replies(None, locate, unexpected_gesture)
        self.assertIn("requested_pointer", first)
        self.assertIn("requested_pointer", second)
        self.assertIsNone(first["requested_pointer"])
        self.assertIsNone(second["requested_pointer"])
        self.assertTrue(bench_skydrive.verified_run(first))
        self.assertFalse(bench_skydrive.verified_run(second))

        legacy_gesture = moving_reply("gesture", "legacy-gesture", 100)
        legacy_locate = moving_reply("locate", "legacy-locate", 100)
        summary = audit.summarize([("a", [first, second]), ("b", [legacy_gesture, legacy_locate])], pool=True)
        self.assertEqual([g["series"]["perfect"] for g in summary["groups"]], [1, 0, 1, 1])
        self.assertEqual([g["conditions"]["requested_pointer"] for g in summary["groups"]],
                         ["locate", "locate", None, None])
        self.assertEqual(summary["groups"][1]["conditions"]["pointer_error"], "pointer_mismatch")
        self.assertEqual([g["gestures"]["all"]["matched_gestures"] for g in summary["groups"]], [0, 0, 8, 0])
        self.assertIsNone(second["requested_pointer"])

    def test_browser_gesture_request_needs_reported_gesture_to_credit_telemetry(self):
        for pointer in (None, "locate"):
            with self.subTest(pointer=pointer):
                row = dict(moving_row(), surface="browser", pointer=pointer)
                result = group(row)
                self.assertTrue(result["conditions"]["configuration_mismatch"])
                self.assertEqual(result["series"]["perfect"], 0)
                self.assertEqual(result["attempts"]["all"]["hits"], 8)
                self.assertEqual(result["gestures"]["all"]["matched_gestures"], 0)

    def test_api_fps_7_and_12_remain_distinct_without_step_limits(self):
        rows = [moving_row(fps=fps, run_id=f"run-{fps}") for fps in (7, 12)]
        result = audit.summarize([("a", rows[:1]), ("b", rows[1:])], pool=True)["groups"]
        self.assertEqual([(g["conditions"]["stream_fps_limit"], g["series"]["perfect"]) for g in result],
                         [(7, 1), (12, 1)])
        self.assertEqual([g["gestures"]["all"]["matched_gestures"] for g in result], [8, 8])

    def test_fps_disagreement_is_an_isolated_unverified_group(self):
        legacy = dict(moving_row(fps=0, run_id="legacy"), surface="browser", first_action_ms=100)
        current = dict(moving_row(run_id="current"), surface="browser", first_action_ms=100)
        current["steps"] = [dict(step, fps_limit=10) for step in current["steps"]]
        mismatch = dict(moving_row(run_id="conflict"), surface="browser", first_action_ms=9900)
        mismatch["steps"] = [dict(step, fps_limit=5) for step in mismatch["steps"]]
        invalid = dict(moving_row(run_id="invalid"), surface="browser", first_action_ms=9900)
        invalid["steps"][0]["fps_limit"] = None
        result = audit.summarize([("a", [legacy, current]), ("b", [mismatch, invalid])], pool=True)["groups"]
        self.assertEqual([g["series"]["perfect"] for g in result], [2, 0, 0])
        for item, observed_limits in zip(result[-2:], ((5,), ())):
            conditions = item["conditions"]
            self.assertTrue(conditions["configuration_mismatch"])
            self.assertTrue(conditions["fps_limit_mismatch"])
            self.assertIsNone(conditions["stream_fps_limit"])
            self.assertEqual(conditions["reported_stream_fps_limit"], 10)
            self.assertEqual(conditions["step_fps_limits"], observed_limits)
            self.assertEqual(item["attempts"]["all"]["recorded_attempts"], 8)
            self.assertEqual(item["timings"]["first_action_ms"]["p50"], 9900)
            self.assertEqual(item["gestures"]["all"]["matched_gestures"], 0)
        self.assertEqual(result[0]["timings"]["first_action_ms"], dict(samples=2, p50=100, p95=100))

    def test_surface_and_pointer_mismatches_do_not_mix_attempt_timings(self):
        baseline = dict(moving_row(run_id="baseline"), surface="browser", first_action_ms=100)
        wrong_surface = dict(moving_row(run_id="wrong_surface"), surface="browser", first_action_ms=9900,
                             reported={"surface": "windows"})
        wrong_pointer = dict(moving_row(run_id="wrong_pointer"), surface="browser", first_action_ms=9900,
                             pointer="locate")
        result = audit.summarize([("a", [baseline]), ("b", [wrong_surface, wrong_pointer])], pool=True)
        self.assertEqual([g["timings"]["first_action_ms"]["p50"] for g in result["groups"]], [100, 9900, 9900])
        self.assertEqual([g["series"]["perfect"] for g in result["groups"]], [1, 0, 0])

    def test_reported_scenes_stay_separate_and_configuration_mismatches_are_not_perfect(self):
        matching = moving_row()
        canvas = moving_row(run_id="canvas-field")
        canvas["reported"] = {"scene": "canvas"}
        journey = moving_row(run_id="journey-field")
        journey["reported"] = {"scene": "journey"}
        wrong_pointer = moving_row(run_id="pointer-field")
        wrong_pointer["requested_pointer"] = "locate"
        data = audit.summarize([("a", [matching, canvas]), ("b", [journey, wrong_pointer])], pool=True)
        self.assertEqual([item["conditions"]["scene"] for item in data["groups"]],
                         ["moving", "canvas", "journey", "moving"])
        self.assertEqual([item["series"]["perfect"] for item in data["groups"]], [1, 0, 0, 0])
        self.assertEqual([item["conditions"]["configuration_mismatch"] for item in data["groups"]],
                         [False, True, True, True])

    def test_radius_variants_stay_separate_when_pooling(self):
        rows = [moving_row(run_id="legacy")]
        for radius in (28, 36, 66):
            row = moving_row(run_id=f"radius-{radius}")
            row.update(target_radius=radius, requested_target_radius=radius)
            row["field"]["diameter_px"] = 2 * radius
            row["field"]["attempts"][0]["distance_px"] = radius - 0.1
            rows.append(row)
        mismatch = moving_row(run_id="mismatch")
        mismatch.update(requested_target_radius=36, target_radius=28)
        result = audit.summarize([("a", rows[:2]), ("b", rows[2:] + [mismatch])], pool=True)["groups"]
        self.assertEqual(len(result), 5)
        self.assertNotIn("target_radius", result[0]["conditions"])
        conditions = [item["conditions"] for item in result[1:]]
        self.assertEqual([
            (item["requested_target_radius"], item["target_radius"], item["diameter_px"],
             item["target_radius_mismatch"])
            for item in conditions
        ], [(28, 28, 56, False), (36, 36, 72, False), (66, 66, 132, False), (36, 28, 56, True)])
        self.assertEqual([item["series"]["perfect"] for item in result], [1, 1, 1, 1, 0])
        self.assertTrue(result[-1]["conditions"]["configuration_mismatch"])
        self.assertEqual(result[-1]["attempts"]["all"]["hits"], 8)

    def test_radius_report_can_have_only_the_actual_value(self):
        row = moving_row()
        row["target_radius"] = 36
        row["field"]["diameter_px"] = 72
        result = group(row)
        self.assertEqual(result["series"]["perfect"], 1)
        self.assertEqual(result["conditions"]["target_radius"], 36)
        self.assertIsNone(result["conditions"]["requested_target_radius"])
        self.assertFalse(result["conditions"]["target_radius_mismatch"])

    def test_radius_with_observed_field_requires_actual_radius_and_matching_diameter(self):
        for requested, actual, diameter in (
            (36, 36, 56), (None, 36, 56), (36, None, 72), (36, 36, None),
        ):
            with self.subTest(requested=requested, actual=actual, diameter=diameter):
                row = moving_row()
                if requested is not None:
                    row["requested_target_radius"] = requested
                if actual is not None:
                    row["target_radius"] = actual
                if diameter is None:
                    del row["field"]["diameter_px"]
                else:
                    row["field"]["diameter_px"] = diameter
                result = group(row)
                self.assertTrue(result["conditions"]["target_radius_mismatch"])
                self.assertTrue(result["conditions"]["configuration_mismatch"])
                self.assertEqual(result["series"]["perfect"], 0)

    def test_explicit_radius_must_be_a_supported_integer(self):
        for key in ("requested_target_radius", "target_radius"):
            for value in (True, 36.0, "36", None, 56):
                with self.subTest(key=key, value=value):
                    row = moving_row()
                    row.update(target_radius=36, requested_target_radius=36)
                    row["field"]["diameter_px"] = 72
                    row[key] = value
                    result = group(row)
                    self.assertTrue(result["conditions"]["target_radius_mismatch"])
                    self.assertEqual(result["series"]["perfect"], 0)

    def test_radius_choices_remain_visible_when_planning_fails_before_scene(self):
        requested = moving_row(recorded=0)
        requested["requested_target_radius"] = 36
        del requested["field"]
        responded = dict(requested, requested_target_radius=66, target_radius=66, field=None)
        conflict = dict(requested, target_radius=28)
        archived = audit.summarize([("a", [requested]), ("b", [responded, conflict])], pool=True)
        for result, radii, mismatch in zip(
            archived["groups"], [(36, None), (66, 66), (36, 28)], [False, False, True],
        ):
            conditions = result["conditions"]
            self.assertEqual((conditions["requested_target_radius"], conditions["target_radius"]), radii)
            self.assertIsNone(conditions["diameter_px"])
            self.assertEqual(conditions["configuration_mismatch"], mismatch)
            self.assertEqual(result["series"]["incomplete"], 1)
            self.assertEqual(result["series"]["perfect"], 0)
            totals = result["attempts"]["all"]
            self.assertEqual((totals["planned_positions"], totals["recorded_attempts"]), (8, 0))
        self.assertEqual(len(archived["groups"]), 3)

    def test_plan_mismatch_prevents_credit_and_keeps_requested_denominator(self):
        row = moving_row()
        row["requested_target_count"] = 12
        result = group(row)
        self.assertTrue(result["conditions"]["configuration_mismatch"])
        totals = result["attempts"]["all"]
        self.assertEqual((totals["planned_positions"], totals["recorded_attempts"]), (12, 8))
        self.assertEqual((totals["hits"], totals["unclassified_attempts"], totals["unrecorded_positions"]), (0, 8, 4))
        self.assertEqual(result["gestures"]["all"]["matched_gestures"], 0)

    def test_frame_age_fps_and_outcome_use_only_available_samples(self):
        row = moving_row(recorded=5)
        row["field"]["attempts"][1].update(button=None, distance_px=56)
        row["field"]["attempts"][2].update(button=6, distance_px=48)
        steps = row["steps"]
        steps[1]["verified"] = steps[2]["verified"] = False
        steps[0].update(press_frame_number=1, stream_frames=1, stream_fps=0)
        steps[1].update(press_frame_number=9, stream_frames=2, stream_fps=5)
        steps[2].update(press_frame_number=9, stream_frame_number=1, stream_fps=7)
        steps[3].pop("press_frame_age_ms")
        steps[4].pop("press_frame_number")
        result = group(row)["gestures"]
        totals = result["all"]
        self.assertEqual((totals["matched_gestures"], totals["frame_number_samples"]), (5, 3))
        self.assertEqual(totals["later_frame_decisions"], dict(numerator=2, denominator=3, rate=2/3))
        self.assertEqual(totals["first_frame_decisions"], 1)
        self.assertEqual(result["first"]["later_frame_decisions"]["numerator"], 0)
        self.assertEqual(result["first"]["gestures_with_one_observed_frame"], 1)
        self.assertEqual(result["first"]["observed_stream_fps"], dict(samples=0, p50=None, p95=None))
        self.assertEqual(result["subsequent"]["observed_stream_fps"]["samples"], 4)
        ages = totals["recorded_press_frame_age_ms_by_outcome"]
        self.assertEqual(ages["hit"], dict(samples=2, p50=50, p95=68))
        self.assertEqual(ages["miss"]["p50"], 40)
        self.assertIsNone(ages["wrong_button"]["p95"])
        self.assertEqual(totals["gesture_timings"]["ms"]["p50"], 120)

    def test_incomplete_or_ambiguous_gesture_mapping_leaves_frame_metrics_unknown(self):
        for change in ("missing_step", "extra_step", "multiple_presses", "ungrounded_press", "wrong_order"):
            with self.subTest(change=change):
                row = moving_row(recorded=2)
                if change == "missing_step":
                    row["steps"].pop(0)
                elif change == "extra_step":
                    row["steps"].append(deepcopy(row["steps"][0]))
                elif change == "multiple_presses":
                    row["steps"][0]["presses"] = 2
                elif change == "ungrounded_press":
                    row["steps"][0]["source"] = "dexter"
                else:
                    row["field"]["attempts"][0]["expected"] = 2
                totals = group(row)["gestures"]["all"]
                self.assertEqual(totals["matched_gestures"], 0)
                self.assertIsNone(totals["later_frame_decisions"]["rate"])
                self.assertIsNone(totals["recorded_press_frame_age_ms"]["p50"])

    def test_reordered_gestures_with_opposite_outcomes_are_not_attributed(self):
        row = moving_row(recorded=2)
        row["field"]["attempts"][0].update(button=None, distance_px=32)
        row["steps"][0]["verified"] = False
        intact = group(row)
        self.assertEqual(intact["gestures"]["first"]["recorded_press_frame_age_ms"]["p50"], 30)
        row["steps"].reverse()
        reordered = group(row)
        self.assertEqual(reordered["attempts"]["all"]["hits"], 1)
        self.assertEqual(reordered["gestures"]["all"]["matched_gestures"], 0)
        self.assertEqual(reordered["gestures"]["all"]["recorded_press_frame_age_ms"]["samples"], 0)

    def test_missing_gesture_counters_and_missing_or_numeric_verification_block_attribution(self):
        for key in ("right_presses", "scroll_ticks", "verified"):
            with self.subTest(key=key):
                row = moving_row(recorded=2)
                del row["steps"][0][key]
                self.assertEqual(group(row)["gestures"]["all"]["matched_gestures"], 0)
        row = moving_row(recorded=2)
        row["steps"][0]["verified"] = 1
        self.assertEqual(group(row)["gestures"]["all"]["matched_gestures"], 0)

    def test_cli_writes_json_with_archive_label_and_no_input_mutation(self):
        row = moving_row()
        saved = deepcopy(row)
        with patch.object(audit, "read_archive", return_value=[row]) as read, redirect_stdout(io.StringIO()) as out:
            audit.main(["runs.json", "--frame-age-basis", "before-click-check"])
        data = json.loads(out.getvalue())
        self.assertEqual(data["frame_age_basis"], "before-click-check")
        self.assertEqual(data["groups"][0]["sources"], ["runs.json"])
        self.assertEqual(data["input_rows"], 1)
        self.assertEqual(row, saved)
        self.assertEqual(read.call_count, 1)


if __name__ == "__main__":
    unittest.main()
