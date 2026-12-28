from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from . import sky_controls, sky_direct, sky_pointer, sky_telegram as tg
from .win_ui import InputSent


class MediaNode:
    def __init__(self, number, name, parent=None, *, label="", role=None):
        self.runtime = (number,)
        self.parent = parent
        self.children = []
        if parent:
            parent.children.append(self)
        self.CurrentClassName = "class " + name
        self.CurrentName = label
        self.CurrentControlType = role if role is not None else tg.uia.UIA_PaneControlTypeId
        self.CurrentNativeWindowHandle = 0
        self.CurrentProcessId = 88
        self.CurrentIsOffscreen = False
        self.CurrentIsEnabled = True
        self.CurrentIsPassword = False
        self.CurrentBoundingRectangle = SimpleNamespace(left=150, top=5, right=180, bottom=35)
        self.dialog = False
        self.value = SimpleNamespace(CurrentIsReadOnly=False)

    def GetRuntimeId(self):
        return self.runtime

    def GetCurrentPropertyValue(self, prop):
        if prop == tg.uia.UIA_IsValuePatternAvailablePropertyId:
            return True
        if prop == tg.uia.UIA_IsDialogPropertyId:
            return self.dialog
        raise AssertionError("Unexpected UIA property")

    def GetCurrentPattern(self, pattern):
        if pattern != tg.uia.UIA_ValuePatternId:
            raise AssertionError("Unexpected UIA pattern")
        return SimpleNamespace(QueryInterface=lambda _: self.value) if self.value is not None else None

    def FindAll(self, scope, condition):
        nodes = list(self.children)
        if scope == tg.uia.TreeScope_Descendants:
            for node in nodes:
                nodes.extend(node.children)
        elif scope != tg.uia.TreeScope_Children:
            raise AssertionError("Unexpected UIA scope")
        if condition is not None:
            prop, name = condition
            if prop != tg.uia.UIA_ClassNamePropertyId:
                raise AssertionError("Unexpected UIA filter")
            nodes = [node for node in nodes if node.CurrentClassName == name]
        return SimpleNamespace(Length=len(nodes), GetElement=nodes.__getitem__)


