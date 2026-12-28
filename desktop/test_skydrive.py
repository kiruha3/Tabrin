import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from pydantic import ValidationError

from . import sky_agent as agent, sky_controls as ui, skydrive as sky
from .bench_skydrive import GOALS, summarize


class ModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_conflicting_http_form_fields_are_rejected_before_planning(self):
        task = sky.Task(goal="Приложи акт", scene="window", hwnd=42)
        first = json.dumps(dict(step=dict(action="done")))
        last = json.dumps(dict(step=dict(action="attach", id=2, text="private.txt")))
        fn = dict(name="next_step", arguments=last)
        tool = dict(id="id", type="function", function=fn)
        message = dict(role="assistant", content=None, tool_calls=[tool])
        choice = dict(index=0, finish_reason="tool_calls", message=message)
        raw = json.dumps(dict(choices=[choice]))
        for field, conflicting in (("arguments", first), ("name", "other"), ("tool_calls", []),
                                   ("role", "user"), ("choices", []), ("finish_reason", "length")):
            tampered = raw.replace(f'"{field}":', f'"{field}":{json.dumps(conflicting)},"{field}":')
            self.assertNotEqual(tampered, raw)
            client = AsyncMock()
            client.request.return_value = httpx.Response(200, content=tampered)
            with self.subTest(field=field), patch.object(sky, "connection", return_value=("https://test.invalid", {})):
                calls = []
                with self.assertRaisesRegex(RuntimeError, "некорректный ответ"):
                    await sky.complete_form(client, task, "План", {}, calls)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("private", str(calls))

    async def test_stream_delta_and_batch_plan_cannot_coexist(self):
        task = sky.Task(goal="Заполни форму", scene="window", hwnd=42)
        for planner in (sky.complete, sky.complete_form):
            message = dict(role="assistant", content='{"steps":[{"action":"done"}]}')
            reason = "stop"
            if planner is sky.complete_form:
                reason = "tool_calls"
                fn = dict(name="next_step", arguments='{"step":{"action":"done"}}')
                message.update(content=None, tool_calls=[dict(id="a", type="function", function=fn)])
            for level in range(4):
                reply = dict(choices=[dict(message=message.copy(), finish_reason=reason)])
                choice = reply["choices"][0]
                if level == 3:
                    reply["object"] = "chat.completion.chunk"
                else:
                    (reply, choice, choice["message"])[level]["delta"] = dict(content="private")
                with self.subTest(level=level, planner=planner), patch.object(sky, "request", AsyncMock(return_value=reply)):
                    with self.assertRaisesRegex(RuntimeError, "Не получен полный ответ"):
                        await planner(None, task, "План", {}, [])
            for key, levels in (("text", (0,1,2)), ("content", (0,1)), ("output", (0,1,2)),
                                ("output_text", (0,1,2)), ("message", (0,2)), ("choices", (1,2))):
                for level in levels:
                    reply = dict(object="chat.completion", choices=[dict(message=message.copy(), finish_reason=reason)])
                    choice = reply["choices"][0]
                    (reply, choice, choice["message"])[level][key] = '{"action":"ask","text":"private"}'
                    with self.subTest(key=key, level=level, planner=planner), patch.object(
                            sky, "request", AsyncMock(return_value=reply)):
                        with self.assertRaisesRegex(RuntimeError, "Не получен полный ответ"):
                            await planner(None, task, "План", {}, [])

    async def test_single_form_proposal_is_strict_and_separate_from_text_completion(self):
        task = sky.Task(goal="Выбери поле", scene="window", hwnd=42)
        steps = [dict(action="fill", id=1, text="Б"), dict(action="click", id=1),
                 dict(action="select", id=2, text="В"), dict(action="attach", id=4, text="В.txt"),
                 dict(action="ask", text="Какое поле?"), dict(action="done")]
        for step in steps:
            fn = dict(name="next_step", arguments=json.dumps(dict(step=step)))
            tool = dict(id="id", type="function", function=fn)
            message = dict(role="assistant", content=None, tool_calls=[tool])
            reply = dict(choices=[dict(message=message, finish_reason="tool_calls")], usage=dict(total_tokens=8))
            calls = []
            with self.subTest(step=step), patch.object(sky, "request", AsyncMock(return_value=reply)) as request:
                response = await sky.complete_form(None, task, "План", {}, calls)
                self.assertEqual(json.loads(response), step)
                self.assertEqual(calls[0]["tokens"], 8)
                body = request.await_args.args[-1]
                self.assertNotIn("response_format", body)
                self.assertIs(body["parallel_tool_calls"], False)
                self.assertEqual(body["tool_choice"]["function"]["name"], "next_step")
                self.assertTrue(body["tools"][0]["function"]["strict"])
                with self.assertRaises(RuntimeError):
                    await sky.complete(None, task, "План", {}, [])

    async def test_reject_conflicting_form_proposals_without_exposing_arguments(self):
        task = sky.Task(goal="Открой форму", scene="window", hwnd=42)
        fn = dict(name="next_step", arguments='{"step":{"action":"ask","text":"private"}}')
        tool = dict(id="first", type="function", function=fn)
        message = dict(role="assistant", tool_calls=[tool])
        choice = dict(message=message, finish_reason="tool_calls")
        cases = [dict(choices=[choice, choice]), dict(choices=[choice], error="private")]
        cases.extend(dict(choices=[dict(choice, finish_reason=reason)]) for reason in (None, "stop", "length"))
        changes = [dict(role="user"), dict(tool_calls=[tool, tool]), dict(tool_calls=[]), dict(content="private"),
                   dict(refusal="private"), dict(function_call=fn), dict(error="private")]
        for change in (dict(id=""), dict(type="other"), dict(function=dict(fn, name="other")), dict(content="private")):
            changes.append(dict(tool_calls=[dict(tool, **change)]))
        for raw in ('{}', '{}{}', '{"step":{"action":"done","action":"click","id":1}}',
                    '{"step":{"action":"done"},"step":{"action":"done"}}', '{"step":{"action":"attach","id":1}}',
                    '{"step":{"action":"scroll","pixels":5}}', '{"step":{"action":"click","id":true}}',
                    '{"step":{"action":"click","id":1,"text":""}}', '{"step":{"action":"fill","id":1,"text":""}}',
                    '{"step":{"action":"done","finish_if":null}}', '{"step":{"action":"done"}}{}', None):
            changes.append(dict(tool_calls=[dict(tool, function=dict(fn, arguments=raw))]))
        cases.extend(dict(choices=[dict(choice, message=dict(message, **change))]) for change in changes)
        for case in cases:
            with self.subTest(case=case), patch.object(sky, "request", AsyncMock(return_value=case)) as request:
                calls = []
                with self.assertRaisesRegex(RuntimeError, "^Не получен полный ответ модели$"):
                    await sky.complete_form(None, task, "План", {}, calls)
                request.assert_awaited_once()
                self.assertNotIn("private", str(calls))

    async def test_cancelled_probe_blocks_pending_input_even_if_callback_is_ready(self):
        from . import win_ui

        calls = []
        released = asyncio.Event()
        async def running(task, report, worker, chromium, origin, valid, resume):
            await released.wait()
            if valid():
                calls.append("invoke")

        async def disconnected():
            probe = asyncio.get_running_loop().create_future()
            probe.cancel()
            released.set()
            await probe

        task = sky.Task(goal="Действие", scene="window", hwnd=42)
        with patch.object(sky, "session", running), patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.return_value = 0
            try:
                report = await asyncio.wait_for(sky.run(task, None, None, "", disconnected), 1)
                self.assertEqual(calls, [])
                self.assertFalse(report["ok"])
                self.assertEqual(report["error_code"], "stopped")
                self.assertFalse(report.get("input_sent"))
            finally:
                win_ui.stopped.clear()

    async def test_normal_probe_shutdown_preserves_success(self):
        from . import win_ui

        ready = asyncio.Event()
        async def running(task, report, worker, chromium, origin, valid, resume):
            await ready.wait()

        async def disconnected():
            ready.set()
            await asyncio.sleep(10)

        task = sky.Task(goal="Действие", scene="window", hwnd=42)
        with patch.object(sky, "session", running), patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.return_value = 0
            try:
                report = await asyncio.wait_for(sky.run(task, None, None, "", disconnected), 1)
                self.assertTrue(report["ok"])
                self.assertFalse(win_ui.stopped.is_set())
            finally:
                win_ui.stopped.clear()

    async def test_stop_overrides_simultaneous_question_after_input(self):
        from . import win_ui

        async def running(task, report, worker, chromium, origin, valid, resume):
            sky.sky_metrics.mark("input_started")
            report.update(clarify=True, reply_to="test-token", choices=["private"], error="private")
            await asyncio.sleep(10)

        task = sky.Task(goal="Действие", scene="window", hwnd=42)
        with patch.object(sky, "session", running), patch.object(win_ui, "user") as user, patch.dict(
                agent.pending, {"test-token": object()}):
            user.GetAsyncKeyState.return_value = 0
            try:
                failed = AsyncMock(side_effect=RuntimeError("private"))
                report = await asyncio.wait_for(sky.run(task, None, None, "", failed), 1)
                self.assertEqual(report["error_code"], "stopped")
                self.assertEqual(report["effect"], "unknown")
                self.assertNotIn("private", str(report))
                self.assertNotIn("test-token", agent.pending)
                self.assertFalse({"reply_to","choices","clarify"} & report.keys())
            finally:
                win_ui.stopped.clear()

    async def test_disconnection_probe_failure_stops_input_and_keeps_report(self):
        from . import win_ui

        async def running(task, report, worker, chromium, origin, valid, resume):
            sky.sky_metrics.mark("input_started")
            await asyncio.sleep(10)

        task = sky.Task(goal="Действие", scene="window", hwnd=42)
        with patch.object(sky, "session", running), patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.return_value = 0
            try:
                failed = AsyncMock(side_effect=RuntimeError("private"))
                report = await asyncio.wait_for(sky.run(task, None, None, "", failed), 1)
                self.assertFalse(report["ok"])
                self.assertEqual(report["error_code"], "stopped")
                self.assertEqual(report["effect"], "unknown")
                self.assertNotIn("private", str(report))
                failed.assert_awaited_once()
            finally:
                win_ui.stopped.clear()

    async def test_conflicting_completion_never_returns_executable_content(self):
        message = dict(content='{"steps":[{"action":"click","id":1}]}')
        choice = dict(message=message, finish_reason="stop")
        task = sky.Task(goal="Выбери поле", scene="window", hwnd=42)
        cases = [dict(choices=[choice, choice]), dict(choices=[])]
        for field in ("error", "refusal", "tool_calls", "function_call"):
            conflict = {field:"private"}
            cases.extend([dict(choices=[choice], **conflict), dict(choices=[dict(choice, **conflict)]),
                          dict(choices=[dict(choice, message=dict(message, **conflict))])])
        for index in (True, 1, "0"):
            cases.append(dict(choices=[dict(choice, index=index)]))
        for change in (dict(content=[]), dict(content=" "), dict(role="user")):
            cases.append(dict(choices=[dict(choice, message=dict(message, **change))]))
        for response in cases:
            with self.subTest(response=response), patch.object(sky, "request", AsyncMock(return_value=response)):
                calls = []
                with self.assertRaisesRegex(RuntimeError, "^Не получен полный ответ модели$"):
                    await sky.complete(None, task, "План", {}, calls)
                self.assertEqual(len(calls), 1)
                self.assertNotIn("private", str(calls))
        message.update(role="assistant", refusal=None, tool_calls=[])
        with patch.object(sky, "request", AsyncMock(return_value=dict(choices=[choice]))):
            self.assertEqual(await sky.complete(None, task, "План", {}, []), message["content"])

    async def test_unavailable_provider_never_uses_dream(self):
        client = AsyncMock()
        with patch.object(sky.os, "getenv") as env:
            for name in ("codex", "", "unexpected"):
                with self.assertRaisesRegex(RuntimeError, "не поддерживается"):
                    await sky.request(client, name, "/models")
            env.assert_not_called()
        client.request.assert_not_awaited()

    async def test_only_dream_has_credentials(self):
        requests = []

        def send(request):
            requests.append(request)
            return httpx.Response(200, json={"data": []})

        with patch.dict("os.environ", {"DREAM_API_KEY": "test-key"}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as client:
                for provider in ("dream", "ollama"):
                    await sky.request(client, provider, "/models")
        self.assertEqual(str(requests[0].url), sky.DREAM + "/models")
        self.assertEqual(requests[0].headers["Authorization"], "Bearer test-key")
        self.assertNotIn("Authorization", requests[1].headers)

    async def test_no_redirect_or_error_body_disclosure(self):
        def send(request):
            return httpx.Response(307, text="hidden", headers={"Location": "https://example.org"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(send), follow_redirects=True) as client:
            with self.assertRaisesRegex(RuntimeError, "^Провайдер вернул HTTP 307$"):
                await sky.request(client, "ollama", "/models")

    def test_random_moving_targets_are_independent_of_static_seeds(self):
        default = sky.Task(scene="moving", goal="Нажми по порядку", seed=101)
        self.assertEqual((default.target_count, default.seed, default.engine), (8, None, "direct"))
        for size in (4, 6, 8, 12):
            task = sky.Task(scene="moving", goal="По порядку", surface="browser", target_count=size)
            self.assertEqual(task.target_count, size)
        for scene, size in (("canvas", 8), ("buttons", 4), ("moving", 0), ("moving", 13)):
            with self.assertRaises(ValidationError):
                sky.Task(scene=scene, goal="По порядку", target_count=size)
        self.assertEqual(sky.Task(scene="canvas", goal="По порядку", seed=101).seed, 101)

    def test_radius_applies_only_to_moving_and_keeps_old_api_size(self):
        self.assertEqual(sky.Task(scene="moving", goal="Click").target_radius, 28)
        for radius in (28, 36, 66):
            self.assertEqual(sky.Task(scene="moving", goal="Click", target_radius=radius).target_radius, radius)
        for scene, radius in (("canvas", 36), ("moving", 65), ("moving", 0)):
            with self.assertRaises(ValidationError):
                sky.Task(scene=scene, goal="Click", target_radius=radius)

    async def test_moving_gesture_reports_requested_rate_even_on_interruption(self):
        for rate in (0, 5, 10, 15):
            task = sky.Task(scene="moving", pointer="gesture", goal="Click", stream_fps=rate)
            with patch.object(sky, "session", side_effect=RuntimeError("Interrupted")):
                report = await sky.run(task, None, None, "", AsyncMock(return_value=False))
            self.assertEqual(report["stream_fps"], rate)
            self.assertEqual(report["error"], "Interrupted")

    def test_moving_frame_rate_requires_gestures(self):
        for options in (dict(surface="browser"), dict(pointer="locate"), dict(surface="browser", pointer="gesture", scene="canvas"),
                        dict(pointer="gesture", scene="canvas"), dict(pointer="gesture", stream_fps=16)):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                sky.Task(**(dict(scene="moving", goal="Click", stream_fps=10) | options))
        self.assertEqual(sky.Task(scene="auto", engine="direct", goal="Click", stream_fps=12).stream_fps, 12)

    def test_page_gestures_are_opt_in_on_click_benches(self):
        for scene in ("canvas", "moving"):
            options = dict(scene=scene, goal="Click", surface="browser")
            self.assertEqual(sky.Task(**options).pointer, "locate")
            task = sky.Task(**options, pointer="gesture", stream_fps=10 if scene=="moving" else 0)
            self.assertEqual((task.engine, task.pointer), ("direct","gesture"))
        with self.assertRaises(ValidationError):
            sky.Task(scene="journey", goal=GOALS["journey"], surface="browser", pointer="gesture")

    def test_completed_series_can_have_misses_but_cannot_claim_a_win(self):
        attempts = [dict(expected=i, button=i if i%2 == 0 else None, distance_px=28 if i%2 == 0 else 41)
                    for i in range(1, 9)]
        report = dict(steps=[dict(verified=a["button"] is not None) for a in attempts])
        field = dict(attempts=attempts, order=[2, 4, 6, 8], misses=4, completed=True, ok=False,
                     run_id="session", target_count=8, diameter_px=56)
        sky.verify_moving_series(report, field, "session", 8)
        self.assertTrue(report["completed"])
        self.assertFalse(report["verified"])
        for invalid in (dict(ok=True), dict(attempts=attempts[:-1]), dict(order=[1, 2, 3, 4]), dict(run_id="new")):
            with self.assertRaises(RuntimeError):
                sky.verify_moving_series(report, dict(field, **invalid), "session", 8)

    def test_scope_and_plan(self):
        for options in [dict(scene="window"), dict(hwnd=7), dict(provider="unknown"),
                        dict(scene="window", hwnd=7, engine="bad"), dict(model="a\nb"), dict(key="raw")]:
            with self.subTest(options=options), self.assertRaises(ValidationError):
                sky.Task(goal="task", **options)
        for obj in [dict(buttons=["X"]), dict(buttons=["A", "A"]), dict(buttons=["A"], code="pwd"),
                    dict(buttons=["B"]), dict(buttons=[1])]:
            with self.subTest(obj=obj), self.assertRaises(RuntimeError):
                sky.decode(json.dumps(obj), ["A", "B"], ["B"], 1)

    async def test_context_is_bounded_and_fresh(self):
        response = dict(choices=[dict(message=dict(content='{"buttons":["5"]}'), finish_reason="stop")],
                        usage={"total_tokens": 40})
        with patch.object(sky, "request", new=AsyncMock(return_value=response)) as request:
            for completed in (["1", "2", "3", "4"], []):
                calls = []
                result = await sky.decide(None, sky.Task(goal="task"), ["5"], completed, calls)
                self.assertEqual(result, ["5"])
                messages = request.call_args.args[3]["messages"]
                self.assertEqual(len(messages), 2)
                self.assertEqual(json.loads(messages[-1]["content"])["pressed"], completed[-3:])
                self.assertEqual(calls[0]["tokens"], 40)

    async def test_batch_and_single_observe_again(self):
        for mode, count in (("batch", 1), ("single", 4)):
            with self.subTest(mode=mode):
                task = sky.Task(goal="buttons", mode=mode)
                report = dict(steps=[], calls=[])
                labels = list("1234")
                observe = AsyncMock(side_effect=lambda: (labels.copy(), [0, 0, 100, 100]))

                async def click(step):
                    self.assertEqual(step.name, labels.pop(0))
                    return dict(ok=True, steps=[dict(verified=True)])

                with patch.object(sky, "decide", new=AsyncMock(side_effect=lambda *a: labels[:4 if mode == "batch" else 1])) as decide:
                    await sky.drive(task, report, observe, click, lambda: True)
                self.assertEqual(decide.await_count, count)
                self.assertEqual(len(report["steps"]), 4)
                self.assertEqual(observe.await_count, count+4)

    async def test_stale_and_unconfirmed_stop_queue(self):
        for stale in (True, False):
            with self.subTest(stale=stale):
                report = dict(steps=[], calls=[])
                observe = AsyncMock(side_effect=[(["1", "2"], None), ([] if stale else ["1"], None)])
                execute = AsyncMock(return_value=dict(ok=False, input_sent=True, error="unknown"))
                with patch.object(sky, "decide", new=AsyncMock(return_value=["1", "2"])), self.assertRaises(RuntimeError):
                    await sky.drive(sky.Task(goal="task"), report, observe, execute, lambda: True)
                self.assertEqual(execute.await_count, 0 if stale else 1)
                if not stale:
                    self.assertTrue(report["input_sent"])

    async def test_revoked_after_plan(self):
        execute = AsyncMock()
        access = iter([True, False])
        with patch.object(sky, "decide", new=AsyncMock(return_value=["1"])), self.assertRaises(RuntimeError):
            await sky.drive(sky.Task(goal="task"), dict(calls=[], steps=[]),
                            AsyncMock(return_value=(["1"], None)), execute, lambda: next(access))
        execute.assert_not_awaited()

    def test_benchmark_counts_failures(self):
        row = dict(model="gpt-a", scene="buttons", engine="uia", mode="batch", ok=True,
                   steps=[{"verified": True, "ms": 10}], calls=[{}], field=dict(ok=True, misses=0),
                   execution_ms=100, llm_ms=50, total_ms=110, tokens=25)
        summary = summarize([row, dict(row, ok=False, execution_ms=999)])[0]
        self.assertEqual((summary["runs"], summary["verified"], summary["medians"]["execution_ms"]), (2, 1, 100))


class AutoTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        agent.pending.clear()
        self.addCleanup(agent.pending.clear)
        self.window = SimpleNamespace(hwnd=7, pid=42, root=None, info={"app": "sample.exe"})
        self.task = sky.Task(scene="auto", goal="Открой настройки и выбери тему")
        self.report = dict(steps=[], calls=[])
        self.valid = lambda: True
        self.title = self.enterContext(patch.object(agent, "title", return_value="private caption"))
        self.enterContext(patch.object(agent.asyncio, "sleep", new=AsyncMock()))

    @staticmethod
    async def worker(func, *args):
        return func(*args)

    @staticmethod
    def entry(label, role="button", state="", review=False):
        return ui.Item(role, label, tuple(map(ord, label)), (10, 20, 40, 50), label, state, review)

    def test_choice_is_bound_to_inventory_and_pin(self):
        from .sky_windows import Route, choose

        app = ("sample.exe", 7, 42)
        choices = [app, ("sample.exe", 12, 24), ("chrome.exe", 2, 22)]
        work = Route(action="work", app="sample.exe")
        self.assertEqual(choose(work, choices, 7), app)
        for route, pinned in [(work, None), (work, 2), (Route(action="browser"), 7),
                              (Route(action="focus", app="fake.exe"), None), (Route(action="unknown"), None)]:
            with self.subTest(route=route), self.assertRaises(RuntimeError):
                choose(route, choices, pinned)

    def test_contact_and_content_stay_local(self):
        from .sky_telegram import personal_name, latin, normalized

        self.assertEqual(normalized("\u200eAnna M"), "anna m")
        self.assertEqual(personal_name("Группа, Анна, текст"), "")
        self.assertEqual(personal_name("Канал, Анна"), "")
        self.assertEqual(personal_name("Анна, скрытое сообщение"), "анна")
        self.assertEqual(latin("Светлана"), "svetlana")
        row = ui.Item("option", "private", (1,), (1, 2, 3, 4), "Совпадение", "", False)
        self.assertEqual(row.summary(5), [5, "option", "Совпадение", ""])

    async def test_unavailable_desktop_skips_planning(self):
        with (
            patch("desktop.sky_windows.cursor", side_effect=RuntimeError("cursor")),
            patch("desktop.sky_windows.windows") as windows,
            patch.object(sky, "complete", new=AsyncMock()) as plan,
        ):
            for engine in ("direct", "dexter", "uia"):
                task = sky.Task(scene="auto", engine=engine, goal="Открой настройки")
                with self.assertRaisesRegex(RuntimeError, "Нет доступа к рабочему столу"):
                    await sky.route_window(task, self.report, self.worker, None, self.valid)
            windows.assert_not_called()
            plan.assert_not_awaited()

    def test_inventory_removes_captions(self):
        from .sky_windows import inventory

        values = [dict(app="Telegram.exe", title="private title", hwnd=42),
                  dict(app="Telegram.exe", title="notification", hwnd=52),
                  dict(app="unknown.exe", title="private title", hwnd=43)]
        with (patch("desktop.sky_windows.cursor"), patch("desktop.sky_windows.windows", return_value=values),
              patch("desktop.sky_windows.automation") as automation, patch("desktop.sky_windows.pid", return_value=9)):
            automation.ElementFromHandle.side_effect = [SimpleNamespace(CurrentClassName="class MainWindow"),
                                                       SimpleNamespace(CurrentClassName="Notification")]
            self.assertEqual(inventory("Переписка", None), [("telegram.exe", 42, 9), ("unknown.exe", 43, 9)])

    def test_plan_rejects_bad_actions_before_execution(self):
        entries = [self.entry("Имя", "textbox", "occupied"), self.entry("Выбор")]
        click = dict(action="click", id=1)
        for steps in [[dict(action="fill", id=1, text="abc")], [dict(action="click", id=3)],
                      [click, click], [click, dict(action="done")], [dict(action="scroll", pixels=601)],
                      [dict(action="run", text="abc")], [dict(action="fill", id=2, text="abc")],
                      [dict(action="click", id=1, verify=False)]]:
            with self.subTest(steps=steps), self.assertRaises(RuntimeError):
                agent.parse(json.dumps(dict(steps=steps)), entries, 8)

    async def test_auto_and_pinned_replan_on_new_screen(self):
        from . import sky_windows

        for pinned in (False, True):
            task = sky.Task(scene="window" if pinned else "auto", hwnd=7 if pinned else None, goal=self.task.goal)
            report = dict(steps=[], calls=[])
            first = [self.entry("Настройки"), self.entry("Выход")]
            second = [self.entry("Тема")]
            last = [self.entry("Готово")]
            responses = [] if pinned else ['{"action":"work","app":"sample.exe"}']
            responses += ['{"steps":[{"action":"click","id":1},{"action":"click","id":2}]}',
                          '{"steps":[{"action":"click","id":1}]}', '{"steps":[{"action":"done"}]}']
            with (
                patch.object(sky_windows, "inventory", return_value=[("sample.exe", 7, 42)]),
                patch.object(sky_windows, "activate", return_value=self.window),
                patch.object(ui, "observe", side_effect=[first, second, second, last, last]),
                patch.object(ui, "execute", return_value={}) as execute,
                patch.object(sky, "complete", new=AsyncMock(side_effect=responses)) as call,
            ):
                await sky.route_window(task, report, self.worker, None, self.valid)
            self.assertFalse(report["verified"])
            self.assertEqual([x.args[4].label for x in execute.call_args_list], ["Настройки", "Тема"])
            self.assertEqual(call.await_count, 3 if pinned else 4)
            self.assertNotIn("private caption", str([x.args[3] for x in call.call_args_list]))
            if not pinned:
                self.assertEqual(call.call_args_list[0].args[3], dict(goal=task.goal, apps=["sample.exe"]))

    def test_dexter_projection_and_fallback(self):
        from unittest.mock import Mock

        self.window.capture = Mock(return_value=((100, 100, 800, 900), object()))
        vision = Mock()
        vision.dexter.timing = {"prediction_ms": 410}
        action = agent.Action(action="click", id=1, target="the next button")
        entry = self.entry("Далее")
        with patch.object(ui, "cursor"), patch("desktop.vision.verify_scene") as check:
            vision.predict.return_value = (15, 25)
            point, metrics = ui.aim(self.window, self.valid, vision, action,
                                    ui.Item("button", "Далее", (1,), (110, 120, 140, 150), "Далее", "", False))
            self.assertEqual(point, (115, 125))
            self.assertEqual(metrics["source"], "dexter")
            check.assert_called_once()
            vision.predict.return_value = (420, 400)
            point, metrics = ui.aim(self.window, self.valid, vision, action, entry)
            self.assertEqual(point, ui.middle(entry.rect))
            self.assertEqual(metrics["source"], "uia_fallback")

    async def test_prevent_repeated_click_after_round_trip(self):
        a, b = [self.entry("Первый")], [self.entry("Второй")]
        complete = AsyncMock(return_value='{"steps":[{"action":"click","id":1}]}')
        with (patch.object(ui, "observe", side_effect=[a, b, a]),
              patch.object(ui, "execute", return_value={}) as execute, self.assertRaisesRegex(RuntimeError, "Повтор")):
            await agent.work(self.task, self.window, self.report, self.worker, self.valid, complete)
        self.assertEqual(execute.call_count, 2)

    async def test_moved_button_cannot_repeat_after_reaim(self):
        from dataclasses import replace

        item = self.entry("Открыть")
        moved = replace(item, rect=(250, 120, 270, 140))
        complete = AsyncMock(return_value='{"steps":[{"action":"click","id":1}]}')
        with (patch.object(ui, "observe", side_effect=[[item], [moved]]),
              patch.object(ui, "execute", return_value={"reaimed": True}) as execute,
              self.assertRaisesRegex(RuntimeError, "Повтор")):
            await agent.work(self.task, self.window, self.report, self.worker, self.valid, complete)
        execute.assert_called_once()

    def test_stale_control_rejected(self):
        with patch.object(ui, "controls", return_value=[]), self.assertRaisesRegex(RuntimeError, "изменился"):
            ui.execute(self.window, self.valid, ui.Accessible(), agent.Action(action="click", id=1), self.entry("A"))

    async def test_single_use_review_bound_to_caption(self):
        entry = self.entry("Сохранить", review=True)
        complete = AsyncMock(return_value='{"steps":[{"action":"click","id":1}]}')
        with patch.object(ui, "observe", return_value=[entry]), patch.object(ui, "execute") as execute:
            args = (self.task, self.window, self.report, self.worker, self.valid, complete)
            await agent.work(*args)
            token = self.report["review"]["token"]
            review = agent.take(token)
            self.assertEqual(review.window, ("sample.exe", 7, 42))
            with self.assertRaises(RuntimeError):
                agent.take(token)
            self.title.return_value = "changed"
            with self.assertRaisesRegex(RuntimeError, "Заголовок"):
                await agent.work(*args, resume=review)
            execute.assert_not_called()

    async def test_reply_continues_same_task_and_window_without_routing(self):
        from . import sky_windows

        complete = AsyncMock(side_effect=['{"steps":[{"action":"ask","text":"Какую тему?"}]}',
                                          '{"steps":[{"action":"click","id":1,"finish_if":"gone"}]}'])
        start, end = [self.entry("Тёмная")], [self.entry("Готово")]
        with (patch.object(ui, "observe", side_effect=[start, start, end, end]),
              patch.object(ui, "execute", return_value={}) as execute,
              patch.object(sky_windows, "inventory") as inventory,
              patch.object(sky_windows, "activate", return_value=self.window),
              patch.object(sky, "complete", complete)):
            with self.assertRaisesRegex(RuntimeError, "Какую тему"):
                await agent.work(self.task, self.window, self.report, self.worker, self.valid, complete)
            token = self.report["reply_to"]
            resume = agent.take(token, "тёмную")
            await sky.route_window(self.task, dict(calls=[], steps=[]), self.worker, None, self.valid, resume)
            inventory.assert_not_called()
            self.assertEqual(complete.call_args.args[3]["goal"], self.task.goal)
            self.assertEqual(complete.call_args.args[3]["answers"][0]["answer"], "тёмную")
            execute.assert_called_once()
            with self.assertRaises(RuntimeError):
                agent.take(token, "светлую")

    async def test_verified_fill_and_click_reuse_plan(self):
        from dataclasses import replace

        field = self.entry("Название", "textbox", "empty")
        button = self.entry("Далее")
        complete = AsyncMock(return_value='{"steps":[{"action":"fill","id":1,"text":"A"},'
                                          '{"action":"click","id":2,"finish_if":"gone"}]}')
        observations = [[field, button], [replace(field, state="occupied"), button], [self.entry("Назад")], [self.entry("Назад")]]
        with patch.object(ui, "observe", side_effect=observations), patch.object(ui, "execute", return_value={}) as execute:
            await agent.work(self.task, self.window, self.report, self.worker, self.valid, complete)
        self.assertEqual(execute.call_count, 2)
        complete.assert_awaited_once()
        self.assertTrue(all(step["verified"] for step in self.report["steps"]))

    async def test_unverified_click_and_done_cannot_confirm_unchanged_form(self):
        plan = AsyncMock(side_effect=['{"steps":[{"action":"click","id":1}]}', '{"steps":[{"action":"done"}]}'])
        with patch.object(ui, "observe", return_value=[self.entry("Первый")]), patch.object(
                ui, "execute", return_value={}) as execute:
            await agent.work(self.task, self.window, self.report, self.worker, self.valid, plan)
        self.assertFalse(self.report["verified"])
        self.assertEqual(self.report["effect"], "unknown")
        execute.assert_called_once()

    async def test_no_success_without_action(self):
        with patch.object(ui, "observe", return_value=[]), self.assertRaisesRegex(RuntimeError, "Нет подтверждённых"):
            await agent.work(self.task, self.window, self.report, self.worker, self.valid,
                             AsyncMock(return_value='{"steps":[{"action":"done"}]}'))

    def test_chat_title_alone_cannot_disambiguate_two_results(self):
        from dataclasses import replace
        from . import sky_telegram as tg

        source = tg.Telegram()
        first = self.entry("Макет Альфа", "option")
        second = replace(first, runtime=(2,))
        with patch.object(tg, "chat_title", return_value="Макет Альфа"), self.assertRaises(RuntimeError):
            source.verify_choice(self.window, second, [second])
        with patch.object(tg, "chat_title", return_value="Другой"):
            with self.assertRaises(RuntimeError):
                source.verify_choice(self.window, second, [first, second])
            source.verify_choice(self.window, second, [second])

    def test_no_unrelated_composer_or_existing_draft(self):
        from . import sky_telegram as tg

        source = tg.Telegram()
        field = SimpleNamespace(CurrentName="Сообщение", CurrentIsPassword=False, CurrentProcessId=42)
        with (patch.object(tg, "search_field", return_value=(None, object(), SimpleNamespace(CurrentValue=""))),
              patch.object(tg, "item", side_effect=lambda *a, **k: a[2]),
              patch.object(tg, "visible_class", return_value=[field]),
              patch.object(tg, "value_of", return_value=SimpleNamespace(CurrentValue="private draft")),
              patch.object(tg, "chat_title", return_value="Анна")):
            for contact in ("", "иван", "анна"):
                source.contact = contact
                self.assertEqual([label for _, label in source.items(self.window)], ["Поиск"])

    async def test_direct_does_not_read_controls_or_replan_after_each_click(self):
        from . import sky_pointer, sky_windows

        for pinned in (False, True):
            task = sky.Task(scene="window" if pinned else "auto", hwnd=7 if pinned else None,
                            engine="direct", goal="Нажми синюю звезду, затем зелёный круг")
            report = dict(steps=[], calls=[])
            targets = ["blue star", "green circle"]
            response = json.dumps(dict(action="point", app="sample.exe", targets=targets))
            with (
                patch.object(sky_windows, "inventory", return_value=[("sample.exe", 7, 42)]),
                patch.object(sky_windows, "activate", return_value=self.window),
                patch.object(sky, "complete", new=AsyncMock(return_value=response)) as plan,
                patch.object(ui, "observe", side_effect=AssertionError("UIA list")),
                patch.object(sky_pointer, "point", return_value=dict(verified=False)) as point,
            ):
                await sky.route_window(task, report, self.worker, None, self.valid)
            plan.assert_awaited_once()
            expected = dict(goal=task.goal, apps=["sample.exe"])
            if pinned:
                expected.update(selected_app="sample.exe", selection="Пользователь уже выбрал окно для этой команды.")
            self.assertEqual(plan.call_args.args[3], expected)
            self.assertEqual([call.args[2] for call in point.call_args_list], targets)
            self.assertFalse(report["verified"])
            self.assertTrue(self.window.mask_vision)

    async def test_one_plan_two_matches_and_no_input_before_preview(self):
        from dataclasses import replace
        from . import sky_windows, sky_telegram

        self.window.info["app"] = "telegram.exe"
        task = sky.Task(scene="auto", engine="direct", goal="Напиши Саше привет")
        self.title.return_value = "Александр Петров @ account (3)"
        source = sky_telegram.Telegram()
        field = replace(self.entry("Поиск", "textbox", "search"), fingerprint=ui.fingerprint("Саша"))
        row = self.entry("Александр Иванов", "option")
        editor = self.entry("Сообщение", "textbox", "draft", True)
        plan = dict(action="point", app="telegram.exe", targets=[
            dict(action="select", target="search", text="Саша", variants=["Александр"]),
            dict(action="fill", target="message", text="привет"),
            dict(action="submit", target="send")])
        def observe(window, valid, adapter):
            return [field, row] + ([editor] if adapter.use_current else [])

        with (
            patch.object(sky_windows, "inventory", return_value=[("telegram.exe", 7, 42)]),
            patch.object(sky_windows, "activate", return_value=self.window),
            patch.object(sky_telegram, "chat_title", return_value="Александр Петров"),
            patch("desktop.sky_direct.title", self.title),
            patch.object(ui, "adapter", return_value=source),
            patch.object(ui, "observe", side_effect=observe),
            patch.object(ui, "execute") as execute,
            patch("desktop.sky_direct.elapsed", return_value=350),
            patch.object(sky, "complete", new=AsyncMock(return_value=json.dumps(plan))) as call,
        ):
            with self.assertRaisesRegex(RuntimeError, "Выберите"):
                await sky.route_window(task, self.report, self.worker, None, self.valid)
            self.assertEqual(len(self.report["choices"]), 2)
            self.assertTrue(self.report["choices"][1]["current"])
            self.title.return_value = "Александр Петров @ account (4)"
            follow = agent.take(self.report["reply_to"], "#2")
            second = dict(steps=[], calls=[])
            await sky.route_window(task, second, self.worker, None, self.valid, follow)
            self.assertEqual(second["review"]["text"], "привет")
            self.assertEqual(second["review"]["target"], "Александр Петров")
            self.assertTrue(second["review"]["replace"])
            call.assert_awaited_once()
            self.assertNotIn("Петров", str(call.call_args.args[3]))
            execute.assert_not_called()
            self.title.return_value = "Александр Иванов @ account (4)"
            with self.assertRaisesRegex(RuntimeError, "Окно изменилось"):
                await sky.route_window(task, second, self.worker, None, self.valid,
                                       agent.take(second["review"]["token"]))
            execute.assert_not_called()

    async def test_wait_is_local_when_screen_is_unchanged(self):
        same = [self.entry("Поле")]
        complete = AsyncMock(return_value='{"steps":[{"action":"wait"}]}')
        with patch.object(ui, "observe", return_value=same), self.assertRaisesRegex(RuntimeError, "не изменился"):
            await agent.work(self.task, self.window, self.report, self.worker, self.valid, complete)
        self.assertTrue(self.report["clarify"])
        complete.assert_awaited_once()

    def test_variant_matching_does_not_confuse_contact_names(self):
        from .sky_telegram import matches_name

        self.assertTrue(matches_name("Alexey Miller", "Алекс"))
        self.assertFalse(matches_name("Alexey Miller", "Алекс Петров"))
        self.assertFalse(matches_name("Алексей Петров", ""))

    def test_direct_plan_requires_descriptions(self):
        from .sky_pointer import decode

        for obj in [dict(action="point"), dict(action="point", targets=[" "]),
                    dict(action="work", targets=["next"]), dict(action="point", targets=[dict(x=1,y=2)]),
                    dict(action="point", targets=["item"], id=1)]:
            with self.subTest(obj=obj), self.assertRaises(RuntimeError):
                decode(json.dumps(obj))

    def test_direct_hit_is_relative_and_rechecked_without_controls(self):
        from unittest.mock import Mock
        from PIL import Image
        from . import sky_pointer as pointer

        window = Mock(hwnd=7)
        frame = Image.new("RGB",(200,140))
        box = (-600, 20, -400, 160)
        window.capture.return_value = (box, frame)
        window.client_box.return_value = box
        window.protected_regions.return_value = []
        vision = Mock()
        vision.predict.return_value = (12, 21)
        vision.dexter.timing = {"prediction_ms": 5}
        with (patch.object(pointer, "cursor", return_value=(8, 8)) as mouse,
              patch.object(pointer.user, "GetAncestor", return_value=7),
              patch.object(pointer, "target_at_point", return_value=None),
              patch.object(pointer, "title", return_value="Demo"),
              patch("desktop.vision.cursor", return_value=(8, 8)),
              patch.object(pointer, "NativeInput") as native):
            pointer.point(window, vision, "green star", self.valid)
            control, x, y = native.return_value.__enter__.return_value.click.call_args.args
            self.assertEqual((x, y), (-588, 41))
            control.verify(x, y)
            window.elements.assert_not_called()
            window.protected_regions.return_value = [(-590, 40, -580, 45)]
            with self.assertRaises(RuntimeError):
                control.verify(x, y)
            window.protected_regions.return_value = []
            mouse.return_value = (7, 9)
            with self.assertRaises(RuntimeError):
                control.verify(x, y)

    async def test_cancelled_worker_stays_cancelled_across_runs(self):
        from . import win_ui

        validations = []

        async def run_session(task, report, worker, chromium, origin, valid, resume):
            if validations:
                self.assertFalse(validations[0]())
            validations.append(valid)
            if len(validations) == 1:
                win_ui.stopped.set()

        with patch.object(sky, "session", run_session), patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.return_value = 0
            for expected in [False, True]:
                result = await sky.run(self.task, self.worker, None, "", AsyncMock(return_value=False))
                self.assertEqual(result["ok"], expected)

    def test_canvas_browser_is_opt_in_for_bench_only(self):
        self.assertEqual(sky.Task(goal="task", scene="canvas").engine, "direct")
        for scene in ("auto", "buttons", "stream", "browser"):
            with self.assertRaises(ValidationError):
                sky.Task(goal="task", scene=scene, surface="browser")

    def test_changed_window_cannot_receive_input(self):
        from . import sky_windows

        with (
            patch.object(sky_windows, "guard"), patch.object(sky_windows, "cursor"),
            patch.object(sky_windows, "Window") as window, self.assertRaisesRegex(RuntimeError, "изменилось"),
        ):
            window.return_value.pid = 93
            sky_windows.activate(("telegram.exe", 77, 12), lambda: True)
        window.return_value.root.SetFocus.assert_not_called()

    def test_cancel_during_window_verification_never_requests_focus(self):
        from . import sky_windows

        with (
            patch.object(sky_windows, "guard"), patch.object(sky_windows, "cursor"),
            patch.object(sky_windows, "Window") as window, patch.object(sky_windows, "user") as user,
            patch.object(sky_windows, "foreground", return_value=88),
        ):
            window.return_value.pid = 12
            window.return_value.info = {"app": "sample.exe"}
            valid = iter([True, False])
            with self.assertRaisesRegex(RuntimeError, "остановлена"):
                sky_windows.activate(("sample.exe", 77, 12), lambda: next(valid))
            user.SetForegroundWindow.assert_not_called()
            window.return_value.root.SetFocus.assert_not_called()

    def test_single_activation_does_not_request_a_second_focus_change(self):
        from . import sky_windows

        with (
            patch.object(sky_windows, "guard"), patch.object(sky_windows, "cursor"),
            patch.object(sky_windows, "Window") as window, patch.object(sky_windows, "user") as user,
            patch.object(sky_windows, "foreground", return_value=88),
            patch.object(sky_windows, "wait_for", side_effect=RuntimeError("Нет фокуса")),
        ):
            window.return_value.pid = 12
            window.return_value.info = {"app": "sample.exe"}
            with self.assertRaisesRegex(RuntimeError, "Нет фокуса"):
                sky_windows.activate(("sample.exe", 77, 12), lambda: True, allow_focus_fallback=False)
            user.SetForegroundWindow.assert_called_once_with(77)
            window.return_value.root.SetFocus.assert_not_called()
