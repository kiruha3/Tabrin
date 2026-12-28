import importlib.util
import unittest
from asyncio import CancelledError
from io import BytesIO
from threading import Event
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from . import sky_controls, sky_metrics, sky_pointer, vision


BOX = (-300, 20, -180, 90)
POSITION = (35, 40)


def scene(color):
    return Image.new("RGB", (120, 70), color)


def element(kind, number, parent=None, name=""):
    node = Mock(CurrentControlType=kind, CurrentName=name, CurrentIsPassword=False,
                CurrentIsEnabled=True, CurrentIsOffscreen=False, parent_node=parent, rect=BOX)
    node.GetRuntimeId.return_value = (number,)
    node.GetCurrentPropertyValue.return_value = False
    return node


def edit(number, parent):
    node = element(50004, number, parent)
    value = node.GetCurrentPattern.return_value.QueryInterface.return_value
    value.CurrentValue = ""
    value.CurrentIsReadOnly = False
    return node


def check_once(check, reason, seconds):
    result = check()
    if not result:
        raise RuntimeError(reason)
    return result


class PointerStreamTests(unittest.TestCase):
    def setUp(self):
        self.root = element(50032, 1)
        self.window = Mock(hwnd=9, identity=(1,))
        self.automation = self.enterContext(patch.object(sky_pointer, "automation"))
        self.automation.ElementFromPoint.return_value = self.root
        self.parents = self.automation.RawViewWalker.GetParentElement
        self.parents.side_effect = lambda node: node.parent_node
        self.enterContext(patch.object(sky_pointer, "bounds", side_effect=lambda node: node.rect))
        self.enterContext(patch.object(sky_pointer, "wait_for", side_effect=check_once))
        self.typed = self.enterContext(patch.object(sky_controls, "type_text"))
        self.window.client_box.return_value = BOX
        self.window.protected_regions.return_value = []
        self.window.capture.return_value = BOX, scene("red")
        self.valid = Mock(return_value=True)
        self.engine = vision.Vision()
        self.engine.stream_fps = 12
        self.engine.dexter = Mock()
        self.engine.dexter.timing = dict(prediction_ms=23, stream=True, press_frame_number=2, stream_frames=3)
        self.engine.dexter.locate.side_effect = lambda image, *args, **kwargs: (POSITION, image)
        self.enterContext(patch.dict("os.environ", TABRIN_DEXTER="1"))
        self.enterContext(patch.object(vision, "stopped", Event()))
        self.enterContext(patch.object(sky_pointer, "title", return_value="Demo"))
        self.enterContext(patch.object(sky_pointer, "guard"))
        self.user = self.enterContext(patch.object(sky_pointer, "user"))
        self.user.GetDpiForWindow.return_value = 120
        self.user.GetAncestor.return_value = self.window.hwnd
        self.focus = self.enterContext(patch.object(sky_pointer, "foreground", return_value=self.window.hwnd))
        self.mouse = self.enterContext(patch.object(sky_pointer, "cursor", return_value=(8, 8)))
        self.enterContext(patch.object(vision, "cursor", self.mouse))
        native = self.enterContext(patch.object(sky_pointer, "NativeInput"))
        self.click = native.return_value.__enter__.return_value.click
        self.sent = []

        def send(control, x, y):
            control.verify(x, y)
            self.sent.append((x, y))
            sky_metrics.mark("input")

        self.click.side_effect = send
        self.timeline = sky_metrics.Timeline()
        self.addCleanup(sky_metrics.current.reset, sky_metrics.current.set(self.timeline))

    def point(self):
        return sky_pointer.point(self.window, self.engine, "green button", self.valid)

    def fill(self):
        step = sky_pointer.InputStep(action="fill", target="the text field", text="sample")
        return sky_pointer.fill(self.window, self.engine, step, self.valid)

    def test_revoke_during_scene_check_cancels_static_and_stream_click(self):
        from .sky_frame_access import FrameAccess, bind

        for fps in (0, 12):
            self.engine.stream_fps = fps
            self.engine.dexter.locate.side_effect = lambda image, *a, **k: (POSITION, image) if fps else POSITION
            access = FrameAccess(None, self.valid)
            with (
                self.subTest(fps=fps),
                patch.object(sky_pointer, "window_frames", return_value=bind(access, 0)),
                patch.object(sky_pointer, "verify_scene", side_effect=lambda *a: access.revoked.set()),
                self.assertRaises(RuntimeError),
            ):
                self.point()
        self.click.assert_not_called()

    def test_intercepted_point_with_valid_uia_tree_cancels_native_click(self):
        self.user.GetAncestor.return_value = 10
        with self.assertRaisesRegex(RuntimeError, "перекрывает"):
            self.point()
        self.assertFalse(self.sent)
        at = self.user.WindowFromPoint.call_args.args[0]
        self.assertEqual((at.x, at.y), (-265, 60))

    def test_submit_button_and_child_icon_require_confirmation(self):
        for name, kind in (("Send", 50000), ("Отправить сообщение", 50000), ("Publish", 50031)):
            button = element(kind, 2, self.root, name)
            icon = element(50006, 3, button, "paper plane")
            for hit in (button, icon):
                self.automation.ElementFromPoint.return_value = hit
                with self.subTest(name=name, icon=hit is icon), self.assertRaisesRegex(RuntimeError, "submit.*подтверждение"):
                    sky_pointer.point(self.window, self.engine, "the paper plane icon", self.valid)
        self.click.assert_not_called()
        self.window.elements.assert_not_called()
        self.assertFalse(self.sent)

    def test_submit_links_menu_items_and_child_labels_block_at_both_checks(self):
        plain = element(50000, 7, self.root, "Open")
        button = element(50000, 2, self.root)
        custom = element(50025, 8, self.root)
        custom.GetCurrentPropertyValue.return_value = True
        hits = {
            "link": element(50005, 3, self.root, "Send"),
            "menu": element(50011, 4, self.root, "Send"),
            "image": element(50006, 5, button, "Send"),
            "nested": element(50006, 6, element(50026, 9, button, "Отправить")),
            "invoke": element(50020, 10, custom, "Submit"),
        }
        for kind, hit in hits.items():
            for check in (1, 2):
                with self.subTest(kind=kind, check=check):
                    lookup = self.automation.ElementFromPoint
                    lookup.reset_mock()
                    lookup.side_effect = [hit] if check == 1 else [plain, hit]
                    with self.assertRaisesRegex(RuntimeError, "submit.*подтверждение"):
                        sky_pointer.point(self.window, self.engine, "the paper plane icon", self.valid)
                    self.assertEqual(lookup.call_count, check)
                    self.assertFalse(self.sent)

    def test_window_title_and_message_text_do_not_identify_a_submit_action(self):
        self.root.CurrentName = "Send"
        message = element(50020, 3, element(50007, 2, self.root), "Please send the file")
        for hit in (message, element(50005, 4, self.root, "Open"), self.root):
            self.automation.ElementFromPoint.return_value = hit
            self.point()
        self.assertEqual(len(self.sent), 3)

    def test_static_click_checks_actual_screen_coordinates_for_submit(self):
        self.engine.stream_fps = 0
        self.engine.dexter.locate.side_effect = None
        self.engine.dexter.locate.return_value = POSITION
        self.automation.ElementFromPoint.return_value = element(50000, 2, self.root, "Submit")
        with patch.object(sky_pointer, "uia") as uia, self.assertRaisesRegex(RuntimeError, "submit"):
            self.point()
        uia.tagPOINT.assert_called_once_with(-265, 60)
        self.automation.ElementFromPoint.assert_called_once_with(uia.tagPOINT.return_value)
        self.click.assert_not_called()

    def test_swapped_submit_button_blocks_native_send(self):
        self.automation.ElementFromPoint.side_effect = [
            element(50000, 2, self.root, "Open"), element(50000, 3, self.root, "Send"),
        ]
        with self.assertRaisesRegex(RuntimeError, "submit"):
            self.point()
        self.assertFalse(self.sent)

    def test_canvas_click_stops_at_window_root_without_scanning(self):
        canvas = element(50030, 2, self.root)
        self.root.parent_node = element(50000, 3, None, "Submit")
        self.automation.ElementFromPoint.return_value = canvas
        self.point()
        self.assertEqual(self.sent, [(-265, 60)])
        self.assertTrue(all(call.args == (canvas,) for call in self.parents.call_args_list))
        self.window.elements.assert_not_called()
        self.root.FindAll.assert_not_called()

    def test_foreign_tree_and_parent_cycle_cannot_authorize_click(self):
        foreign = element(50033, 5)
        cycle = element(50025, 6)
        cycle.parent_node = cycle
        for hit in (foreign, cycle, None):
            self.automation.ElementFromPoint.return_value = hit
            with self.subTest(hit=hit), self.assertRaises(RuntimeError):
                self.point()
        self.click.assert_not_called()

    def test_fill_rejects_non_edit_and_unavailable_value_before_click(self):
        occupied = edit(2, self.root)
        sky_controls.value_of(occupied).CurrentValue = "existing"
        readonly = edit(3, self.root)
        sky_controls.value_of(readonly).CurrentIsReadOnly = True
        missing = edit(4, self.root)
        missing.GetCurrentPattern.return_value = None
        password = edit(5, self.root)
        password.CurrentIsPassword = True
        disabled = edit(6, self.root)
        disabled.CurrentIsEnabled = False
        outside = edit(7, self.root)
        outside.rect = (0, 0, 10, 10)
        for hit in (self.root, element(50000, 8, self.root, "Next"), occupied, readonly, missing,
                    password, disabled, outside):
            self.automation.ElementFromPoint.return_value = hit
            with self.subTest(hit=hit), self.assertRaises(RuntimeError):
                self.fill()
        self.click.assert_not_called()
        self.typed.assert_not_called()

    def test_fill_rejects_changed_edit_before_send(self):
        self.automation.ElementFromPoint.side_effect = [edit(2, self.root), edit(3, self.root)]
        with self.assertRaisesRegex(RuntimeError, "изменилось"):
            self.fill()
        self.assertFalse(self.sent)
        self.typed.assert_not_called()

    def test_fill_rejects_same_bounds_with_different_focused_runtime(self):
        self.automation.ElementFromPoint.return_value = edit(2, self.root)
        self.automation.GetFocusedElement.return_value = edit(3, self.root)
        with self.assertRaises(sky_pointer.InputSent):
            self.fill()
        self.assertEqual(self.sent, [(-265, 60)])
        self.typed.assert_not_called()

    def test_fill_accepts_edit_parent_and_matching_focused_runtime(self):
        self.automation.ElementFromPoint.return_value = element(50020, 3, edit(2, self.root))
        focused = edit(2, self.root)
        self.automation.GetFocusedElement.return_value = focused

        def type_once(native, field, text):
            self.assertIs(field, focused)
            sky_controls.value_of(field).CurrentValue = text

        self.typed.side_effect = type_once
        self.assertTrue(self.fill()["verified"])
        self.assertEqual(self.sent, [(-265, 60)])
        self.typed.assert_called_once()

    def test_only_explicit_positive_integer_enables_stream(self):
        for fps in (0, False, True, 1.5, "12", None, Mock()):
            with self.subTest(fps=fps):
                self.engine = Mock()
                self.engine.stream_fps = fps
                self.engine.predict.return_value = POSITION
                self.engine.dexter.timing = {"prediction_ms": 8}
                row = self.point()
                self.assertNotIn("stream", row)
                self.assertFalse(self.engine.predict.call_args.args[1].stream)
                self.assertFalse(self.engine.predict.call_args.kwargs)
        self.user.GetDpiForWindow.assert_not_called()
        self.assertEqual(len(self.sent), 7)

    def test_decision_frame_replaces_initial_and_marks_metrics(self):
        self.window.capture.side_effect = [(BOX, scene(color)) for color in ("red", "green", "green", "green")]

        def locate(image, target, stop, timeout, preview, *, capture, fps, valid):
            self.assertEqual((target, fps), ("green button", 12))
            self.assertTrue(valid())
            return POSITION, capture()

        self.engine.dexter.locate.side_effect = locate
        row = self.point()
        self.assertEqual(self.sent, [(-265, 60)])
        self.assertEqual((row["source"], row["prediction_ms"], row["press_frame_number"]), ("dexter", 23, 2))
        self.assertIn("capture_ms", row)
        self.assertGreaterEqual(row["decision_age_ms"], 0)
        self.assertFalse(row["stream_reaimed"])
        self.assertFalse(row["verified"])
        self.assertEqual([event["event"] for event in self.timeline.events],
                         ["start", "capture", "prediction", "capture", "capture", "prediction_end", "input"])

    @unittest.skipUnless(importlib.util.find_spec("vla_client"), "Dexter SDK")
    def test_dexter_session_observes_new_frame_before_virtual_press(self):
        from .dexter import DISPLAY, Dexter, PointerHow

        def capture(**kwargs):
            return BOX, scene("red" if self.window.capture.call_count == 1 else "green")

        self.window.capture.side_effect = capture
        dexter = self.engine.dexter = Dexter()
        dexter.ready = Mock()

        def play(target, display, timeout, cancel, end_rule):
            stream = dexter.session.stream
            deadline = perf_counter() + 2
            while stream.source.latest(after=1) is None:
                self.assertLess(perf_counter(), deadline)
                self.assertFalse(cancel.wait(.005))
            stream.observation = 5, True
            stream.newest(DISPLAY)
            stream.note_read(5)
            stream.press_id = 5
            command = SimpleNamespace(position=dexter.pointer.cursor, left_down=True, right_down=False, scroll_ticks=0)
            dexter.pointer.apply(command)
            command.left_down = False
            dexter.pointer.apply(command)
            return SimpleNamespace(how=PointerHow.COMPLETE)

        dexter.session = SimpleNamespace(play_pointer=play, stream=None)
        row = self.point()
        self.assertEqual(row["press_frame_id"], 5)
        self.assertGreaterEqual(row["press_frame_number"], 2)
        self.assertEqual(row["fps_limit"], 12)
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(dexter.session.stream)

    def test_unrelated_reference_with_identical_pixels_is_rejected(self):
        self.engine.dexter.locate.side_effect = lambda *args, **kwargs: (POSITION, scene("red"))
        with self.assertRaisesRegex(RuntimeError, "Нет кадра"):
            self.point()
        self.click.assert_not_called()

    def test_target_changes_again_before_native_click(self):
        self.window.capture.side_effect = [(BOX, scene(color)) for color in ("red", "green", "green", "red")]
        self.engine.dexter.locate.side_effect = lambda *args, capture, **kwargs: (POSITION, capture())
        with self.assertRaisesRegex(RuntimeError, "Изображение цели"):
            self.point()
        self.click.assert_not_called()

    def test_single_reaim_before_input(self):
        self.window.capture.side_effect = [(BOX, scene(color)) for color in ("red", "blue", "blue", "blue")]
        self.assertTrue(self.point()["stream_reaimed"])
        self.assertEqual(self.timeline.dexter, 2)
        self.assertEqual(self.engine.dexter.locate.call_count, 2)
        self.assertEqual(self.sent, [(-265, 60)])

    def test_second_target_change_aborts(self):
        self.window.capture.side_effect = [(BOX, scene(color)) for color in ("red", "blue", "green")]
        with self.assertRaisesRegex(RuntimeError, "снова изменилась"):
            self.point()
        self.assertEqual(self.engine.dexter.locate.call_count, 2)
        self.click.assert_not_called()

    def test_changed_capture_box_aborts_even_if_size_matches(self):
        self.window.capture.side_effect = [(BOX, scene("red")), ((-299, 20, -179, 90), scene("red"))]
        with self.assertRaisesRegex(RuntimeError, "Границы"):
            self.point()
        self.click.assert_not_called()

    def test_manual_takeover_between_actions_stops_before_first_frame(self):
        sky_metrics.moved_to(90, 90)
        with self.assertRaisesRegex(RuntimeError, "Курсор"):
            self.point()
        self.window.capture.assert_not_called()
        self.engine.dexter.locate.assert_not_called()
        self.click.assert_not_called()

    def test_stream_stops_before_capture_on_interruption(self):
        for state, changed, reason in (
            (self.mouse, (10, 8), "Курсор"), (self.focus, 18, "фокус"), (self.valid, False, "остановлено"),
            (self.user.GetDpiForWindow, 144, "масштаб"), (self.window.client_box, (-299, 20, -179, 90), "Границы"),
        ):
            def locate(*args, capture, **kwargs):
                previous = state.return_value
                try:
                    state.return_value = changed
                    return POSITION, capture()
                finally:
                    state.return_value = previous

            self.engine.dexter.locate.side_effect = locate
            self.engine.dexter.locate.reset_mock()
            self.window.capture.reset_mock()
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(RuntimeError, reason):
                    self.point()
                self.engine.dexter.locate.assert_called_once()
                self.window.capture.assert_called_once()
                self.click.assert_not_called()

    def test_protected_region_blocks_send(self):
        self.window.protected_regions.return_value = [(-266, 59, -250, 70)]
        with self.assertRaisesRegex(RuntimeError, "защищённом"):
            self.point()
        self.assertFalse(self.sent)

    def test_post_input_failure_is_not_retried(self):
        self.click.side_effect = sky_pointer.InputSent("sent")
        with self.assertRaises(sky_pointer.InputSent):
            self.point()
        self.click.assert_called_once()
        self.engine.dexter.locate.assert_called_once()


class BrowserCancellationTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_click_keeps_input_started(self):
        timeline = sky_metrics.Timeline()
        self.addCleanup(sky_metrics.current.reset, sky_metrics.current.set(timeline))
        data = BytesIO()
        scene("green").save(data, "JPEG")
        page = Mock()
        page.is_closed.return_value = False
        page.screenshot = AsyncMock(return_value=data.getvalue())
        page.mouse.click = AsyncMock(side_effect=CancelledError)
        worker = AsyncMock(return_value=POSITION)
        with self.assertRaises(CancelledError):
            await sky_pointer.browser_click(page, worker, Mock(), "button", lambda: True)
        page.mouse.click.assert_awaited_once_with(*POSITION)
        self.assertEqual([event["event"] for event in timeline.events], ["start", "capture", "input_started"])
