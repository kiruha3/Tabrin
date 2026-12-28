import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from . import sky_direct, sky_metrics, sky_queue, skydrive, win_ui
from .sky_pointer import PointerPlan


def click(label):
    return PointerPlan(action="point", app="test.exe", targets=[label])


class StreamTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.task = skydrive.Task(goal="private request", scene="auto", engine="direct", planning="stream")
        self.report = dict(calls=[], steps=[])
        self.batch = AsyncMock(return_value=click("batch"))

    def open(self, generator):
        self.enterContext(patch.object(sky_queue.sky_stream, "stream_plan", generator))
        return sky_queue.planning(self.task, ["test.exe"], self.report, lambda: True, self.batch)

    def test_selected_window_is_explicit_without_handle_or_title(self):
        pinned = skydrive.Task(goal="Нажми 1", scene="window", hwnd=37167, engine="direct", previous_app="old.exe")
        context = sky_queue.pointer_context(pinned, ["test.exe"])
        self.assertEqual(context["selected_app"], "test.exe")
        self.assertEqual(context["goal"], pinned.goal)
        self.assertNotIn("previous_app", context)
        self.assertNotIn("37167", json.dumps(context))
        self.assertNotIn("selected_app", sky_queue.pointer_context(self.task, ["test.exe"]))
        with self.assertRaises(RuntimeError):
            sky_queue.pointer_context(pinned, ["first.exe", "second.exe"])

    def test_selected_bench_has_no_supplied_targets(self):
        for scene in ("buttons", "canvas", "moving"):
            task = skydrive.Task(goal="Нажми по порядку", scene=scene, engine="direct")
            context = sky_queue.pointer_context(task, ["test.exe"])
            self.assertEqual(context["selected_app"], "test.exe")
            self.assertEqual(set(context), {"goal", "apps", "selected_app", "selection"})
            self.assertEqual(context["goal"], task.goal)

    async def test_click_before_last_token_and_ordered_input(self):
        action = asyncio.Event()
        order = []

        async def generate(*args):
            yield click("first")
            await asyncio.wait_for(action.wait(), 1)
            for i in range(2, 5):
                yield click(str(i))

        async with self.open(generate) as (first, targets, active):
            async for step in targets:
                self.assertTrue(active())
                order.append(step)
                action.set()
        self.assertEqual(order, ["first", "2", "3", "4"])
        self.assertFalse(active())
        self.batch.assert_not_awaited()

    async def test_no_batch_even_if_first_click_lost_focus(self):
        async def generate(*args):
            yield click("first")
            await asyncio.Event().wait()

        with self.assertRaisesRegex(RuntimeError, "focus"):
            async with self.open(generate) as (_, targets, active):
                await anext(targets)
                raise RuntimeError("focus")
        self.assertFalse(active())
        self.batch.assert_not_awaited()

    async def test_stream_error_invalidates_running_worker(self):
        ready, failed = asyncio.Event(), asyncio.Event()

        async def generate(*args):
            yield click("first")
            await ready.wait()
            yield click("second")
            failed.set()
            raise RuntimeError("broken")

        with self.assertRaisesRegex(RuntimeError, "broken"):
            async with self.open(generate) as (_, targets, active):
                self.assertEqual(await anext(targets), "first")
                ready.set()
                await failed.wait()
                self.assertFalse(active())
                await anext(targets)
        self.batch.assert_not_awaited()

    async def test_batch_only_before_first_step(self):
        async def unsupported(*args):
            raise RuntimeError("no SSE")
            yield

        async with self.open(unsupported) as (first, targets, active):
            self.assertEqual(first.targets, ["batch"])
            self.assertIsNone(targets)
        self.assertTrue(self.report["stream_fallback"])
        self.batch.assert_awaited_once()

    async def test_timeout_and_rate_limit_do_not_restart_the_same_request(self):
        async def failed(client, task, context, calls, mark):
            calls.append(dict(stream_error=reason))
            raise RuntimeError("failed")
            yield

        for reason in ("timeout", "http_429", "http_401", "http_403"):
            with self.subTest(reason=reason), self.assertRaisesRegex(RuntimeError, "failed"):
                async with self.open(failed):
                    self.fail("unexpected plan")
            self.assertFalse(self.report["stream_fallback"])
        self.batch.assert_not_awaited()

    async def test_cancel_stalled_producer(self):
        opened, closed = asyncio.Event(), asyncio.Event()

        async def generate(*args):
            try:
                opened.set()
                await asyncio.Event().wait()
                yield click("late")
            finally:
                closed.set()

        async def consume():
            async with self.open(generate):
                self.fail("unexpected plan")

        job = asyncio.create_task(consume())
        await opened.wait()
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(job, 1)
        self.assertTrue(closed.is_set())
        self.batch.assert_not_awaited()

    async def test_private_chat_does_not_click_raw_target(self):
        window = SimpleNamespace(hwnd=7, info={"app": "telegram.exe"})
        worker = AsyncMock()
        worker.return_value = []
        with patch.object(sky_direct, "title", return_value="chat"), self.assertRaisesRegex(RuntimeError, "проверьте черновик"):
            await sky_direct.run(self.task, window, self.report, worker, None, lambda: True,
                                 ["the send button"], None)
        self.assertEqual(worker.await_count, 1)
        self.assertIs(worker.await_args.args[0], sky_direct.ui.observe)

    async def test_failure_after_physical_input_is_reported(self):
        async def input_then_error(*args):
            sky_metrics.mark("input")
            raise RuntimeError("focus lost")

        with patch.object(skydrive, "session", input_then_error), patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.return_value = 0
            data = await skydrive.run(self.task, None, None, "", AsyncMock(return_value=False))
        self.assertFalse(data["ok"])
        self.assertTrue(data["input_sent"])
        self.assertFalse(data["verified"])
        self.assertNotIn(self.task.goal, json.dumps(data))

    async def test_stream_discarded_after_document_replacement(self):
        window = Mock(hwnd=7, identity=(42,), info={"app": "sample.exe"})
        document = Mock()
        document.GetRuntimeId.side_effect = [(1,), (2,)]
        window.elements.return_value = [(document, {})]

        async def worker(func, *args):
            return func(*args)

        async def targets():
            yield "first"
            yield "second"

        with patch.object(sky_direct, "title", return_value="Same title"), patch.object(
            sky_direct, "perform_target", return_value=dict(verified=False)
        ) as send, self.assertRaisesRegex(RuntimeError, "документ изменился"):
            await sky_direct.stream(self.task, window, self.report, worker, None, lambda: True, targets())
        send.assert_called_once()
        self.assertEqual(len(self.report["steps"]), 1)

    async def test_send_waits_for_stream_and_confirmation(self):
        window = SimpleNamespace(hwnd=7, info={"app": "sample.exe"})
        worker = AsyncMock()
        async def broken():
            yield "the send button"
            raise RuntimeError("stream ended early")

        with self.assertRaisesRegex(RuntimeError, "stream ended early"):
            await sky_direct.stream(self.task, window, self.report, worker, None, lambda: True, broken())
        worker.assert_not_awaited()

    def test_interruption_between_clicks(self):
        token = sky_metrics.current.set(sky_metrics.Timeline())
        try:
            sky_metrics.check_cursor((2, 1))
            sky_metrics.moved_to(21, 22)
            sky_metrics.check_cursor((21, 22))
            with self.assertRaisesRegex(RuntimeError, "между действиями"):
                sky_metrics.check_cursor((23, 24))
        finally:
            sky_metrics.current.reset(token)

    def test_partial_keyboard_releases_modifiers(self):
        with patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.return_value = 0
            user.SendInput.side_effect = [1, 1]
            with self.assertRaises(win_ui.InputSent):
                win_ui.NativeInput()._send([win_ui.key_event(17), win_ui.key_event(17, up=True)])
            release = user.SendInput.call_args.args[1]._obj.keyboard
            self.assertEqual((release.key, release.flags), (17, 2))

    def test_partial_click_releases_button(self):
        with patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.return_value = 0
            user.SendInput.side_effect = [2, 1]
            with self.assertRaises(win_ui.InputSent):
                win_ui.NativeInput()._send([win_ui.Input(mouse=win_ui.Mouse(flags=f)) for f in (1, 2, 4)])
        self.assertEqual(user.SendInput.call_count, 2)


class TimingTests(unittest.TestCase):
    def test_overlapping_operations_and_user_pause(self):
        clock = Mock(return_value=1)
        first = sky_metrics.Timeline(clock=clock)
        clock.return_value = 1.1
        first.mark("first_step")
        clock.return_value = 1.2
        first.mark("input")
        clock.return_value = 1.4
        first.mark("response")
        report = dict(calls=[{}], tokens=369)
        first.finish(report)
        self.assertEqual((report["first_action_ms"], report["task_ms"]), (200, 400))
        clock.return_value = 3.4
        second = sky_metrics.Timeline(previous=first, clock=clock)
        clock.return_value = 3.5
        resumed = dict(calls=[])
        second.finish(resumed)
        self.assertEqual(report["task_id"], resumed["task_id"])
        self.assertEqual((resumed["attempt"], resumed["task_ms"], resumed["user_wait_ms"]), (2, 500, 2000))
        self.assertEqual((resumed["task_calls"], resumed["task_tokens"]), (1, 369))
        self.assertNotEqual(second.task_id, sky_metrics.Timeline().task_id)
