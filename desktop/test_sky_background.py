import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from .sky_background import BackgroundBlocked, BackgroundUnsupported, Target, _WindowsUIA, open_background


class Element:
    def __init__(self, control_type=50004, name="Test field"):
        self.runtime = (42, 7)
        self.CurrentAutomationId = "fixture"
        self.CurrentProcessId = 31
        self.CurrentControlType = control_type
        self.CurrentName = name
        self.CurrentIsPassword = False
        self.CurrentIsOffscreen = False
        self.CurrentIsEnabled = True
        self.owner = 21

    def GetRuntimeId(self):
        return self.runtime


class Pattern:
    def __init__(self, element):
        self.element = element
        self.calls = []
        self.CurrentValue = ""
        self.CurrentIsReadOnly = False
        self.CurrentToggleState = 0
        self.CurrentIsSelected = False
        self.CurrentExpandCollapseState = 0
        self.change = True
        self.after_write = lambda: None

    def _write(self, operation, value, owner, prop):
        self.calls.append(operation)
        if self.change:
            setattr(owner, prop, value)
        self.after_write()

    def SetValue(self, text):
        self._write("fill", text, self, "CurrentValue")

    def Invoke(self):
        self._write("invoke", "Test complete", self.element, "CurrentName")

    def Toggle(self):
        self._write("toggle", 1 - self.CurrentToggleState, self, "CurrentToggleState")

    def Select(self):
        self._write("select", True, self, "CurrentIsSelected")

    def Expand(self):
        self._write("expand", 1, self, "CurrentExpandCollapseState")

    def Collapse(self):
        self._write("collapse", 0, self, "CurrentExpandCollapseState")


