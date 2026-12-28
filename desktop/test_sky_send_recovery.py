from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from . import (
    server, sky_agent, sky_confirm, sky_controls, sky_direct, sky_metrics, sky_progress, sky_telegram, sky_windows,
    skydrive, vision, win_ui,
)
from .sky_pointer import InputStep, PointerPlan
from .sky_results import ResultsTimeout


TEXT = "Синтетический полный черновик"
CONTACT = "Стендовый собеседник"
CAPTION = f"{CONTACT} @ Стендовый аккаунт"


class Element:
    def __init__(self, runtime, *, name="", class_name="", role=50026, parent=None):
        self.runtime = (runtime,)
        self.parent = parent
        self.children = []
        if parent is not None:
            parent.children.append(self)
        self.CurrentName = name
        self.CurrentClassName = "class " + class_name
        self.CurrentControlType = role
        self.CurrentProcessId = 80
        self.CurrentIsOffscreen = False
        self.CurrentIsPassword = False
        self.CurrentIsEnabled = True
        self.CurrentHasKeyboardFocus = False
        self.CurrentBoundingRectangle = SimpleNamespace(left=10, top=10, right=80, bottom=35)
        self.patterns = {}

    def GetRuntimeId(self):
        return self.runtime

    def GetCurrentPropertyValue(self, prop):
        return {
            win_ui.uia.UIA_IsInvokePatternAvailablePropertyId: win_ui.uia.UIA_InvokePatternId in self.patterns,
        }.get(prop, False)

    def GetCurrentPattern(self, prop):
        return self.patterns.get(prop)

    def SetFocus(self):
        self.CurrentHasKeyboardFocus = True

    def descendants(self):
        for child in self.children:
            yield child
            yield from child.descendants()

    def FindAll(self, scope, query):
        prop, value = query
        if scope != win_ui.uia.TreeScope_Descendants or prop != 30012:
            raise AssertionError("Unexpected UIA query")
        matches = [element for element in self.descendants() if element.CurrentClassName == value]
        return SimpleNamespace(Length=len(matches), GetElement=matches.__getitem__)


def provider(**values):
    result = SimpleNamespace(**values)
    result.QueryInterface = lambda interface: result
    return result


class SyntheticChat:
    def __init__(self):
        self.root = Element(1)
        Element(2, class_name="Dialogs::Widget", parent=self.root)
        conversation = Element(3, class_name="HistoryView::ChatWidget", parent=self.root)
        self.history = Element(4, class_name="HistoryView::ListWidget", parent=conversation)
        panel = Element(5, parent=conversation)
        editor_host = Element(6, parent=panel)
        self.editor = Element(10, name="Сообщение", class_name="Ui::InputField::Inner", role=50004, parent=editor_host)
        self.button = Element(11, name="Отправить", class_name="Ui::SendButton", role=50000, parent=panel)
        self.field_writes = []
        self.native_clicks = []
        self.field = provider(CurrentValue="", CurrentIsReadOnly=False, SetValue=self.write)
        self.editor.patterns[win_ui.uia.UIA_ValuePatternId] = self.field
        self.send_effect = lambda: None
        self.invoke = Mock(side_effect=lambda: self.send_effect())
        self.button.patterns[win_ui.uia.UIA_InvokePatternId] = provider(Invoke=self.invoke)
        self.clock = 0.0
        self.history_reads = 0
        self.second_history_read = lambda: None
        self.append_outgoing()

    def write(self, text):
        self.field_writes.append(text)
        self.field.CurrentValue = text

    def append_outgoing(self, *, clear_editor=False):
        Element(60 + len(self.history.children), name=f"Не просмотрено\nМеня\n{TEXT}\nОтправлено в 2:02",
                role=50007, parent=self.history)
        if clear_editor:
            self.field.CurrentValue = ""

    def last_child(self, node):
        if node is self.history and self.invoke.called:
            self.history_reads += 1
            if self.history_reads == 2:
                self.second_history_read()
        return node.children[-1] if node.children else None

    @staticmethod
    def previous_sibling(node):
        siblings = node.parent.children
        index = siblings.index(node)
        return siblings[index - 1] if index else None

    def advance(self, seconds):
        self.clock += seconds

    def automation(self):
        return SimpleNamespace(
            CreatePropertyCondition=lambda prop, value: (prop, value),
            GetFocusedElement=lambda: self.editor,
            ControlViewWalker=SimpleNamespace(GetParentElement=lambda element: element.parent),
            RawViewWalker=SimpleNamespace(GetLastChildElement=self.last_child,
                                          GetPreviousSiblingElement=self.previous_sibling),
        )


class SendRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat = SyntheticChat()
        self.caption = CAPTION
        self.window = SimpleNamespace(hwnd=55, pid=80, root=self.chat.root, verify=Mock(),
                                      client_box=lambda: (0, 0, 200, 200), info={"app": "telegram.exe"})
        self.task = skydrive.Task(scene="auto", engine="direct", confirmation="panel",
                                  goal=f"Отправь в открытый чат {CONTACT}: «{TEXT}»")
        self.request = SimpleNamespace(
            headers={"origin": server.tabrin.BASE_URL, "sec-fetch-site": "same-origin",
                     "x-tabrin-panel": "desktop", "x-tabrin-run": "a" * 32},
            is_disconnected=AsyncMock(return_value=False),
        )
        plan = PointerPlan(action="point", app="telegram.exe", targets=[
            InputStep(action="select", target="chat", text="@current"),
            InputStep(action="fill", target="message", text=TEXT),
            InputStep(action="submit", target="send"),
        ])
        self.planner = self.enterContext(patch.object(skydrive, "plan_pointer", new=AsyncMock(return_value=plan)))
        self.enterContext(patch.dict(sky_agent.pending, clear=True))
        self.enterContext(patch.object(sky_progress, "sessions", {}))
        self.enterContext(patch.object(sky_progress, "used_keys", set()))
        self.enterContext(patch.object(server, "locks", set()))
        self.enterContext(patch.object(server, "grant", None))
        self.enterContext(patch.object(server, "worker", self.worker))
        self.enterContext(patch.object(server.app.state, "chromium", object(), create=True))
        self.enterContext(patch.object(sky_windows, "inventory", return_value=[("telegram.exe", 55, 80)]))
        self.enterContext(patch.object(sky_windows, "activate", return_value=self.window))
        self.enterContext(patch.object(vision, "Vision", return_value=SimpleNamespace(close=lambda: None)))
        self.enterContext(patch.object(win_ui, "stopped", Event()))
        self.enterContext(patch.object(win_ui, "user", SimpleNamespace(
            GetAsyncKeyState=lambda key: 0, GetForegroundWindow=lambda: self.window.hwnd,
        )))
        self.enterContext(patch.object(win_ui, "monotonic", side_effect=lambda: self.chat.clock))
        self.enterContext(patch.object(win_ui, "sleep", side_effect=self.chat.advance))
        for module in (sky_telegram, sky_controls):
            self.enterContext(patch.object(module, "automation", self.chat.automation()))
        for module in (sky_direct, sky_agent, sky_telegram, sky_controls):
            self.enterContext(patch.object(module, "title", side_effect=lambda hwnd: self.caption))

        chat = self.chat

        class FixtureInput(win_ui.NativeInput):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def click(self, *args):
                chat.native_clicks.append(args)
                raise AssertionError("Global input reached")

            def _send(self, events):
                raise AssertionError("Global input reached")

        self.enterContext(patch.object(sky_controls, "NativeInput", FixtureInput))

    @staticmethod
    async def worker(func, *args):
        return func(*args)

    async def approve(self, review, approval=True):
        return await server.sky_run(self.request, sky_agent.Approval(token=review["token"], approve=approval))

    async def answer(self, paused, answer="#1"):
        return await server.sky_run(self.request, sky_agent.Answer(token=paused["reply_to"], answer=answer))

    def assert_send_paused(self, result):
        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.chat.invoke.assert_not_called()
        self.assert_one_write_no_click()
        self.assertTrue(result.get("clarify"), result.get("error"))
        self.assertTrue(result.get("reply_to"))
        self.assertEqual(result.get("input_status"), "not_submitted")
        self.assertNotIn("review", result)

    def simulate_button_timeout(self):
        async def timeout(observe, *, timeout, ready, **options):
            self.assertEqual(timeout, 3)
            self.assertFalse(ready(await observe()))
            raise ResultsTimeout()

        return patch.object(sky_direct, "wait_for_results", new=AsyncMock(side_effect=timeout))

    async def pause_before_send(self, confirmation):
        self.chat.button.CurrentIsOffscreen = True
        self.task = self.task.model_copy(update={"confirmation": confirmation})

        with self.simulate_button_timeout() as wait:
            if confirmation == "panel":
                result = await self.approve(await self.fill_review())
            else:
                result = await server.sky_run(self.request, self.task)

        wait.assert_awaited_once()
        self.assert_send_paused(result)
        return result

    def reveal_button_during_retry(self):
        queries = []
        find = self.chat.root.FindAll

        def reveal(scope, query):
            if query == (30012, "class Ui::SendButton"):
                queries.append(query)
                if len(queries) == 2:
                    self.chat.button.CurrentIsOffscreen = False
            return find(scope, query)

        self.enterContext(patch.object(self.chat.root, "FindAll", side_effect=reveal))
        return queries

    async def assert_answer_consumed(self, paused):
        with self.assertRaises(HTTPException) as error:
            await self.answer(paused)
        self.assertEqual(error.exception.status_code, 409)

    async def assert_resume_rejected(self, paused, answer="#1"):
        try:
            result = await self.answer(paused, answer)
        except HTTPException as error:
            self.assertIn(error.status_code, (400, 409, 422))
        else:
            self.assertFalse(result.get("ok"))
            self.assertTrue(result.get("error"))
            self.assertNotIn("review", result)
        self.chat.invoke.assert_not_called()
        self.assert_one_write_no_click()

    async def fill_review(self):
        result = await server.sky_run(self.request, self.task)
        self.assertIn("review", result, result.get("error"))
        self.assertEqual(result["review"]["action"], "fill")
        self.assertEqual(self.chat.field.CurrentValue, "")
        return result["review"]

    async def send_review(self):
        result = await self.approve(await self.fill_review())
        self.assertIn("review", result, result.get("error"))
        self.assertEqual(result["review"]["action"], "click")
        self.assertEqual(result["review"]["draft"], TEXT)
        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.chat.invoke.assert_not_called()
        return result["review"]

    async def assert_review_consumed(self, review):
        with self.assertRaises(HTTPException) as error:
            await self.approve(review)
        self.assertEqual(error.exception.status_code, 409)

    def assert_one_write_no_click(self):
        self.assertEqual(self.chat.field_writes, [TEXT])
        self.assertEqual(self.chat.native_clicks, [])
        self.planner.assert_awaited_once()

    async def test_declining_send_preserves_complete_draft_and_consumes_review(self):
        review = await self.send_review()
        cancelled = await self.approve(review, False)

        self.assertTrue(cancelled["cancelled"])
        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.chat.invoke.assert_not_called()
        await self.assert_review_consumed(review)
        self.assert_one_write_no_click()

    async def test_expired_send_approval_preserves_complete_draft(self):
        review = await self.send_review()
        sky_agent.pending[review["token"]].expires = 0

        await self.assert_review_consumed(review)

        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.chat.invoke.assert_not_called()
        self.assert_one_write_no_click()

    async def test_approval_runs_only_unsent_remainder_with_full_draft(self):
        review = await self.send_review()
        self.chat.send_effect = lambda: self.chat.append_outgoing(clear_editor=True)

        completed = await self.approve(review)

        self.assertTrue(completed["ok"], completed.get("error"))
        self.assertTrue(completed["verified"])
        self.assertEqual(completed["effect"], "history")
        self.assertEqual([step["action"] for step in completed["steps"]], ["focus", "click"])
        self.assertEqual(completed["steps"][-1]["source"], "uia_invoke")
        self.assertEqual(len(self.chat.history.children), 2)
        self.chat.invoke.assert_called_once_with()
        await self.assert_review_consumed(review)
        self.assert_one_write_no_click()

    async def test_history_arriving_after_timeout_preserves_draft_without_a_duplicate(self):
        review = await self.send_review()
        unknown = await self.approve(review)

        self.assertGreaterEqual(self.chat.clock, 8)
        self.assertEqual(unknown["input_status"], "unknown")
        self.assertEqual(unknown["effect"], "unknown")
        self.assertFalse(unknown["ok"])
        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.chat.append_outgoing()
        await self.assert_review_consumed(review)
        with self.assertRaises(HTTPException) as error:
            await server.sky_run(self.request, self.task)
        self.assertEqual(error.exception.status_code, 409)

        self.assertFalse(unknown["verified"])
        self.assertEqual(len(self.chat.history.children), 2)
        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.chat.invoke.assert_called_once_with()
        self.assert_one_write_no_click()
        diagnostics = repr(sky_metrics.diagnostics(unknown))
        self.assertNotIn(TEXT, diagnostics)
        self.assertNotIn(CONTACT, diagnostics)

    async def test_known_pre_send_timeout_keeps_unsent_remainder_available(self):
        review = await self.fill_review()
        self.chat.button.CurrentIsOffscreen = True
        stopped_before_send = await self.approve(review)

        self.assert_send_paused(stopped_before_send)

    async def test_panel_resume_waits_for_button_then_uses_a_separate_send_approval(self):
        paused = await self.pause_before_send("panel")
        queries = self.reveal_button_during_retry()

        resumed = await self.answer(paused)

        self.assertIn("review", resumed, resumed.get("error"))
        review = resumed["review"]
        self.assertEqual(review["action"], "click")
        self.assertEqual(review["draft"], TEXT)
        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.assertGreaterEqual(len(queries), 2)
        self.chat.invoke.assert_not_called()
        await self.assert_answer_consumed(paused)
        self.chat.send_effect = lambda: self.chat.append_outgoing(clear_editor=True)

        completed = await self.approve(review)

        self.assertTrue(completed["ok"], completed.get("error"))
        self.assertTrue(completed["verified"])
        self.assertEqual(completed["effect"], "history")
        self.assertEqual(len(self.chat.history.children), 2)
        self.chat.invoke.assert_called_once_with()
        self.assert_one_write_no_click()

    async def test_auto_resume_waits_then_invokes_once_with_prior_approval(self):
        paused = await self.pause_before_send("auto")
        queries = self.reveal_button_during_retry()
        self.chat.send_effect = lambda: self.chat.append_outgoing(clear_editor=True)

        completed = await self.answer(paused)

        self.assertTrue(completed["ok"], completed.get("error"))
        self.assertTrue(completed["verified"])
        self.assertEqual(completed["effect"], "history")
        self.assertNotIn("review", completed)
        self.assertGreaterEqual(len(queries), 2)
        self.assertEqual(len(self.chat.history.children), 2)
        await self.assert_answer_consumed(paused)
        self.chat.invoke.assert_called_once_with()
        self.assert_one_write_no_click()

    async def test_auto_resume_rejects_lost_history(self):
        paused = await self.pause_before_send("auto")
        self.chat.history.CurrentIsOffscreen = True
        self.chat.button.CurrentIsOffscreen = False

        await self.assert_resume_rejected(paused)

        self.assertEqual(self.chat.field.CurrentValue, TEXT)

    async def test_auto_resume_rejects_a_changed_chat(self):
        paused = await self.pause_before_send("auto")
        self.caption = "Другой стендовый чат @ Стендовый аккаунт"
        self.chat.button.CurrentIsOffscreen = False

        await self.assert_resume_rejected(paused)

        self.assertEqual(self.chat.field.CurrentValue, TEXT)

    async def test_auto_resume_rejects_a_changed_draft_without_restoring_it(self):
        paused = await self.pause_before_send("auto")
        changed = TEXT + " с ручной правкой"
        self.chat.field.CurrentValue = changed
        self.chat.button.CurrentIsOffscreen = False

        await self.assert_resume_rejected(paused)

        self.assertEqual(self.chat.field.CurrentValue, changed)

    async def test_auto_resume_rejects_an_unexpected_answer_and_consumes_the_token(self):
        paused = await self.pause_before_send("auto")
        self.chat.button.CurrentIsOffscreen = False

        await self.assert_resume_rejected(paused, "#2")
        await self.assert_answer_consumed(paused)

        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.chat.invoke.assert_not_called()

    async def test_account_switch_after_confirmed_fill_cannot_transfer_send_approval(self):
        self.task = self.task.model_copy(update={"confirmation": "ask"})
        other_caption = f"{CONTACT} @ Другой стендовый аккаунт"
        original_mark = sky_direct.mark
        switches = []

        def switch_account(event):
            original_mark(event)
            if event == "effect" and self.chat.field.CurrentValue == TEXT and not switches:
                switches.append(self.caption)
                self.caption = other_caption

        with patch.object(sky_confirm, "ask", new=AsyncMock(return_value=None)):
            review = await self.fill_review()
            self.assertTrue(review.get("send_after_fill"))
            self.chat.button.CurrentIsOffscreen = True
            with patch.object(sky_direct, "mark", side_effect=switch_account), self.simulate_button_timeout():
                result = await self.approve(review)

            self.assertEqual(switches, [CAPTION])
            self.assertEqual(self.caption, other_caption)
            self.assertEqual(self.chat.field.CurrentValue, TEXT)
            if result.get("reply_to"):
                self.chat.button.CurrentIsOffscreen = False
                self.chat.send_effect = lambda: self.chat.append_outgoing(clear_editor=True)
                result = await self.answer(result)

        self.chat.invoke.assert_not_called()
        self.assertFalse(result.get("ok"))
        self.assertEqual(self.chat.field.CurrentValue, TEXT)
        self.assert_one_write_no_click()

    async def assert_last_button_lookup_change_blocks_send(self, change):
        review = await self.send_review()
        original_find = self.chat.root.FindAll
        button_searches = 0
        changed_before_invoke = []

        def find(scope, query):
            nonlocal button_searches
            result = original_find(scope, query)
            if query == (30012, "class Ui::SendButton"):
                button_searches += 1
                if button_searches == 2:
                    changed_before_invoke.append(self.chat.invoke.call_count)
                    change()
            return result

        with patch.object(self.chat.root, "FindAll", side_effect=find):
            result = await self.approve(review)

        self.assertEqual(changed_before_invoke, [0])
        self.chat.invoke.assert_not_called()
        self.assertFalse(result.get("ok"))
        self.assertFalse(result.get("verified"))
        self.assert_one_write_no_click()

    async def test_history_appended_in_last_button_lookup_blocks_invoke(self):
        self.chat.send_effect = lambda: setattr(self.chat.field, "CurrentValue", "")

        await self.assert_last_button_lookup_change_blocks_send(self.chat.append_outgoing)

        self.assertEqual(len(self.chat.history.children), 2)
        self.assertEqual(self.chat.field.CurrentValue, TEXT)

    async def test_draft_replaced_in_last_button_lookup_blocks_invoke(self):
        edited = TEXT + " с ручной правкой"

        await self.assert_last_button_lookup_change_blocks_send(
            lambda: setattr(self.chat.field, "CurrentValue", edited)
        )

        self.assertEqual(self.chat.field.CurrentValue, edited)

    async def test_editor_runtime_replaced_in_last_button_lookup_blocks_invoke(self):
        replacement = (99,)

        await self.assert_last_button_lookup_change_blocks_send(
            lambda: setattr(self.chat.editor, "runtime", replacement)
        )

        self.assertEqual(self.chat.editor.GetRuntimeId(), replacement)
        self.assertEqual(self.chat.field.CurrentValue, TEXT)

    async def test_draft_cleared_in_final_history_read_cannot_be_offered_as_preserved(self):
        self.task = self.task.model_copy(update={"confirmation": "auto"})
        self.chat.button.CurrentIsOffscreen = True
        walker = sky_telegram.automation.RawViewWalker
        last_child = walker.GetLastChildElement
        draft_reads = []

        def clear_draft(node):
            result = last_child(node)
            if node is self.chat.history:
                draft_reads.append(self.chat.field.CurrentValue)
                if len(draft_reads) == 2:
                    self.chat.field.CurrentValue = ""
            return result

        with patch.object(walker, "GetLastChildElement", side_effect=clear_draft), self.simulate_button_timeout() as wait:
            result = await server.sky_run(self.request, self.task)

        wait.assert_awaited_once()
        self.assertEqual(draft_reads, [TEXT, TEXT])
        self.assertEqual(self.chat.field.CurrentValue, "")
        self.chat.invoke.assert_not_called()
        self.assertFalse(result.get("reply_to"))
        self.assertFalse(result.get("clarify"))
        self.assertNotEqual(result.get("effect"), "draft")
        self.assertNotRegex(result.get("error", "").casefold(), r"текст (?:сохран[её]н|остался в поле)")
        self.assert_one_write_no_click()

    def final_submission_phase(self, active):
        check = sky_telegram.Telegram.check_submission_state

        def track(source, window, button):
            active.set()
            try:
                return check(source, window, button)
            finally:
                active.clear()

        return patch.object(sky_telegram.Telegram, "check_submission_state", new=track)

    def assert_final_submission_blocked(self, result, changes):
        self.assertEqual(changes, [0])
        self.chat.invoke.assert_not_called()
        self.assertFalse(result.get("ok"))
        self.assertFalse(result.get("verified"))
        self.assert_one_write_no_click()

    async def assert_final_editor_lookup_change_blocks_send(self, change):
        review = await self.send_review()
        active = Event()
        changes = []
        original_find = self.chat.root.FindAll

        def find(scope, query):
            result = original_find(scope, query)
            if active.is_set() and not changes and query == (30012, "class Ui::InputField::Inner"):
                changes.append(self.chat.invoke.call_count)
                change()
            return result

        with self.final_submission_phase(active), patch.object(self.chat.root, "FindAll", side_effect=find):
            result = await self.approve(review)

        self.assert_final_submission_blocked(result, changes)

    async def test_history_appended_in_final_editor_lookup_blocks_invoke(self):
        self.chat.send_effect = lambda: setattr(self.chat.field, "CurrentValue", "")

        await self.assert_final_editor_lookup_change_blocks_send(self.chat.append_outgoing)

        self.assertEqual(len(self.chat.history.children), 2)
        self.assertEqual(self.chat.field.CurrentValue, TEXT)

    async def test_send_button_repurposed_to_edit_during_final_editor_lookup_blocks_invoke(self):
        await self.assert_final_editor_lookup_change_blocks_send(
            lambda: setattr(self.chat.button, "CurrentName", "Edit")
        )

        self.assertEqual(self.chat.button.CurrentName, "Edit")
        self.assertEqual(self.chat.field.CurrentValue, TEXT)

    async def assert_cached_editor_change_in_final_history_blocks_send(self, change):
        review = await self.send_review()
        active = Event()
        changes = []
        saved_editor = None
        captured_editors = []
        original_draft = sky_telegram.Telegram.draft_field
        walker = sky_telegram.automation.RawViewWalker
        last_child = walker.GetLastChildElement

        def remember(source, window):
            nonlocal saved_editor
            editor = original_draft(source, window)
            if active.is_set():
                saved_editor = editor
            return editor

        def history_boundary(node):
            result = last_child(node)
            if active.is_set() and saved_editor is not None and not changes and node is self.chat.history:
                changes.append(self.chat.invoke.call_count)
                captured_editors.append(saved_editor)
                change(saved_editor)
            return result

        with (
            self.final_submission_phase(active),
            patch.object(sky_telegram.Telegram, "draft_field", new=remember),
            patch.object(walker, "GetLastChildElement", side_effect=history_boundary),
        ):
            result = await self.approve(review)

        self.assertEqual(captured_editors, [self.chat.editor])
        self.assert_final_submission_blocked(result, changes)

    async def test_cached_editor_text_changed_in_final_history_read_blocks_invoke(self):
        changed = TEXT + " с ручной правкой"

        def change(editor):
            field = editor.GetCurrentPattern(win_ui.uia.UIA_ValuePatternId)
            field.CurrentValue = changed

        await self.assert_cached_editor_change_in_final_history_blocks_send(change)

        self.assertEqual(self.chat.field.CurrentValue, changed)

    async def test_cached_editor_runtime_changed_in_final_history_read_blocks_invoke(self):
        replacement = (99,)

        await self.assert_cached_editor_change_in_final_history_blocks_send(
            lambda editor: setattr(editor, "runtime", replacement)
        )

        self.assertEqual(self.chat.editor.GetRuntimeId(), replacement)
        self.assertEqual(self.chat.field.CurrentValue, TEXT)

    async def test_history_confirmation_completing_past_deadline_is_unknown(self):
        review = await self.send_review()
        self.chat.send_effect = lambda: self.chat.append_outgoing(clear_editor=True)
        self.chat.second_history_read = lambda: self.chat.advance(8.1)

        result = await self.approve(review)

        self.assertGreater(self.chat.clock, 8)
        self.assertEqual(self.chat.history_reads, 2)
        self.chat.invoke.assert_called_once_with()
        self.assert_one_write_no_click()
        self.assertFalse(result["ok"], "History was verified after the deadline")
        self.assertEqual(result["input_status"], "unknown")


if __name__ == "__main__":
    unittest.main()
