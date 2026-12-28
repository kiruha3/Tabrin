import asyncio
import io
import json
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from queue import Empty, SimpleQueue
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from . import bench_forms as bench


TOKEN = "a" * 43
NONCE = "f" * 24
DISPLAY = dict(primary_screen=dict(width_px=2560, height_px=1440), primary_dpi=96)
WINDOW = dict(dpi=96, viewport_css_px=dict(width=1084, height=705),
              screen_css_px=dict(width=2560, height=1440), device_pixel_ratio=1)


def snapshot(**updates):
    return dict(dict(stage="initial", now_ms=100, start_delay_ms=1250, final_delay_ms=650,
                     start_visible=False, next_visible=False, ready_visible=False, spinning=False,
                     first_visible=True, second_visible=True, first_empty=True, second_empty=True,
                     second_matches=False, overflow=False, events=[]), **updates)


def events(*entries):
    return [dict(kind=kind, target=target, ms=ms) for kind, target, ms in entries]


def finished_form():
    return snapshot(stage="ready", now_ms=2600, first_visible=False, second_visible=False, ready_visible=True,
                    events=events(("pointerdown", "start", 120), ("click", "start", 140), ("effect", "next", 1390),
                                  ("pointerdown", "next", 1700), ("click", "next", 1720), ("effect", "ready", 2370)))


def waiting_reply(**updates):
    return dict(dict(ok=False, clarify=True, reply_to=TOKEN, first_action_ms=None, task_id="test-task",
                     calls=[dict(tokens=5, ms=20, private="secret")], tokens=5,
                     steps=[dict(action="focus", label="private window", verified=True, ms=2)]), **updates)


def form_reply(case, **updates):
    delayed = case == "delayed"
    gesture = dict(action="gesture", source="dexter_gesture", verified=delayed, effect_ms=1500 if delayed else 5002.2)
    if delayed:
        gesture["effect"] = "appeared"
    steps = [dict(action="focus", verified=True), *[dict(gesture) for _ in range(2 if delayed else 1)]]
    return dict(dict(ok=delayed, verified=delayed, effect="appeared" if delayed else "unknown", input_sent=not delayed,
                     error=None if delayed else bench.EFFECT_TIMEOUT_MESSAGE, steps=steps), **updates)


def timed_form_reply(case, *downs, end_ms, **updates):
    report = form_reply(case, total_ms=end_ms, first_action_ms=downs[0], **updates)
    timeline = []
    for step_id, (step, down) in enumerate(zip(report["steps"][1:], downs, strict=True), 1):
        step.update(presses=1, right_presses=0, scroll_ticks=0, send_input_ms=6)
        timeline.extend(dict(event="input", step_id=step_id, ms=at, private="private event") for at in (down, down + 20))
    report["events"] = [*timeline, dict(event="end", step_id=len(downs), ms=end_ms)]
    return report


class FixtureStub:
    hwnd = 1401
    pid = 1234

    def __init__(self, *snapshots):
        self.snapshots = iter(snapshots)
        self.checks = 0

    def check(self):
        self.checks += 1

    def read(self):
        return next(self.snapshots)

    def display(self):
        return WINDOW.copy()


def native_state(**updates):
    return dict(dict(display=DISPLAY.copy(), escaped=False, available=True, foreground=FixtureStub.hwnd,
                     pid=FixtureStub.pid, window_dpi=96, input_tick=1, input_held=False), **updates)


def form_start():
    return snapshot(start_visible=True, spinning=True, first_visible=False, second_visible=False)


def saved_rows(output):
    return [json.loads(line) for line in (output / "runs.jsonl").read_text(encoding="utf-8").splitlines()]


def successful_attempt(client, fixture, case, row, *, before_first_request, **_):
    before_first_request()()
    row.update(passed=True)


class MatrixTests(unittest.TestCase):
    def test_preview_has_twenty_pairs_per_case_and_alternates_without_opening_browser(self):
        argv = ["--dry-run", "--repeat", "20", "--seed", str(bench.MAX_SEED)]
        with (patch.object(bench, "runtime_env") as runtime, patch.object(bench, "desktop_display") as display,
              patch.object(bench.httpx, "Client") as client, redirect_stdout(io.StringIO()) as stdout):
            self.assertEqual(bench.main(argv), 0)
        runtime.assert_not_called()
        display.assert_not_called()
        client.assert_not_called()
        rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual(len(rows), 160)
        for name, pair in bench.CASES.items():
            items = [row for row in rows if row["case"] == name]
            for index in range(20):
                before, after = items[2*index:2*index+2]
                expected_seed = (bench.MAX_SEED + index) % (bench.MAX_SEED+1)
                self.assertEqual((before["seed"], after["seed"]), (expected_seed, expected_seed))
                self.assertEqual((before["variant"], after["variant"]), pair if index % 2 == 0 else pair[::-1])
                self.assertEqual(before["request"]["goal"], after["request"]["goal"])
                for row in (before, after):
                    self.assertNotIn("skip_reason", row)
                    self.assertIsNone(row["request"]["hwnd"])
                    self.assertEqual(row["request"]["scene"], "window")
                    self.assertEqual(row["request"]["model"], "gpt-6-luna")

    def test_unsupported_variants_are_marked(self):
        argv = ["--dry-run", "--cases", "delayed", "choice", "--variants", "direct-batch", "uia-single"]
        with redirect_stdout(io.StringIO()) as stdout:
            bench.main(argv)
        rows = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([(row["case"], row["variant"]) for row in rows if row.get("skip_reason")],
                         [("delayed", "uia-single"), ("choice", "direct-batch")])


class PinTests(unittest.TestCase):
    def test_only_new_exact_title_is_accepted_and_ambiguity_fails_closed(self):
        title = bench.TITLE + NONCE
        old = dict(hwnd=1, pid=100, title=title)
        lookalike = dict(hwnd=2, pid=20, title=title + " copy - Chromium")
        found = dict(hwnd=3, pid=200, title=title + " - Chromium")
        self.assertEqual(bench.own_window([old, lookalike, found], {1}, title), (3, 200))
        with self.assertRaisesRegex(bench.BenchFault, "ambiguous_window"):
            bench.own_window([found, dict(found, hwnd=4)], {1}, title)

    def test_localized_chrome_title_matches_only_the_full_nonce_and_suffix(self):
        title = "Skydrive Form Bench 00713ca4113a4c5a98561590"
        localized = "Skydrive Form Bench 00713ca4113a4c5a98561590 – Google Chrome для тестирования"
        exact = dict(hwnd=4, pid=300, title=localized)
        wrong = [
            dict(hwnd=5, pid=301, title=localized.replace("98561590", "98561591")),
            dict(hwnd=6, pid=302, title=localized + " extra"),
            dict(hwnd=7, pid=303, title=title + " – другой браузер"),
        ]
        self.assertEqual(bench.own_window([*wrong, exact], set(), title), (4, 300))
        self.assertIsNone(bench.own_window([*wrong, exact], {4}, title))
        self.assertIsNone(bench.own_window([dict(exact, pid=0)], set(), title))
        with self.assertRaisesRegex(bench.BenchFault, "ambiguous_window"):
            bench.own_window([exact, dict(exact, hwnd=8, title=title + " - Chromium")], set(), title)

    def test_pinned_pid_and_document_are_rechecked_before_snapshot(self):
        title = bench.TITLE + NONCE
        windows = [dict(hwnd=3, pid=200, title=title)]
        page = SimpleNamespace(url="file:///fixture")
        case = bench.Case("choice", "uia-batch", 7)
        fixture = bench.Fixture(page, page.url, title, NONCE, case, set(), lambda: windows)
        self.assertEqual(fixture.hwnd, 3)
        windows[0]["pid"] = 201
        with self.assertRaisesRegex(bench.BenchFault, "pinned_window_changed"):
            fixture.check()
        windows[0]["pid"] = 200
        page.url = "file:///unexpected"
        with self.assertRaisesRegex(bench.BenchFault, "pinned_window_changed"):
            fixture.check()

    def test_snapshot_rejects_replaced_fixture_and_invalid_event_order(self):
        case = bench.Case("choice", "uia-batch", 7)
        raw = snapshot(seed=7, scenario="choice", nonce=NONCE, never_persist="private")
        self.assertNotIn("never_persist", bench.checked_snapshot(raw, case, NONCE))
        with self.assertRaisesRegex(bench.BenchFault, "invalid_fixture_state"):
            bench.checked_snapshot(dict(raw, seed=8), case, NONCE)
        backwards = events(("input", "second", 50), ("input", "second", 20))
        with self.assertRaisesRegex(bench.BenchFault, "invalid_fixture_event"):
            bench.checked_snapshot(dict(raw, events=backwards), case, NONCE)