class Automation:
    uia = SimpleNamespace(UIA_EditControlTypeId=50004, UIA_ButtonControlTypeId=50000,
                          UIA_CheckBoxControlTypeId=50002, UIA_ListItemControlTypeId=50007,
                          UIA_RadioButtonControlTypeId=50013, UIA_TreeItemControlTypeId=50024)

    def __init__(self):
        self.identity = (31, (0, 100), 51, (42,), "Fixture")
        self.focus_state = (32, 99, (11, 12))
        self.native_class = "FixtureWindow"
        self.view = "first"
        self.available = True
        self.element = Element()
        self.elements_found = [self.element]
        self.writer = Pattern(self.element)
        self.available_patterns = {"Value", "Invoke", "Toggle", "SelectionItem", "ExpandCollapse"}

    def window(self, hwnd):
        return self.identity, SimpleNamespace(view=self.view)

    def window_class(self, hwnd):
        return self.native_class

    def focus(self):
        return self.focus_state

    def elements(self, root, target):
        return self.elements_found

    def belongs_to_window(self, element, hwnd):
        return element.owner == hwnd

    def pattern(self, element, name):
        if name not in self.available_patterns:
            raise BackgroundUnsupported(f"Missing UIA {name}")
        return self.writer


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.api = Automation()

    @contextmanager
    def bound(self, pid=31):
        with open_background(21, pid, context=lambda root: root.view, expected_context="first",
                             valid=lambda: self.api.available, api=self.api) as window:
            yield window

    def execute(self, operation="fill", *, review=False, **options):
        target = Target.from_element(self.api.element, review=review)
        with self.bound() as window:
            return window.perform(operation, target, **options)

    def test_fill_empty_field_while_another_window_has_focus(self):
        focus = self.api.focus_state
        result = self.execute(text="Synthetic text")
        self.assertEqual(result.status, "verified")
        self.assertTrue(result.input_sent)
        self.assertEqual(self.api.writer.CurrentValue, "Synthetic text")
        self.assertEqual(self.api.writer.calls, ["fill"])
        self.assertEqual(self.api.focus_state, focus)

    def test_chromium_fill_is_rejected_before_set_value_can_move_focus(self):
        self.api.native_class = "Chrome_WidgetWin_1"
        focus = self.api.focus_state
        self.api.writer.after_write = lambda: setattr(self.api, "focus_state", (21, 31, (42, 7)))
        target = Target.from_element(self.api.element, review=False)
        with self.bound() as window:
            for dry_run in (True, False):
                with self.subTest(dry_run=dry_run):
                    result = window.perform("fill", target, text="Synthetic text", dry_run=dry_run)
                    self.assertEqual(result.status, "unsupported")
                    self.assertIn("Chromium", result.reason)
                    self.assertFalse(result.input_sent)
        self.assertEqual(self.api.writer.calls, [])
        self.assertEqual(self.api.writer.CurrentValue, "")
        self.assertEqual(self.api.focus_state, focus)

    def test_dry_run_checks_capability_without_writing(self):
        result = self.execute(text="Synthetic text", dry_run=True)
        self.assertEqual(result.status, "available")
        self.assertFalse(result.input_sent)
        self.assertEqual(self.api.writer.calls, [])

    def test_supported_click_patterns_check_effect_on_the_target(self):
        for operation, control_type in (("invoke", 50000), ("toggle", 50002), ("select", 50007),
                                        ("expand", 50024), ("collapse", 50024)):
            with self.subTest(operation=operation):
                self.api = Automation()
                self.api.element.CurrentControlType = control_type
                options = {}
                if operation == "invoke":
                    options["effect"] = lambda element: element.CurrentName == "Test complete"
                if operation == "collapse":
                    self.api.writer.CurrentExpandCollapseState = 1
                self.assertEqual(self.execute(operation, **options).status, "verified")
                self.assertEqual(self.api.writer.calls, [operation])

    def test_missing_pattern_and_unaddressed_actions_are_unsupported(self):
        self.api.available_patterns.clear()
        for operation in ("fill", "scroll", "click", "focus"):
            with self.subTest(operation=operation):
                self.assertEqual(self.execute(operation, text="Synthetic text").status, "unsupported")
        self.assertEqual(self.api.writer.calls, [])

    def test_invoke_requires_a_local_effect(self):
        self.api.element.CurrentControlType = 50000
        self.assertEqual(self.execute("invoke").status, "unsupported")
        self.assertEqual(self.api.writer.calls, [])

    def test_tab_items_confirmation_labels_and_review_targets_are_unsupported(self):
        self.api.element.CurrentControlType = 50019
        self.assertEqual(self.execute("select").status, "unsupported")
        self.api.element.CurrentControlType = 50000
        self.assertEqual(self.execute("invoke", review=True, effect=lambda element: False).status, "unsupported")
        self.api.element.CurrentName = "Confirm"
        self.assertEqual(self.execute("invoke", effect=lambda element: False).status, "unsupported")
        self.assertEqual(self.api.writer.calls, [])

    def test_password_read_only_and_occupied_fields_are_never_written(self):
        self.api.element.CurrentIsPassword = True
        self.assertEqual(self.execute(text="Synthetic text").status, "unsupported")
        self.api.element.CurrentIsPassword = False
        self.api.writer.CurrentIsReadOnly = True
        self.assertEqual(self.execute(text="Synthetic text").status, "unsupported")
        self.api.writer.CurrentIsReadOnly = False
        self.api.writer.CurrentValue = "Before"
        self.assertEqual(self.execute(text="Synthetic text").status, "blocked")
        self.assertEqual(self.api.writer.calls, [])
        self.assertEqual(self.api.writer.CurrentValue, "Before")

    def test_binding_rejects_another_process(self):
        with self.assertRaises(BackgroundBlocked), self.bound(pid=61):
            self.fail("Bound to a different process")

    def test_window_reuse_and_context_changes_are_blocked_before_mutation(self):
        target = Target.from_element(self.api.element, review=False)
        identity = self.api.identity
        for position, changed in ((0, 99), (1, (0, 101)), (2, 52), (3, (43,)), (4, "Other title")):
            with self.subTest(position=position):
                self.api.identity = identity
                with self.bound() as window:
                    self.api.identity = identity[:position] + (changed,) + identity[position + 1:]
                    result = window.perform("fill", target, text="Synthetic text")
                    self.assertEqual(result.status, "blocked")
                    self.assertFalse(result.input_sent)
        self.api.identity = identity
        with self.bound() as window:
            self.api.view = "another tab"
            self.assertEqual(window.perform("fill", target, text="Synthetic text").status, "blocked")
        self.assertEqual(self.api.writer.calls, [])

    def test_changed_context_during_preflight_cannot_write(self):
        target = Target.from_element(self.api.element, review=False)
        pattern = self.api.pattern

        def change_view(element, name):
            self.api.view = "another tab"
            return pattern(element, name)

        with self.bound() as window:
            self.api.pattern = change_view
            self.assertEqual(window.perform("fill", target, text="Synthetic text").status, "blocked")
        self.assertEqual(self.api.writer.calls, [])

    def test_focus_change_while_reading_pattern_is_detected_before_write(self):
        target = Target.from_element(self.api.element, review=False)
        pattern = self.api.pattern

        def change_focus(element, name):
            self.api.focus_state = (21, 31, (42, 7))
            return pattern(element, name)

        with self.bound() as window:
            self.api.pattern = change_focus
            result = window.perform("fill", target, text="Synthetic text")

        self.assertEqual(result.status, "blocked")
        self.assertIn("Фокус", result.reason)
        self.assertFalse(result.input_sent)
        self.assertEqual(self.api.writer.calls, [])

    def test_element_must_remain_a_unique_descendant_in_the_bound_window(self):
        target = Target.from_element(self.api.element, review=False)
        with self.bound() as window:
            for elements in ([], [self.api.element, self.api.element]):
                self.api.elements_found = elements
                self.assertEqual(window.perform("fill", target, text="Synthetic text").status, "blocked")
            self.api.elements_found = [self.api.element]
            self.api.element.owner = 22
            self.assertEqual(window.perform("fill", target, text="Synthetic text").status, "blocked")
            self.api.element.owner = 21
            self.api.element.CurrentProcessId = 32
            self.assertEqual(window.perform("fill", target, text="Synthetic text").status, "blocked")
        self.assertEqual(self.api.writer.calls, [])

    def test_no_retry_after_provider_error_even_if_effect_occurred(self):
        def fail():
            raise OSError("provider response lost")

        self.api.writer.after_write = fail
        target = Target.from_element(self.api.element, review=False)
        with self.bound() as window:
            result = window.perform("fill", target, text="Synthetic text")
            self.assertEqual(result.status, "unverified")
            self.assertTrue(result.input_sent)
            self.assertEqual(window.perform("fill", target, text="Again").status, "blocked")
        self.assertEqual(self.api.writer.calls, ["fill"])

    def test_no_retry_if_effect_is_unconfirmed(self):
        self.api.writer.change = False
        target = Target.from_element(self.api.element, review=False)
        with self.bound() as window:
            result = window.perform("fill", target, text="Synthetic text", timeout=0)
            self.assertEqual(result.status, "unverified")
            self.assertTrue(result.input_sent)
            self.assertEqual(window.perform("fill", target, text="Again").status, "blocked")
        self.assertEqual(self.api.writer.calls, ["fill"])

    def test_interruption_after_attempt_leaves_the_binding_blocked(self):
        class Interrupted(BaseException):
            pass

        def interrupt():
            raise Interrupted()

        self.api.writer.after_write = interrupt
        target = Target.from_element(self.api.element, review=False)
        with self.bound() as window:
            with self.assertRaises(Interrupted):
                window.perform("fill", target, text="Synthetic text")
            self.assertEqual(window.perform("fill", target, text="Again").status, "blocked")
        self.assertEqual(self.api.writer.calls, ["fill"])

    def test_change_in_focus_context_or_window_after_input_is_unverified(self):
        for key, changed in (("focus_state", (21, 31, (42, 7))), ("view", "another tab"),
                             ("identity", (31, (0, 100), 51, (43,), "Fixture")),
                             ("available", False)):
            with self.subTest(key=key):
                self.api = Automation()
                self.api.writer.after_write = lambda: setattr(self.api, key, changed)
                result = self.execute(text="Synthetic text")
                self.assertEqual(result.status, "unverified")
                self.assertTrue(result.input_sent)
                self.assertEqual(self.api.writer.calls, ["fill"])

    def test_revoked_access_and_closed_binding_cannot_write(self):
        target = Target.from_element(self.api.element, review=False)
        with self.bound() as window:
            self.api.available = False
            self.assertEqual(window.perform("fill", target, text="Synthetic text").status, "blocked")
        self.api.available = True
        self.assertEqual(window.perform("fill", target, text="Synthetic text").status, "blocked")
        self.assertEqual(self.api.writer.calls, [])


