import unittest
from contextlib import nullcontext
from threading import Event
from unittest.mock import Mock, patch

from . import sky_gesture as gestures, sky_metrics


class MouseOutputTests(unittest.TestCase):
    def setUp(self):
        self.user = self.enterContext(patch.object(gestures, "user"))
        self.enterContext(patch.object(gestures, "desktop_bounds", return_value=(0, 0, 800, 600)))
        self.pixel = Mock(box=(10, 20, 200, 300), mouse=(10, 20))
        self.pixel.window.hwnd = self.user.GetAncestor.return_value = 7
        self.pixel.window.client_box.return_value = self.pixel.box
        self.pixel.active.return_value = True
        self.events = []
        self.buttons = set()
        self.user.GetAsyncKeyState.side_effect = lambda key: 0x8000 if key in self.buttons else 0
        self.user.GetDoubleClickTime.return_value = 500
        self.user.SendInput.side_effect = self.receive
        self.output = gestures.MouseOutput(self.pixel)

    def receive(self, count, event, size):
        flags = event._obj.mouse.flags
        self.events.append(flags)
        for key, down, up in ((1, 2, 4), (2, 8, 16)):
            if flags & down:
                self.buttons.add(key)
            if flags & up:
                self.buttons.discard(key)
        return 1

    def test_drag(self):
        for x, held in ((1, True), (2, True), (3, True), (3, False)):
            self.output.emit(x, 0, held, False, 0)
        self.assertEqual(self.events, [0xC001, 2, 0xC001, 0xC001, 4])
        self.assertEqual(self.output.held_moves, 2)
        self.pixel.verify.assert_called_once_with(11, 20)

    def test_press_time_starts_after_verification_before_send(self):
        with patch.object(gestures, "perf_counter", side_effect=[1.0, 1.1, 1.11, 1.12]):
            pressed_at = self.output.emit(0, 0, True, False, 0)
        self.assertEqual(pressed_at, 1.11)
        self.assertEqual(pressed_at, self.output.first_press)
        self.assertIsNone(self.output.emit(0, 0, False, False, 0))

    def test_hover_changed_target(self):
        def verify(x, y):
            if self.events == [0xC001]:
                raise RuntimeError("Send")
        self.pixel.verify.side_effect = verify
        with self.assertRaisesRegex(RuntimeError, "Send"):
            self.output.emit(2, 2, True, False, 0)
        self.assertEqual(self.events, [0xC001])
        self.assertIsNone(self.output.first_press)

    def test_cancel_between_press_and_wheel(self):
        self.pixel.active.side_effect = lambda: not self.buttons
        with self.assertRaises(RuntimeError):
            self.output.emit(0, 0, True, False, 1)
        self.output.release()
        self.assertEqual(self.events, [2, 4])

    def test_overlap_between_press_and_wheel(self):
        self.user.GetAncestor.side_effect = lambda *_: 8 if self.buttons else 7
        with self.assertRaises(RuntimeError):
            self.output.emit(0, 0, True, False, 1)
        self.output.release()
        self.assertEqual(self.events, [2, 4])

    def test_no_extra_press(self):
        for instruction, count in (("Click X", 1), ("Double-click X", 2)):
            self.events.clear()
            output = gestures.MouseOutput(self.pixel, instruction)
            for _ in range(count):
                output.emit(0, 0, True, False, 0)
                output.emit(0, 0, False, False, 0)
            with self.assertRaisesRegex(RuntimeError, "лишнее"):
                output.emit(1, 1, True, False, 0)
            self.assertEqual(self.events, [2, 4] * count)

    def test_double_click_rejects_drag_new_position_and_late_press(self):
        output = gestures.MouseOutput(self.pixel, "Double click the item")
        output.emit(0, 0, True, False, 0)
        for held in (True, False):
            with self.assertRaisesRegex(RuntimeError, "Точка"):
                output.emit(5, 6, held, False, 0)
        output.emit(0, 0, False, False, 0)
        with self.assertRaisesRegex(RuntimeError, "Точка"):
            output.emit(165, 165, True, False, 0)
        with patch.object(gestures, "perf_counter", return_value=output.first_press + .6):
            with self.assertRaisesRegex(RuntimeError, "интервал"):
                output.emit(0, 0, True, False, 0)
        self.assertEqual(self.events, [2, 4])
        self.assertFalse(self.buttons)

    def test_scroll_describes_the_wheel_without_changing_the_target(self):
        for command, expected in (
            ("Scroll down inside the REPORTS list", "Scroll down using the mouse wheel over the REPORTS list"),
            ("Scroll up", "Scroll up using the mouse wheel"),
            ("Scroll down over 'Q1'", "Scroll down using the mouse wheel over 'Q1'"),
            ("Click the wheel", "Click the wheel"),
        ):
            with self.subTest(command=command):
                self.assertEqual(gestures.gesture_instruction(command), expected)
                self.assertEqual(gestures.gesture_instruction(expected), expected)

    def test_scroll_never_sends_a_click_or_wrong_direction(self):
        for command, args in (("Scroll down", (True, False, 0)), ("Scroll up", (False, True, 0)),
                              ("Scroll down", (False, False, 1)), ("Scroll up", (False, False, -1)),
                              ("Double-click", (False, True, 0)), ("Double click", (False, False, 1))):
            with self.subTest(command=command, args=args), self.assertRaises(RuntimeError):
                gestures.MouseOutput(self.pixel, command).emit(1, 1, *args)
        self.assertFalse(self.events)
        gestures.MouseOutput(self.pixel, "Scroll down").emit(0, 0, False, False, -3)
        self.assertEqual(self.events, [0x0800])

    def test_wheel_delta_respects_the_configured_number_of_lines(self):
        def read_lines(action, unused, result, flags):
            result._obj.value = 3
            return 1
        self.user.SystemParametersInfoW.side_effect = read_lines
        self.assertEqual(gestures.wheel_delta(-3), -120)
        self.assertEqual(gestures.wheel_delta(1), 40)

    def test_right_and_wheel(self):
        self.output.emit(0, 0, False, True, 0)
        self.output.emit(0, 0, False, False, -3)
        self.assertEqual(self.events, [8, 16, 0x0800])
        self.assertEqual(self.output.scroll_ticks, 3)
        self.assertEqual(self.output.right_presses, 1)
        self.assertEqual(self.pixel.verify.call_count, 2)

    def test_send_time_and_press_timestamp_exclude_slow_guard(self):
        now = 1.
        checks = []

        def guard(*, quick):
            nonlocal now
            checks.append(quick)
            now += .005 if quick else .3

        def send(*args):
            nonlocal now
            now += .002
            return self.receive(*args)

        token = gestures.input_guard.set(guard)
        self.addCleanup(gestures.input_guard.reset, token)
        self.user.SendInput.side_effect = send
        with patch.object(gestures, "perf_counter", side_effect=lambda: now):
            pressed = self.output.emit(0, 0, True, False, 0)
            self.assertAlmostEqual(pressed, now - .002)
            self.assertAlmostEqual(self.output.send_time, .002)
            self.assertEqual(checks.count(False), 1)
            self.output.release()
            self.assertAlmostEqual(self.output.send_time, .004)

    def test_native_boundary_rechecks_after_event_preparation(self):
        expired = False

        def guard(*, quick):
            if expired:
                raise RuntimeError("expired")

        def prepare(*args):
            nonlocal expired
            expired = True
            return mouse(*args)

        mouse = gestures.Mouse
        token = gestures.input_guard.set(guard)
        self.addCleanup(gestures.input_guard.reset, token)
        with patch.object(gestures, "Mouse", side_effect=prepare):
            for args in ((1, 0, False, False, 0), (0, 0, True, False, 0),
                         (0, 0, False, True, 0), (0, 0, False, False, -1)):
                expired = False
                with self.subTest(args=args), self.assertRaisesRegex(RuntimeError, "expired"):
                    self.output.emit(*args)
        self.user.SendInput.assert_not_called()

    def test_stop_between_move_and_down_blocks_press_but_not_emergency_release(self):
        def guard(*, quick):
            if self.events:
                raise RuntimeError("stop")

        token = gestures.input_guard.set(guard)
        self.addCleanup(gestures.input_guard.reset, token)
        with self.assertRaisesRegex(RuntimeError, "stop"):
            self.output.emit(1, 1, True, False, 0)
        self.assertEqual(self.events, [0xC001])
        self.events.clear()
        with self.assertRaisesRegex(RuntimeError, "stop"):
            self.output.emit(1, 1, True, False, 1)
        self.output.release()
        self.output.release()
        self.assertEqual(self.events, [2, 4])
        self.assertFalse(self.buttons)

    def test_release_retry(self):
        self.output.emit(0, 0, False, True, 0)
        self.user.SendInput.side_effect = [0, 1]
        self.output.release()
        self.output.release()
        self.assertFalse(self.output.right)
        self.assertEqual(self.user.SendInput.call_count, 3)

    def test_release_failure_bounded(self):
        self.output.emit(0, 0, True, False, 0)
        self.user.SendInput.side_effect = [0, 0]
        with self.assertRaises(gestures.InputSent):
            self.output.release()
        self.assertTrue(self.output.left)
        self.assertEqual(self.user.SendInput.call_count, 3)

    def test_rate_and_measurements_use_the_gesture_session(self):
        timeline = sky_metrics.Timeline()
        self.addCleanup(sky_metrics.current.reset, sky_metrics.current.set(timeline))

        def click(*args, emit, **kwargs):
            timeline.mark("frame", source_number=2)
            timeline.mark("frame", source_number=3)
            emit(0, 0, True, False, 0)
            emit(0, 0, False, False, 0)
            return dict(press_frame_number=2, press_frame_age_ms=118.2, connection_reused=False,
                        stream_frames=3, stream_fps=8.5, command_wait_ms=0.1, unrelated="ignored",
                        connection_before="pending_release_end", connection_after_wait="pending_release_end",
                        session_end_wait_ms=80.2, session_end_wait_limit_ms=80, connection_action="reopen")
        for name in ("guard", "cursor", "NativeInput", "title", "PixelTarget"):
            mocked = self.enterContext(patch.object(gestures, name))
            if name == "PixelTarget":
                mocked.return_value = self.pixel
            if name == "title":
                mocked.return_value = "Control"
        self.pixel.window.capture.return_value = self.pixel.box, Mock()
        vision = Mock()
        vision.gestures.gesture.side_effect = click
        for rate in (0, 5, 10, 15):
            timeline.mark("step")
            vision.stream_fps = rate
            with patch.dict(gestures.environ, TABRIN_DEXTER="1"):
                step = gestures.perform(self.pixel.window, vision, "Click X", lambda: True)
            params = vision.gestures.gesture.call_args.kwargs
            self.assertEqual(params["fps"], rate or 10)
            self.assertGreater(params["initial_captured_at"], 0)
            self.assertEqual((step["press_frame_number"], step["press_frame_age_ms"]), (2, 118.2))
            self.assertEqual((step["connection_reused"], step["stream_fps"]), (False, 8.5))
            self.assertEqual(step["connection_action"], "reopen")
            self.assertEqual(step["connection_before"], "pending_release_end")
            self.assertEqual(step["connection_after_wait"], "pending_release_end")
            self.assertEqual((step["session_end_wait_ms"], step["session_end_wait_limit_ms"]), (80.2, 80))
            self.assertNotIn("unrelated", step)
        frames = [e for e in timeline.events if e["event"] == "press_frame"]
        self.assertEqual([e["decision_frame_id"] for e in frames], [1, 3, 5, 7])

    def test_stop_during_gesture_metrics_keeps_input_and_suppresses_decision(self):
        from .dexter_stream import GestureAborted, GestureCancelled, GestureInvalidated
        from .sky_frame_access import FrameAccess

        for name in ("guard", "cursor", "NativeInput", "title", "PixelTarget"):
            mocked = self.enterContext(patch.object(gestures, name))
            if name == "PixelTarget":
                mocked.return_value = self.pixel
            if name == "title":
                mocked.return_value = "Control"
        self.enterContext(patch.dict(gestures.environ, TABRIN_DEXTER="1"))
        self.pixel.window.capture.return_value = self.pixel.box, Mock()
        local, global_stop = Event(), Event()
        access = FrameAccess(None, lambda: True)
        self.enterContext(patch.object(gestures, "window_frames", return_value=nullcontext(access)))
        self.enterContext(patch.object(gestures, "stopped", global_stop))
        vision = Mock()
        for stop, expected in ((local, GestureAborted), (global_stop, GestureCancelled), (None, GestureCancelled),
                               (access.revoked, GestureInvalidated)):
            with self.subTest(expected=expected):
                local.clear()
                global_stop.clear()
                timeline = sky_metrics.Timeline()
                token = sky_metrics.current.set(timeline)
                timeline.mark("step")

                def click(*args, emit, **kwargs):
                    timeline.mark("frame", source_number=1)
                    emit(0, 0, True, False, 0)
                    emit(0, 0, False, False, 0)
                    if stop is not None:
                        stop.set()
                    return dict(press_frame_number=1)

                def valid():
                    if stop is None and timeline.first.get("input") is not None:
                        global_stop.set()
                    return True

                vision.gestures.gesture.side_effect = click
                try:
                    with self.assertRaises(expected):
                        gestures.perform(self.pixel.window, vision, "Click X", valid, cancel=local)
                finally:
                    sky_metrics.current.reset(token)
                self.assertFalse(self.buttons)
                events = [e["event"] for e in timeline.events]
                self.assertEqual(events.count("input"), 2)
                self.assertNotIn("press_frame", events)

    def test_disconnect_releases_button(self):
        def disconnect(*args, emit, **kwargs):
            emit(0, 0, True, False, 0)
            raise RuntimeError("disconnect")
        for name in ("guard", "cursor", "NativeInput", "title", "PixelTarget"):
            mocked = self.enterContext(patch.object(gestures, name))
            if name == "PixelTarget":
                mocked.return_value = self.pixel
            if name == "title":
                mocked.return_value = "Control"
        vision = Mock()
        vision.gestures.gesture.side_effect = disconnect
        self.pixel.window.capture.return_value = self.pixel.box, Mock()
        with patch.dict(gestures.environ, TABRIN_DEXTER="1"), self.assertRaisesRegex(RuntimeError, "disconnect"):
            gestures.perform(self.pixel.window, vision, "Drag X", lambda: True)
        self.assertEqual(self.events, [2, 4])
        self.assertFalse(self.buttons)

    def test_user_takeover_and_outside(self):
        with self.assertRaises(RuntimeError):
            self.output.emit(190, 0, True, False, 0)
        self.pixel.active.return_value = False
        with self.assertRaises(RuntimeError):
            self.output.emit(0, 0, True, False, 0)
        self.assertFalse(self.events)