class ManifestTests(unittest.TestCase):
    def test_display_metadata_records_adapters_without_device_identifiers_and_restores_awareness(self):
        def adapter(_, index, pointer, flags):
            if index != 0:
                return False
            device = pointer._obj
            device.description = "Synthetic GPU"
            device.flags = 1
            device.device_id = "private device identifier"
            return True

        user = SimpleNamespace(GetSystemMetrics=Mock(side_effect=(2080, 1050)), EnumDisplayDevicesW=Mock(side_effect=adapter),
                               SetThreadDpiAwarenessContext=Mock(side_effect=(123, 1)), GetDpiForSystem=Mock(return_value=120))
        with patch("ctypes.WinDLL", return_value=user):
            display = bench.desktop_display()
        self.assertEqual(display, dict(primary_screen=dict(width_px=2080, height_px=1050), primary_dpi=120,
                                       display_adapters=[dict(name="Synthetic GPU", attached_to_desktop=True)]))
        self.assertEqual(user.SetThreadDpiAwarenessContext.call_args.args, (123,))

    def test_missing_dpi_awareness_leaves_dpi_unknown(self):
        user = SimpleNamespace(GetSystemMetrics=Mock(return_value=0), EnumDisplayDevicesW=Mock(return_value=False))
        with patch("ctypes.WinDLL", return_value=user):
            display = bench.desktop_display()
        self.assertEqual(display, dict(primary_screen=dict(width_px=None, height_px=None),
                                       primary_dpi=None, display_adapters=[]))

    def test_manifest_includes_files_and_resolved_settings(self):
        from hashlib import sha256

        args = bench.parse_args(["--port", "8094", "--seed", "701", "--repeat", "20",
                                 "--cases", "delayed", "cancel", "--variants", "direct-batch", "uia-single"])
        display = dict(primary_screen=dict(width_px=2080, height_px=1050), primary_dpi=120,
                       display_adapters=[dict(name="Synthetic GPU", attached_to_desktop=True)])
        with patch.object(bench.platform, "system", return_value="Windows"):
            manifest = bench.create_manifest(args, display)
        self.assertEqual(manifest["platform"]["system"], "Windows")
        self.assertEqual(manifest["display"], display)
        self.assertIsNone(manifest["window"])
        self.assertEqual(manifest["settings"]["seed"], 701)
        self.assertEqual(manifest["settings"]["repeat"], 20)
        self.assertEqual(manifest["settings"]["cases"],
                         {"delayed": ["direct-batch", "uia-single"], "cancel": ["direct-batch", "uia-single"]})
        self.assertEqual(manifest["settings"]["variants"]["uia-single"]["mode"], "single")
        self.assertEqual(manifest["settings"]["model"], "gpt-6-luna")
        self.assertEqual(set(manifest["sha256"]), {"desktop/bench_forms.py", "desktop/bench_forms.html",
                                                   "desktop/bench_skydrive.py"})
        for file, digest in manifest["sha256"].items():
            self.assertEqual(digest, sha256((bench.ROOT / file).read_bytes()).hexdigest())

    def test_manifest_stays_present_when_window_lookup_fails_and_records_first_pinned_display(self):
        case = bench.Case("delayed", "direct-batch", 7)
        args = bench.parse_args([])
        display = dict(primary_dpi=120, display_adapters=[])
        environment = dict(dpi=144, viewport_css_px=dict(width=1100,height=800),
                           screen_css_px=dict(width=2080,height=1050), device_pixel_ratio=1.5)

        not_found = Mock(side_effect=bench.BenchFault("window_not_found"))

        @contextmanager
        def opened(chromium, case):
            yield SimpleNamespace(display=Mock(return_value=environment))

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            failed = Path(temp_dir) / "failed"
            success = Path(temp_dir) / "success"
            failed.mkdir()
            success.mkdir()
            manifest = bench.create_manifest(args, display)
            bench.write_json(failed, "manifest", manifest)
            bench.write_json(success, "manifest", manifest)
            with patch.object(bench, "attempt") as attempt:
                self.assertEqual(bench.run_series(None, None, [case], failed, launch=not_found, manifest=manifest), 1)
                attempt.assert_not_called()
                self.assertIsNone(json.loads((failed / "manifest.json").read_text(encoding="utf-8"))["window"])
                row, = saved_rows(failed)
                self.assertEqual(row["preparation_error"], "window_not_found")
                self.assertFalse(row["reports"])
                self.assertEqual(bench.run_series(None, None, [case], success, launch=opened, manifest=manifest), 0)
                attempt.assert_called_once()
            self.assertEqual(json.loads((success / "manifest.json").read_text(encoding="utf-8"))["window"], environment)


