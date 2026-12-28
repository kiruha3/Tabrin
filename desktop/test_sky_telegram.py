from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from . import sky_controls, sky_direct, sky_pointer, sky_telegram as tg
from .win_ui import InputSent


class TelegramObservationTests(unittest.TestCase):
    def setUp(self):
        self.window = SimpleNamespace(hwnd=55, pid=88, root=object(), verify=Mock())
        self.adapter = tg.Telegram()
        self.adapter.contact = "избранное"
        self.adapter.draft = "Проверка"
        self.adapter.draft_editor = (10,)
        self.action = SimpleNamespace(action="click")
        self.selected = SimpleNamespace(role="button", review=True)
        self.editor = SimpleNamespace(CurrentName="Сообщение", CurrentIsPassword=False,
                                      CurrentProcessId=88, GetRuntimeId=lambda: (10,))
        self.field = SimpleNamespace(CurrentValue="")
        self.caption = self.enterContext(patch.object(tg, "title", return_value="Избранное @ Автор"))
        self.enterContext(patch.object(tg, "visible_class", return_value=[self.editor]))
        self.enterContext(patch.object(tg, "value_of", return_value=self.field))
        self.tail = self.enterContext(patch.object(tg, "history_tail"))
        self.tail.return_value = (1,), (2,), None
        self.adapter.before_submit(self.window)
        self.adapter.check_before_submit(self.window)
        self.tail.reset_mock()
        self.automation = self.enterContext(patch.object(tg, "automation"))
        self.automation.RawViewWalker.GetPreviousSiblingElement.return_value.GetRuntimeId.return_value = (2,)
        self.enterContext(patch.object(tg, "wait_for", side_effect=self.poll))
        self.samples = []
        self.reads = 0

    @staticmethod
    def row(status="", *, when="Получено в 12:00", author="Автор", text="Проверка", number=3):
        node = SimpleNamespace(CurrentName=f"{author}\n{text}\n{when}", CurrentItemStatus=status)
        return (1,), (number,), node

    def poll(self, check, reason, seconds):
        self.assertEqual(seconds, 8)
        for sample in self.samples:
            self.reads += 1
            self.tail.return_value = sample
            if check():
                return True
        raise RuntimeError(reason)

    def verify(self, *samples):
        self.samples = samples
        return self.adapter.after(self.window, self.action, self.selected, lambda: True)

    def test_sending_then_two_identical_new_rows(self):
        self.assertTrue(self.verify(self.row("Sending"), self.row(number=4), self.row(), self.row()))
        self.assertEqual(self.reads, 4)
        self.assertEqual(self.adapter.effect, "history")

    def test_unnamed_send_rechecks_editor_content_and_destination_after_capture(self):
        self.adapter.use_current = True
        self.field.CurrentValue = self.adapter.draft
        self.enterContext(patch.object(tg, "search_field", return_value=(None, None, None)))
        self.enterContext(patch.object(tg, "primary_controls", return_value=[]))
        self.enterContext(patch.object(tg, "item", return_value="send"))
        for change in ("none", "editor", "text", "voice", "button", "invoke"):
            with self.subTest(change=change):
                self.adapter.send_owner = None
                button = Mock(CurrentName="", CurrentProcessId=88, CurrentControlType=50000)
                button.GetCurrentPropertyValue.return_value = True
                button.GetRuntimeId.return_value = (12,)
                editor = SimpleNamespace(**vars(self.editor))
                self.field.CurrentValue = self.adapter.draft
                def swap(*args):
                    if change == "editor":
                        editor.GetRuntimeId = lambda: (11,)
                    if change == "text":
                        self.field.CurrentValue = "Заменённый текст"
                    if change == "voice":
                        button.CurrentName = "Записать голосовое сообщение"
                    if change == "button":
                        button.GetRuntimeId.return_value = (13,)
                    if change == "invoke":
                        button.GetCurrentPropertyValue.return_value = False
                    return ((35,), (36,))
                owner = ((35,), (36,)) if change != "invoke" else None
                with (patch.object(tg, "composer_identity", return_value=owner),
                        patch.object(tg, "visible_class", side_effect=[[editor], [button], [editor], [button]]),
                        patch.object(tg, "unnamed_send", side_effect=swap)):
                    result = list(self.adapter.items(self.window))
                self.assertEqual(result, [(button, "send")] if change == "none" else [])

    def test_unnamed_send_cannot_move_to_new_chat_between_observations(self):
        self.adapter.use_current = True
        self.field.CurrentValue = self.adapter.draft
        self.enterContext(patch.object(tg, "search_field", return_value=(None, None, None)))
        self.enterContext(patch.object(tg, "primary_controls", return_value=[]))
        self.enterContext(patch.object(tg, "item", return_value="send"))
        button = Mock(CurrentName="", CurrentProcessId=88, CurrentControlType=50000)
        button.GetRuntimeId.return_value = (12,)
        for chat in (36, 40):
            owner = ((35,), (chat,))
            with (patch.object(tg, "composer_identity", return_value=owner),
                  patch.object(tg, "visible_class", side_effect=[[self.editor], [button]]*2),
                  patch.object(tg, "unnamed_send", return_value=owner)):
                if chat == 36:
                    self.assertEqual(list(self.adapter.items(self.window)), [(button, "send")])
                else:
                    with self.assertRaisesRegex(RuntimeError, "Изменился диалог"):
                        list(self.adapter.items(self.window))

    def test_named_send_pins_original_owner_even_if_label_disappears(self):
        self.adapter.use_current = True
        self.field.CurrentValue = self.adapter.draft
        self.enterContext(patch.object(tg, "search_field", return_value=(None, None, None)))
        self.enterContext(patch.object(tg, "primary_controls", return_value=[]))
        self.enterContext(patch.object(tg, "item", return_value="send"))
        button = Mock(CurrentName="Отправить", CurrentProcessId=88, CurrentControlType=50000)
        button.GetRuntimeId.return_value = (12,)
        for label, chat in (("Отправить", 36), ("Отправить", 40), ("", 40)):
            button.CurrentName = label
            owner = ((35,), (chat,))
            with (patch.object(tg, "composer_identity", return_value=owner),
                  patch.object(tg, "visible_class", side_effect=[[self.editor], [button]]*2),
                  patch.object(tg, "unnamed_send", return_value=owner)):
                if chat == 36:
                    self.assertEqual(list(self.adapter.items(self.window)), [(button, "send")])
                else:
                    with self.assertRaisesRegex(RuntimeError, "Изменился диалог"):
                        list(self.adapter.items(self.window))

    def test_failure_overrides_timestamp(self):
        for row in (self.row("Ошибка отправки"), self.row(when="Failed"), self.row("Not sent")):
            with self.assertRaisesRegex(InputSent, "ошибке отправки"):
                self.verify(row, row)
            self.assertIsNone(self.adapter.effect)
            self.assertEqual(self.adapter.draft, "Проверка")

    def test_draft_reappearing_during_final_history_read_blocks_success(self):
        samples = iter((self.row(), self.row()))
        def read(window):
            if self.reads == 2:
                self.field.CurrentValue = self.adapter.draft
            return next(samples)
        self.tail.side_effect = read
        with patch.object(tg, "mark") as mark, self.assertRaisesRegex(InputSent, "не подтверждено"):
            self.verify(None, None)
        self.assertEqual(self.field.CurrentValue, self.adapter.draft)
        self.assertIsNone(self.adapter.effect)
        self.assertEqual([c.args[0] for c in mark.call_args_list], ["history_candidate", "history_draft"])

    def test_lost_editor_does_not_imply_restored_draft(self):
        tg.visible_class.side_effect = [[self.editor], [self.editor], []]
        with patch.object(tg, "mark") as mark, self.assertRaisesRegex(InputSent, "не подтверждено"):
            self.verify(self.row(), self.row())
        self.assertEqual([c.args[0] for c in mark.call_args_list], ["history_candidate", "history_editor"])

    def test_explicit_error_with_restored_draft_is_reported_without_retyping(self):
        self.field.CurrentValue = self.adapter.draft
        with self.assertRaisesRegex(InputSent, "ошибке отправки"):
            self.verify(self.row("Failed"), self.row("Failed"))
        self.assertEqual(self.field.CurrentValue, "Проверка")
        self.assertIsNone(self.adapter.effect)

    def test_temporarily_unavailable_tail_waits_only_before_submit(self):
        self.tail.side_effect = [None, None, ((1,), (2,), None)]
        def poll(snapshot, reason, seconds):
            self.assertEqual(seconds, 1.5)
            return snapshot() or snapshot()
        with patch.object(tg, "wait_for", side_effect=poll):
            self.adapter.before_submit(self.window)
        self.assertEqual(self.adapter.baseline, ((1,), (2,)))
        self.assertEqual(self.tail.call_count, 3)

    def test_unobservable_history_does_not_allow_blind_send(self):
        self.tail.return_value = None
        def timeout(check, reason, seconds):
            self.assertIsNone(check())
            raise RuntimeError(reason)
        with patch.object(tg, "wait_for", side_effect=timeout), self.assertRaisesRegex(RuntimeError, "не начиналась"):
            self.adapter.before_submit(self.window)
        with self.assertRaisesRegex(RuntimeError, "не начиналась"):
            self.adapter.check_before_submit(self.window)
        self.assertIsNone(self.adapter.baseline)
        self.assertEqual(self.adapter.draft, "Проверка")

    def test_queue_is_not_success(self):
        for row in (self.row("Pending"), self.row(when="Отправляется…"), self.row("В очереди")):
            with self.assertRaisesRegex(InputSent, "ещё отправляет"):
                self.verify(row, row, row)
            self.assertIsNone(self.adapter.effect)

    def test_other_sender_draft_or_unknown_state_is_not_success(self):
        for row in (self.row(author="Другой", when="Sent at 12:00"), self.row(text="Другой текст"),
                    self.row("unrecognized"), self.row(number=2), None):
            with self.assertRaisesRegex(InputSent, "не подтверждено"):
                self.verify(row, row)
        self.field.CurrentValue = "Восстановленный черновик"
        with self.assertRaisesRegex(InputSent, "не подтверждено"):
            self.verify(self.row(), self.row())
        self.assertIsNone(self.adapter.effect)

    def test_account_change_invalidates_history(self):
        self.caption.return_value = "Избранное @ Другой"
        with self.assertRaisesRegex(InputSent, "Получатель изменился"):
            self.verify(self.row(author="Другой"), self.row(author="Другой"))
        self.tail.assert_not_called()

    def test_account_change_before_submit_blocks_click(self):
        self.caption.return_value = "Избранное @ Другой"
        with self.assertRaisesRegex(RuntimeError, "Аккаунт"):
            self.adapter.check_before_submit(self.window)
        self.tail.assert_not_called()

    def test_account_change_between_polls(self):
        self.caption.side_effect = ["Избранное @ Автор", "Избранное @ Автор", "Избранное @ Другой"]
        with self.assertRaisesRegex(InputSent, "Получатель изменился"):
            self.verify(self.row(), self.row())
        self.tail.assert_called_once()

    def test_unread_count_is_not_an_account_change(self):
        self.caption.return_value = "Избранное @ Автор (2)"
        self.assertTrue(self.verify(self.row(), self.row()))

    def test_intermediate_disappearance_resets_confirmation(self):
        with self.assertRaisesRegex(InputSent, "не подтверждено"):
            self.verify(self.row(), None, self.row())
        self.assertIsNone(self.adapter.effect)

    def private_dialog(self):
        self.adapter.contact = "контакт"
        self.caption.return_value = "Контакт @ Автор"
        self.adapter.before_submit(self.window)
        self.adapter.check_before_submit(self.window)
        self.tail.reset_mock()

    def test_receipt_or_reaction_change_keeps_the_same_outgoing_identity(self):
        self.private_dialog()
        sent = self.row(author="Не просмотрено\nМеня", when="Отправлено в 2:01")
        reacted = self.row(author="Просмотрено\nМеня", when="Отправлено изменено в 2:01\nРеакции: 👀")
        self.assertTrue(self.verify(sent, reacted))
        self.assertEqual(self.reads, 2)
        self.assertEqual(self.adapter.effect, "history")

    def test_private_history_rejects_received_malformed_and_changed_messages(self):
        self.private_dialog()
        for author, text, when in (
            ("Просмотрено\nКонтакт", "Проверка", "Отправлено в 2:01"),
            ("Просмотрено\nМеня", "Проверка", "Получено в 2:01"),
            ("Просмотрено\nМеня", "Проверка!", "Отправлено в 2:01"),
            ("Не просмотрено\nМеня", "Проверка", "Отправлено в 24:10"),
            ("В обработке\nМеня", "Проверка", "Отправлено в 2:01"),
            ("Просмотрено\nМеня", "Проверка", "Отправлено в 2:01\nОтвет"),
            ("Просмотрено\nМеня", "Проверка", "Отправлено в 2:01\nРеакции: 👀\nТекст"),
        ):
            row = self.row(author=author, text=text, when=when)
            with self.subTest(row=row), self.assertRaisesRegex(InputSent, "не подтверждено"):
                self.verify(row, row)
            self.assertIsNone(self.adapter.effect)

    def test_incoming_reply_above_new_outgoing_message(self):
        self.private_dialog()
        sent = self.row(author="Просмотрено\nМеня", when="Отправлено в 2:01")[2]
        sent.GetRuntimeId = lambda: (3,)
        sent.CurrentControlType, sent.CurrentProcessId, sent.CurrentIsOffscreen = 50007, 88, False
        old = SimpleNamespace(GetRuntimeId=lambda: (2,))
        self.automation.RawViewWalker.GetPreviousSiblingElement.side_effect = lambda n: old if n is sent else sent
        reply = self.row(author="Контакт", when="Получено в 2:01", number=4)
        self.assertTrue(self.verify(reply, reply))
        self.assertEqual(self.adapter.effect, "history")

    def test_duplicate_lost_baseline_or_changed_panel_never_confirms(self):
        self.private_dialog()
        row = self.row(author="Просмотрено\nМеня", when="Отправлено в 2:01", number=4)
        duplicate = self.row(author="Не просмотрено\nМеня", when="Отправлено в 2:01")[2]
        duplicate.GetRuntimeId = lambda: (3,)
        duplicate.CurrentControlType, duplicate.CurrentProcessId, duplicate.CurrentIsOffscreen = 50007, 88, False
        old = SimpleNamespace(GetRuntimeId=lambda: (2,))
        walk = self.automation.RawViewWalker.GetPreviousSiblingElement
        for previous, panel in ((duplicate, (1,)), (None, (1,)), (old, (9,))):
            walk.side_effect = lambda n: old if n is duplicate else previous
            sample = (panel, *row[1:])
            with self.assertRaisesRegex(InputSent, "не подтверждено"):
                self.verify(sample, sample)
            self.assertIsNone(self.adapter.effect)
            self.assertEqual(self.adapter.draft, "Проверка")

    def test_outgoing_duplicate_with_unclear_status_blocks_both_orders(self):
        self.private_dialog()
        old = SimpleNamespace(GetRuntimeId=lambda: (2,))
        walk = self.automation.RawViewWalker.GetPreviousSiblingElement
        for statuses in (("Unclear", ""), ("", "Unclear")):
            row, previous = [self.row(status, author="Просмотрено\nМеня", when="Отправлено в 2:01", number=number)
                             for number, status in zip((4, 3), statuses)]
            node = previous[2]
            node.GetRuntimeId = lambda: (3,)
            node.CurrentControlType, node.CurrentProcessId, node.CurrentIsOffscreen = 50007, 88, False
            walk.side_effect = lambda n: old if n is node else node
            with self.subTest(statuses=statuses), self.assertRaisesRegex(InputSent, "не подтверждено"):
                self.verify(row, row)
            self.assertIsNone(self.adapter.effect)


class TelegramSendFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.window = SimpleNamespace(hwnd=55, pid=88, root=object(), verify=Mock())
        self.source = tg.Telegram()
        self.text = "Проверка"
        self.task = SimpleNamespace(confirmation="auto", goal="Отправь в открытый чат Контакт: «Проверка»")
        self.plan = [sky_pointer.InputStep(action="select", target="chat", text="@current"),
                     sky_pointer.InputStep(action="fill", target="message", text=self.text),
                     sky_pointer.InputStep(action="submit", target="send")]
        self.editor = SimpleNamespace(CurrentName="Сообщение", CurrentIsPassword=False, CurrentIsOffscreen=False,
                                      CurrentProcessId=88, GetRuntimeId=lambda: (10,))
        self.field = SimpleNamespace(CurrentValue="")
        self.button = Mock(CurrentName="Отправить", CurrentIsOffscreen=False, CurrentIsEnabled=True, CurrentIsPassword=False)
        self.button.GetRuntimeId.return_value = (11,)
        self.button.GetCurrentPropertyValue.return_value = True
        self.invoke = self.button.GetCurrentPattern.return_value.QueryInterface.return_value.Invoke
        self.send = sky_controls.Item("button", "Отправить", (11,), (), "Отправить", "", True)
        self.input = sky_controls.Item("textbox", "Сообщение", (10,), (), "Сообщение", "empty", True)
        self.report = dict(steps=[], calls=[])
        self.writes = []
        self.observations = 0
        self.status = ""
        self.caption = "Контакт @ Автор"
        self.online = True
        self.active = True
        self.ready_at = 3
        self.reads = 0
        self.enterContext(patch.object(sky_controls, "adapter", return_value=self.source))
        self.enterContext(patch.object(sky_controls, "observe", side_effect=self.observe))
        self.enterContext(patch.object(sky_controls, "controls", return_value=[(self.button, self.send)]))
        self.owner = ((6,), (3,))
        self.enterContext(patch.object(tg, "composer_identity", return_value=self.owner))
        self.enterContext(patch.object(sky_controls, "NativeInput"))
        for module in (sky_direct, tg, sky_controls):
            self.enterContext(patch.object(module, "title", side_effect=lambda hwnd: self.caption))
        self.enterContext(patch.object(tg, "visible_class", return_value=[self.editor]))
        self.enterContext(patch.object(tg, "value_of", return_value=self.field))
        self.enterContext(patch.object(tg, "history_tail", side_effect=self.tail))
        walker = self.enterContext(patch.object(tg, "automation")).RawViewWalker
        walker.GetPreviousSiblingElement.return_value.GetRuntimeId.return_value = (2,)
        self.enterContext(patch.object(tg, "wait_for", side_effect=self.poll))

    def observe(self, window, valid, source):
        if not source.draft:
            return [self.input]
        self.observations += 1
        if self.observations < self.ready_at:
            return []
        source.send_owner = self.owner
        return [self.send]

    def tail(self, window):
        if not self.invoke.called:
            return (1,), (2,), None
        self.reads += 1
        if self.reads < 3 or not self.online:
            return (1,), (2,), None
        self.field.CurrentValue = ""
        return TelegramObservationTests.row(self.status, author="Не просмотрено\nМеня", when="Отправлено в 2:02")

    def poll(self, check, reason, seconds):
        self.assertEqual(seconds, 8)
        for _ in range(6):
            if check():
                return True
        raise RuntimeError(reason)

    async def worker(self, func, *args):
        if func is sky_controls.execute and args[3].action == "fill":
            self.writes.append(args[3].text)
            self.field.CurrentValue = args[3].text
            return dict(source="synthetic")
        return func(*args)

    async def submit(self):
        await sky_direct.run(self.task, self.window, self.report, self.worker, None, lambda: self.active, self.plan, None)

    async def test_delayed_button_and_history_one_write_one_invoke(self):
        await self.submit()
        self.assertEqual(self.writes, [self.text])
        self.invoke.assert_called_once()
        self.assertEqual(self.observations, 3)
        self.assertEqual(self.reads, 5)
        self.assertEqual(self.report["effect"], "history")
        self.assertTrue(self.report["verified"])

    async def test_offline_with_restored_draft_never_resends(self):
        self.online = False
        with self.assertRaisesRegex(InputSent, "не подтверждено"):
            await self.submit()
        self.invoke.assert_called_once()
        self.assertEqual(self.writes, [self.text])
        self.assertEqual(self.field.CurrentValue, self.text)
        self.assertFalse(self.report.get("verified"))

    async def test_invoke_failure_does_not_fall_back_to_click(self):
        self.invoke.side_effect = tg.COMError(-1, "refused", None)
        with self.assertRaisesRegex(InputSent, "Не повторяйте"):
            await self.submit()
        self.invoke.assert_called_once()
        sky_controls.NativeInput.return_value.__enter__.return_value.click.assert_not_called()
        self.assertEqual(self.field.CurrentValue, self.text)
        self.assertFalse(self.report.get("verified"))

    async def test_chat_switch_during_button_wait_cancels_submit(self):
        def change(window, valid, source):
            result = self.observe(window, valid, source)
            if self.observations == 2:
                self.caption = "Другой @ Автор"
            return result
        sky_controls.observe.side_effect = change
        with self.assertRaisesRegex(RuntimeError, "Контекст изменился"):
            await self.submit()
        self.invoke.assert_not_called()
        self.assertEqual(self.writes, [self.text])
        self.assertFalse(self.report.get("verified"))

    async def test_stop_during_button_wait_preserves_draft(self):
        def stop(window, valid, source):
            result = self.observe(window, valid, source)
            if self.observations == 2:
                self.active = False
            return result
        sky_controls.observe.side_effect = stop
        with self.assertRaisesRegex(RuntimeError, "остановлена"):
            await self.submit()
        self.invoke.assert_not_called()
        self.assertEqual(self.field.CurrentValue, self.text)
        self.assertFalse(self.report.get("verified"))


