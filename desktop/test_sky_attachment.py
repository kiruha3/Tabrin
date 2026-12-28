from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from . import sky_agent as agent, sky_controls as ui
from .sky_attachment import Attachment, uploaded
from .skydrive import Task


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / ("b"*24) / "Акт.txt"
        self.path.parent.mkdir()
        self.path.write_bytes(b"abc")
        self.args = dict(goal="Приложи Акт.txt.", scene="window", hwnd=42, engine="dexter",
                         file_sha256=sha256(b"abc").hexdigest(), file_target="c"*64, file_id=self.path.parent.name)

    def test_only_pinned_window_and_complete_reference(self):
        for change in (dict(hwnd=None, scene="auto"), dict(engine="direct"), dict(file_id="../1"),
                       dict(file_target=None), dict(file_sha256=None), dict(_files=["file.txt"])):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Task(**{**self.args, **change})

    def test_bound_copy_not_serialized_and_content_rechecked(self):
        task = Task(**self.args)
        task._files = uploaded(self.root, task)
        self.assertNotIn(str(self.root), str(task.model_dump()))
        task._files[0].check()
        self.path.write_bytes(b"xyz")
        with self.assertRaises(RuntimeError):
            task._files[0].check()
        with self.assertRaises(RuntimeError):
            uploaded(self.root, task)

    def test_goal_requires_exact_filename_without_path(self):
        for goal in ("Приложи Отчёт-Акт.txt", "Акт.txt.exe", "C:\\Акт.txt", "Файл-1", "Акт.txt.old"):
            with self.subTest(goal=goal), self.assertRaises(RuntimeError):
                uploaded(self.root, Task(**{**self.args, "goal":goal}))

    def test_extra_file_or_hardlink_rejected(self):
        other = self.path.with_name("copy.txt")
        other.write_bytes(b"123")
        with self.assertRaises(RuntimeError):
            uploaded(self.root, Task(**self.args))
        os.link(self.path, self.root / "linked")
        with self.assertRaises(RuntimeError):
            Attachment.read(self.path)

    def test_shortcut_rejected(self):
        for suffix in (".lnk", ".URL", ".pif", ".search-ms"):
            path = self.path.with_suffix(suffix)
            path.write_bytes(b"test")
            with self.assertRaises(RuntimeError):
                Attachment.read(path)

    def test_only_readonly_chrome_button_value_is_stable_and_private(self):
        element = Mock(CurrentIsEnabled=True, CurrentIsPassword=False, CurrentIsOffscreen=False,
                       CurrentFrameworkId="Chrome", CurrentName="Файл: старая копия.txt")
        element.GetRuntimeId.return_value = (1, 2)
        pattern = Mock(CurrentValue="старая копия.txt", CurrentIsReadOnly=True)
        with patch.object(ui, "value_of", return_value=pattern), patch.object(ui, "bounds", return_value=(0,0,20,20)):
            field = ui.file_field(element)
            self.assertEqual(field.summary(3), [3, "file", "Файл", "occupied"])
            self.assertNotIn("старая", repr(field))
            pattern.CurrentIsReadOnly = False
            self.assertIsNone(ui.file_field(element))
            pattern.CurrentIsReadOnly = True
            element.CurrentIsPassword = True
            self.assertIsNone(ui.file_field(element))

    def test_inaccessible_file_value_never_falls_back_to_public_button(self):
        element = Mock(CurrentFrameworkId="Chrome", CurrentIsPassword=False,
                       CurrentAriaProperties="readonly=true;expanded=false;multiline=false")
        element.GetCurrentPropertyValue.return_value = False
        window = Mock()
        window.elements.return_value = [(Mock(),dict(name="Форма", role="document", enabled=True)),
                                        (element,dict(name="Файл: ранее.txt", role="button", enabled=True))]
        with patch.object(ui, "bounds", return_value=(0,0,20,20)):
            self.assertEqual(list(ui.standard(window)), [])
            element.CurrentAriaProperties = "expanded=false; readonly = true "
            self.assertEqual(list(ui.standard(window)), [])

    def test_normal_chromium_button_with_colon_remains_available(self):
        element = Mock(CurrentFrameworkId="Chrome", CurrentIsPassword=False, CurrentAriaProperties="",
                       CurrentIsEnabled=True, CurrentIsOffscreen=False, CurrentName="Sort: newest first")
        element.GetRuntimeId.return_value = (1, 2)
        element.GetCurrentPropertyValue.return_value = False
        window = Mock()
        window.elements.return_value = [(Mock(),dict(name="Форма", role="document", enabled=True)),
                                        (element,dict(name="Sort: newest first", role="button", enabled=True))]
        with patch.object(ui, "bounds", return_value=(0,0,20,20)):
            first, = [entry for _,entry in ui.standard(window)]
            self.assertEqual(first.summary(1), [1, "button", "Sort", ""])
            element.CurrentName = window.elements.return_value[1][1]["name"] = "Sort: secret"
            second, = [entry for _,entry in ui.standard(window)]
            self.assertNotEqual(first, second)
            self.assertNotIn("secret", repr(second))
            self.assertEqual(second.summary(1), [1, "button", "Sort", ""])
            prefix = "Attachment: " + "X"*168
            window.elements.return_value[1][1]["name"] = prefix
            element.CurrentName = prefix + "A.txt"
            original, = [entry for _,entry in ui.standard(window)]
            element.CurrentName = prefix + "B.txt"
            changed, = [entry for _,entry in ui.standard(window)]
            self.assertNotEqual(original, changed)
            self.assertEqual(original.summary(1), changed.summary(1))
            self.assertNotIn("B.txt", repr(changed))


class AgentAttachmentTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.window = Mock(hwnd=42, info={"app": "sample.exe"}, pid=10, identity=(5,))
        self.doc = Mock()
        self.doc.GetRuntimeId.return_value = (11,)
        self.window.elements.return_value = [(self.doc,{})]
        self.enterContext(patch("desktop.win_ui.title", return_value="Обмен"))
        for module in (agent, ui):
            self.enterContext(patch.object(module, "title", return_value="Обмен"))
        self.enterContext(patch.object(ui, "cursor", return_value=(1, 1)))
        self.enterContext(patch.object(ui, "Control"))
        self.enterContext(patch.object(ui, "wait_for", side_effect=lambda f,*args: self.assertTrue(f())))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "Заявление.txt"
        path.write_bytes(b"INTERNAL")
        self.task = Task(goal="Приложи Заявление.txt", hwnd=42, scene="window")
        self.task._files = (Attachment.read(path),)
        self.field = ui.Item("file", "Дополнение", (1,), (1,2,21,22), "Дополнение", "occupied", False,
                             ui.fingerprint("Другое.txt"))
        self.done = replace(self.field, fingerprint=ui.fingerprint(path.name))
        self.action = dict(action="attach", id=1, text=path.name)
        self.field_element = Mock()
        self.field_element.GetRuntimeId.return_value = self.field.runtime
        self.window._read_elements.side_effect = lambda query, limit: [
            (self.doc if query["role"] == "document" else self.field_element, {})]
        self.enterContext(patch.object(ui, "file_field", return_value=self.field))
        self.enterContext(patch.object(ui, "controls", return_value=[(self.field_element, self.field)]))
        self.observe = self.enterContext(patch.object(ui, "observe", side_effect=[
            [self.field], [self.done], [self.done], [self.done]]))
        self.choose = self.enterContext(patch("desktop.sky_file_dialog.choose_file", side_effect=self.pick))
        self.report = dict(calls=[], steps=[])

    def pick(self, window, valid, open_picker, path, check_file):
        check_file()
        open_picker()
        check_file()

    async def work(self, *actions, resume=None):
        async def worker(func, *args):
            return func(*args)
        self.plan = AsyncMock(side_effect=[json.dumps(dict(steps=[step])) for step in actions])
        await agent.work(self.task, self.window, self.report, worker, lambda: True, self.plan, resume)

    async def test_replaced_field_stops_dialog_before_confirmation(self):
        confirmed = Mock()
        def replace_field(window, valid, open_picker, path, check_file):
            check_file()
            open_picker()
            self.field_element.GetRuntimeId.return_value = (401,)
            check_file()
            confirmed()
        self.choose.side_effect = replace_field
        with self.assertRaises(RuntimeError):
            await self.work(self.action)
        confirmed.assert_not_called()

    async def test_gone_cannot_confirm_a_reset_attachment(self):
        button = ui.Item("button", "Свернуть", (77,), (1,2,21,22), "Свернуть", "", False)
        self.observe.side_effect = [[self.field], [self.done], [self.done,button], [self.field], [self.field]]
        original = ui.execute
        def perform(*args):
            return {} if args[3].action == "click" else original(*args)
        with patch.object(ui, "execute", side_effect=perform), self.assertRaises(ui.InputSent):
            await self.work(self.action, dict(action="click", id=2, finish_if="gone"))
        self.assertFalse(self.report.get("verified"))

    async def test_field_choice_continues_to_attachment(self):
        fields = [ui.Item("textbox", label, (index,), (1,2,21,22), label, "empty", False)
                  for index, label in enumerate(("Описание","Заметки"), 2)]
        self.task.goal = "Впиши «Запись» и приложи Заявление.txt"
        self.observe.side_effect = [fields+[self.field]]
        with self.assertRaises(RuntimeError):
            await self.work(dict(action="choose_fill", ids=[1,2], text="Запись"))
        resume = agent.take(self.report["reply_to"], "#1")
        self.report = dict(calls=[], steps=[])
        text = replace(fields[0], state="occupied", fingerprint=ui.fingerprint("Запись"))
        self.observe.side_effect = [fields+[self.field], [self.field,text], [self.done,text],
                                    [self.done,text], [self.done,text]]
        original = ui.execute
        def perform(*args):
            return {} if args[3].action == "fill" else original(*args)
        with patch.object(ui, "execute", side_effect=perform), patch.object(ui, "controls",
                return_value=[(self.field_element, self.field), (Mock(), text)]):
            await self.work(self.action, dict(action="done"), resume=resume)
        self.assertEqual(["fill", "attach"], [step["action"] for step in self.report["steps"]])

    async def test_real_choice_requires_updated_field_and_hides_path(self):
        await self.work(self.action, dict(action="done"))
        self.choose.assert_called_once()
        self.field_element.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke.assert_called_once()
        self.assertEqual(self.report["steps"][0]["source"], "uia_file")
        self.assertTrue(self.report["steps"][0]["verified"])
        payload = str([c.args[2:4] for c in self.plan.await_args_list]) + str(self.report)
        for hidden in (str(self.task._files[0].path.parent), "INTERNAL", "Другое.txt"):
            self.assertNotIn(hidden, payload)

    async def test_replan_invalid_click_after_confirmed_replacement_without_second_picker(self):
        self.observe.side_effect = [[self.field], [self.done], [self.done], [self.done], [self.done]]
        await self.work(self.action, dict(action="click", id=1), dict(action="done"))
        self.choose.assert_called_once()
        self.assertEqual(len(self.report["steps"]), 1)
        self.assertEqual(self.plan.await_count, 3)
        _, _, prompt, state, _ = self.plan.await_args.args
        self.assertIn("Вложение уже подтверждено", prompt)
        self.assertIn("Файл можно выбрать только", prompt)
        self.assertEqual(state["limit"], 1)
        self.assertEqual(state["completed"][0]["action"], "attach")
        self.assertNotIn("Другое.txt", str(state))

    async def test_invalid_form_repair_is_bounded_and_never_resends_input(self):
        invalid = dict(action="invalid")
        self.observe.side_effect = [[self.field], [self.done], [self.done], [self.done]]
        with self.assertRaisesRegex(RuntimeError, "некорректный набор"):
            await self.work(self.action, invalid, invalid, dict(action="done"))
        self.assertEqual(self.plan.await_count, 3)
        self.choose.assert_called_once()
        self.assertFalse(self.report.get("verified"))

    async def test_replan_cannot_continue_if_attachment_reset(self):
        self.observe.side_effect = [[self.field], [self.done], [self.done], [self.field]]
        with self.assertRaisesRegex(RuntimeError, "Значение поля"):
            await self.work(self.action, dict(action="invalid"), dict(action="done"))
        self.choose.assert_called_once()
        self.assertEqual(self.plan.await_count, 2)

    async def test_clarification_preserves_used_repair_budget(self):
        self.observe.side_effect = [[self.field]] + [[self.done] for _ in range(7)]
        invalid = dict(action="invalid")
        with self.assertRaisesRegex(RuntimeError, "Что дальше"):
            await self.work(self.action, invalid, dict(action="ask", text="Что дальше?"))
        resume = agent.take(self.report["reply_to"], "Заверши")
        self.report = dict(calls=[], steps=[])
        with self.assertRaisesRegex(RuntimeError, "некорректный набор"):
            await self.work(invalid, dict(action="done"), resume=resume)
        self.assertEqual(self.plan.await_count, 1)
        self.choose.assert_called_once()

    async def test_same_name_already_present_is_not_success(self):
        self.observe.side_effect = [[self.done]]
        with self.assertRaises(RuntimeError):
            await self.work(self.action)
        self.choose.assert_not_called()

    async def test_changed_bound_window_rejected_before_model(self):
        self.task.file_target = "0"*64
        with self.assertRaises(RuntimeError):
            await self.work(self.action)
        self.plan.assert_not_awaited()

    async def test_click_wrong_name_or_done_cannot_bypass_file_binding(self):
        for step in (dict(action="click",id=1), dict(action="done"), {**self.action, "text":"Другое.txt"}):
            self.observe.side_effect = [[self.field]]
            with self.subTest(step=step), self.assertRaises(RuntimeError):
                await self.work(step)
            self.choose.assert_not_called()

    async def test_dialog_close_and_stale_field_do_not_confirm(self):
        self.observe.side_effect = [[self.field], [self.field]]
        with self.assertRaises(ui.InputSent):
            await self.work(self.action)
        self.choose.assert_called_once()

    async def test_later_reset_or_duplicate_never_repeats(self):
        for last, step in ((self.field, dict(action="done")), (self.done, self.action)):
            self.choose.reset_mock()
            self.observe.side_effect = [[self.field], [self.done], [last]]
            with self.subTest(step=step), self.assertRaises(RuntimeError):
                await self.work(self.action, step)
            self.choose.assert_called_once()