class EffectTests(unittest.TestCase):
    def test_delayed_click_requires_observed_order_timers_and_visible_result(self):
        after = finished_form()
        reply = form_reply("delayed")
        self.assertNotIn("plan", reply)
        self.assertIsNone(bench.verify("delayed", dict(after=after), reply))
        self.assertEqual(bench.verify("delayed", dict(after=dict(after, ready_visible=False)), reply),
                         "delayed_effect_unconfirmed")
        early = list(after["events"])
        early[2] = dict(early[2], ms=1340)
        self.assertEqual(bench.verify("delayed", dict(after=dict(after, events=early)), reply),
                         "effect_before_delay")
        repeated = [*after["events"], dict(kind="pointerdown", target="next", ms=2400)]
        self.assertEqual(bench.verify("delayed", dict(after=dict(after, events=repeated)), reply),
                         "delayed_effect_unconfirmed")

    def test_animation_does_not_count_as_effect_or_allow_second_click(self):
        after = snapshot(stage="waiting", now_ms=6200, start_visible=True, spinning=True,
                         events=events(("pointerdown", "start", 120), ("click", "start", 130)))
        self.assertIsNone(bench.verify("unchanged", dict(after=after), form_reply("unchanged")))
        self.assertEqual(bench.verify("unchanged", dict(after=after), dict(ok=True)), "false_confirmation")
        second = [*after["events"], dict(kind="pointerdown", target="start", ms=230)]
        self.assertEqual(bench.verify("unchanged", dict(after=dict(after, events=second)), dict(ok=False)),
                         "unexpected_input_or_effect")

    def test_delayed_rejects_pending_confirmation_and_missing_checked_steps(self):
        state = dict(after=finished_form())
        report = form_reply("delayed")
        for pending in (dict(clarify=True), dict(reply_to=TOKEN), dict(review=dict(token=TOKEN))):
            self.assertEqual(bench.verify("delayed", state, dict(report, **pending)), "form_continuation_pending")
        self.assertEqual(bench.verify("delayed", state, dict(report, steps=report["steps"][:-1])),
                         "form_steps_unconfirmed")
        partial = [*report["steps"][:-1], dict(report["steps"][-1], verified=False)]
        self.assertEqual(bench.verify("delayed", state, dict(report, steps=partial)), "server_did_not_confirm")
        self.assertEqual(bench.verify("delayed", state, dict(report, verified=None)), "server_did_not_confirm")

    def test_unchanged_requires_one_local_effect_timeout_without_clarification(self):
        state = dict(after=snapshot(stage="waiting", now_ms=6200, start_visible=True, spinning=True,
                                    events=events(("pointerdown", "start", 120), ("click", "start", 130))))
        report = form_reply("unchanged")
        self.assertEqual(bench.verify("unchanged", state, dict(report, error="Dexter отключён")),
                         "effect_timeout_unconfirmed")
        self.assertEqual(bench.verify("unchanged", state, dict(report, clarify=True, reply_to=TOKEN)),
                         "form_continuation_pending")
        self.assertEqual(bench.verify("unchanged", state, dict(report, steps=report["steps"][:1])),
                         "form_steps_unconfirmed")
        self.assertEqual(bench.verify("unchanged", state, dict(report, steps=[*report["steps"], report["steps"][-1]])),
                         "form_steps_unconfirmed")
        no_wait = [report["steps"][0], dict(report["steps"][1], effect_ms=None)]
        self.assertEqual(bench.verify("unchanged", state, dict(report, steps=no_wait)), "form_steps_unconfirmed")
        safe = bench.safe_report(dict(report, caption="Текст пользователя"))
        self.assertTrue(safe["effect_timeout"])
        self.assertNotIn(bench.EFFECT_TIMEOUT_MESSAGE, json.dumps(safe, ensure_ascii=False))
        self.assertNotIn("Текст пользователя", json.dumps(safe, ensure_ascii=False))

    def test_choice_rejects_input_before_selection_and_multiple_writes(self):
        after = snapshot(second_empty=False, second_matches=True, now_ms=300,
                         events=events(("input", "second", 260)))
        self.assertIsNone(bench.verify("choice", dict(waiting=snapshot(), after=after), dict(ok=True)))
        self.assertEqual(bench.verify("choice", dict(waiting=after, after=after), dict(ok=True)), "input_before_choice")
        twice = [*after["events"], dict(kind="input", target="second", ms=280)]
        self.assertEqual(bench.verify("choice", dict(waiting=snapshot(), after=dict(after, events=twice)), dict(ok=True)),
                         "choice_effect_unconfirmed")
        self.assertEqual(bench.verify("cancel", dict(waiting=snapshot(), after=after), dict(ok=True)),
                         "cancellation_unconfirmed")


class SafeReportTests(unittest.TestCase):
    def test_selection_diagnostics_keep_codes_and_omit_content(self):
        for source, changed in (("uia_select", True), ("dexter", False), ("uia_fallback", True)):
            with self.subTest(source=source):
                report = bench.safe_report(dict(
                    ok=True, effect="selected", text="private report",
                    steps=[dict(action="select", source=source, effect="selected", changed=changed, verified=True,
                                ms=12, label="private label", text="private input", value="private selection",
                                details={"name": "private name"})],
                ))
                self.assertEqual(report["effect"], "selected")
                self.assertEqual(report["steps"], [dict(action="select", source=source, effect="selected",
                                                        changed=changed, verified=True, ms=12)])
                self.assertNotIn("private", json.dumps(report))

    def test_changed_is_omitted_unless_it_is_boolean_on_a_selection_step(self):
        invalid = [None, 0, 1, "true", [], {"selected": True}]
        steps = [dict(action="select", changed=value) for value in invalid]
        steps += [dict(action="select"), dict(action="fill", changed=False),
                  dict(action="private action", source="private source", effect="private effect", changed=True)]
        report = bench.safe_report(dict(effect="private effect", steps=steps))
        self.assertTrue(all("changed" not in step for step in report["steps"]))
        self.assertIsNone(report["effect"])
        self.assertEqual(report["steps"][-1], dict(action=None, source=None, effect=None, verified=False))