class TelegramSendButtonTests(unittest.TestCase):
    def setUp(self):
        self.icon = Image.new("RGB", (44, 46), "#20272b")
        self.draw = ImageDraw.Draw(self.icon)

    def arrow(self):
        self.draw.polygon([(12, 13), (31, 22), (31, 23), (12, 32), (13, 24), (23, 23),
                           (23, 22), (13, 21)], fill="#66b0e8")

    def test_arrow_distinct_from_record_edit_and_empty(self):
        self.assertFalse(tg.send_arrow(self.icon))
        self.draw.ellipse((12, 13, 31, 32), fill="white")
        self.assertFalse(tg.send_arrow(self.icon))
        self.draw.rectangle((0, 0, 43, 45), fill="white")
        self.draw.line([(13, 22), (19, 28), (32, 13)], fill="blue", width=3)
        self.assertFalse(tg.send_arrow(self.icon))
        self.draw.rectangle((0, 0, 43, 45), fill="white")
        self.arrow()
        self.assertTrue(tg.send_arrow(self.icon))
        self.assertFalse(tg.send_arrow(self.icon.transpose(Image.Transpose.FLIP_LEFT_RIGHT)))

    def test_button_must_belong_to_current_composer_and_support_invoke(self):
        self.arrow()
        editor, button, field, panel, other, chat = (Mock() for _ in range(6))
        button.CurrentControlType = 50000
        button.CurrentProcessId = 12
        button.GetCurrentPropertyValue.return_value = True
        panel.GetRuntimeId.return_value = (1,)
        other.GetRuntimeId.return_value = (2,)
        chat.CurrentClassName = "class HistoryView::ChatWidget"
        chat.GetRuntimeId.return_value = (3,)
        parents = {editor: field, field: panel, button: panel, panel: chat}
        window = Mock(pid=12)
        box = (100, 100, 144, 146)
        window.capture.return_value = box, self.icon
        window.client_box.return_value = box
        with patch.object(tg, "automation") as automation, patch.object(tg, "bounds", return_value=box):
            automation.ControlViewWalker.GetParentElement.side_effect = parents.get
            self.assertTrue(tg.unnamed_send(window, editor, button))
            parents[field] = other
            self.assertFalse(tg.unnamed_send(window, editor, button))
            parents[field] = panel
            button.GetCurrentPropertyValue.return_value = False
            self.assertFalse(tg.unnamed_send(window, editor, button))
            window.capture.assert_called_once()
            button.GetCurrentPropertyValue.return_value = True
            def swap_parent():
                parents[button] = other
                return box, self.icon
            window.capture.side_effect = swap_parent
            self.assertFalse(tg.unnamed_send(window, editor, button))
            parents[button] = panel
            def swap_chat():
                chat.GetRuntimeId.return_value = (4,)
                return box, self.icon
            window.capture.side_effect = swap_chat
            self.assertFalse(tg.unnamed_send(window, editor, button))