class FixtureDesktop:
    def __init__(self):
        self.windows = {}
        self.birth = {}
        self.foreground = 10
        self.cursor = (317, 208)
        api = _WindowsUIA.__new__(_WindowsUIA)
        api.uia = SimpleNamespace(
            **vars(Automation.uia),
            UIA_ControlTypePropertyId=30003,
            UIA_AutomationIdPropertyId=30011,
            TreeScope_Descendants=4,
            UIA_ValuePatternId=10002,
            UIA_ExpandCollapsePatternId=10005,
            IUIAutomationValuePattern="Value",
            IUIAutomationExpandCollapsePattern="ExpandCollapse",
        )
        api.user = Mock(spec_set=[
            "IsWindow", "IsWindowVisible", "GetAncestor", "IsIconic", "IsWindowEnabled",
            "GetWindowThreadProcessId", "GetWindowTextW", "GetClassNameW", "GetForegroundWindow",
        ])
        api.user.IsWindow.side_effect = lambda hwnd: self.windows[hwnd].open
        api.user.IsWindowVisible.side_effect = lambda hwnd: self.windows[hwnd].visible
        api.user.GetAncestor.side_effect = lambda hwnd, kind: hwnd
        api.user.IsIconic.side_effect = lambda hwnd: self.windows[hwnd].iconic
        api.user.IsWindowEnabled.side_effect = lambda hwnd: self.windows[hwnd].enabled
        api.user.GetWindowThreadProcessId.side_effect = self.window_thread
        api.user.GetWindowTextW.side_effect = self.read_title
        api.user.GetClassNameW.side_effect = self.read_class
        api.user.GetForegroundWindow.side_effect = lambda: self.foreground
        api.kernel = Mock(spec_set=["OpenProcess", "GetProcessTimes", "CloseHandle"])
        api.kernel.OpenProcess.side_effect = lambda access, inherit, pid: pid
        api.kernel.GetProcessTimes.side_effect = self.process_times
        api.automation = Mock(spec_set=[
            "ElementFromHandle", "GetFocusedElement", "CreatePropertyCondition", "CreateAndCondition",
        ])
        api.automation.ElementFromHandle.side_effect = lambda hwnd: self.windows[hwnd].root
        api.automation.GetFocusedElement.side_effect = lambda: self.windows[self.foreground].element
        api.automation.CreatePropertyCondition.side_effect = self.condition
        api.automation.CreateAndCondition.side_effect = lambda first, second: lambda element: first(element) and second(element)
        self.api = api

    @staticmethod
    def condition(prop, value):
        name = {30003: "CurrentControlType", 30011: "CurrentAutomationId"}[prop]
        return lambda element: getattr(element, name) == value

    def window_thread(self, hwnd, pid):
        c.cast(pid, c.POINTER(w.DWORD)).contents.value = self.windows[hwnd].pid
        return hwnd + 100

    def read_title(self, hwnd, buffer, length):
        buffer.value = self.windows[hwnd].title
        return len(buffer.value)

    def read_class(self, hwnd, buffer, length):
        buffer.value = self.windows[hwnd].native_class
        return len(buffer.value)

    def process_times(self, handle, created, exited, kernel, user):
        c.cast(created, c.POINTER(w.FILETIME)).contents.dwLowDateTime = self.birth[handle]
        return True

    def add_window(self, hwnd, pid, title, *, native_class, control_type, pattern_id, name):
        self.birth.setdefault(pid, pid * 10)
        element = Element(control_type, name)
        element.CurrentProcessId = pid
        element.CurrentNativeWindowHandle = hwnd
        element.runtime = (hwnd, 7)
        writer = Pattern(element)
        element.GetCurrentPattern = lambda requested: (
            SimpleNamespace(QueryInterface=lambda interface: writer) if requested == pattern_id else None
        )
        root = SimpleNamespace(CurrentProcessId=pid, view="initial", GetRuntimeId=lambda: (hwnd,))

        def find_descendants(scope, condition):
            matches = [element] if scope == 4 and condition(element) else []
            return SimpleNamespace(Length=len(matches), GetElement=matches.__getitem__)

        root.FindAll = Mock(side_effect=find_descendants)
        fixture = SimpleNamespace(hwnd=hwnd, pid=pid, title=title, native_class=native_class,
                                  open=True, visible=True, enabled=True, iconic=False,
                                  root=root, element=element, writer=writer)
        self.windows[hwnd] = fixture
        return fixture

    def bind(self, fixture):
        return open_background(fixture.hwnd, fixture.pid, context=lambda root: root.view,
                               expected_context="initial", valid=lambda: True, api=self.api)


class NativeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.desktop = FixtureDesktop()
        self.foreground = self.desktop.add_window(
            10, 20, "Лист A", native_class="FixtureForm", control_type=50004, pattern_id=10002, name="Поле A",
        )
        self.form = self.desktop.add_window(
            21, 31, "Форма B", native_class="FixtureForm", control_type=50004, pattern_id=10002, name="Поле B",
        )
        self.sibling = self.desktop.add_window(
            22, 31, "Форма C", native_class="FixtureForm", control_type=50004, pattern_id=10002, name="Поле B",
        )
        self.tree = self.desktop.add_window(
            30, 40, "Каталог D", native_class="FixtureTree", control_type=50024, pattern_id=10005, name="Образцы",
        )

    def test_two_interfaces_read_bound_controls_while_foreground_receives_its_own_text(self):
        self.foreground.writer.CurrentValue = "A0"
        self.sibling.writer.CurrentValue = "C0"
        before_focus = self.desktop.api.focus()
        before_cursor = self.desktop.cursor

        def type_in_fixture_a():
            self.foreground.writer.CurrentValue += " A1"

        for target, operation, options in (
            (self.form, "fill", dict(text="B1")),
            (self.tree, "expand", {}),
            (self.tree, "collapse", {}),
        ):
            with self.subTest(interface=target.title, operation=operation), self.desktop.bind(target) as window:
                target.writer.after_write = type_in_fixture_a
                control = Target.from_element(target.element, review=False)
                probe = window.perform(operation, control, dry_run=True, **options)
                self.assertEqual(probe.status, "available")
                self.assertFalse(probe.input_sent)
                result = window.perform(operation, control, **options)
                self.assertEqual(result.status, "verified", result.reason)

        self.assertEqual(self.form.writer.CurrentValue, "B1")
        self.assertEqual(self.form.writer.calls, ["fill"])
        self.assertEqual(self.tree.writer.CurrentExpandCollapseState, 0)
        self.assertEqual(self.tree.writer.calls, ["expand", "collapse"])
        self.assertEqual(self.foreground.writer.CurrentValue, "A0 A1 A1 A1")
        self.assertEqual(self.sibling.writer.CurrentValue, "C0")
        for untouched in (self.foreground, self.sibling):
            self.assertEqual(untouched.writer.calls, [])
            untouched.root.FindAll.assert_not_called()
        self.assertEqual(self.desktop.api.focus(), before_focus)
        self.assertEqual(self.desktop.cursor, before_cursor)

    def test_unreliable_read_disabled_hidden_closed_and_reused_windows_block_before_input(self):
        target = Target.from_element(self.form.element, review=False)
        with self.desktop.bind(self.form) as window:
            states = (
                (self.form.element, "CurrentIsOffscreen", True, "вне отображаемой области"),
                (self.form, "iconic", True, "свёрнуто"),
                (self.form, "visible", False, "скрыто"),
                (self.form, "enabled", False, "модальное окно"),
                (self.form, "open", False, "закрыто"),
                (self.form.root, "GetRuntimeId", lambda: (21, 99), "Изменился экземпляр"),
            )
            for fixture, attribute, value, reason in states:
                with self.subTest(attribute=attribute):
                    original = getattr(fixture, attribute)
                    setattr(fixture, attribute, value)
                    try:
                        result = window.perform("fill", target, text="B1")
                        self.assertEqual(result.status, "blocked")
                        self.assertIn(reason, result.reason)
                        self.assertFalse(result.input_sent)
                    finally:
                        setattr(fixture, attribute, original)
            self.desktop.birth[self.form.pid] += 1
            result = window.perform("fill", target, text="B1")
            self.assertEqual(result.status, "blocked")
            self.assertIn("Изменился экземпляр", result.reason)
            self.assertFalse(result.input_sent)
        self.assertEqual(self.form.writer.calls, [])

    def test_off_target_change_does_not_verify_effect_or_trigger_another_write(self):
        self.form.writer.change = False
        self.form.writer.after_write = lambda: setattr(self.sibling.writer, "CurrentValue", "B1")
        target = Target.from_element(self.form.element, review=False)
        with self.desktop.bind(self.form) as window:
            result = window.perform("fill", target, text="B1", timeout=0)
            self.assertEqual(result.status, "unverified")
            self.assertTrue(result.input_sent)
            self.assertEqual(window.perform("fill", target, text="B1").status, "blocked")
        self.assertEqual(self.form.writer.CurrentValue, "")
        self.assertEqual(self.form.writer.calls, ["fill"])

    def test_unreadable_or_changing_foreground_focus_blocks_preflight(self):
        target = Target.from_element(self.form.element, review=False)
        with self.desktop.bind(self.form) as window:
            self.foreground.element.runtime = ()
            result = window.perform("fill", target, text="B1")
            self.assertEqual(result.status, "blocked")
            self.assertIn("фокус", result.reason)
            self.foreground.element.runtime = (10, 7)
            self.desktop.api.user.GetForegroundWindow.side_effect = [10, 22]
            result = window.perform("fill", target, text="B1")
            self.assertEqual(result.status, "blocked")
            self.assertIn("фокус", result.reason)
        self.assertEqual(self.form.writer.calls, [])


