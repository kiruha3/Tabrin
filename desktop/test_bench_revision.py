import asyncio
import io
import json
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from . import bench_revision as revision
from .bench_revision import summarize, verified


def attempt(variant, seed=101):
    return dict(scenario=variant, scene="canvas", surface="browser", model="test", engine="direct",
                requested_seed=seed, ok=True, observed_clicks=4, observed_first_ms=200, total_ms=500,
                field=dict(order=[1, 2, 3, 4], seed=seed, ok=True, misses=0), tokens=600,
                steps=[dict(source="dexter", verified=True) for _ in range(4)], calls=[dict(tokens=600)])


class RevisionTests(unittest.TestCase):
    def test_requires_matching_independent_evidence(self):
        for fault in ("seed", "order", "misses", "clicks", "fallback", "extra_step", "empty"):
            with self.subTest(fault=fault):
                row = attempt("baseline")
                if fault == "seed":
                    row["field"]["seed"] += 1
                elif fault == "order":
                    row["field"]["order"].reverse()
                elif fault == "misses":
                    row["field"]["misses"] = 1
                elif fault == "clicks":
                    row["observed_clicks"] = 3
                elif fault == "fallback":
                    row["steps"][1]["source"] = "uia_fallback"
                elif fault == "extra_step":
                    row["steps"].append(row["steps"][0])
                else:
                    row["steps"].clear()
                self.assertFalse(verified(row))

    def test_http_failure_not_a_zero_cost_or_zero_latency(self):
        row = attempt("baseline")
        row.update(ok=False, steps=[], calls=[], observed_clicks=0, tokens=None, observed_first_ms=None)
        del row["field"]
        data = summarize([row, attempt("batch")], ["baseline", "batch"])
        old = data["groups"]["baseline"]
        self.assertEqual((old["successes"], old["attempts"]), (0, 1))
        self.assertIsNone(old["misses"])
        self.assertIsNone(old["tokens_per_success"])
        self.assertIsNone(old["metrics"]["observed_first_ms"]["p50"])
        self.assertEqual(old["failed_without_call_record"], 1)
        self.assertEqual(data["comparisons"]["batch"]["both_verified"], 0)

    def test_incomplete_pairs_and_expenditure(self):
        rows = [attempt("compat"), attempt("batch"), attempt("batch", 102),
                attempt("compat", 102), attempt("compat", 103)]
        rows[1]["observed_first_ms"] = 120
        rows[2].update(ok=False, tokens=405)
        data = summarize(rows, ["compat", "batch"])
        pair = data["comparisons"]["batch"]
        self.assertEqual((pair["complete"], pair["both_verified"]), (2, 1))
        self.assertEqual(pair["difference"]["observed_first_ms"]["p50"], -80)
        self.assertEqual(data["groups"]["batch"]["tokens_per_success"], 1005)
        rows[2]["tokens"] = None
        self.assertIsNone(summarize(rows, ["compat", "batch"])["groups"]["batch"]["tokens_per_success"])

    def test_reject_mixed_surfaces_and_duplicate_seeds(self):
        rows = [attempt("batch"), attempt("batch")]
        with self.assertRaises(ValueError):
            summarize(rows, ["batch"])
        rows[1].update(scenario="compat", surface="windows")
        with self.assertRaises(ValueError):
            summarize(rows, ["compat", "batch"])


def frame_report(fps, press_frame=2):
    variant = "stream-fresh" if fps else "stream"
    row = attempt(variant)
    row.update(experiment="frames", scene="point", requested_scene="window", planning="stream", pointer="locate",
               surface="windows", stream_fps=fps, stream_fallback=False, verified=False,
               calls=[dict(content_chunks=1, tokens=600)],
               geometry={"viewport": [1200, 800, 1]})
    row["field"]["mode"] = "canvas"
    row["steps"] = [dict(action="focus", verified=True)] + [
        dict(action="click", source="dexter", verified=False) for _ in range(4)
    ]
    if fps:
        for step in row["steps"][1:]:
            step.update(fps_limit=fps, stream_frames=2, stream_frame_number=2, press_frame_id=0,
                        press_frame_number=press_frame, decision_age_ms=30)
    return row