class TelegramMediaLayerTests(unittest.TestCase):
    def setUp(self):
        uia = tg.uia
        self.root = MediaNode(1, "MainWindow")
        self.root.CurrentNativeWindowHandle = 55
        self.window = SimpleNamespace(hwnd=55, pid=88, identity=self.root.runtime, root=self.root,
                                      info={"app": "Telegram.exe"}, verify=Mock(),
                                      client_box=lambda: (0, 0, 200, 200))
        self.shell = MediaNode(13, "Ui::RpWidget", self.root, role=uia.UIA_GroupControlTypeId)
        host = MediaNode(14, "Ui::RpWidget", self.shell, role=uia.UIA_GroupControlTypeId)
        self.stack = MediaNode(2, "Ui::LayerStackWidget", host)
        self.background = MediaNode(15, "Ui::LayerStackWidget::BackgroundWidget", self.stack)
        self.layer = MediaNode(3, "Info::LayerWidget", self.stack)
        self.wrap = MediaNode(4, "Info::WrapWidget", self.layer)
        self.bar = MediaNode(5, "Info::TopBar", self.wrap)
        self.media = MediaNode(6, "Info::Media::Widget", self.wrap)
        MediaNode(16, "Ui::FadeShadow", self.wrap, role=uia.UIA_GroupControlTypeId)
        self.search_wrap = MediaNode(7, "Ui::InputField", self.media, role=uia.UIA_EditControlTypeId)
        holder = MediaNode(17, "Ui::InputField", self.search_wrap, role=uia.UIA_EditControlTypeId)
        self.search = MediaNode(8, "Ui::InputField::Inner", holder, label="Поиск", role=uia.UIA_EditControlTypeId)
        self.search.value = SimpleNamespace(CurrentIsReadOnly=False, CurrentValue="")
        back_wrap = MediaNode(18, "Ui::FadeWrap<class Ui::IconButton>", self.bar, role=uia.UIA_GroupControlTypeId)
        close_wrap = MediaNode(19, "Ui::FadeWrap<class Ui::IconButton>", self.bar, role=uia.UIA_GroupControlTypeId)
        self.back = MediaNode(9, "Ui::IconButton", back_wrap, label="Назад", role=uia.UIA_ButtonControlTypeId)
        self.close = MediaNode(10, "Ui::IconButton", close_wrap, label="Закрыть панель", role=uia.UIA_ButtonControlTypeId)
        MediaNode(21, "Ui::FadeWrap<class Ui::FlatLabel>", self.bar, role=uia.UIA_GroupControlTypeId)
        MediaNode(22, "Ui::FadeWrap<class Ui::RpWidget>", self.bar, role=uia.UIA_GroupControlTypeId)
        scroll = MediaNode(23, "Ui::ScrollArea", self.media, role=uia.UIA_GroupControlTypeId)
        viewport = MediaNode(27, "QWidget", scroll, role=uia.UIA_GroupControlTypeId)
        padding = MediaNode(28, "Ui::PaddingWrap<class Ui::RpWidget>", viewport, role=uia.UIA_GroupControlTypeId)
        inner = MediaNode(24, "Info::Media::InnerWidget", padding, role=uia.UIA_GroupControlTypeId)
        MediaNode(25, "Info::Media::ListWidget", inner, label="Синтетическое содержимое",
                  role=uia.UIA_GroupControlTypeId)
        MediaNode(26, "Ui::FlatLabel", inner, role=uia.UIA_TextControlTypeId)
        MediaNode(29, "Ui::FixedHeightWidget", inner, role=uia.UIA_GroupControlTypeId)
        MediaNode(30, "Ui::PlainShadow", inner, role=uia.UIA_GroupControlTypeId)
        behind = MediaNode(12, "UnrelatedEditor", self.root, role=uia.UIA_EditControlTypeId)
        behind.value = SimpleNamespace(CurrentIsReadOnly=False, CurrentValue="Чужой черновик")
        automation = SimpleNamespace(ElementFromHandle=lambda hwnd: self.root if hwnd == 55 else None,
                                     CreateTrueCondition=lambda: None,
                                     CreatePropertyCondition=lambda prop, val: (prop, val),
                                     RawViewWalker=SimpleNamespace(GetParentElement=lambda node: node.parent))
        self.enterContext(patch.object(tg, "automation", automation))

    def test_only_the_close_button_is_returned_for_verified_media(self):
        for names in (("Назад", "Закрыть панель", "Поиск"), ("Back", "Close panel", "Search")):
            with self.subTest(names=names):
                self.back.CurrentName, self.close.CurrentName, self.search.CurrentName = names
                element, result = tg.blocking_media_close(self.window)
                self.assertIs(element, self.close)
                self.assertEqual((result.role, result.label, result.public, result.state, result.review),
                                 ("button", names[1], names[1], "dismiss_layer", False))
                self.assertEqual(result.rect, (150, 5, 180, 35))
                self.assertEqual(result.runtime, self.close.runtime)
                self.assertEqual(len(result.fingerprint), 32)

    def test_fingerprint_binds_the_layer_panel_and_empty_search(self):
        first = tg.blocking_media_close(self.window)[1]
        self.assertEqual(first, tg.blocking_media_close(self.window)[1])
        for node in (self.shell, self.stack, self.background, self.layer, self.wrap, self.bar,
                     self.media, self.search_wrap, self.search):
            with self.subTest(node=node.CurrentClassName):
                with patch.object(node, "runtime", (101,)):
                    self.assertNotEqual(first.fingerprint, tg.blocking_media_close(self.window)[1].fingerprint)

    def test_no_visible_layer_returns_none(self):
        self.stack.CurrentIsOffscreen = True
        self.assertIsNone(tg.blocking_media_close(self.window))

    def test_foreign_or_nested_layer_does_not_expose_close(self):
        for parent, name in ((self.root, "Ui::LayerStackWidget"), (self.stack, "Ui::BoxLayer"),
                             (self.wrap, "Ui::BoxContent"), (self.media, "Ui::LayerStackWidget"),
                             (self.media, "Ui::ConfirmBox"), (self.media, "Info::Media::Widget")):
            with self.subTest(parent=parent.CurrentClassName, name=name):
                node = MediaNode(20, name, parent, label="Личные данные")
                try:
                    with self.assertRaises(RuntimeError) as raised:
                        tg.blocking_media_close(self.window)
                    self.assertNotIn("Личные данные", str(raised.exception))
                finally:
                    parent.children.remove(node)

    def test_nonempty_or_unreadable_search_does_not_expose_close(self):
        for value in (None, SimpleNamespace(CurrentIsReadOnly=True, CurrentValue=""),
                      SimpleNamespace(CurrentIsReadOnly=False, CurrentValue=None),
                      SimpleNamespace(CurrentIsReadOnly=False, CurrentValue=" "),
                      SimpleNamespace(CurrentIsReadOnly=False, CurrentValue="Человек")):
            with self.subTest(value=value), patch.object(self.search, "value", value):
                with self.assertRaisesRegex(RuntimeError, "Поле поиска") as raised:
                    tg.blocking_media_close(self.window)
                self.assertNotIn("Человек", str(raised.exception))

    def test_extra_editor_or_generic_confirmation_blocks_even_with_empty_search(self):
        for variant in ("edit", "other_search_wrapper", "custom", "combo", "dialog", "duplicate_runtime"):
            with self.subTest(variant=variant):
                role = {"edit": tg.uia.UIA_EditControlTypeId, "other_search_wrapper": tg.uia.UIA_EditControlTypeId,
                        "custom": tg.uia.UIA_CustomControlTypeId,
                        "combo": tg.uia.UIA_ComboBoxControlTypeId}.get(variant, tg.uia.UIA_PaneControlTypeId)
                name = "Ui::InputField" if variant == "other_search_wrapper" else "ExtraControl"
                node = MediaNode(20, name, self.media, role=role)
                node.dialog = variant == "dialog"
                if variant == "duplicate_runtime":
                    node.runtime = self.search.runtime
                try:
                    with self.assertRaises(RuntimeError):
                        tg.blocking_media_close(self.window)
                finally:
                    self.media.children.remove(node)

    def test_wrong_window_and_unusable_close_are_refused(self):
        for target, attr, value in ((self.root, "CurrentClassName", "class ForeignWindow"),
                                    (self.root, "CurrentNativeWindowHandle", 97),
                                    (self.stack, "CurrentProcessId", 97),
                                    (self.shell, "CurrentClassName", "class ForeignWrapper"),
                                    (self.close, "CurrentName", "Закрыть"),
                                    (self.close, "CurrentIsEnabled", False),
                                    (self.close, "CurrentBoundingRectangle",
                                     SimpleNamespace(left=220, top=5, right=250, bottom=35))):
            with self.subTest(attr=attr), patch.object(target, attr, value):
                with self.assertRaises(RuntimeError):
                    tg.blocking_media_close(self.window)

    def test_items_exposes_only_media_close_during_recipient_lookup(self):
        agent = tg.Telegram()
        agent.terms = ("Вымышленный получатель",)
        with patch.object(tg, "search_field") as chat_search:
            found = list(agent.items(self.window))
        chat_search.assert_not_called()
        self.assertEqual(found, [tg.blocking_media_close(self.window)])

    def test_items_waits_until_empty_stack_or_background_is_gone(self):
        agent = tg.Telegram()
        agent.terms = ("Вымышленный получатель",)
        ordinary = object()
        for children in ([], [self.background]):
            with self.subTest(children=len(children)), patch.object(self.stack, "children", children):
                with self.assertRaises(tg.MediaTransition):
                    tg.blocking_media_close(self.window)
                with patch.object(tg, "search_field") as main_search:
                    self.assertEqual(list(agent.items(self.window)), [])
                main_search.assert_not_called()
        self.stack.CurrentIsOffscreen = True
        with (patch.object(tg, "search_field", return_value=(None, ordinary, SimpleNamespace(CurrentValue=""))),
              patch.object(tg, "item", return_value="ordinary")):
            self.assertEqual(list(agent.items(self.window)), [(ordinary, "ordinary")])

    def test_background_with_foreign_content_is_not_a_transition(self):
        self.stack.children = [self.background]
        MediaNode(20, "Ui::BoxLayer", self.background)
        with self.assertRaises(RuntimeError) as raised:
            tg.blocking_media_close(self.window)
        self.assertNotIsInstance(raised.exception, tg.MediaTransition)

    def test_late_custom_editor_or_popup_blocks_previously_recognized_panel(self):
        for kind in ("custom", "popup"):
            with self.subTest(kind=kind):
                self.assertIs(tg.blocking_media_close(self.window)[0], self.close)
                box = self.window.client_box
                added = []

                def add_content_after_initial_observation():
                    if kind == "custom":
                        node = MediaNode(40, "CustomEditor", self.media, role=tg.uia.UIA_CustomControlTypeId)
                        node.value = SimpleNamespace(CurrentIsReadOnly=False, CurrentValue="Синтетический черновик")
                    else:
                        node = MediaNode(40, "Ui::Popup", self.media, role=tg.uia.UIA_GroupControlTypeId)
                        MediaNode(41, "Ui::IconButton", node, label="Save", role=tg.uia.UIA_ButtonControlTypeId)
                    added.append(node)
                    return box()

                with patch.object(self.window, "client_box", side_effect=add_content_after_initial_observation):
                    with self.assertRaises(RuntimeError) as raised:
                        tg.blocking_media_close(self.window)
                self.assertNotIsInstance(raised.exception, tg.MediaTransition)
                self.assertNotIn("Синтетический черновик", str(raised.exception))
                self.assertEqual(len(added), 1)
                self.media.children.remove(added[0])

    def test_items_waits_when_layer_disappears_during_observation(self):
        agent = tg.Telegram()
        agent.terms = ("Вымышленный получатель",)
        box = self.window.client_box

        def remove_layer_after_initial_observation():
            self.stack.children = [self.background]
            return box()

        with (patch.object(self.window, "client_box", side_effect=remove_layer_after_initial_observation),
              patch.object(tg, "search_field") as main_search):
            self.assertEqual(list(agent.items(self.window)), [])
        main_search.assert_not_called()

    def test_items_propagates_unknown_modal_without_reading_controls_behind_it(self):
        agent = tg.Telegram()
        agent.terms = ("Вымышленный получатель",)
        MediaNode(20, "Ui::BoxLayer", self.stack)
        with patch.object(tg, "search_field") as chat_search, self.assertRaises(RuntimeError):
            list(agent.items(self.window))
        chat_search.assert_not_called()

    def test_items_keeps_normal_path_without_layer_or_outside_lookup_state(self):
        ordinary = object()
        for terms, contact, current, no_layer in ((("Поиск",), "", False, True),
                                                  ((), "", False, False),
                                                  (("Поиск",), "Контакт", False, False),
                                                  (("Поиск",), "", True, False)):
            with self.subTest(terms=terms, contact=contact, current=current, no_layer=no_layer):
                agent = tg.Telegram()
                agent.terms, agent.contact, agent.use_current = terms, contact, current
                self.stack.CurrentIsOffscreen = no_layer
                with (patch.object(tg, "blocking_media_close", wraps=tg.blocking_media_close) as blocker,
                      patch.object(tg, "search_field", return_value=(None, ordinary, SimpleNamespace(CurrentValue=""))),
                      patch.object(tg, "chat_title", return_value="Другой чат"),
                      patch.object(tg, "message_editors", return_value=[]),
                      patch.object(tg, "item", return_value="ordinary")):
                    self.assertEqual(list(agent.items(self.window)), [(ordinary, "ordinary")])
                self.assertEqual(blocker.call_count, int(no_layer))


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
