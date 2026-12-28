import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

from fastapi import HTTPException
from PIL import Image

from . import sky_progress as live, sky_metrics, sky_telegram as tg, sky_direct, sky_pointer, sky_controls
from .win_ui import InputSent


class ProgressTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(live.sessions, clear=True))
        self.enterContext(patch.object(live, "used_keys", set()))
        self.request = SimpleNamespace(headers={"x-tabrin-run": "a"*32, "x-tabrin-preview": "1"})
        self.progress = live.begin(self.request, None)
        self.addCleanup(live.active.reset, live.active.set(self.progress))
        self.timeline = sky_metrics.Timeline()

    async def test_press_uses_decision_number_without_replacing_live_frame(self):
        self.addCleanup(sky_metrics.current.reset, sky_metrics.current.set(self.timeline))
        for step in (1, 2):
            self.timeline.mark("step")
            self.timeline.mark("prediction")
            self.timeline.mark("frame", b"earlier", source_number=1)
            self.timeline.mark("frame", b"latest", source_number=3)
            self.timeline.mark("input")
            sky_metrics.mark_press_frame({"press_frame_number": 1})
            sky_metrics.mark_press_frame({"press_frame_number": 3})
            self.timeline.mark("prediction_end")
            state = await self.progress.read(0)
            presses = [e for e in state["events"] if e["event"] == "press_frame"]
            self.assertEqual(len(presses), step)
            event = presses[-1]
            self.assertEqual((event["step_id"], event["source_number"]), (step, 1))
            self.assertEqual((event["decision_frame_id"], event["frame_id"]), (step*2-1, step*2))
            self.assertEqual(state["frame"]["jpeg"], live.jpeg(b"latest"))
            self.assertEqual(state["frame"]["source_number"], 3)
            self.assertEqual(state["frame"]["number"], step*2)
            clean = sky_metrics.diagnostics(dict(events=[event]))["events"]
            self.assertEqual(clean[0]["decision_frame_id"], step*2-1)
        self.progress.finish("finished")
        self.assertIsNone((await self.progress.read(0))["frame"])

    async def test_decision_is_never_guessed_from_other_frames(self):
        for frames, number, inputs in [
                ([1], True, True), ([1], 0, True), ([1], None, True), ([1], 1, False),
                ([1, 1], 1, True), ([2], 1, True), (range(1, 520), 2, True)]:
            self.timeline.mark("step")
            self.timeline.mark("prediction")
            self.timeline.mark("frame", source_number=1)
            self.timeline.mark("input")
            self.timeline.mark("prediction_end")
            self.timeline.mark("prediction")
            for source in frames:
                self.timeline.mark("frame", source_number=source)
            if inputs:
                self.timeline.mark("input")
            self.timeline.mark("press_frame", source_number=number)
            self.timeline.mark("prediction_end")
            self.timeline.mark("press_frame", source_number=1)
        self.assertNotIn("press_frame", [e["event"] for e in self.timeline.events])

    async def test_reconnect_and_client_binding(self):
        self.timeline.mark("input")
        first = await self.progress.read(0)
        self.assertEqual(first, await self.progress.read(0))
        self.assertFalse((await self.progress.read(2))["events"])
        with self.assertRaises(HTTPException):
            live.begin(self.request, None)
        self.progress.finish("waiting")
        resume = SimpleNamespace(timeline=self.timeline)
        with self.assertRaises(HTTPException):
            live.begin(SimpleNamespace(headers={"x-tabrin-run": "b"*32}), resume)
        self.assertIs(live.begin(self.request, resume), self.progress)
        self.progress.finish("cancelled")
        with self.assertRaises(HTTPException):
            live.begin(self.request, resume)

    async def test_discard_returns_final_wait_once_without_reopening_task(self):
        from . import server
        token = "z" * 43
        self.progress.finish("waiting")
        timeline = SimpleNamespace(progress=self.progress, end=3.0, duration=2.0, wait=.5,
                                   clock=lambda: 4.25, task_id="abc", attempt=2, task_calls=3, task_tokens=51)
        entry = SimpleNamespace(timeline=timeline)
        with patch.dict(server.pending, {token: entry}, clear=True), patch.object(server, "protect"):
            result = await server.sky_discard(self.request, server.Discard(token=token))
            self.assertEqual(result, dict(ok=True, cancelled=True, task_id="abc", attempt=2,
                                          task_calls=3, task_tokens=51, task_ms=2000, user_wait_ms=1750))
            self.assertEqual(self.progress.state, "cancelled")
            self.assertNotIn(token, server.pending)
            self.assertEqual(await server.sky_discard(self.request, server.Discard(token=token)), {"ok": True})

    def test_evicted_run_stays_single_use(self):
        for i in range(65):
            live.begin(SimpleNamespace(headers={"x-tabrin-run": f"{i:032x}"}), None).finish("finished")
        self.assertEqual(len(live.sessions), 64)
        with self.assertRaises(HTTPException):
            live.begin(self.request, None)

    async def test_frame_id_and_revocation(self):
        for i in range(300):
            self.timeline.mark("frame", Image.new("RGB",(4,3)))
        reply = await self.progress.read(0)
        self.assertEqual(len(reply["events"]), 256)
        self.assertEqual(reply["frame"]["number"], reply["events"][-1]["frame_id"])
        self.assertTrue(reply["frame"]["jpeg"].startswith("/9j/"))
        self.progress.finish("waiting")
        self.assertIsNone((await self.progress.read(0))["frame"])
        self.progress.start(False)
        self.timeline.mark("frame", Image.new("RGB",(4,3)))
        self.assertIsNone(self.progress.latest)

    async def test_no_late_frame_after_stop(self):
        self.timeline.mark("frame",Image.new("RGB",(4,3)))
        async def late(*args):
            self.progress.finish("cancelled")
            return "old"
        with patch.object(asyncio, "to_thread", late):
            self.assertIsNone((await self.progress.read(0))["frame"])
        self.assertIsNone(self.progress.cached)

    def test_export_whitelists_technical_fields_and_keeps_unknown_usage(self):
        raw = dict(ok=True, goal="canary", app="canary", calls=[dict(payload="canary")],
                   steps=[dict(label="canary", caption="canary", verified=True, ms="canary")],
                   events=[dict(event="input", frame_id=2, debug="canary"), dict(event="canary")],
                   field=dict(total_ms=170, jpeg="canary"))
        report = sky_metrics.diagnostics(raw)
        self.assertNotIn("canary", str(report))
        self.assertEqual(report["status"], "verified")
        self.assertEqual(report["browser"]["total_ms"], 170)
        self.assertEqual(report["events"][0]["frame_id"], 2)
        self.assertIsNone(report["calls"][0]["tokens"])

    def test_no_command_data_and_totals_on_cancel(self):
        self.timeline.finish(dict(calls=[dict(private="canary")],tokens=77))
        result = live.cancellation(SimpleNamespace(timeline=self.timeline))
        self.assertEqual(result["task_tokens"], 77)
        self.assertEqual(result["task_calls"], 1)
        self.assertNotIn("canary", str(result)+str(self.progress.events))


