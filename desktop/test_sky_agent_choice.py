import json
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from . import sky_agent as agent, sky_controls as ui, skydrive


class FillContinuationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.window = SimpleNamespace(hwnd=55, pid=9, info={"app": "sample.exe"})
        self.document = Mock()
        self.document.GetRuntimeId.return_value = (1, 55)
        self.window.elements = Mock(return_value=[(self.document, {})])
        self.task = skydrive.Task(scene="window", hwnd=55, engine="uia", goal="Впиши «Омск» в поле города")
        self.entries = [ui.Item("textbox", label, (index,), (12, 12, 22, 22), label, "empty", False)
                        for index, label in enumerate(["Город регистрации", "Город проживания"], 1)]
        self.title = self.enterContext(patch.object(agent, "title", return_value="Заявка"))
        self.observe = self.enterContext(patch.object(ui, "observe", return_value=self.entries))
        self.original_execute = ui.execute
        self.execute = self.enterContext(patch.object(ui, "execute", return_value={"source": "uia"}))
        self.plan = AsyncMock(return_value=self.response())
        self.before = dict(calls=[], steps=[])
        self.after = dict(calls=[], steps=[])
        self.addCleanup(agent.pending.clear)

    def response(self, **params):
        return json.dumps({"steps": [dict({"action": "choose_fill", "ids": [1, 2], "text": "Омск"}, **params)]})

    async def work(self, report, resume=None, valid=lambda: True):
        async def worker(func, *args):
            return func(*args)
        await agent.work(self.task, self.window, report, worker, valid, self.plan, resume)

    async def question(self):
        with self.assertRaisesRegex(RuntimeError, "Какое поле"):
            await self.work(self.before)
        self.assertEqual(self.before["choices"], [dict(name=e.public, current=False) for e in self.entries])
        self.execute.assert_not_called()
        return self.before["reply_to"]

    async def test_fill_by_name_once_after_relocation(self):
        token = await self.question()
        moved = replace(self.entries[1], rect=(21, 33, 54, 60))
        self.observe.return_value = [moved, self.entries[0]]
        await self.work(self.after, agent.take(token, "Город проживания"))
        self.plan.assert_awaited_once()
        self.execute.assert_called_once()
        self.assertEqual(self.execute.call_args.args[3].text, "Омск")
        self.assertEqual(self.execute.call_args.args[4], moved)
        self.assertTrue(self.after["verified"])
        with self.assertRaises(RuntimeError):
            agent.take(token, "#1")

    async def test_changed_window_stops_before_plan_or_input(self):
        token = await self.question()
        self.title.return_value = "Другая заявка"
        with self.assertRaises(RuntimeError):
            await self.work(self.after, agent.take(token, "#2"))
        self.plan.assert_awaited_once()
        self.execute.assert_not_called()

    async def test_changed_document_with_same_title_and_field_ids(self):
        token = await self.question()
        self.document.GetRuntimeId.return_value = (1, 56)
        with self.assertRaisesRegex(RuntimeError, "Документ изменился"):
            await self.work(self.after, agent.take(token, "#2"))
        self.execute.assert_not_called()
        self.plan.assert_awaited_once()

    async def test_reject_partial_literal(self):
        for goal in ("Впиши „Омск-Северный“ в поле города", "Впиши «Омск-Северный» в поле города"):
            self.task.goal = goal
            for value in ("Омск", "города"):
                self.plan.return_value = self.response(text=value)
                with self.assertRaises(RuntimeError):
                    await self.work(self.before)
                self.assertNotIn("reply_to", self.before)
        self.execute.assert_not_called()

    async def test_label_fragment_cannot_be_chosen_as_value(self):
        self.task.goal = "Впиши «Омск» в поле «Город»"
        self.plan.return_value = self.response(text="Город")
        with self.assertRaises(RuntimeError):
            await self.work(self.before)
        self.execute.assert_not_called()
        self.assertNotIn("reply_to", self.before)
        self.assertEqual(agent.field_value(self.task.goal, self.entries), "Омск")
        self.assertIsNone(agent.field_value("Впиши Омск в поле «Город»", self.entries))
        self.assertIsNone(agent.field_value("Впиши Омск в поле «Город проживания»", self.entries))
        self.assertIsNone(agent.field_value("Введи «Омск» или «Тулу»", self.entries))

    async def test_detached_field_value_is_not_confirmation(self):
        token = await self.question()
        entry = self.entries[1]
        element = Mock(CurrentHasKeyboardFocus=True)
        current = Mock(CurrentHasKeyboardFocus=True)
        self.window.verify = Mock()
        original = self.original_execute
        native = Mock()
        control = Mock(runtime=entry.runtime, rect=entry.rect)
        with patch.object(ui, "execute", original), patch.object(ui, "title", return_value=self.title.return_value), \
                patch.object(ui, "controls", side_effect=[[(element, entry)], [(current, replace(entry, runtime=(10,)))]]), \
                patch.object(ui.Control, "from_element", return_value=control), \
                patch.object(ui, "NativeInput") as inputs, \
                patch.object(ui, "value_of", return_value=Mock(CurrentValue="Омск")):
            inputs.return_value.__enter__.return_value = native
            with self.assertRaises(agent.InputSent):
                await self.work(self.after, agent.take(token, "#2"))
        native.fill_empty.assert_called_once()
        self.assertNotIn("verified", self.after)
        self.plan.assert_awaited_once()

    async def test_draft_blocks_fill(self):
        token = await self.question()
        self.observe.return_value = [self.entries[0], replace(self.entries[1], state="occupied")]
        with self.assertRaises(RuntimeError):
            await self.work(self.after, agent.take(token, "#2"))
        self.execute.assert_not_called()
        self.plan.assert_awaited_once()

    async def test_cancel_during_fresh_read(self):
        token = await self.question()
        with self.assertRaises(RuntimeError):
            await self.work(self.after, agent.take(token, "#2"), iter([True, False]).__next__)
        self.execute.assert_not_called()

    async def test_reject_invented_value_and_invalid_ids(self):
        for params in ({"text": "Тула"}, {"ids": [1, 1]}, {"ids": [True, 2]}, {"ids": [2, 4]}):
            self.plan.return_value = self.response(**params)
            with self.subTest(params=params), self.assertRaises(RuntimeError):
                await self.work(self.before)
            self.assertNotIn("reply_to", self.before)
        self.execute.assert_not_called()

    async def test_mixed_plan_does_not_execute(self):
        plan = json.loads(self.response())
        plan["steps"].insert(0, {"action": "click", "id": 1})
        self.plan.return_value = json.dumps(plan)
        with self.assertRaises(RuntimeError):
            await self.work(self.before)
        self.execute.assert_not_called()

    async def test_private_context_excludes_general_choice(self):
        with patch.object(ui, "adapter", return_value=ui.PrivateWebView()), self.assertRaises(RuntimeError):
            await self.work(self.before)
        self.assertNotIn("choose_fill", self.plan.call_args.args[2])
        self.assertNotIn("reply_to", self.before)
        self.execute.assert_not_called()
