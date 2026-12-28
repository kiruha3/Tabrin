import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from . import server, sky_agent, sky_confirm, sky_controls, sky_direct, skydrive, win_ui
from .sky_pointer import InputStep
from .test_sky_continuation import DraftAdapter, FIRST, OTHER, NEW_DRAFT


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.window = SimpleNamespace(hwnd=7, pid=80, info={"app": "sample-drafts.exe"})
        self.source = DraftAdapter()
        self.source.drafts[OTHER] = ""
        self.enterContext(patch.dict(sky_agent.pending, clear=True))
        self.enterContext(patch.object(sky_direct, "title", return_value="Стенд макетов"))
        self.enterContext(patch.object(sky_agent, "title", return_value="Стенд макетов"))
        self.enterContext(patch.object(sky_controls, "adapter", return_value=self.source))
        self.enterContext(patch.object(sky_controls, "observe", side_effect=self.source.observe))
        self.enterContext(patch.object(sky_controls, "execute", side_effect=self.source.execute))
        self.steps = [InputStep(action="select", target="search", text="@current"),
                      InputStep(action="fill", target="message", text=NEW_DRAFT),
                      InputStep(action="submit", target="send")]

    @staticmethod
    async def worker(func, *args):
        return func(*args)

    def task(self, mode="auto", prefix=""):
        return skydrive.Task(goal=prefix + "Отправь в Макет Гамма «" + NEW_DRAFT + "»",
                             scene="auto", engine="direct", confirmation=mode)

    async def run_plan(self, task, resume=None):
        report = dict(steps=[], calls=[])
        await sky_direct.run(task, self.window, report, self.worker, None, lambda: True, self.steps, resume)
        return report

    def test_instruction_and_literal_quoted_text_are_distinct(self):
        self.assertEqual(self.task(prefix="Сначала спроси. ").confirmation, "ask")
        self.assertEqual(self.task(prefix="Не спрашивай. ").confirmation, "auto")
        self.assertFalse(sky_confirm.requests_review("Напиши «спроси меня»"))
        self.assertFalse(sky_confirm.requests_review("Напиши в чат «Сначала спроси у коллег»"))
        for word in ("Перед отправкой «спроси»", "Перед отправкой — «спроси»"):
            self.assertTrue(sky_confirm.requests_review("Отправь в текущий чат «Готово». " + word))
        self.assertEqual(skydrive.Task(goal="task").confirmation, "panel")

    def test_exact_person_and_message_boundaries(self):
        for command, text, expected in (
                ("Отправь в чат Макет Альфа «Готово»", "Готово", False),
                ("Отправь в чат Макет Гамма: Буду через час", "час", False),
                ("Отправь в чат Макет Гамма Буду через час", "час", False),
                ("Отправь в чат Макет Гамма: Буду через час", "Буду через час", True)):
            self.assertEqual(sky_direct.explicit_message(command, text, True, "Макет Гамма", False), expected)

    def test_entire_address_and_body_are_required(self):
        for name in ("Макет", "Альфа", "Альфа Макет", "Макет Альфа 2"):
            self.assertFalse(sky_direct.explicit_message("Отправь в чат Макет Альфа «Готово»", "Готово", True, name, False))
        goal = "Отправь в чат Alpha: отмена встречи: сегодня в 15:00"
        for text in ("сегодня в 15:00", "15:00", "00"):
            self.assertFalse(sky_direct.explicit_message(goal, text, True, "Alpha", False))
        self.assertTrue(sky_direct.explicit_message(goal, "отмена встречи: сегодня в 15:00", True, "Alpha", False))
        self.assertTrue(sky_direct.explicit_message("Напиши Юре Лужинскому привет", "привет", True, "Yuriy Luzhinskiy", False))
        self.assertTrue(sky_direct.explicit_message("В Telegram в текущий открытый чат «Избранное» отправь сообщение «Готово».",
                                                   "Готово", True, "Избранное", False))

    async def test_unquoted_body_before_transliterated_dative_name(self):
        self.source.current_name = lambda window: "Yuriy Luzhinskiy"
        self.steps[1] = InputStep(action="fill", target="message", text="Привет")
        task = skydrive.Task(goal="отправь привет юре лужинскому", scene="auto", engine="direct", confirmation="auto")
        report = await self.run_plan(task)
        self.assertNotIn("review", report)
        self.assertEqual(self.source.sent, [(OTHER, "Привет")])

    def test_address_after_body_requires_complete_match(self):
        for goal, body, expected in (
            ("отправь привет юре лужинскому", "привет", True),
            ("напиши юре лужинскому привет", "Привет", True),
            ("Отправь «До завтра» Юре Лужинскому", "До завтра", True),
            ("Отправь до завтра Юре Лужинскому", "До завтра", False),
            ("Отправь привет Юре Лужинскому и Ивану", "Привет", False),
            ("отправь привет юре другому", "Привет", False),
            ("отправь привет юре лужинскому", "Привет!", False),
            ("отправь привет юре лужинскому", "Привет мир", False),
            ("не отправь привет юре лужинскому", "Привет", False),
            ("отправь «привет мир» юре лужинскому", "Привет", False),
        ):
            with self.subTest(goal=goal, body=body):
                self.assertEqual(sky_direct.explicit_message(goal, body, True, "Yuriy Luzhinskiy", False), expected)
        self.assertFalse(sky_direct.explicit_message("отправь привет юре лужинскому", "Привет юре",
                                                     True, "Лужинский", False))

    async def test_same_caption_different_editor_invalidates_approval(self):
        self.source.context_key = lambda caption: caption
        task = self.task("ask")
        review = (await self.run_plan(task))["review"]
        after = self.source.after

        def changed(*args):
            result = after(*args)
            self.source.selected = FIRST
            self.source.drafts[FIRST] = NEW_DRAFT
            return result

        self.source.after = changed
        with self.assertRaises(RuntimeError):
            await self.run_plan(task, sky_agent.take(review["token"]))
        self.assertFalse(self.source.sent)

    async def test_late_send_button_only_waits_and_never_retypes(self):
        calls = 0

        def observe(*args):
            nonlocal calls
            calls += 1
            rows = self.source.observe(*args)
            return [r for r in rows if r.role != "button"] if calls <= 3 else rows

        sky_controls.observe.side_effect = observe
        result = await self.run_plan(self.task())
        self.assertEqual(self.source.sent, [(OTHER, NEW_DRAFT)])
        self.assertEqual(len(self.source.inputs), 2)
        self.assertEqual(len(result["steps"]), 2)

    async def test_exact_message_once(self):
        report = await self.run_plan(self.task())
        self.assertNotIn("review", report)
        self.assertEqual(self.source.sent, [(OTHER, NEW_DRAFT)])
        self.assertEqual(len(self.source.inputs), 2)

    async def test_one_question_includes_target_and_message(self):
        task = self.task("ask")
        review = (await self.run_plan(task))["review"]
        self.assertTrue(review["send_after_fill"])
        self.assertFalse(self.source.inputs)
        self.assertIn(NEW_DRAFT, sky_confirm.question(review))
        self.assertIn(review["target"], sky_confirm.question(review))
        self.assertIn("Отправить", sky_confirm.question(review))
        final = await self.run_plan(task, sky_agent.take(review["token"]))
        self.assertNotIn("review", final)
        self.assertEqual(self.source.sent, [(OTHER, NEW_DRAFT)])
        with self.assertRaises(RuntimeError):
            sky_agent.take(review["token"])

    async def test_changed_recipient_after_fill_never_receives_submit(self):
        task = self.task("ask")
        review = (await self.run_plan(task))["review"]
        after = self.source.after

        def changed(*args):
            result = after(*args)
            self.source.selected = FIRST
            self.source.drafts[FIRST] = NEW_DRAFT
            return result

        self.source.after = changed
        with self.assertRaises(RuntimeError):
            await self.run_plan(task, sky_agent.take(review["token"]))
        self.assertFalse(self.source.sent)

    async def test_draft_requires_review(self):
        self.source.drafts[OTHER] = "Existing"
        review = (await self.run_plan(self.task()))["review"]
        self.assertTrue(review["replace"])
        self.assertFalse(self.source.inputs)

    async def test_partial_text_and_wrong_recipient_do_not_send(self):
        for text, goal in (("мир", "Напиши Гамма «привет мир»"), ("привет", "Напиши Ивану привет"),
                           ("привет", "Не отправляй Гамма привет")):
            self.steps[1] = InputStep(action="fill", target="message", text=text)
            report = await self.run_plan(skydrive.Task(scene="auto", engine="direct", confirmation="auto", goal=goal))
            self.assertIn("review", report)
            self.assertFalse(self.source.inputs)

    def test_only_own_dialog_can_regain_focus(self):
        with patch.object(win_ui, "user") as user, patch.object(win_ui, "automation") as automation:
            user.GetWindowThreadProcessId.return_value = 22
            sky_confirm.focus_dialog(11, 33)
            automation.ElementFromHandle.assert_not_called()
            user.GetWindowThreadProcessId.side_effect = [33, 22]
            sky_confirm.focus_dialog(11, 33)
            automation.ElementFromHandle.return_value.SetFocus.assert_called_once()
            user.SetForegroundWindow.assert_not_called()
            user.GetWindowThreadProcessId.side_effect = [33, 33]
            sky_confirm.focus_dialog(11, 33)
            user.SetForegroundWindow.assert_called_once_with(11)
            user.SetWindowPos.assert_called_once()

    async def test_native_result_controls_resume(self):
        request = SimpleNamespace(is_disconnected=AsyncMock(return_value=False))
        self.enterContext(patch.object(server, "protect"))
        self.enterContext(patch.object(server, "grant", None))
        self.enterContext(patch.object(server, "locks", set()))
        self.enterContext(patch.object(server, "worker", new=AsyncMock()))
        self.enterContext(patch.object(server.app, "state", SimpleNamespace(chromium=None)))
        self.enterContext(patch.object(win_ui, "user", Mock(GetAsyncKeyState=lambda key: 0)))
        self.enterContext(patch.object(win_ui, "stopped", Mock(is_set=lambda: False)))

        async def run(task, worker, chromium, origin, disconnected, resume):
            return await self.run_plan(task, resume)

        self.enterContext(patch.object(skydrive, "run", side_effect=run))
        with patch.object(sky_confirm, "ask", new=AsyncMock()) as modal:
            self.source.drafts[OTHER] = "Existing"
            reply = await server.sky_run(request, self.task("auto"))
            modal.assert_not_awaited()
            self.assertTrue(reply["review"]["replace"])
            self.assertEqual(self.source.drafts[OTHER], "Existing")
            self.assertFalse(self.source.inputs)
            self.source.drafts[OTHER] = ""
        with patch.object(sky_confirm, "ask", new=AsyncMock(return_value=False)) as modal:
            reply = await server.sky_run(request, self.task("auto", "Сначала спроси. "))
            modal.assert_awaited_once()
            self.assertTrue(reply["cancelled"])
        for approve in (False, True):
            with patch.object(sky_confirm, "ask", new=AsyncMock(return_value=approve)) as modal:
                reply = await server.sky_run(request, self.task("ask"))
                modal.assert_awaited_once()
                self.assertFalse(sky_agent.pending)
                self.assertEqual(len(self.source.sent), int(approve))
                self.assertEqual(bool(reply.get("cancelled")), not approve)
