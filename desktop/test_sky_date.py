from contextlib import ExitStack
from dataclasses import dataclass, replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from comtypes import COMError

from . import sky_controls, sky_date
from . import window as desktop_window


CAPTION = "Синтетический редактор"
DATE_ISO = "2028-02-29"


@dataclass(frozen=True)
class DateItem(sky_controls.Item):
    date: bool = True


class Element:
    def __init__(self, scenario, name, kind, runtime, *, localized=""):
        self.scenario = scenario
        self.CurrentName = name
        self.CurrentControlType = kind
        self.CurrentLocalizedControlType = localized
        self.CurrentProcessId = scenario.window.pid
        self.CurrentIsEnabled = True
        self.CurrentIsOffscreen = False
        self.CurrentIsPassword = False
        self.CurrentBoundingRectangle = SimpleNamespace(left=10, top=20, right=80, bottom=50)
        self.runtime = runtime
        self.children = []
        self.patterns = {}
        self.parent = None

    @property
    def CurrentHasKeyboardFocus(self):
        return self.scenario.focus is self

    def GetRuntimeId(self):
        return self.runtime

    def FindAll(self, scope, condition):
        self.scenario.find_count += 1
        if condition != (sky_date.uia.UIA_ControlTypePropertyId, sky_date.uia.UIA_SpinnerControlTypeId):
            raise AssertionError("Unexpected UIA filter")
        matches = [child for child in self.children if child.CurrentControlType == condition[1]]
        return SimpleNamespace(Length=len(matches), GetElement=matches.__getitem__)

    def GetCurrentPattern(self, pattern):
        return self.patterns.get(pattern)

    def SetFocus(self):
        if not self.scenario.locked:
            raise AssertionError("Focus outside NativeInput")
        self.scenario.focus = self
        self.scenario.focus_calls.append(self.runtime)
        self.scenario.on_focus(self)


class Range:
    def __init__(self, minimum=1, maximum=31):
        self.CurrentMinimum = minimum
        self.CurrentMaximum = maximum
        self.CurrentValue = 0.0
        self.CurrentIsReadOnly = False

    def QueryInterface(self, interface):
        return self