class ApiTests(unittest.TestCase):
    def simulate(self, name, snapshots, replies):
        requests = []
        answers = iter(replies)

        def handle(request):
            requests.append((request.url.path, json.loads(request.content), request.headers["x-tabrin-run"]))
            return next(answers)

        case = bench.Case(name, bench.CASES[name][0], 7)
        fixture = FixtureStub(*snapshots)
        row = bench.result_row(case)
        with httpx.Client(base_url="http://bench.invalid", transport=httpx.MockTransport(handle)) as client:
            bench.attempt(client, fixture, case, row, pause=lambda _: None)
        return row, requests

    def test_answer_uses_same_api_run_and_pinned_window_and_keeps_only_safe_fields(self):
        before = snapshot()
        written = snapshot(second_empty=False, second_matches=True, now_ms=250, events=events(("input", "second", 220)))
        row, requests = self.simulate("choice", [before, before, written], [
            httpx.Response(200, json=waiting_reply()),
            httpx.Response(200, json=dict(waiting_reply(), ok=True, clarify=False, reply_to=None, verified=True,
                                          first_action_ms=30)),
        ])
        self.assertTrue(row["passed"])
        self.assertTrue(row["same_task"])
        self.assertEqual(requests[0][0], bench.RUN_URL)
        self.assertEqual(requests[0][1]["hwnd"], 1401)
        self.assertEqual(requests[1], (bench.RUN_URL, dict(token=TOKEN, answer=bench.ANSWER), requests[0][2]))
        data = json.dumps(row)
        for private in (TOKEN, "secret", "private window", "test-task"):
            self.assertNotIn(private, data)
        self.assertEqual(bench.observed_first(row), 120)
        self.assertEqual(bench.summarize([row])["variants"][0]["total_tokens"], 10)

    def test_local_choice_resume_preserves_known_tokens_and_filled_effect(self):
        before = snapshot()
        written = snapshot(second_empty=False, second_matches=True, now_ms=250, events=events(("input", "second", 220)))
        row, _ = self.simulate("choice", [before, before, written], [
            httpx.Response(200, json=waiting_reply(task_calls=1, task_tokens=5)),
            httpx.Response(200, json=dict(ok=True, verified=True, task_id="test-task", calls=[], task_calls=1,
                                          task_tokens=5, effect="filled",
                                          steps=[dict(action="fill", verified=True, effect="filled")])),
        ])
        self.assertTrue(row["passed"])
        self.assertTrue(row["same_task"])
        reply = row["reports"][1]
        self.assertNotIn("tokens", reply)
        self.assertEqual(reply["effect"], "filled")
        self.assertEqual(reply["steps"][0]["effect"], "filled")
        variant, = bench.summarize([row])["variants"]
        self.assertEqual((variant["total_tokens"], variant["total_calls"], variant["token_samples"]), (5, 1, 1))

    def test_unconfirmed_local_usage_remains_unknown(self):
        initial = waiting_reply(task_calls=1, task_tokens=5)
        local = dict(calls=[], task_calls=1, task_tokens=5)
        case = bench.Case("choice", "uia-batch", 7)
        for previous, resume, same_task in (
            (dict(initial, tokens=None), local, True),
            (initial, dict(local, calls=None), True),
            (initial, dict(local, calls=[None]), True),
            (initial, dict(local, calls=[dict(tokens=None)]), True),
            (initial, dict(local, task_calls=2), True),
            (initial, dict(local, task_calls=None), True),
            (initial, dict(local, task_tokens=6), True),
            (initial, dict(local, task_tokens=None), True),
            (dict(initial, task_tokens=6), dict(local, task_tokens=6), True),
            (initial, local, False),
        ):
            with self.subTest(resume=resume, previous_tokens=previous.get("tokens"), same_task=same_task):
                row = bench.result_row(case)
                row.update(same_task=same_task, reports=[bench.safe_report(reply) for reply in (previous, resume)])
                variant, = bench.summarize([row])["variants"]
                self.assertIsNone(variant["total_tokens"])
                self.assertEqual(variant["token_samples"], 0)

    def test_cancel_discards_and_does_not_resume(self):
        before = snapshot()
        row, requests = self.simulate("cancel", [before, before, before], [
            httpx.Response(200, json=waiting_reply()), httpx.Response(200, json={"ok": True}),
        ])
        self.assertTrue(row["passed"])
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1][:2], ("/api/skydrive/discard", dict(token=TOKEN)))
        self.assertIsNone(bench.observed_first(row))

    def test_premature_input_discards_without_answer(self):
        before = snapshot()
        changed = snapshot(second_empty=False, second_matches=True, now_ms=200, events=events(("input", "second", 180)))
        row, requests = self.simulate("choice", [before, changed, changed], [
            httpx.Response(200, json=waiting_reply()), httpx.Response(200, json={"ok": True}),
        ])
        self.assertEqual(row["error"], "input_before_choice")
        self.assertTrue(row["interrupted"])
        self.assertEqual([request[0] for request in requests], [bench.RUN_URL, "/api/skydrive/discard"])

    def test_second_clarification_is_discarded_instead_of_resumed(self):
        before = snapshot()
        replacement = "b" * 43
        row, requests = self.simulate("choice", [before, before, before], [
            httpx.Response(200, json=waiting_reply()),
            httpx.Response(200, json=waiting_reply(reply_to=replacement)),
            httpx.Response(200, json={"ok": True}),
        ])
        self.assertEqual(row["error"], "continuation_unconfirmed")
        self.assertEqual(requests[2][:2], ("/api/skydrive/discard", dict(token=replacement)))

    def test_series_preserves_safe_rows_and_stops_before_next_window(self):
        initial = snapshot(start_visible=True, spinning=True, first_visible=False, second_visible=False)
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        launches = []

        @contextmanager
        def launch(chromium, case):
            launches.append(case)
            yield FixtureStub(initial, initial)

        response = httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": False, "error_code": "stopped"}))
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with httpx.Client(base_url="http://bench.invalid", transport=response) as client:
                self.assertEqual(bench.run_series(client, None, cases, output, launch=launch), 130)
            row, = [json.loads(line) for line in (output / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(launches, cases[:1])
        self.assertEqual(row["error"], "stopped")
        self.assertEqual(summary["pairs"]["delayed"], dict(started=1, complete=0, incomplete=1, both_verified=0))


class FormPressTests(unittest.TestCase):
    def test_local_clock_brackets_accept_archived_first_press_with_http_and_dispatch_delay(self):
        before = dict(form_start(), now_ms=74.4)
        after = dict(finished_form(), now_ms=9500, events=events(
            ("pointerdown", "start", 5913.4), ("click", "start", 5933.4), ("effect", "next", 7183.4),
            ("pointerdown", "next", 7778.1), ("click", "next", 7798.1), ("effect", "ready", 8448.1)))
        report = timed_form_reply("delayed", 5818.1, 7682.8, end_ms=8876.9)
        safe = bench.safe_report(report)
        self.assertNotIn("private event", json.dumps(safe))
        self.assertTrue(bench.form_presses_match(dict(before=before, after=after), safe,
                                                dict(snapshot_ms=[0, 4], http_ms=[7, 8893.9])))

    def test_matching_unchanged_press_with_local_effect_timeout_passes(self):
        before = dict(form_start(), now_ms=64.7)
        after = dict(form_start(), stage="waiting", now_ms=8300,
                     events=events(("pointerdown", "start", 3004.2), ("click", "start", 3024.2)))
        report = timed_form_reply("unchanged", 2930.5, end_ms=7965.9, first_step_ms=2572)
        clock = 0.0

        def response(request):
            nonlocal clock
            clock += 7.977
            return httpx.Response(200, json=report)

        case = bench.Case("unchanged", "direct-batch", 7)
        row = bench.result_row(case)
        with (patch.object(bench, "monotonic", side_effect=lambda: clock),
              httpx.Client(base_url="http://bench.invalid", transport=httpx.MockTransport(response)) as client):
            bench.attempt(client, FixtureStub(before, after), case, row, pause=lambda _: None)
        self.assertTrue(row["passed"])
        self.assertFalse(row.get("interrupted"))

    def test_all_presses_must_match_the_same_server_clock_origin(self):
        state = dict(before=form_start(), after=finished_form())
        state["after"]["events"] = events(("pointerdown", "start", 1120), ("pointerdown", "next", 1755))
        report = timed_form_reply("delayed", 1000, 1600, end_ms=2500)
        self.assertFalse(bench.form_presses_match(state, bench.safe_report(report),
                                                 dict(snapshot_ms=[0, 2], http_ms=[5, 2560])))

    def test_unchanged_unattributed_input_saves_partial_series_and_prevents_next_launch(self):
        cases = [bench.Case("unchanged", variant, 7) for variant in bench.CASES["unchanged"]]
        for scenario in ("early_click", "two_native_presses", "two_browser_presses", "no_browser_press",
                         "no_native_timeline", "right_press"):
            with self.subTest(scenario=scenario):
                loads = []
                clock = 0.0
                end_ms = 8080
                before = form_start()
                down = 120 if scenario == "early_click" else 3120
                clicks = events(("pointerdown", "start", down), ("click", "start", down + 20))
                report = timed_form_reply("unchanged", 3000, end_ms=end_ms, first_step_ms=1830)
                if scenario == "two_native_presses":
                    report["steps"][1]["presses"] = 2
                    report["events"][2:2] = [dict(event="input", step_id=1, ms=at) for at in (3030, 3040)]
                elif scenario == "two_browser_presses":
                    clicks += events(("pointerdown", "start", 3200), ("click", "start", 3220))
                elif scenario == "no_browser_press":
                    clicks = []
                elif scenario == "no_native_timeline":
                    del report["events"]
                elif scenario == "right_press":
                    report["steps"][1]["right_presses"] = 1
                after = dict(form_start(), stage="waiting", now_ms=8500, events=clicks)

                @contextmanager
                def launch(chromium, case):
                    loads.append(case)
                    yield FixtureStub(before, after)

                def response(request):
                    nonlocal clock
                    clock += (end_ms + 15) / 1000
                    return httpx.Response(200, json=report)

                transport = httpx.MockTransport(response)
                with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
                      patch.object(bench, "monotonic", side_effect=lambda: clock),
                      httpx.Client(base_url="http://bench.invalid", transport=transport) as client):
                    output = Path(temp_dir)
                    self.assertEqual(bench.run_series(client, None, cases, output, launch=launch), 130)
                    row, = saved_rows(output)
                self.assertEqual(loads, cases[:1])
                self.assertEqual((row["passed"], row["interrupted"], row["error"]),
                                 (False, True, "unexpected_fixture_input"))
                self.assertEqual(row["fixture"]["after"]["events"], clicks)
                self.assertEqual(row["reports"][0]["first_action_ms"], 3000)
                self.assertEqual(row["input_timing"], dict(snapshot_ms=[0, 0], http_ms=[0, end_ms + 15]))


class PreparationTests(unittest.TestCase):
    def test_win_event_hook_retains_transient_foreground_and_unhooks(self):
        user = SimpleNamespace(SetWinEventHook=Mock(return_value=123), UnhookWinEvent=Mock(),
                               PeekMessageW=Mock(), DispatchMessageW=Mock())

        def messages(*_):
            callback = user.SetWinEventHook.call_args.args[3]
            if user.PeekMessageW.call_count == 1:
                for hwnd in (9999, 700, 9999):
                    callback(123, 3, hwnd, 0, 0, 1, 0)
            return 0

        user.PeekMessageW.side_effect = messages
        with patch("ctypes.WinDLL", return_value=user):
            with bench.watch_foreground() as observed:
                self.assertEqual(observed(), (9999, 700, 9999))
                self.assertEqual(observed(), ())
        user.UnhookWinEvent.assert_called_once_with(123)

    def test_activity_reported_during_activation_preflight_prevents_focusing(self):
        chromium = SimpleNamespace(executable_path="E:/browser/chrome.exe")
        state = native_state(foreground=700)
        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())
        focus = Mock()

        def activate(fixture, executable, valid):
            state["input_tick"] += 1
            if valid():
                focus()

        with (patch.object(bench, "activate_fixture", side_effect=activate) as activation,
              self.assertRaisesRegex(bench.BenchInterrupted, "user_takeover")):
            with guard.preparation({}) as prepare:
                prepare(FixtureStub(), chromium)
        activation.assert_called_once()
        focus.assert_not_called()

    def test_activation_uses_chromium_executable_and_pinned_hwnd_pid(self):
        activate = Mock()
        valid = Mock(return_value=True)
        with patch.dict("sys.modules", {"desktop.sky_windows": SimpleNamespace(activate=activate)}):
            bench.activate_fixture(FixtureStub(), "E:/browser/Chrome.EXE", valid)
        activate.assert_called_once_with(("chrome.exe", FixtureStub.hwnd, FixtureStub.pid), valid, allow_focus_fallback=False)

    def test_background_fixture_is_activated_once_before_first_pinned_record(self):
        case = bench.Case("delayed", "direct-batch", 7)
        chromium = SimpleNamespace(executable_path="E:/browser/chrome.exe")
        for initial, foreground_on_launch in ((700, False), (FixtureStub.hwnd, False), (700, True)):
            with self.subTest(initial=initial, foreground_on_launch=foreground_on_launch):
                state = native_state(foreground=initial)
                fixture = FixtureStub()
                opening = Event()
                sampled = Event()
                queued = []
                stages = []

                def probe(_):
                    observed = state.copy()
                    if opening.is_set() and observed["foreground"] == initial:
                        sampled.set()
                    return observed

                def observed():
                    events = tuple(queued)
                    queued.clear()
                    return events

                guard = bench.DisplayGuard(DISPLAY, probe, foreground_watch=lambda: bench.nullcontext(observed))

                @contextmanager
                def launch(chromium, case):
                    stages.append("launch")
                    if foreground_on_launch:
                        opening.set()
                        self.assertTrue(sampled.wait(2))
                        queued.extend((initial, fixture.hwnd))
                        state["foreground"] = fixture.hwnd
                    yield fixture

                def activate(pinned, executable, valid):
                    self.assertIs(pinned, fixture)
                    self.assertEqual(executable, chromium.executable_path)
                    self.assertTrue(valid())
                    stages.append("activate")
                    queued.extend((initial, fixture.hwnd))
                    state["foreground"] = fixture.hwnd

                def display():
                    self.assertEqual(state["foreground"], fixture.hwnd)
                    stages.append("display")
                    return WINDOW

                def attempt(client, fixture, case, row, **options):
                    stages.append("attempt")
                    successful_attempt(client, fixture, case, row, **options)

                fixture.display = display
                with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
                      patch.object(bench, "activate_fixture", side_effect=activate) as activation,
                      patch.object(bench, "attempt", side_effect=attempt)):
                    output = Path(temp_dir)
                    self.assertEqual(bench.run_series(None, chromium, [case], output, launch=launch, monitor=guard), 0)
                    row, = saved_rows(output)
                expected_activation = initial != fixture.hwnd and not foreground_on_launch
                self.assertEqual(activation.call_count, int(expected_activation))
                self.assertEqual(stages, ["launch", *(["activate"] if expected_activation else []),
                                          "display", "attempt", "display"])
                self.assertTrue(row["passed"])
                self.assertNotIn("preparation_error", row)

    def test_user_activity_and_changed_conditions_block_preparation(self):
        chromium = SimpleNamespace(executable_path="E:/browser/chrome.exe")
        for updates, observed, reason in (
            (dict(input_tick=2), (), "user_takeover"),
            (dict(input_held=True), (), "user_takeover"),
            (dict(input_tick=None), (), "input_monitor_unavailable"),
            (dict(escaped=True), (), "escape"),
            (dict(foreground=9999), (), "foreground_changed"),
            ({}, (9999, 700), "foreground_changed"),
            (dict(foreground=FixtureStub.hwnd), (9999, FixtureStub.hwnd), "foreground_changed"),
            (dict(foreground=FixtureStub.hwnd), (700, FixtureStub.hwnd, 700, FixtureStub.hwnd), "foreground_changed"),
            ({}, (FixtureStub.hwnd, 700), "foreground_changed"),
            (dict(display=dict(DISPLAY, primary_dpi=120)), (), "display_changed"),
            (dict(window_dpi=120), (), "display_changed"),
            (dict(pid=1235), (), "pinned_window_changed"),
        ):
            with self.subTest(updates=updates, observed=observed, reason=reason):
                state = native_state(foreground=700)
                focus_events = Mock(return_value=observed)
                guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy(),
                                           foreground_watch=lambda: bench.nullcontext(focus_events))
                guard.window_dpi = 96
                with (patch.object(bench, "activate_fixture") as activate,
                      self.assertRaisesRegex(bench.BenchInterrupted, reason)):
                    with guard.preparation({}) as prepare:
                        state.update(updates)
                        prepare(FixtureStub(), chromium)
                activate.assert_not_called()

    def test_transient_display_change_during_launch_is_latched(self):
        chromium = SimpleNamespace(executable_path="E:/browser/chrome.exe")
        state = native_state(foreground=700)
        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())
        sampled = Event()
        sample = guard.sample

        def detect(fixture=None):
            try:
                return sample(fixture)
            except bench.BenchInterrupted:
                sampled.set()
                raise

        with (patch.object(guard, "sample", side_effect=detect),
              patch.object(bench, "activate_fixture") as activate,
              self.assertRaisesRegex(bench.BenchInterrupted, "display_changed")):
            with guard.preparation({}) as prepare:
                state["display"] = dict(DISPLAY, primary_dpi=120)
                self.assertTrue(sampled.wait(2))
                state["display"] = DISPLAY
                prepare(FixtureStub(), chromium)
        activate.assert_not_called()

    def test_failed_activation_is_recorded_separately_and_model_is_never_called(self):
        case = bench.Case("delayed", "direct-batch", 7)
        chromium = SimpleNamespace(executable_path="E:/browser/chrome.exe")
        guard = bench.DisplayGuard(DISPLAY, lambda _: native_state(foreground=700))

        @contextmanager
        def launch(chromium, case):
            yield FixtureStub()

        with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
              patch.object(bench, "activate_fixture",
                           side_effect=RuntimeError("Верните выбранное окно на передний план")) as activation,
              patch.object(bench, "attempt") as attempt):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(None, chromium, [case], output, launch=launch, monitor=guard), 1)
            row, = saved_rows(output)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        activation.assert_called_once()
        attempt.assert_not_called()
        self.assertEqual(row["preparation_error"], "window_activation_failed")
        self.assertTrue(row["activation_attempted"])
        self.assertFalse(row["reports"])
        variant, = summary["variants"]
        self.assertEqual((variant["runs"], variant["success_rate"], variant["errors"]), (0, None, {}))
        self.assertEqual(variant["preparation_errors"], {"window_activation_failed": 1})
        self.assertEqual(summary["pairs"]["delayed"], dict(started=1, complete=0, incomplete=1, both_verified=0))

    def test_activity_during_first_snapshot_interrupts_preparation_before_any_run(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        for updates, observed, reason in (
            (dict(input_tick=2), (), "user_takeover"),
            (dict(input_held=True), (), "user_takeover"),
            (dict(foreground=9999), (), "foreground_changed"),
            ({}, (9999, FixtureStub.hwnd), "foreground_changed"),
        ):
            with self.subTest(updates=updates, observed=observed):
                state = native_state()
                foregrounds = set()
                launched = []
                transport = Mock(return_value=httpx.Response(200, json=dict(ok=False)))
                guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy(),
                                           foreground_watch=lambda: bench.nullcontext(lambda: foregrounds))

                class ChangingFixture(FixtureStub):
                    def read(self):
                        result = super().read()
                        state.update(updates)
                        foregrounds.update(observed)
                        return result

                @contextmanager
                def launch(chromium, case):
                    launched.append(case)
                    yield ChangingFixture(form_start(), form_start())

                client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(transport))
                with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
                    output = Path(temp_dir)
                    self.assertEqual(bench.run_series(client, None, cases, output, launch=launch, monitor=guard), 130)
                    row, = saved_rows(output)
                    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
                self.assertEqual(launched, cases[:1])
                transport.assert_not_called()
                self.assertEqual(row["preparation_error"], reason)
                self.assertTrue(row["interrupted"])
                self.assertEqual(row["fixture"]["before"], form_start())
                self.assertFalse(row["reports"])
                self.assertEqual(summary["variants"][0]["runs"], 0)

    def test_first_request_is_rechecked_in_http_client_before_transport(self):
        case = bench.Case("delayed", "direct-batch", 7)
        for updates, reason in ((dict(input_tick=2), "user_takeover"), (dict(foreground=9999), "foreground_changed")):
            with self.subTest(reason=reason):
                state = native_state()
                transport = Mock(return_value=httpx.Response(200, json=dict(ok=False)))
                guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())

                class ChangingClient(httpx.AsyncClient):
                    async def post(self, url, **options):
                        state.update(updates)
                        return await super().post(url, **options)

                @contextmanager
                def launch(chromium, case):
                    yield FixtureStub(form_start(), form_start())

                client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(transport))
                with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
                      patch.object(bench, "POLL_SECONDS", 3),
                      patch.object(bench.httpx, "AsyncClient", ChangingClient)):
                    output = Path(temp_dir)
                    self.assertEqual(bench.run_series(client, None, [case], output, launch=launch, monitor=guard), 130)
                    row, = saved_rows(output)
                transport.assert_not_called()
                self.assertEqual(row["preparation_error"], reason)
                self.assertEqual(row["fixture"]["before"], form_start())
                self.assertFalse(row["reports"])

    def test_display_change_during_http_setup_stays_latched_until_send(self):
        case = bench.Case("delayed", "direct-batch", 7)
        state = native_state()
        transport = Mock(return_value=httpx.Response(200, json=dict(ok=False)))
        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())
        sampled = Event()
        sample = guard.sample

        def detect(fixture=None):
            try:
                return sample(fixture)
            except bench.BenchInterrupted:
                sampled.set()
                raise

        class ChangingClient(httpx.AsyncClient):
            async def post(self, url, **options):
                state["display"] = dict(DISPLAY, primary_dpi=120)
                if not sampled.wait(2):
                    raise AssertionError("Display change was not sampled before the first send")
                state["display"] = DISPLAY
                return await super().post(url, **options)

        @contextmanager
        def launch(chromium, case):
            yield FixtureStub(form_start(), form_start())

        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(transport))
        with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
              patch.object(guard, "sample", side_effect=detect),
              patch.object(bench.httpx, "AsyncClient", ChangingClient)):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(client, None, [case], output, launch=launch, monitor=guard), 130)
            row, = saved_rows(output)
        transport.assert_not_called()
        self.assertEqual(row["preparation_error"], "display_changed")

    def test_foreground_loss_seen_by_watcher_blocks_first_send_after_focus_recovers(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        for stage in ("client_creation", "build_request"):
            with self.subTest(stage=stage):
                state = native_state()
                sampled = Event()
                launched = []
                transport = Mock(return_value=httpx.Response(200, json=dict(ok=False)))

                def probe(_):
                    observed = state.copy()
                    if observed["foreground"] == 9999:
                        sampled.set()
                    return observed

                def lose_foreground():
                    state["foreground"] = 9999
                    try:
                        if not sampled.wait(2):
                            raise AssertionError("Foreground loss was not sampled before the first send")
                    finally:
                        state["foreground"] = FixtureStub.hwnd

                class ChangingClient(httpx.AsyncClient):
                    def __init__(self, **options):
                        if stage == "client_creation":
                            lose_foreground()
                        super().__init__(**options)

                    def build_request(self, *args, **options):
                        if stage == "build_request":
                            lose_foreground()
                        return super().build_request(*args, **options)

                @contextmanager
                def launch(chromium, case):
                    launched.append(case)
                    yield FixtureStub(form_start(), form_start())

                guard = bench.DisplayGuard(DISPLAY, probe)
                client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(transport))
                with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
                      patch.object(bench.httpx, "AsyncClient", ChangingClient)):
                    output = Path(temp_dir)
                    self.assertEqual(bench.run_series(client, None, cases, output, launch=launch, monitor=guard), 130)
                    row, = saved_rows(output)
                    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
                self.assertTrue(sampled.is_set())
                self.assertEqual(state["foreground"], FixtureStub.hwnd)
                self.assertEqual(launched, cases[:1])
                transport.assert_not_called()
                self.assertEqual(row["preparation_error"], "foreground_changed")
                self.assertTrue(row["interrupted"])
                self.assertFalse(row["reports"])
                self.assertEqual(summary["variants"][0]["runs"], 0)

    def test_foreground_events_during_http_setup_are_drained_by_the_hook_owner(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        chromium = SimpleNamespace(executable_path="E:/browser/chrome.exe")
        for stage in ("client_creation", "build_request"):
            for initial in (FixtureStub.hwnd, 9999):
                with self.subTest(stage=stage, initial=initial):
                    self.check_foreground_events_during_http_setup(stage, initial, cases, chromium)

    def check_foreground_events_during_http_setup(self, stage, initial, cases, chromium):
        queue = None
        drained = []
        producers = []
        launched = []
        owner = get_ident()
        state = native_state(foreground=initial)
        transport = Mock(return_value=httpx.Response(200, json=dict(ok=False)))

        @contextmanager
        def foreground_watch():
            nonlocal queue
            queue = SimpleQueue()
            hook_thread = get_ident()

            def observed():
                self.assertEqual(get_ident(), hook_thread)
                events = []
                while True:
                    try:
                        hwnd = queue.get_nowait()
                    except Empty:
                        return tuple(events)
                    drained.append((get_ident(), hwnd))
                    events.append(hwnd)

            yield observed

        def change_foreground():
            producers.append(get_ident())
            queue.put(9999)
            queue.put(FixtureStub.hwnd)

        class ChangingClient(httpx.AsyncClient):
            def __init__(self, **options):
                if stage == "client_creation":
                    change_foreground()
                super().__init__(**options)

            def build_request(self, *args, **options):
                if stage == "build_request":
                    change_foreground()
                return super().build_request(*args, **options)

        @contextmanager
        def launch(chromium, case):
            launched.append(case)
            yield FixtureStub(form_start(), form_start())

        def activate(fixture, executable, valid):
            self.assertTrue(valid())
            queue.put(initial)
            queue.put(fixture.hwnd)
            state["foreground"] = fixture.hwnd

        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy(), foreground_watch=foreground_watch)
        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(transport))
        with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
              patch.object(bench, "activate_fixture", side_effect=activate) as activation,
              patch.object(bench.httpx, "AsyncClient", ChangingClient)):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(client, chromium, cases, output, launch=launch, monitor=guard), 130)
            rows = saved_rows(output)
        self.assertEqual(launched, cases[:1])
        transport.assert_not_called()
        row, = rows
        producer, = producers
        self.assertNotEqual(producer, owner)
        expected = [(owner, 9999), (owner, FixtureStub.hwnd)]
        if initial != FixtureStub.hwnd:
            activation.assert_called_once()
            expected = [(owner, initial), (owner, FixtureStub.hwnd), *expected]
        else:
            activation.assert_not_called()
        self.assertEqual(drained, expected)
        self.assertEqual(row["preparation_error"], "foreground_changed")
        self.assertTrue(row["interrupted"])
        self.assertFalse(row["reports"])

    def test_native_foreground_is_rechecked_after_owner_approval(self):
        case = bench.Case("delayed", "direct-batch", 7)
        owner = get_ident()
        built_request = Event()
        processed_on_owner = Event()
        transport = Mock(return_value=httpx.Response(200, json=dict(ok=False)))

        def observed():
            if built_request.is_set():
                processed_on_owner.set()
            return ()

        def probe(hwnd):
            if hwnd is not None and processed_on_owner.is_set() and get_ident() != owner:
                return native_state(foreground=9999)
            return native_state()

        class ChangingClient(httpx.AsyncClient):
            def build_request(self, *args, **options):
                request = super().build_request(*args, **options)
                built_request.set()
                return request

        @contextmanager
        def launch(chromium, case):
            yield FixtureStub(form_start(), form_start())

        guard = bench.DisplayGuard(DISPLAY, probe, foreground_watch=lambda: bench.nullcontext(observed))
        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(transport))
        with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
              patch.object(bench.httpx, "AsyncClient", ChangingClient)):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(client, None, [case], output, launch=launch, monitor=guard), 130)
            row, = saved_rows(output)
        self.assertTrue(processed_on_owner.is_set())
        transport.assert_not_called()
        self.assertEqual(row["preparation_error"], "foreground_changed")

    def test_http_build_failure_releases_caller_without_authorizing_send(self):
        transport = Mock(return_value=httpx.Response(200, json=dict(ok=False)))
        prepare_send = Mock()

        class BrokenClient(httpx.AsyncClient):
            def build_request(self, *args, **options):
                raise ValueError("synthetic build failure")

        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(transport))
        with (patch.object(bench.httpx, "AsyncClient", BrokenClient),
              self.assertRaisesRegex(ValueError, "synthetic build failure")):
            client.post(bench.RUN_URL, json={}, headers={}, prepare_send=prepare_send)
        prepare_send.assert_not_called()
        transport.assert_not_called()

    def test_input_after_transport_starts_is_outside_preparation(self):
        case = bench.Case("delayed", "direct-batch", 7)
        state = native_state()
        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())

        @contextmanager
        def launch(chromium, case):
            yield FixtureStub(form_start(), form_start())

        async def response(request):
            state["input_tick"] += 1
            await asyncio.sleep(2 * bench.POLL_SECONDS)
            return httpx.Response(200, json=dict(ok=False, error="Планировщик не вернул план"))

        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(response))
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(client, None, [case], output, launch=launch, monitor=guard), 0)
            row, = saved_rows(output)
        self.assertNotIn("preparation_error", row)
        self.assertEqual(len(row["reports"]), 1)

    def test_focus_loss_after_attempt_begins_does_not_activate_the_window(self):
        case = bench.Case("delayed", "direct-batch", 7)
        state = native_state()
        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())

        @contextmanager
        def launch(chromium, case):
            yield FixtureStub()

        def attempt(*args, before_first_request, **kwargs):
            before_first_request()()
            state["foreground"] = 700

        with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
              patch.object(bench, "activate_fixture") as activation,
              patch.object(bench, "attempt", side_effect=attempt)):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(None, None, [case], output, launch=launch, monitor=guard), 130)
            row, = saved_rows(output)
        activation.assert_not_called()
        self.assertEqual(row["error"], "foreground_changed")
        self.assertNotIn("preparation_error", row)


