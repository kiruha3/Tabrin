from contextlib import contextmanager
from types import SimpleNamespace
import unittest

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