class Scenario:
    def __init__(self):
        uia = sky_date.uia
        self.window = SimpleNamespace(pid=33, hwnd=7, verify=self.verify_window)
        self.parent = Element(self, "Календарь", uia.UIA_EditControlTypeId, (10,), localized="окно выбора даты")
        self.editor = Element(self, "Адрес", uia.UIA_EditControlTypeId, (11,), localized="поле ввода")
        self.parent_value = Range()
        self.parent_value.CurrentValue = ""
        self.parent.patterns[uia.UIA_ValuePatternId] = self.parent_value
        self.ranges = {}
        self.segments = {}
        for index, (part, label, maximum) in enumerate((
            ("year", "Год", 275760), ("month", "Месяц", 12), ("day", "День", 31),
        )):
            segment = Element(self, label + " Календарь", uia.UIA_SpinnerControlTypeId, (10, index + 1))
            left = 14 + (2 - index) * 20
            segment.CurrentBoundingRectangle = SimpleNamespace(left=left, top=24, right=left + 17, bottom=46)
            self.segments[part] = segment
            self.ranges[part] = Range(maximum=maximum)
            segment.patterns[uia.UIA_RangeValuePatternId] = self.ranges[part]
            segment.parent = self.parent
        self.parent.children = [self.segments[part] for part in ("day", "month", "year")]
        self.caption = CAPTION
        self.documents = ((21,),)
        self.source = sky_controls.Accessible()
        self.source.documents = lambda window: self.read_documents()
        self.active = True
        self.in_foreground = True
        self.focus = self.editor
        self.locked = False
        self.find_count = 0
        self.inventory_reads = 0
        self.cursor = (810, 240)
        self.cursor_checks = []
        self.native_hit = self.window.hwnd
        self.segment_hit = True
        self.parent_hit = True
        self.uncovered_checks = []
        self.covered = False
        self.input = []
        self.focus_calls = []
        self.events = []
        self.on_focus = lambda _: None
        self.on_focus_confirmed = lambda: None
        self.on_get_focus = lambda: None
        self.on_document_read = lambda: None
        self.on_mark = lambda _: None
        self.on_compare = lambda: None
        self.on_hit = lambda _: None
        self.on_confirm = lambda: None
        self.on_send = self.apply_digits
        self.selected = DateItem("textbox", self.parent.CurrentName, self.parent.runtime,
                                 (10, 20, 80, 50), self.parent.CurrentName, "empty", False)
        self.automation = SimpleNamespace(CreatePropertyCondition=lambda *args: args,
                                          GetFocusedElement=self.get_focused,
                                          CompareElements=self.compare,
                                          RawViewWalker=SimpleNamespace(GetParentElement=lambda element: element.parent))

    def verify_window(self):
        if not self.in_foreground:
            raise RuntimeError("Окно потеряло фокус")

    def controls(self, window, valid, source):
        self.inventory_reads += 1
        status, digest = sky_date.date_state(self.parent) or ("empty", b"")
        return [(self.parent, replace(self.selected, state=status, fingerprint=digest,
                                      runtime=self.parent.runtime, label=self.parent.CurrentName,
                                      public=self.parent.CurrentName))]

    def read_documents(self):
        self.on_document_read()
        return self.documents

    def mark(self, event):
        self.events.append(event)
        self.on_mark(event)

    def change_during_document_read_before_keys(self, part, change):
        def change_once():
            self.on_document_read = lambda: None
            change()

        def arm_document_read():
            self.on_get_focus = lambda: None
            self.on_document_read = change_once

        def arm_focus_read(event):
            if event == "input_started" and self.focus is self.segments[part]:
                self.on_get_focus = arm_document_read

        self.on_mark = arm_focus_read

    def get_focused(self):
        element = self.focus
        self.on_get_focus()
        return element

    def compare(self, left, right):
        self.on_compare()
        return left is right

    def at_point(self, x, y, runtime, hwnd):
        if not self.locked or hwnd != self.window.hwnd:
            raise AssertionError("Unexpected address verification")
        if runtime == self.parent.runtime:
            return self.parent_hit
        element = next(segment for segment in self.segments.values() if segment.runtime == runtime)
        l, t, r, b = sky_date.bounds(element)
        if not l < x < r or not t < y < b:
            raise AssertionError("Point outside segment")
        self.on_hit(element)
        return self.segment_hit

    def check_uncovered(self, hwnd, box, *, allow_client_render=False):
        if not allow_client_render:
            raise AssertionError("Expected transparent overlay support")
        self.uncovered_checks.append(box)
        if hwnd != self.window.hwnd or self.covered:
            raise RuntimeError("Сегмент даты перекрыт")

    def apply_digits(self, segment, digits):
        part = next(part for part, element in self.segments.items() if element is segment)
        self.ranges[part].CurrentValue = float(digits)

    def send(self, events):
        if not self.locked:
            raise AssertionError("Input outside NativeInput")
        digits = "".join(chr(code) for code, _ in events[::2])
        paired = [(ord(digit), up) for digit in digits for up in (False, True)]
        if events != paired or not digits.isascii() or not digits.isdecimal():
            raise AssertionError("Unexpected key events")
        self.input.append((self.focus.runtime, digits))
        self.on_send(self.focus, digits)

    def bindings(self, stack):
        scenario = self

        class Native:
            def __enter__(self):
                scenario.locked = True
                return self

            def __exit__(self, *_):
                scenario.locked = False

            def _send(self, events):
                scenario.send(events)

        def wait_for(check, reason, seconds):
            for _ in range(3):
                result = check()
                if result:
                    if reason == "Новое значение сегмента даты не подтверждено":
                        scenario.on_confirm()
                    elif reason == "Сегмент даты не получил фокус":
                        scenario.on_focus_confirmed()
                    return result
            raise RuntimeError(reason)

        stack.enter_context(patch.multiple(
            sky_date, NativeInput=Native, automation=self.automation, title=lambda hwnd: self.caption,
            key_event=lambda code, up: (code, up), wait_for=wait_for, mark=self.mark,
            user=SimpleNamespace(WindowFromPoint=lambda point: self.native_hit,
                                 GetAncestor=lambda handle, kind: handle),
            cursor=lambda: self.cursor, check_cursor=self.cursor_checks.append,
            at_point=self.at_point, check_uncovered=self.check_uncovered,
        ))
        stack.enter_context(patch.object(sky_controls, "controls", self.controls))

    def run(self, text=DATE_ISO):
        return sky_date.set_date(self.window, lambda: self.active, self.source, self.selected, text, CAPTION)