class NativePreflightTests(unittest.TestCase):
    def test_hidden_minimized_and_modal_windows_are_rejected_before_uia(self):
        api = _WindowsUIA.__new__(_WindowsUIA)
        for visible, minimized, enabled, message in (
            (False, False, True, "скрыто"),
            (True, True, True, "свёрнуто"),
            (True, False, False, "модальное окно"),
        ):
            with self.subTest(message=message):
                api.user = SimpleNamespace(
                    IsWindow=lambda hwnd: True,
                    IsWindowVisible=lambda hwnd: visible,
                    IsIconic=lambda hwnd: minimized,
                    IsWindowEnabled=lambda hwnd: enabled,
                    GetAncestor=lambda hwnd, kind: hwnd,
                )
                with self.assertRaisesRegex(BackgroundBlocked, message):
                    api.window(21)

    def test_native_missing_pattern_is_reported_as_unsupported(self):
        api = _WindowsUIA.__new__(_WindowsUIA)
        api.uia = SimpleNamespace(UIA_ValuePatternId=10002)

        def unsupported(pattern):
            error = OSError("UIA_E_NOTSUPPORTED")
            error.hresult = -2147220988
            raise error

        for get_pattern in (lambda pattern: None, unsupported):
            with self.subTest(get_pattern=get_pattern):
                with self.assertRaises(BackgroundUnsupported):
                    api.pattern(SimpleNamespace(GetCurrentPattern=get_pattern), "Value")


if __name__ == "__main__":
    unittest.main()