class ExperimentTests(unittest.TestCase):
    def test_schedule_preserves_order_seeds_and_changes_only_the_experimental_setting(self):
        for variants, surface, experiment in (
            (["baseline", "batch"], "browser", "revision"),
            (["cold", "warm"], "browser", "transport"),
            (["stream", "stream-fresh"], "windows", "frames"),
        ):
            with self.subTest(variants=variants), patch.object(revision.sys, "platform", "win32"):
                args = revision.parse_args(["--variants", *variants, "--surface", surface, "--repeat", "20"])
                rows = list(revision.schedule(args))
                self.assertEqual(len(rows), 40)
                self.assertTrue(all("skip_reason" not in row for row in rows))
                for i in range(20):
                    first, second = rows[i * 2:i * 2 + 2]
                    self.assertEqual((first["requested_seed"], second["requested_seed"]), (101 + i, 101 + i))
                    self.assertEqual([first["scenario"], second["scenario"]], variants[::1 if i % 2 == 0 else -1])
                    if experiment != "revision":
                        self.assertEqual({k: v for k, v in first.items() if k not in ("scenario", "stream_fps")},
                                         {k: v for k, v in second.items() if k not in ("scenario", "stream_fps")})
                if experiment == "frames":
                    self.assertEqual([(r["scene"], r["planning"], r["pointer"], r["stream_fps"]) for r in rows[:2]],
                                     [("window", "stream", "locate", 0), ("window", "stream", "locate", 10)])

    def test_unsupported_browser_pair_is_reported_by_dry_run_without_launch(self):
        with patch.object(revision, "compare") as run, redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(revision.main(["--variants", "stream", "stream-fresh", "--repeat", "1", "--dry-run"]), 0)
        run.assert_not_called()
        rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([row["skip_reason"] for row in rows], ["fresh_frames_require_windows"] * 2)
        data = summarize([dict(r, ok=False, calls=[], steps=[]) for r in rows], ["stream", "stream-fresh"])
        self.assertEqual(data["comparisons"]["stream-fresh"]["complete"], 0)
        for group in data["groups"].values():
            self.assertEqual((group["attempts"], group["skipped"]), (0, 1))
            self.assertIsNone(group["metrics"]["total_ms"]["p50"])

    def test_missing_local_requirements_are_explicit_and_never_schedule_work(self):
        args = revision.parse_args(["--variants", "cold", "warm", "--repeat", "1"])
        with patch.dict(revision.os.environ, {}, clear=True):
            self.assertTrue(all(row["skip_reason"] == "dexter_disabled" for row in revision.schedule(args, live=True)))
            with patch.dict(revision.os.environ, {"TABRIN_DEXTER": "1"}):
                self.assertTrue(all(row["skip_reason"] == "dream_credentials_unavailable"
                                    for row in revision.schedule(args, live=True)))

    def test_frame_telemetry_rejects_fallback_and_checks_the_actual_decision_frame(self):
        normal, fresh = frame_report(0), frame_report(10)
        self.assertNotIn("error", revision.frames_used(normal, 0))
        self.assertNotIn("error", revision.frames_used(fresh, 10))
        self.assertEqual(revision.frames_used(fresh, 10)["fresh_decision_clicks"], 4)
        fresh["steps"][1]["stream_frames"] = 1
        self.assertEqual(revision.frames_used(fresh, 10)["fresh_decision_clicks"], 4)
        self.assertTrue(verified(fresh))
        self.assertEqual(revision.frames_used(frame_report(10, press_frame=1), 10)["error"], "fresh_frame_not_used")
        self.assertEqual(revision.frames_used(dict(fresh, stream_fallback=True), 10)["error"], "stream_plan_unverified")
        self.assertEqual(revision.frames_used(fresh, 15)["error"], "frame_mode_unverified")
        self.assertEqual(revision.frames_used(fresh, 0)["error"], "frame_mode_unverified")
        for field in ("observed_clicks", "field"):
            self.assertFalse(verified(dict(fresh, **{field: None})))

    def test_frame_telemetry_rejects_press_outside_the_observed_frames(self):
        for updates in (dict(press_frame_number=9, stream_frame_number=1, stream_frames=1),
                        dict(stream_frame_number=None), dict(stream_frame_number=True),
                        dict(stream_frames=3, stream_frame_number=2)):
            with self.subTest(updates=updates):
                row = frame_report(10)
                row["steps"][1].update(updates)
                evidence = revision.frames_used(row, 10)
                self.assertEqual(evidence["error"], "frame_mode_unverified")
                self.assertEqual(evidence["confirmed_streamed_clicks"], 3)
                self.assertEqual(evidence["fresh_decision_clicks"], 3)

    def test_recalculation_rejects_corrupted_frame_despite_saved_success(self):
        control, fresh = frame_report(0), frame_report(10)
        fresh.update(frames=revision.frames_used(fresh, 10), accepted=True, configuration_error=None)
        variants = ["stream", "stream-fresh"]
        valid = summarize([control, fresh], variants)
        self.assertEqual(valid["comparisons"]["stream-fresh"]["both_verified"], 1)

        rows = json.loads(json.dumps([control, fresh]))
        rows[1]["steps"][1]["press_frame_number"] = 9
        source = json.dumps(rows)
        data = summarize(rows, variants)

        group = data["groups"]["stream-fresh"]
        self.assertEqual((group["attempts"], group["task_successes"], group["successes"]), (1, 1, 0))
        self.assertEqual(group["configuration_errors"], {"frame_mode_unverified": 1})
        pair = data["comparisons"]["stream-fresh"]
        self.assertEqual((pair["complete"], pair["both_configured"], pair["both_verified"]), (1, 0, 0))
        self.assertEqual(pair["difference"]["total_ms"]["samples"], 0)
        self.assertEqual(json.dumps(rows), source)

    def test_recalculation_rejects_missing_or_inconsistent_requested_fps(self):
        control = frame_report(0)
        for fps in (None, 0, True, 15):
            with self.subTest(fps=fps):
                fresh = dict(frame_report(10), stream_fps=fps)
                data = summarize([control, fresh], ["stream", "stream-fresh"])
                self.assertEqual(data["groups"]["stream-fresh"]["configuration_errors"], {"frame_mode_unverified": 1})
                self.assertEqual(data["comparisons"]["stream-fresh"]["both_verified"], 0)

    def test_frame_pairs_require_geometry_on_both_sides(self):
        for missing in (("stream",), ("stream", "stream-fresh")):
            with self.subTest(missing=missing):
                rows = [frame_report(0), frame_report(10)]
                for row in rows:
                    if row["scenario"] in missing:
                        del row["geometry"]
                pair = summarize(rows, ["stream", "stream-fresh"])["comparisons"]["stream-fresh"]
                self.assertEqual((pair["complete"], pair["both_verified"], pair["geometry_missing"]), (1, 0, 1))
                self.assertEqual(pair["geometry_mismatches"], 0)
                self.assertEqual(pair["difference"]["total_ms"]["samples"], 0)

    def test_mode_and_geometry_mismatches_are_excluded_from_comparison(self):
        control = frame_report(0)
        fresh = frame_report(10)
        data = summarize([control, dict(fresh, geometry={"viewport": [1100, 800, 1]})], ["stream", "stream-fresh"])
        self.assertEqual(data["comparisons"]["stream-fresh"]["geometry_mismatches"], 1)
        self.assertEqual(data["comparisons"]["stream-fresh"]["difference"]["total_ms"]["samples"], 0)
        fresh["configuration_error"] = "fresh_frame_not_used"
        data = summarize([control, fresh], ["stream", "stream-fresh"])
        self.assertEqual(data["groups"]["stream-fresh"]["task_successes"], 1)
        self.assertEqual(data["groups"]["stream-fresh"]["successes"], 0)
        self.assertEqual(data["comparisons"]["stream-fresh"]["both_configured"], 0)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_client_hooks_prove_reuse_and_keep_other_pools_untouched(self):
        for reconnect, warmup_status in ((False, 200), (True, 200), (False, 503)):
            with self.subTest(reconnect=reconnect, warmup_status=warmup_status):
                transports = []

                class Transport(httpx.MockTransport):
                    def __init__(self):
                        super().__init__(self.reply)
                        self.methods = []
                        self.stream = object()
                        self.closed = False

                    async def reply(self, request):
                        trace = request.extensions["trace"]
                        if not self.methods or reconnect:
                            self.stream = object()
                            for event in ("connection.connect_tcp.started", "connection.connect_tcp.complete",
                                          "connection.start_tls.started"):
                                await trace(event, {})
                        self.methods.append(request.method)
                        status = warmup_status if request.method == "GET" else 200
                        return httpx.Response(status, json={}, extensions={"network_stream": self.stream})

                    async def aclose(self):
                        self.closed = True

                def make_transport(**_):
                    transport = Transport()
                    transports.append(transport)
                    return transport

                async def measured(engine, chromium, worker, origin, surface, seed, scenario):
                    async with revision.sky_provider.client_for("dream") as client:
                        await engine.request(client, "dream", "/chat/completions", {"stream": False})
                    return dict(attempt(scenario, seed), planning="batch", pointer="locate")

                unrelated = object()
                marker = object()
                with (patch.dict(revision.sky_provider._pools, {unrelated: marker}),
                      patch.object(revision.sky_provider.httpx, "AsyncHTTPTransport", side_effect=make_transport),
                      patch.object(revision.skydrive, "connection", return_value=("https://bench.invalid/v1", {})),
                      patch.object(revision, "attempt", side_effect=measured)):
                    cold = await revision.transport_attempt(revision.skydrive, None, None, "", "browser", 101, "cold")
                    warm = await revision.transport_attempt(revision.skydrive, None, None, "", "browser", 101, "warm")
                    self.assertIs(revision.sky_provider._pools[unrelated], marker)
                    self.assertNotIn(asyncio.get_running_loop(), revision.sky_provider._pools)
                self.assertEqual([t.methods for t in transports],
                                 [["POST"], ["GET", "POST"] if warmup_status == 200 else ["GET"]])
                self.assertTrue(all(t.closed for t in transports))
                self.assertEqual(cold["transport"]["tcp_completed"], 1)
                self.assertIsNone(cold["configuration_error"])
                if warmup_status != 200:
                    self.assertEqual(warm["configuration_error"], "warmup_failed")
                    self.assertNotIn("total_ms", warm)
                elif reconnect:
                    self.assertEqual(warm["configuration_error"], "warm_connection_unverified")
                    self.assertFalse(warm["transport"]["reused_warmup"])
                else:
                    self.assertIsNone(warm["configuration_error"])
                    self.assertTrue(warm["transport"]["reused_warmup"])
                    self.assertEqual(warm["transport"]["tcp_started"], 0)
                self.assertIsNotNone(warm["transport"]["warmup_ms"])

    async def test_existing_pool_on_runner_loop_is_never_replaced_or_closed(self):
        loop = asyncio.get_running_loop()
        marker = object()
        with patch.dict(revision.sky_provider._pools, {loop: marker}):
            with self.assertRaises(RuntimeError):
                async with revision.private_pool():
                    self.fail("Existing pool was accepted")
            self.assertIs(revision.sky_provider._pools[loop], marker)

    async def test_frames_use_same_fixture_and_window_route_in_both_arms(self):
        page, fixture = object(), SimpleNamespace(hwnd=55)

        async def disconnected():
            return False

        @asynccontextmanager
        async def canvas(engine, chromium, origin, seed, harness):
            self.assertEqual((origin, seed), ("http://bench.invalid", 101))
            harness["geometry"] = {"viewport": [1200, 800, 1]}
            yield page, fixture, disconnected

        async def measured(engine, chromium, worker, origin, surface, seed, scenario, **kwargs):
            self.assertEqual((surface, seed, kwargs["hwnd"]), ("windows", 101, fixture.hwnd))
            self.assertIs(kwargs["disconnected"], disconnected)
            raw = frame_report(kwargs["fps"])
            del raw["field"]
            return raw

        field = frame_report(0)["field"]
        with (patch.object(revision, "canvas_window", canvas),
              patch.object(revision, "canvas_state", AsyncMock(return_value=field)),
              patch.object(revision, "attempt", side_effect=measured)):
            rows = [await revision.frame_attempt(revision.skydrive, None, None, "http://bench.invalid", "windows",
                                                 101, variant, fps)
                    for variant, fps in (("stream", 0), ("stream-fresh", 10))]
        self.assertTrue(all(verified(row) for row in rows))
        self.assertEqual([row["frames"]["fresh_decision_clicks"] for row in rows], [0, 4])
        self.assertEqual(rows[0]["geometry"], rows[1]["geometry"])


    async def test_close_failure_records_full_attempt_and_prevents_next_trial(self):
        args = revision.parse_args(["--variants", "stream", "stream-fresh", "--surface", "windows", "--repeat", "2"])
        with patch.object(revision.sys, "platform", "win32"):
            schedule = list(revision.schedule(args))
        for stopped in (True, False):
            with self.subTest(stopped=stopped):
                original = frame_report(0)
                if stopped:
                    original.update(ok=False, stopped=True, error_code="stopped", error="Остановлено по Esc")
                page, fixture = object(), SimpleNamespace(hwnd=55)

                async def disconnected():
                    return False

                @asynccontextmanager
                async def canvas(engine, chromium, origin, seed, harness):
                    harness["geometry"] = original["geometry"]
                    yield page, fixture, disconnected
                    raise revision.PlaywrightError("Synthetic close failure")

                @asynccontextmanager
                async def playwright():
                    yield SimpleNamespace(chromium=object())

                with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
                      patch.object(revision, "OUTPUT_ROOT", Path(temp_dir)),
                      patch.object(revision, "async_playwright", playwright),
                      patch.object(revision, "schedule", return_value=iter(schedule)),
                      patch.object(revision, "working_hash", return_value="synthetic"),
                      patch.object(revision, "canvas_window", canvas),
                      patch.object(revision, "canvas_state", AsyncMock(return_value=original["field"])),
                      patch.object(revision, "attempt", AsyncMock(return_value=original.copy())) as measured):
                    code = await revision.compare(args)
                    journal, = Path(temp_dir).glob("*/rows.jsonl")
                    row, = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
                    summary = json.loads(journal.with_name("summary.json").read_text(encoding="utf-8"))
                self.assertEqual(code, 130 if stopped else 1)
                measured.assert_awaited_once()
                self.assertEqual(row.get("stopped"), original.get("stopped"))
                self.assertEqual(row.get("error_code"), original.get("error_code"))
                self.assertEqual(row.get("error"), original.get("error"))
                self.assertEqual(row["cleanup_error"], "browser_close_failed")
                self.assertEqual((row["steps"], row["calls"], row["tokens"], row["total_ms"]),
                                 (original["steps"], original["calls"], original["tokens"], original["total_ms"]))
                self.assertFalse(row["accepted"])
                self.assertEqual(summary["groups"]["stream"]["attempts"], 1)
                self.assertEqual(summary["groups"]["stream-fresh"]["attempts"], 0)