class DateTests(unittest.TestCase):
    def setUp(self):
        self.scene = Scenario()
        self.scene.bindings(self.enterContext(ExitStack()))

    def test_normal_textbox_does_not_read_children(self):
        self.assertIsNone(sky_date.date_state(self.scene.editor))
        self.assertEqual(self.scene.find_count, 0)

    def test_empty_and_full_date_are_read_from_segments_only(self):
        self.assertEqual(sky_date.date_state(self.scene.parent), ("empty", b""))
        for part, number in (("year", 2028), ("day", 29), ("month", 2)):
            self.scene.ranges[part].CurrentValue = float(number)
        self.assertEqual(sky_date.date_state(self.scene.parent), ("occupied", sky_controls.fingerprint(DATE_ISO)))

    def test_partial_and_impossible_dates_are_occupied_without_digest(self):
        self.scene.ranges["day"].CurrentValue = 30.0
        self.assertEqual(sky_date.date_state(self.scene.parent), ("occupied", b""))
        self.scene.ranges["year"].CurrentValue = 2028.0
        self.scene.ranges["month"].CurrentValue = 2.0
        self.assertEqual(sky_date.date_state(self.scene.parent), ("occupied", b""))

    def test_unavailable_range_or_duplicate_identity_is_occupied(self):
        month = self.scene.segments["month"]
        with patch.object(month, "GetCurrentPattern", side_effect=COMError(-1, "unavailable", None)):
            self.assertEqual(sky_date.date_state(self.scene.parent), ("occupied", b""))
        month.runtime = self.scene.segments["day"].runtime
        self.assertEqual(sky_date.date_state(self.scene.parent), ("occupied", b""))

    def test_writes_in_calendar_order_for_russian_ui_with_leading_zeroes(self):
        self.assertEqual(self.scene.run("29.02.2028"), {"source": "uia_date"})
        self.assertEqual(self.scene.input, [((10, 1), "2028"), ((10, 2), "02"), ((10, 3), "29")])
        self.assertEqual(sky_date.date_fingerprint(DATE_ISO), sky_date.date_fingerprint("29.02.2028"))
        self.assertEqual(sky_date.date_state(self.scene.parent), ("occupied", sky_date.date_fingerprint(DATE_ISO)))

    def test_parent_hit_in_strictly_inside_uncovered_segment_on_edge(self):
        self.scene.segment_hit = False
        self.assertEqual(self.scene.run(), {"source": "uia_date"})
        self.assertEqual([digits for _, digits in self.scene.input], ["2028", "02", "29"])
        self.assertEqual(self.scene.uncovered_checks, [
            sky_date.bounds(self.scene.segments[part])
            for part in ("year", "month", "day") for _ in range(2)
        ])
        self.assertEqual(self.scene.inventory_reads, 2)

    def test_parent_hit_refuses_foreign_window_parent_or_covered_segment(self):
        self.scene.segment_hit = False
        for attribute, change in (("native_hit", 99), ("parent_hit", False), ("covered", True)):
            with self.subTest(attribute=attribute), patch.object(self.scene, attribute, change):
                with self.assertRaises(RuntimeError) as raised:
                    self.scene.run()
                self.assertNotIsInstance(raised.exception, sky_date.InputSent)
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_parent_hit_allows_transparent_layer_but_refuses_real_native_occlusion(self):
        overlay = 77
        overlay_flags = desktop_window.WS_EX_TOOLWINDOW | desktop_window.WS_EX_NOACTIVATE
        for style, occludes, accepted in ((overlay_flags, False, True), (overlay_flags, True, False),
                                           (0, False, False)):
            with self.subTest(style=style, occludes=occludes), ExitStack() as stack:
                scene = Scenario()
                scene.bindings(stack)
                scene.segment_hit = False
                corner = sky_date.bounds(scene.segments["year"])[0] + 2
                native = SimpleNamespace(
                    GetWindow=lambda hwnd, kind: overlay if hwnd == scene.window.hwnd else 0,
                    IsWindowVisible=lambda hwnd: True,
                    IsIconic=lambda hwnd: False,
                    GetWindowLongW=lambda hwnd, index: style,
                    GetAncestor=lambda hwnd, kind: hwnd,
                    WindowFromPoint=lambda point: overlay if occludes and point.x == corner else scene.window.hwnd,
                )
                stack.enter_context(patch.multiple(
                    desktop_window, user=native, has_custom_shape=lambda hwnd: False,
                    frame_rect=lambda hwnd: sky_date.bounds(scene.parent),
                    dwm=SimpleNamespace(DwmGetWindowAttribute=lambda *args: 0),
                ))
                stack.enter_context(patch.multiple(sky_date, user=native, check_uncovered=desktop_window.check_uncovered))
                if accepted:
                    self.assertEqual(scene.run(), {"source": "uia_date"})
                    self.assertEqual([digits for _, digits in scene.input], ["2028", "02", "29"])
                else:
                    with self.assertRaisesRegex(RuntimeError, "перекрыто"):
                        scene.run()
                    self.assertEqual(scene.focus_calls, [])
                    self.assertEqual(scene.input, [])

    def test_parent_hit_refuses_overlapping_segments(self):
        self.scene.segment_hit = False
        self.scene.segments["month"].CurrentBoundingRectangle = self.scene.segments["year"].CurrentBoundingRectangle
        with self.assertRaisesRegex(RuntimeError, "перекрыт"):
            self.scene.run()
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_parent_hit_refuses_point_on_segment_edge(self):
        self.scene.segment_hit = False
        rectangle = self.scene.segments["year"].CurrentBoundingRectangle
        rectangle.right = rectangle.left + 1
        with self.assertRaisesRegex(RuntimeError, "границы"):
            self.scene.run()
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_english_date_picker_and_focus_on_another_segment(self):
        self.scene.parent.CurrentLocalizedControlType = "Date Picker"
        for part, element in self.scene.segments.items():
            element.CurrentName = part.title() + " Calendar"

        def auto_advance(segment, digits):
            self.scene.apply_digits(segment, digits)
            self.scene.focus = self.scene.segments["month"]

        self.scene.on_send = auto_advance
        self.assertEqual(self.scene.run("2027-01-03"), {"source": "uia_date"})
        self.assertEqual([digits for _, digits in self.scene.input], ["2027", "01", "03"])

    def test_invalid_calendar_dates_are_rejected_before_ui_access(self):
        for text in ("2027-02-29", "31.04.2028", "0000-01-01", "2028-2-29", "2028-02-29\n"):
            with self.subTest(text=text), self.assertRaises(RuntimeError):
                self.scene.run(text)
        self.assertEqual(self.scene.find_count, 0)
        self.assertEqual(self.scene.input, [])

    def test_unmarked_item_or_implausible_range_cannot_receive_input(self):
        with patch.object(self.scene, "selected", replace(self.scene.selected, date=False)):
            with self.assertRaises(RuntimeError):
                self.scene.run()
        self.scene.ranges["day"].CurrentMaximum = 12.0
        self.assertEqual(sky_date.date_state(self.scene.parent), ("occupied", b""))
        with self.assertRaises(RuntimeError):
            self.scene.run()
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_preexisting_partial_date_is_not_overwritten(self):
        self.scene.ranges["year"].CurrentValue = 2028.0
        with self.assertRaisesRegex(RuntimeError, "уже заполнено"):
            self.scene.run()
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_read_only_or_hidden_segment_is_not_focused(self):
        day = self.scene.segments["day"]
        for item, attribute in ((self.scene.ranges["day"], "CurrentIsReadOnly"), (day, "CurrentIsOffscreen"),
                                (self.scene.parent_value, "CurrentIsReadOnly"), (day, "CurrentIsPassword")):
            with self.subTest(attribute=attribute), patch.object(item, attribute, True):
                with self.assertRaises(RuntimeError) as raised:
                    self.scene.run()
                self.assertNotIsInstance(raised.exception, sky_date.InputSent)
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_window_document_or_cancellation_during_hit_blocks_input(self):
        for attr, changed in (("documents", ((22,),)), ("caption", "Другая форма"), ("active", False),
                              ("in_foreground", False)):
            def change_after_focus(_):
                if self.scene.focus_calls:
                    setattr(self.scene, attr, changed)

            with self.subTest(attr=attr), patch.object(self.scene, attr, getattr(self.scene, attr)):
                self.scene.focus_calls.clear()
                self.scene.on_hit = change_after_focus
                with self.assertRaises(RuntimeError) as raised:
                    self.scene.run()
                self.assertNotIsInstance(raised.exception, sky_date.InputSent)
        self.assertEqual(self.scene.input, [])

    def test_same_process_segment_under_another_date_cannot_receive_input(self):
        other = Element(self.scene, "Другой календарь", sky_date.uia.UIA_EditControlTypeId, (40,),
                        localized="окно выбора даты")
        self.scene.on_hit = lambda element: setattr(element, "parent", other)
        with self.assertRaises(RuntimeError):
            self.scene.run()
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_runtime_replacement_after_focus_blocks_input(self):
        def replace_year(element):
            element.runtime = (10, 99)

        self.scene.on_focus = replace_year
        with self.assertRaises(RuntimeError):
            self.scene.run()
        self.assertEqual(self.scene.input, [])

    def test_context_switch_during_last_compare_blocks_first_key_batch(self):
        for attribute, change in (("focus", self.scene.editor), ("documents", ((22,),)),
                                  ("in_foreground", False)):
            def arm_compare_after_focus():
                self.scene.on_compare = lambda: setattr(self.scene, attribute, change)

            with self.subTest(attribute=attribute), patch.object(self.scene, attribute, getattr(self.scene, attribute)):
                self.scene.focus = self.scene.editor
                self.scene.focus_calls.clear()
                self.scene.on_compare = lambda: None
                self.scene.on_focus_confirmed = arm_compare_after_focus
                with self.assertRaises(RuntimeError) as raised:
                    self.scene.run()
                self.assertNotIsInstance(raised.exception, sky_date.InputSent)
                self.assertEqual(self.scene.focus_calls, [(10, 1)])
                self.assertEqual(self.scene.input, [])

    def test_window_covering_day_during_document_read_blocks_its_keys(self):
        for exact in (True, False):
            with self.subTest(exact=exact), ExitStack() as stack:
                scene = Scenario()
                scene.bindings(stack)
                scene.segment_hit = exact
                scene.change_during_document_read_before_keys("day", lambda: setattr(scene, "native_hit", 99))
                with self.assertRaises(sky_date.InputSent):
                    scene.run()
                self.assertEqual(scene.native_hit, 99)
                self.assertEqual(scene.input, [((10, 1), "2028"), ((10, 2), "02")])
                self.assertEqual(scene.ranges["day"].CurrentValue, 0.0)

    def test_year_filled_during_document_read_is_not_overwritten(self):
        year = self.scene.ranges["year"]
        self.scene.change_during_document_read_before_keys("year", lambda: setattr(year, "CurrentValue", 1999.0))
        with self.assertRaises(RuntimeError) as raised:
            self.scene.run()
        self.assertNotIsInstance(raised.exception, sky_date.InputSent)
        self.assertEqual(year.CurrentValue, 1999.0)
        self.assertEqual(self.scene.input, [])

    def test_day_hidden_during_document_read_blocks_its_keys(self):
        day = self.scene.segments["day"]
        self.scene.change_during_document_read_before_keys("day", lambda: setattr(day, "CurrentIsOffscreen", True))
        with self.assertRaises(sky_date.InputSent):
            self.scene.run()
        self.assertTrue(day.CurrentIsOffscreen)
        self.assertEqual(self.scene.input, [((10, 1), "2028"), ((10, 2), "02")])

    def test_focus_leaving_date_during_last_document_read_blocks_set_focus(self):
        for exact in (True, False):
            with self.subTest(exact=exact), ExitStack() as stack:
                scene = Scenario()
                scene.bindings(stack)
                scene.segment_hit = exact

                def leave_date():
                    scene.focus = scene.editor
                    scene.on_document_read = lambda: None

                def arm_document_read():
                    scene.on_document_read = leave_date
                    scene.on_get_focus = lambda: None

                def arm_on_month_hit(element):
                    if element is scene.segments["month"]:
                        scene.on_hit = lambda _: None
                        scene.on_get_focus = arm_document_read

                scene.on_hit = arm_on_month_hit
                with self.assertRaises(sky_date.InputSent):
                    scene.run()
                self.assertIs(scene.focus, scene.editor)
                self.assertEqual(scene.focus_calls, [(10, 1)])
                self.assertEqual(scene.input, [((10, 1), "2028")])

    def test_late_focus_transition_from_month_to_year_stays_inside_date(self):
        def auto_advance_after_confirmation():
            if self.scene.ranges["month"].CurrentValue and not self.scene.ranges["day"].CurrentValue:
                self.scene.focus = self.scene.segments["year"]

        self.scene.on_confirm = auto_advance_after_confirmation
        self.assertEqual(self.scene.run(), {"source": "uia_date"})
        self.assertEqual(self.scene.input, [((10, 1), "2028"), ((10, 2), "02"), ((10, 3), "29")])

    def test_mouse_move_after_year_stops_before_focusing_month(self):
        def move_mouse(element, digits):
            self.scene.apply_digits(element, digits)
            self.scene.cursor = (920, 180)

        self.scene.on_send = move_mouse
        with self.assertRaises(sky_date.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.focus_calls, [(10, 1)])
        self.assertEqual(self.scene.input, [((10, 1), "2028")])
        self.assertEqual(self.scene.cursor_checks[-1], (920, 180))

    def test_missing_document_identity_blocks_any_action(self):
        self.scene.documents = ()
        with self.assertRaisesRegex(RuntimeError, "Документ изменился"):
            self.scene.run()
        self.assertEqual(self.scene.inventory_reads, 0)
        self.assertEqual(self.scene.focus_calls, [])
        self.assertEqual(self.scene.input, [])

    def test_focused_target_with_same_runtime_from_another_process_blocks_input(self):
        foreign = Element(self.scene, "Год", sky_date.uia.UIA_SpinnerControlTypeId, (10, 1))
        foreign.CurrentProcessId = 99
        self.scene.on_focus = lambda _: setattr(self.scene, "focus", foreign)
        with self.assertRaises(RuntimeError):
            self.scene.run()
        self.assertEqual(self.scene.input, [])

    def test_focus_in_unrelated_field_after_first_write_is_unknown_and_not_retried(self):
        def move_focus(segment, digits):
            self.scene.apply_digits(segment, digits)
            self.scene.focus = self.scene.editor

        self.scene.on_send = move_focus
        with self.assertRaises(sky_date.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.input, [((10, 1), "2028")])

    def test_other_segment_changes_during_key_input(self):
        def modify_day(segment, digits):
            self.scene.apply_digits(segment, digits)
            self.scene.ranges["day"].CurrentValue = 1.0

        self.scene.on_send = modify_day
        with self.assertRaises(sky_date.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.input, [((10, 1), "2028")])

    def test_unconfirmed_or_failed_send_is_never_retried(self):
        def fail(*_):
            raise OSError("send failed")

        for callback in (lambda *_: None, fail):
            with self.subTest(callback=callback):
                self.scene.input.clear()
                self.scene.on_send = callback
                with self.assertRaises(sky_date.InputSent):
                    self.scene.run()
                self.assertEqual(self.scene.input, [((10, 1), "2028")])

    def test_cancellation_after_first_write_keeps_later_segments_untouched(self):
        def cancel(segment, digits):
            self.scene.apply_digits(segment, digits)
            self.scene.active = False

        self.scene.on_send = cancel
        with self.assertRaises(sky_date.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.input, [((10, 1), "2028")])

    def test_last_focus_read_cannot_hide_a_day_reset_or_document_switch(self):
        for attribute in ("day", "document"):
            with self.subTest(attribute=attribute), ExitStack() as stack:
                scene = Scenario()
                scene.bindings(stack)

                def change_state():
                    if attribute == "day":
                        scene.ranges["day"].CurrentValue = 0.0
                    else:
                        scene.documents = ((22,),)

                def arm_final_focus_read():
                    if scene.ranges["day"].CurrentValue:
                        scene.on_get_focus = change_state

                scene.on_confirm = arm_final_focus_read
                with self.assertRaises(sky_date.InputSent):
                    scene.run()
                self.assertEqual([digits for _, digits in scene.input], ["2028", "02", "29"])

    def test_value_reverted_after_last_segment_confirmation_is_not_success(self):
        def reset_after_confirmation():
            if self.scene.ranges["day"].CurrentValue:
                self.scene.ranges["month"].CurrentValue = 0.0

        self.scene.on_confirm = reset_after_confirmation
        with self.assertRaises(sky_date.InputSent):
            self.scene.run()
        self.assertEqual([digits for _, digits in self.scene.input], ["2028", "02", "29"])

    def test_missing_segment_read_after_first_write_is_unverified(self):
        def hide_month(segment, digits):
            self.scene.apply_digits(segment, digits)
            self.scene.segments["month"].CurrentIsOffscreen = True

        self.scene.on_send = hide_month
        with self.assertRaises(sky_date.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.input, [((10, 1), "2028")])