class ConfirmationEvidenceTests(unittest.IsolatedAsyncioTestCase):
    def test_sent_text_must_be_exact_and_outgoing(self):
        for label in ("A\nhello!\nSent at 11:00", "A\nhello\nReceived at 11:00", "A\nhello\nFailed",
                      "A\nhello\nSending", "A\nhello\nquoted\nSent at 11:00"):
            self.assertFalse(tg.message_matches(label,"hello",False))
        self.assertTrue(tg.message_matches("A\nhello\nSent at 11:00","hello",False))
        self.assertFalse(tg.message_matches("A\nhello\nПолучено в 11:00","hello","B"))
        self.assertTrue(tg.message_matches("A\nhello\nПолучено в 11:00","hello","a"))
        self.assertIsNone(tg.saved_account("Избранное", "избранное"))
        self.assertEqual(tg.saved_account("Избранное @ A (12)", "избранное"), "a")
        self.assertIsNone(tg.saved_account("Канал @ A (12)", "канал"))

    def test_new_entry_before_invoke_cancels_submit(self):
        source = tg.Telegram()
        source.contact = "избранное"
        window = SimpleNamespace(hwnd=55)
        with patch.object(tg, "title", return_value="Избранное @ Автор"), patch.object(
                tg, "history_tail", side_effect=[((1,), (2,), None), ((1,), (3,), None)]):
            source.before_submit(window)
            with self.assertRaisesRegex(RuntimeError, "История изменилась"):
                source.check_before_submit(window)

    def test_changed_draft_during_history_read_prevents_invoke_and_click(self):
        for invoke in (True, False):
            with self.subTest(invoke=invoke):
                source = sky_controls.Accessible()
                source.private = True
                selected = sky_controls.Item("button", "Send", (10,), (3, 5, 42, 35), "Send", "", True)
                element = Mock(CurrentIsOffscreen=False, CurrentIsEnabled=True, CurrentIsPassword=False)
                element.GetRuntimeId.return_value = (10,)
                element.GetCurrentPropertyValue.return_value = invoke
                pairs = [(element, selected)]
                source.check_before_submit = lambda window: pairs.clear()
                with patch.object(sky_controls, "controls", return_value=pairs), patch.object(
                        sky_controls, "NativeInput") as native, patch.object(
                        sky_controls.Control, "from_element", return_value=selected):
                    with self.assertRaisesRegex(RuntimeError, "Черновик"):
                        sky_controls.execute(Mock(), lambda: True, source, SimpleNamespace(action="click"), selected)
                    native.return_value.__enter__.return_value.click.assert_not_called()
                    element.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke.assert_not_called()

    def test_history_requires_appended_record(self):
        node = SimpleNamespace(CurrentName="A\nhello\nSent at 11:00")
        with patch.object(tg,"history_tail") as tail, patch.object(tg,"automation") as automation:
            previous = automation.RawViewWalker.GetPreviousSiblingElement.return_value
            previous.GetRuntimeId.return_value = (2,)
            def sample(panel, row):
                tail.return_value = (panel,), (row,), node
                return tg.new_message(None, ((1,), (2,)), "hello", False)
            self.assertIsNone(sample(1,2))
            self.assertIsNone(sample(2,3))
            self.assertEqual(sample(1,3), (3,))
            previous.GetRuntimeId.return_value = (4,)
            self.assertIsNone(sample(1,3))

    async def test_delayed_chain_one_click_each(self):
        async def worker(f,*args):
            return f(*args)
        window = SimpleNamespace(identity=(1,), info={"app":"test.exe"})
        report = {"steps":[]}
        plan = [sky_pointer.CheckedClick(action="click", target=label, appears=expected)
                for label,expected in [("First","Next"),("Next","Done")]]
        with patch.object(sky_direct,"document_context",return_value=((1,),"title",())), patch.object(
                sky_direct,"expected_element",side_effect=[(),(),((1,),),(),((2,),),((2,),),(),((3,),),((3,),)]), patch.object(
                sky_direct,"perform_target",side_effect=lambda *a:dict(action="click",verified=False)) as click:
            await sky_direct.run(SimpleNamespace(goal="First Next Done"),window,report,worker,None,lambda:True,plan,None)
        self.assertEqual(click.call_count,2)
        self.assertTrue(report["verified"])
        self.assertEqual(report["effect"],"appeared")

    async def test_timeout_does_not_repeat_or_advance(self):
        async def worker(f,*args):
            return f(*args)
        window = SimpleNamespace(identity=(1,), info={"app":"test.exe"})
        step = sky_pointer.CheckedClick(action="click",target="First",appears="Done")
        with patch.object(sky_direct,"document_context",return_value=((1,),"title",())), patch.object(
                sky_direct,"expected_element",return_value=()), patch.object(sky_direct,"wait_for_results",
                side_effect=sky_direct.ResultsTimeout()), patch.object(sky_direct,"perform_target",return_value={}) as click:
            with self.assertRaises(InputSent):
                await sky_direct.run(SimpleNamespace(goal="First Done"),window,{"steps":[]},worker,None,
                                     lambda:True,[step,"later"],None)
        click.assert_called_once()