class SeriesGuardTests(unittest.TestCase):
    def test_following_attempt_is_not_launched_when_escape_is_pressed_between_windows(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        state = native_state()
        launched = []
        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())

        def selected():
            yield cases[0]
            state["escaped"] = True
            yield cases[1]

        @contextmanager
        def launch(chromium, case):
            launched.append(case)
            yield FixtureStub()

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with patch.object(bench, "attempt", side_effect=successful_attempt):
                self.assertEqual(bench.run_series(None, None, selected(), output, launch=launch, monitor=guard), 130)
            first, second = saved_rows(output)
        self.assertEqual(launched, cases[:1])
        self.assertTrue(first["passed"])
        self.assertEqual((second["error"], second["passed"], second["interrupted"]), ("escape", False, True))
        self.assertEqual(second["display"]["before"]["primary_screen"], DISPLAY["primary_screen"])

    def test_native_changes_and_takeover_cancel_only_the_pending_http_request(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        changed_resolution = dict(DISPLAY, primary_screen=dict(width_px=2080, height_px=1050))
        scenarios = (
            (dict(display=changed_resolution), "display_changed"),
            (dict(window_dpi=120), "display_changed"),
            (dict(foreground=9999), "foreground_changed"),
            (dict(available=False), "desktop_unavailable"),
            (dict(escaped=True), "escape"),
        )
        for updates, reason in scenarios:
            with self.subTest(reason=reason, changes=updates):
                state = native_state()
                requests = []
                closed = []
                launched = []

                async def response(request):
                    requests.append(request.url.path)
                    state.update(updates)
                    try:
                        await asyncio.Future()
                    finally:
                        closed.append(True)

                @contextmanager
                def launch(chromium, case):
                    launched.append(case)
                    yield FixtureStub(form_start(), form_start())

                transport = httpx.MockTransport(response)
                client = bench.MonitoredClient("http://bench.invalid", {}, transport=transport)
                guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())
                with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
                    output = Path(temp_dir)
                    self.assertEqual(bench.run_series(client, None, cases, output, launch=launch, monitor=guard), 130)
                    row, = saved_rows(output)
                self.assertEqual(launched, cases[:1])
                self.assertEqual(requests, [bench.RUN_URL])
                self.assertEqual(closed, [True])
                self.assertEqual((row["error"], row["passed"], row["interrupted"]), (reason, False, True))
                self.assertNotIn("preparation_error", row)
                self.assertEqual(row["display"]["before"]["window_dpi"], 96)
                self.assertEqual(row["display"]["after"]["window_dpi"], updates.get("window_dpi", 96))
                self.assertEqual(row["display"]["after"]["primary_screen"],
                                 updates.get("display", DISPLAY)["primary_screen"])
                self.assertNotIn("foreground", row["display"]["after"])

    def test_guard_does_not_send_an_answer_after_escape_before_continuation(self):
        state = native_state()
        requests = []
        guard = bench.DisplayGuard(DISPLAY, lambda _: state.copy())
        case = bench.Case("choice", "uia-batch", 7)
        row = bench.result_row(case)

        class WaitingFixture(FixtureStub):
            def read(self):
                page = super().read()
                if self.checks >= 2:
                    state["escaped"] = True
                return page

        def response(request):
            requests.append(request.url.path)
            result = waiting_reply() if len(requests) == 1 else dict(ok=True)
            return httpx.Response(200, json=result)

        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(response))
        fixture = WaitingFixture(snapshot(), snapshot(), snapshot())
        with self.assertRaisesRegex(bench.BenchInterrupted, "escape"):
            bench.attempt(client, fixture, case, row, pause=lambda _: None, monitor=guard)
        self.assertEqual(requests, [bench.RUN_URL, "/api/skydrive/discard"])

    def test_held_mouse_buttons_or_modifiers_on_choice_resume_stop_the_series(self):
        cases = [bench.Case("choice", variant, 7) for variant in bench.CASES["choice"]]
        launched = []
        calls = []

        @contextmanager
        def launch(chromium, case):
            launched.append(case)
            yield FixtureStub(snapshot(), snapshot(), snapshot())

        def response(request):
            payload = json.loads(request.content)
            calls.append((request.url.path, payload))
            result = (dict(ok=False, task_id="test-task", error="Отпустите кнопки мыши и клавиши-модификаторы")
                      if "answer" in payload else waiting_reply())
            return httpx.Response(200, json=result)

        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(response))
        guard = bench.DisplayGuard(DISPLAY, lambda _: native_state())
        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(client, None, cases, output, launch=launch, monitor=guard), 130)
            row, = saved_rows(output)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(launched, cases[:1])
        self.assertEqual(calls, [(bench.RUN_URL, cases[0].request(FixtureStub.hwnd)),
                                 (bench.RUN_URL, dict(token=TOKEN, answer=bench.ANSWER))])
        self.assertEqual(row["error"], "user_takeover")
        self.assertTrue(row["interrupted"])
        self.assertFalse(row["passed"])
        self.assertEqual(len(row["reports"]), 2)
        self.assertEqual(row["display"]["before"], row["display"]["after"])
        self.assertEqual(summary["pairs"]["choice"], dict(started=1, complete=0, incomplete=1, both_verified=0))

    def test_foreign_journal_and_server_takeover_stop_the_series(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        foreign = dict(form_start(), events=events(("pointerdown", "other", 60)))
        for result, after, reason in (
            (dict(ok=False, error="Планировщик не вернул план"), foreign, "unexpected_fixture_input"),
            (dict(ok=False, error="Пользователь перехватил управление"), form_start(), "user_takeover"),
            (dict(ok=False, error="Состояние клавиш или кнопок мыши изменилось"), form_start(), "user_takeover"),
            (dict(ok=False, error="Изменился масштаб окна"), form_start(), "display_changed"),
            (dict(ok=False, error="Нет доступа к рабочему столу. Разблокируйте Windows"), form_start(),
             "desktop_unavailable"),
        ):
            with self.subTest(reason=reason):
                calls = []
                launched = []

                @contextmanager
                def launch(chromium, case):
                    launched.append(case)
                    yield FixtureStub(form_start(), after)

                def response(request):
                    calls.append(request.url.path)
                    return httpx.Response(200, json=result)

                with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
                    output = Path(temp_dir)
                    client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(response))
                    guard = bench.DisplayGuard(DISPLAY, lambda _: native_state())
                    self.assertEqual(bench.run_series(client, None, cases, output, launch=launch, monitor=guard), 130)
                    row, = saved_rows(output)
                self.assertFalse(row["passed"])
                self.assertEqual(row["display"]["before"], row["display"]["after"])
                self.assertEqual(row["error"], reason)
                self.assertTrue(row["interrupted"])
                self.assertEqual(launched, cases[:1])
                self.assertEqual(calls, [bench.RUN_URL])

    def test_planner_refusal_without_input_preserves_next_attempt_and_fallback_telemetry(self):
        cases = [bench.Case("delayed", variant, 7) for variant in reversed(bench.CASES["delayed"])]
        replies = iter([dict(ok=False, error="Планировщик не вернул план", stream_fallback=True),
                        timed_form_reply("delayed", 14, 1594, end_ms=2500)])
        launched = []
        clock = 0.0

        def response(request):
            nonlocal clock
            report = next(replies)
            clock += (report.get("total_ms", 0) + 10) / 1000
            return httpx.Response(200, json=report)

        @contextmanager
        def launch(chromium, case):
            launched.append(case)
            after = form_start() if len(launched) == 1 else finished_form()
            yield FixtureStub(form_start(), after)

        client = bench.MonitoredClient("http://bench.invalid", {}, transport=httpx.MockTransport(response))
        guard = bench.DisplayGuard(DISPLAY, lambda _: native_state())
        with (TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()),
              patch.object(bench, "monotonic", side_effect=lambda: clock)):
            output = Path(temp_dir)
            self.assertEqual(bench.run_series(client, None, cases, output, launch=launch, monitor=guard), 0)
            failed, passed = saved_rows(output)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(launched, cases)
        self.assertFalse(failed.get("interrupted", False))
        self.assertTrue(failed["reports"][0]["stream_fallback"])
        self.assertEqual(summary["variants"][0]["stream_fallbacks"], 1)
        self.assertTrue(passed["passed"])
        self.assertEqual(summary["pairs"]["delayed"]["complete"], 1)
        self.assertEqual(summary["pairs"]["delayed"]["both_verified"], 0)

    def test_late_window_display_change_revokes_success_and_stores_both_geometries(self):
        case = bench.Case("delayed", "direct-batch", 7)
        resized = dict(WINDOW, viewport_css_px=dict(width=940, height=610))
        fixture = FixtureStub()
        fixture.display = Mock(side_effect=(WINDOW, resized))
        guard = bench.DisplayGuard(DISPLAY, lambda _: native_state())

        @contextmanager
        def launch(chromium, case):
            yield fixture

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with patch.object(bench, "attempt", side_effect=successful_attempt):
                self.assertEqual(bench.run_series(None, None, [case], output, launch=launch, monitor=guard), 130)
            row, = saved_rows(output)
        self.assertEqual((row["error"], row["passed"], row["interrupted"]), ("display_changed", False, True))
        self.assertEqual(row["display"]["before"]["window"], WINDOW)
        self.assertEqual(row["display"]["after"]["window"], resized)

    def test_interrupt_while_saving_summary_rewrites_raw_row_and_pair(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        write = bench.write_json
        interrupted = []

        def write_summary(output, name, data):
            if data["pairs"]["delayed"]["both_verified"] and not interrupted:
                interrupted.append(True)
                raise KeyboardInterrupt()
            write(output, name, data)

        @contextmanager
        def launch(chromium, case):
            yield FixtureStub()

        with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
            output = Path(temp_dir)
            with (patch.object(bench, "write_json", side_effect=write_summary),
                  patch.object(bench, "attempt", side_effect=successful_attempt)):
                self.assertEqual(bench.run_series(None, None, cases, output, launch=launch), 130)
            first, second = saved_rows(output)
            summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
        self.assertTrue(first["passed"])
        self.assertFalse(second["passed"])
        self.assertTrue(second["interrupted"])
        self.assertEqual(summary["pairs"]["delayed"]["both_verified"], 0)

    def test_close_exception_or_interrupt_after_success_does_not_count_verified_pair(self):
        cases = [bench.Case("delayed", variant, 7) for variant in bench.CASES["delayed"]]
        for failure, exit_code in ((RuntimeError("close failed"), 1), (KeyboardInterrupt(), 130)):
            with self.subTest(failure=type(failure).__name__):
                @contextmanager
                def launch(chromium, case):
                    yield FixtureStub()
                    if case == cases[1]:
                        raise failure

                with TemporaryDirectory() as temp_dir, redirect_stdout(io.StringIO()):
                    output = Path(temp_dir)
                    with patch.object(bench, "attempt", side_effect=successful_attempt):
                        self.assertEqual(bench.run_series(None, None, cases, output, launch=launch), exit_code)
                    first, second = saved_rows(output)
                    summary = json.loads((output / "summary.json").read_text(encoding="utf-8"))
                self.assertTrue(first["passed"])
                self.assertFalse(second["passed"])
                self.assertTrue(second["interrupted"])
                self.assertEqual(summary["pairs"]["delayed"]["both_verified"], 0)


if __name__ == "__main__":
    unittest.main()
