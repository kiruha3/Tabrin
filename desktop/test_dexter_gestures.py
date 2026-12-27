import importlib.util
import unittest
from queue import Queue
from threading import Event, get_ident
from time import perf_counter
from unittest.mock import Mock, patch

from PIL import Image


HAS_SDK = importlib.util.find_spec("vla_client") is not None

if HAS_SDK:
    from vla_client.screen import MouseCommand, ScreenPoint
    from vla_client.session import (
        ActionDropped, CloseInfo, EndRule, Link, Phase, PointerEnd, PointerHow, SessionState, Viewing,
    )
    from vla_protocol import (
        ActionsMessage, CombineRule, CombineRuleName, ImageSchedule, PlayNumbers, ServerConfigMessage, StepStatus,
    )

    from .dexter import DISPLAY, GestureDexter, GestureSession


@unittest.skipUnless(HAS_SDK, "Dexter SDK")
class GestureTests(unittest.TestCase):
    def setUp(self):
        self.owner = get_ident()
        self.image = Image.new("RGB", (384, 384), "white")
        self.sent = []
        self.previews = []
        self.stop = Event()
        self.access = True
        self.dexter = GestureDexter()
        self.connection = Mock(actions=Queue())
        self.connection.config = ServerConfigMessage(
            20, ImageSchedule(1, 1, 1, True), PlayNumbers(.5, 0, .1, 1), CombineRule(CombineRuleName.PLAY_STEPS, {})
        )

        def open_session(session):
            session.display = DISPLAY
            session.current = SessionState(Phase.READY)
            session.link = Link(self.connection, Viewing(DISPLAY, DISPLAY))

        self.open = self.enterContext(patch.object(GestureSession, "open", autospec=True, side_effect=open_session))
        self.addCleanup(self.dexter.close)

    def valid(self):
        self.assertEqual(get_ident(), self.owner)
        return self.access

    def capture(self):
        self.assertEqual(get_ident(), self.owner)
        return Image.new("RGB", self.image.size, "blue")

    def preview(self, jpeg):
        self.assertEqual(get_ident(), self.owner)
        self.previews.append(jpeg)

    def emit(self, *args):
        self.assertEqual(get_ident(), self.owner)
        self.sent.append(args)

    def gesture(self, **overrides):
        params = dict(timeout=2, fps=15, capture=self.capture, valid=self.valid, emit=self.emit, preview=self.preview)
        params.update(overrides)
        instruction = params.pop("instruction", "Drag the handle")
        return self.dexter.gesture(self.image, instruction, self.stop, **params)

    def play(self, callback):
        return self.enterContext(patch.object(GestureSession, "play_pointer", autospec=True, side_effect=callback))

    def test_sdk_steps_and_reuse(self):
        rows = (
            (.5, .5, 0, 0, 0), (.5, .5, 1, 0, 0), (.6, .75, 1, 0, 0), (.6, .75, 0, 0, 0),
            (.5, .5, 0, 1, 0), (.5, .5, 0, 0, 0), (.5, .5, 0, 0, -2),
            (.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0), (.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0),
        )
        observed = []
        read_numbers = []

        def observe(jpeg, state, frame, captured_at, *, request):
            self.assertNotEqual(get_ident(), self.owner)
            observed.append(state)
            if frame == 0:
                read_numbers.append(self.dexter.session.stream.last_number)
                self.connection.actions.put(ActionsMessage("play", rows, 0, 0, 1, StepStatus.COMPLETE))
            return True

        self.connection.send_obs.side_effect = observe
        with patch("vla_client.session.LiveClock") as clock:
            clock.return_value.seconds_until.return_value = .01
            for _ in range(2):
                clock.return_value.frame_at.side_effect = range(1 + len(rows))
                self.sent.clear()
                observed.clear()
                timing = self.gesture(fps=30)
                self.assertEqual(timing["commands"], len(rows))
                self.assertEqual(timing["press_frame_number"], read_numbers[-1])
                self.assertGreater(timing["stream_frames"], 1)
                self.assertEqual(self.sent, [
                    (192, 192, False, False, 0), (192, 192, True, False, 0),
                    (260, 288, True, False, 0), (260, 288, False, False, 0),
                    (192, 192, False, True, 0), (192, 192, False, False, 0),
                    (192, 192, False, False, -2),
                    (192, 192, True, False, 0), (192, 192, False, False, 0),
                    (192, 192, True, False, 0), (192, 192, False, False, 0),
                ])
                self.assertEqual(observed[3][:3], (820 / DISPLAY.w, .75, 1))
                self.assertIsNone(self.dexter.session.stream)
                self.connection.send_instruction.assert_called_with("Drag the handle", 0)
        self.open.assert_called_once()
        self.assertGreaterEqual(len(self.previews), 4)

    def test_sdk_single_click_stops_before_extra_press_and_resets_rule_on_reuse(self):
        def observe(jpeg, state, frame, captured_at, *, request):
            if frame == 0:
                self.connection.actions.put(ActionsMessage("play", rows, 0, 0, 1, status))
            return True

        self.connection.send_obs.side_effect = observe
        with patch("vla_client.session.LiveClock") as clock:
            clock.return_value.seconds_until.return_value = .001
            for button in ("left", "right", None):
                left, right = button != "right", button == "right"
                down = (.5, .5, int(left), int(right), 0)
                up = (.5, .5, 0, 0, 0)
                rows = (up, down, down, up, down, up)
                status = StepStatus.NONE if button else StepStatus.COMPLETE
                clock.return_value.frame_at.side_effect = range(1 + len(rows))
                self.sent.clear()
                options = {"single_click": button} if button else {}
                timing = self.gesture(instruction="Click the handle", **options)
                expected = rows[:4] if button else rows
                self.assertEqual(self.sent, [(192, 192, bool(row[2]), bool(row[3]), 0) for row in expected])
                self.assertEqual(timing["end_rule"], "release" if button else "status")
                self.assertEqual(timing["pointer_how"], "released" if button else "complete")
                self.assertNotIn("verified", timing)
        self.open.assert_called_once()

    def test_single_click_rejects_spurious_release_and_wrong_commands(self):
        def play(session, instruction, display, timeout, cancel, rule):
            self.assertIs(rule, EndRule.RELEASE)
            for command in commands:
                session.desktop.apply(command)
            return PointerEnd(how, 0)

        self.play(play)
        center = ScreenPoint(683, 384)
        up = MouseCommand(center, False, False, 0)
        left = MouseCommand(center, True, False, 0)
        right = MouseCommand(center, False, True, 0)
        both = MouseCommand(center, True, True, 0)
        wheel = MouseCommand(center, False, False, 1)
        drag = MouseCommand(ScreenPoint(693, 384), True, False, 0)
        for button, commands, how, delivered in (
            ("left", (), PointerHow.RELEASED, 0),
            ("left", (up,), PointerHow.RELEASED, 1),
            ("right", (right,), PointerHow.RELEASED, 1),
            ("left", (right, up), PointerHow.RELEASED, 0),
            ("right", (left, up), PointerHow.RELEASED, 0),
            ("left", (both, up), PointerHow.RELEASED, 0),
            ("left", (wheel, left, up), PointerHow.RELEASED, 0),
            ("left", (left, wheel), PointerHow.RELEASED, 1),
            ("left", (left, drag, up), PointerHow.RELEASED, 1),
            ("left", (left, up, left, up), PointerHow.RELEASED, 2),
            ("left", (left, up), PointerHow.COMPLETE, 2),
            ("left", (left, up), PointerHow.STOPPED, 2),
        ):
            self.sent.clear()
            with self.subTest(button=button, commands=commands, how=how):
                with self.assertRaises(RuntimeError):
                    self.gesture(single_click=button)
                self.assertEqual(len(self.sent), delivered)

    def test_single_click_release_must_be_delivered(self):
        def play(session, *args):
            for down in (True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), down, False, 0))
            return PointerEnd(PointerHow.RELEASED, 0)

        self.play(play)
        emit = Mock(side_effect=[None, RuntimeError("release failed")])
        with self.assertRaisesRegex(RuntimeError, "release failed"):
            self.gesture(single_click="left", emit=emit)
        self.assertEqual(emit.call_count, 2)

    def test_invalid_single_click_mode_never_opens(self):
        for value in (True, False, "double", "middle", ""):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.gesture(single_click=value)
        self.open.assert_not_called()

    def test_every_callback_is_acknowledged_before_next_command(self):
        def play(session, instruction, display, timeout, cancel, rule):
            self.assertNotEqual(get_ident(), self.owner)
            self.assertIs(rule, EndRule.STATUS)
            self.assertTrue(0 < timeout <= 2)
            for x in (299, 299, 1066):
                command = MouseCommand(ScreenPoint(x, 767), False, False, 3)
                before = len(self.sent)
                session.desktop.apply(command)
                self.assertEqual(len(self.sent), before + 1)
                self.assertEqual(session.desktop.position(), command.position)
            return PointerEnd(PointerHow.COMPLETE, 0)

        self.play(play)
        self.gesture()
        self.assertEqual(self.sent, [(0, 383, False, False, 3)] * 2 + [(383, 383, False, False, 3)])

    def test_no_replay_after_move(self):
        def dropped(session, *args):
            session.desktop.apply(MouseCommand(ScreenPoint(683, 384), False, False, 0))
            raise ActionDropped(CloseInfo(None, "dropped"), input_sent=False)

        with patch.object(GestureSession, "play_once", autospec=True, side_effect=dropped) as play:
            with self.assertRaisesRegex(RuntimeError, "повтор"):
                self.gesture()
            play.assert_called_once()
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(self.dexter.session)

    def test_emit_failure_cancels_waiting_sdk_and_preserves_exception(self):
        finished = Event()

        def play(session, *args):
            try:
                for down in (True, False):
                    session.desktop.apply(MouseCommand(ScreenPoint(683, 384), down, False, 0))
            finally:
                finished.set()

        self.play(play)
        failure = RuntimeError("intercepted")
        emit = Mock(side_effect=failure)
        with self.assertRaises(RuntimeError) as error:
            self.gesture(emit=emit)
        self.assertIs(error.exception, failure)
        self.assertTrue(finished.wait(1))
        emit.assert_called_once()
        self.assertIsNone(self.dexter.session)

    def test_revocation_during_capture_drops_pending_press(self):
        capturing, finished = Event(), Event()

        def capture():
            capturing.set()
            pointer = self.dexter.session.desktop
            with pointer.changed:
                self.assertTrue(pointer.changed.wait_for(lambda: pointer.pending is not None, 1))
            self.access = False
            return self.image

        def play(session, *args):
            try:
                self.assertTrue(capturing.wait(1))
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), True, False, 0))
            finally:
                finished.set()

        self.play(play)
        with self.assertRaisesRegex(RuntimeError, "остановлен"):
            self.gesture(capture=capture)
        self.assertTrue(finished.wait(1))
        self.assertFalse(self.sent)

    def test_timeout_detaches_stalled_sdk_and_rejects_late_input(self):
        resume, finished = Event(), Event()

        def play(session, instruction, display, timeout, cancel, rule):
            resume.wait(2)
            if cancel.is_set():
                try:
                    session.desktop.apply(MouseCommand(ScreenPoint(683, 384), True, False, 0))
                except RuntimeError:
                    finished.set()

        self.play(play)
        self.connection.close.side_effect = lambda: resume.wait(2)
        start = perf_counter()
        try:
            with self.assertRaisesRegex(RuntimeError, "время"):
                self.gesture(timeout=.2)
            self.assertLess(perf_counter() - start, 1)
        finally:
            resume.set()
        self.assertTrue(finished.wait(1))
        self.assertFalse(self.sent)

    def test_only_confirmed_complete_with_released_commands_succeeds(self):
        def play(session, *args):
            if command is not None:
                session.desktop.apply(command)
            return PointerEnd(how, 0)

        self.play(play)
        move = MouseCommand(ScreenPoint(683, 384), False, False, 0)
        held = MouseCommand(ScreenPoint(683, 384), True, False, 0)
        for how, command in (
            (PointerHow.RELEASED, move), (PointerHow.IMPOSSIBLE, move),
            (PointerHow.STOPPED, move), (PointerHow.TIMED_OUT, move),
            (PointerHow.COMPLETE, held), (PointerHow.COMPLETE, None),
        ):
            with self.subTest(how=how, command=command), self.assertRaises(RuntimeError):
                self.gesture()
            self.assertIsNone(self.dexter.session)

    def test_stop_after_press_never_synthesizes_release_or_repeats(self):
        def play(session, *args):
            for down in (True, False, True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), down, False, 0))

        def emit(*args):
            self.emit(*args)
            self.stop.set()

        self.play(play)
        with self.assertRaisesRegex(RuntimeError, "остановлен"):
            self.gesture(emit=emit)
        self.assertEqual(self.sent, [(192, 192, True, False, 0)])

    def test_geometry_change_cancels_sdk_without_input(self):
        finished = Event()

        def play(session, instruction, display, timeout, cancel, rule):
            if cancel.wait(1):
                finished.set()
            return PointerEnd(PointerHow.STOPPED, 0)

        self.play(play)
        with self.assertRaisesRegex(RuntimeError, "Размер"):
            self.gesture(capture=lambda: Image.new("RGB", (380, 384)))
        self.assertTrue(finished.wait(1))
        self.assertFalse(self.sent)

    def test_disconnected_session_cannot_deliver_press(self):
        def play(session, *args):
            session.current = SessionState(Phase.RECONNECTING)
            session.desktop.apply(MouseCommand(ScreenPoint(683, 384), True, False, 0))

        self.play(play)
        with self.assertRaisesRegex(RuntimeError, "Связь"):
            self.gesture()
        self.assertFalse(self.sent)

    def test_outside_projection_never_emitted(self):
        def play(session, *args):
            session.desktop.apply(MouseCommand(ScreenPoint(0, 384), True, False, 0))

        self.play(play)
        with self.assertRaisesRegex(RuntimeError, "вне снимка"):
            self.gesture()
        self.assertFalse(self.sent)

    def test_already_stopped_never_opens(self):
        self.stop.set()
        with self.assertRaises(RuntimeError):
            self.gesture()
        self.open.assert_not_called()
        self.assertFalse(self.sent)
