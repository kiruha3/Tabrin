import importlib.util
import unittest
from threading import Event, get_ident
from time import perf_counter
from unittest.mock import Mock, patch

from PIL import Image


HAS_SDK = importlib.util.find_spec("vla_client") is not None

if HAS_SDK:
    from vla_client.screen import MouseCommand, ScreenPoint
    from vla_client.session import (
        ActionDropped, CloseInfo, Connection, EndRule, Link, Phase, PointerEnd, PointerHow, SessionState, Viewing,
    )
    from vla_protocol import (
        ActionsMessage, CombineRule, CombineRuleName, ImageSchedule, MessageType, PlayNumbers,
        ServerConfigMessage, SessionMessage, StepStatus,
    )

    from . import sky_frame_access
    from .dexter import DISPLAY, Dexter, FrameEncoder, GestureDexter, GesturePointer, GestureSession, Projection, StreamSession
    from .dexter_stream import GestureCancelled, GestureInvalidated, GestureTimeout, LiveFrames, LocateStopped, LocateTimeout
    from .sky_frames import FrameScope


@unittest.skipUnless(HAS_SDK, "Dexter SDK")
class GestureTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS=""))
        self.owner = get_ident()
        self.image = Image.new("RGB", (384, 384), "white")
        self.sent = []
        self.previews = []
        self.stop = Event()
        self.access = True
        self.dexter = GestureDexter()
        self.connection = self.make_connection()

        def open_session(session):
            session.display = DISPLAY
            session.current = SessionState(Phase.READY)
            session.link = Link(self.connection, Viewing(DISPLAY, DISPLAY))

        self.open = self.enterContext(patch.object(GestureSession, "open", autospec=True, side_effect=open_session))
        self.addCleanup(self.dexter.close)

    def make_connection(self, acknowledge_end=True):
        connection = Connection("", None, None, Mock())
        connection.config = ServerConfigMessage(
            20, ImageSchedule(1, 1, 1, True), PlayNumbers(.5, 0, .1, 1), CombineRule(CombineRuleName.PLAY_STEPS, {})
        )

        def send(message):
            if not isinstance(message, SessionMessage):
                return
            if message.type == MessageType.SESSION_BEGIN:
                connection.route(SessionMessage(MessageType.SESSION_READY, message.session_id))
            elif message.type == MessageType.SESSION_END and acknowledge_end:
                connection.route(SessionMessage(MessageType.SESSION_ENDED, message.session_id))

        connection.send = send
        connection.send_instruction = Mock(wraps=connection.send_instruction)
        connection.send_obs = Mock()
        connection.close = Mock()
        return connection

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
                self.connection.actions.put(ActionsMessage("play", rows, 0, 0, 1, StepStatus.COMPLETE))
            return True

        self.connection.send_obs.side_effect = observe
        with (
            patch("vla_client.session.LiveClock") as clock,
            patch("desktop.dexter.sky_frame_access.observer", return_value=lambda frame: read_numbers.append(frame.number)),
        ):
            clock.return_value.seconds_until.return_value = .01
            for reused in (False, True):
                clock.return_value.frame_at.side_effect = range(1 + len(rows))
                self.sent.clear()
                observed.clear()
                read_numbers.clear()
                timing = self.gesture(fps=30)
                self.assertEqual(timing["commands"], len(rows))
                self.assertIs(timing["connection_reused"], reused)
                self.assertEqual(timing["connection_action"], "reuse" if reused else "open")
                self.assertGreater(timing["projection_ms"], 0)
                self.assertGreaterEqual(timing["command_wait_ms"], timing["max_command_wait_ms"])
                for key in ("press_wait_ms", "release_wait_ms"):
                    self.assertLessEqual(0, timing[key])
                    self.assertLessEqual(timing[key], timing["max_command_wait_ms"])
                self.assertEqual(timing["press_frame_number"], read_numbers[0])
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

    def test_reuse_requires_end_acknowledgement_and_no_pending_frames(self):
        connection = Connection("", None, None, Mock())
        connection.config = self.connection.config
        connection.close = Mock()
        self.connection = connection
        rows = ((.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0))
        ids = []
        send_obs = connection.send_obs

        def observe(jpeg, state, frame, captured_at, *, request):
            if frame == 0:
                self.assertFalse(self.dexter.can_reuse())
                ids.append(connection.session_id)
                connection.route(SessionMessage(MessageType.SESSION_READY, ids[-1]))
                connection.route(ActionsMessage(ids[-1], rows, 0, 0, 1, StepStatus.COMPLETE))
            return send_obs(jpeg, state, frame, captured_at, request=request)

        connection.send_obs = observe
        self.assertFalse(self.dexter.can_reuse())
        for reused in (False, True):
            timing = self.gesture(instruction="Click", single_click="left")
            self.assertIs(timing["connection_reused"], reused)
            self.assertIsNone(self.dexter.session.play)
            self.assertIsNone(self.dexter.session.stream)
            self.assertIsNone(self.dexter.session.desktop.press)
            self.assertIsNone(connection.session_id)
            self.assertFalse(self.dexter.can_reuse())
            while not connection.outbound.empty():
                connection.outbound.get_nowait()
            self.assertFalse(self.dexter.can_reuse())
            connection.route(SessionMessage(MessageType.SESSION_ENDED, ids[-1]))
            self.assertTrue(self.dexter.can_reuse())
        self.assertNotEqual(ids[0], ids[1])
        self.assertEqual(len(ids), 2)
        self.open.assert_called_once()

    def click_connection(self, acknowledge_end=True):
        connection = self.make_connection(acknowledge_end)
        rows = ((.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0))

        def respond(jpeg, state, frame, captured_at, *, request):
            if frame == 0:
                connection.route(ActionsMessage(connection.session_id, rows, 0, 0, 1, StepStatus.COMPLETE))
            return True

        connection.send_obs.side_effect = respond
        return connection

    def test_release_wait_is_opt_in_and_bounded(self):
        from .dexter import session_end_wait_ms

        for value, expected in (("", 0), ("off", 0), ("-1", 0), ("0", 0), ("120", 120), ("999", 250)):
            with self.subTest(value=value), patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS=value):
                self.assertEqual(session_end_wait_ms(), expected)

    def test_wait_reuses_only_after_the_matching_release_end_and_refreshes_old_frame(self):
        old = self.connection = self.click_connection(False)
        initial = self.gesture(single_click="left")
        self.assertEqual((initial["connection_before"], initial["connection_action"]), ("none", "open"))
        first_id, = old.ending_session_ids

        def confirm(seconds):
            self.assertLessEqual(seconds, .005)
            self.assertFalse(self.dexter.can_reuse())
            old.route(SessionMessage(MessageType.SESSION_ENDED, first_id))

        capture = Mock(side_effect=self.capture)
        with (patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS="120"),
              patch.object(self.stop, "wait", side_effect=confirm) as wait):
            timing = self.gesture(single_click="left", capture=capture, initial_captured_at=perf_counter() - 1, fps=1)
        wait.assert_called_once()
        capture.assert_called_once()
        self.assertTrue(timing["connection_reused"])
        self.assertEqual(timing["connection_action"], "reuse_after_end")
        self.assertEqual(timing["connection_before"], "pending_release_end")
        self.assertEqual(timing["connection_after_wait"], "idle")
        self.assertGreater(timing["session_end_wait_ms"], 0)
        self.assertEqual(timing["session_end_wait_limit_ms"], 120)
        self.open.assert_called_once()
        self.assertNotIn(first_id, old.ending_session_ids)
        self.assertEqual(old.send_instruction.call_count, 2)
        self.assertEqual([cmd[2] for cmd in self.sent], [True, False] * 2)

    def test_late_action_during_frame_refresh_blocks_play_after_ack(self):
        old = self.connection = self.click_connection(False)
        self.gesture(single_click="left")

        def confirm(seconds):
            old.route(SessionMessage(MessageType.SESSION_ENDED, next(iter(old.ending_session_ids))))

        def capture():
            old.actions.put(object())
            return self.capture()

        with (patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS="120"),
              patch.object(self.stop, "wait", side_effect=confirm),
              self.assertRaisesRegex(RuntimeError, "не готово")):
            self.gesture(single_click="left", capture=capture, initial_captured_at=perf_counter() - 2)
        self.assertIsNone(self.dexter.session)
        self.open.assert_called_once()
        old.send_instruction.assert_called_once()
        self.assertEqual([cmd[2] for cmd in self.sent], [True, False])

    def test_expired_release_wait_opens_clean_connection_once(self):
        old = self.connection = self.click_connection(False)
        self.gesture(single_click="left")
        self.connection = self.click_connection()
        with patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS="5"):
            timing = self.gesture(single_click="left")
        self.assertFalse(timing["connection_reused"])
        self.assertEqual(timing["connection_action"], "reopen")
        self.assertEqual(timing["connection_after_wait"], "pending_release_end")
        self.assertGreaterEqual(timing["session_end_wait_ms"], 5)
        self.assertEqual(self.open.call_count, 2)
        old.send_instruction.assert_called_once()
        self.connection.send_instruction.assert_called_once()
        self.assertEqual([cmd[2] for cmd in self.sent], [True, False] * 2)

    def test_release_wait_rejects_unrelated_or_occupied_sessions(self):
        for cause, state in (("status", "pending_replies"), ("reply", "pending_replies"),
                             ("actions", "queued_actions"), ("outbound", "queued_output"), ("active", "active")):
            with self.subTest(cause=cause), patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS="120"):
                self.dexter.close()
                old = self.connection = self.click_connection(False)
                self.gesture(single_click=None if cause == "status" else "left")
                if cause == "reply":
                    old.await_reply(MessageType.SESSION_ENDED, "different")
                if cause in ("actions", "outbound"):
                    getattr(old, cause).put(object())
                if cause == "active":
                    old.session_id = "active"
                self.connection = self.click_connection()
                with patch.object(self.stop, "wait", side_effect=AssertionError("unexpected wait")):
                    timing = self.gesture(single_click="left")
                self.assertEqual(timing["connection_before"], state)
                self.assertEqual(timing["connection_action"], "reopen")
                self.assertEqual(timing["session_end_wait_ms"], 0)
                self.assertFalse(timing["connection_reused"])
                old.send_instruction.assert_called_once()

    def test_ack_does_not_authorize_replaced_disconnected_or_dirty_link(self):
        for cause, state in (("link", "link_changed"), ("lost", "closed"), ("extra", "queued_actions")):
            with self.subTest(cause=cause):
                self.dexter.close()
                old = self.connection = self.click_connection(False)
                self.gesture(single_click="left")
                self.connection = self.click_connection()

                def confirm(seconds):
                    old.route(SessionMessage(MessageType.SESSION_ENDED, next(iter(old.ending_session_ids))))
                    if cause == "link":
                        self.dexter.session.link = Link(old, Viewing(DISPLAY, DISPLAY))
                    if cause == "lost":
                        old.closed = CloseInfo(None, "lost")
                    if cause == "extra":
                        old.actions.put(object())

                with (patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS="120"),
                      patch.object(self.stop, "wait", side_effect=confirm)):
                    timing = self.gesture(single_click="left")
                self.assertEqual(timing["connection_before"], "pending_release_end")
                self.assertEqual(timing["connection_after_wait"], state)
                self.assertEqual(timing["connection_action"], "reopen")
                self.assertFalse(timing["connection_reused"])
                old.send_instruction.assert_called_once()
                self.connection.send_instruction.assert_called_once()

    def test_stop_close_revocation_and_deadline_win_over_ack_before_next_gesture(self):
        for cause, code in (("stop", "gesture_cancelled"), ("close", "gesture_cancelled"),
                            ("access", "gesture_invalidated"), ("cancel", "gesture_aborted"),
                            ("deadline", "gesture_timeout")):
            self.stop.clear()
            self.access = True
            self.sent.clear()
            self.open.reset_mock()
            old = self.connection = self.click_connection(False)
            self.gesture(single_click="left")
            cancel = Event()
            expired = Event()

            def confirm(seconds):
                old.route(SessionMessage(MessageType.SESSION_ENDED, next(iter(old.ending_session_ids))))
                if cause == "stop":
                    self.stop.set()
                if cause == "close":
                    self.dexter.close()
                if cause == "access":
                    self.access = False
                if cause == "cancel":
                    cancel.set()
                expired.set()

            def clock():
                return perf_counter() + (10 if expired.is_set() else 0)

            with (self.subTest(cause=cause), patch.dict("os.environ", TABRIN_DEXTER_END_WAIT_MS="120"),
                  patch.object(self.stop, "wait", side_effect=confirm),
                  patch("desktop.dexter.perf_counter", side_effect=clock), self.assertRaises(RuntimeError) as caught):
                self.gesture(single_click="left", cancel=cancel)
            self.assertEqual(caught.exception.code, code)
            self.assertIsNone(self.dexter.session)
            self.open.assert_called_once()
            old.send_instruction.assert_called_once()
            self.assertEqual([cmd[2] for cmd in self.sent], [True, False])

    def test_unacknowledged_end_opens_new_connection_without_waiting(self):
        old = self.connection = self.make_connection(acknowledge_end=False)
        new = self.make_connection()
        closing, resume = Event(), Event()

        def close():
            closing.set()
            resume.wait(2)

        old.close.side_effect = close
        rows = ((.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0))

        def respond(connection):
            def observe(jpeg, state, frame, captured_at, *, request):
                if frame == 0:
                    connection.route(ActionsMessage(connection.session_id, rows, 0, 0, 1, StepStatus.COMPLETE))
                return True
            return observe

        old.send_obs.side_effect = respond(old)
        new.send_obs.side_effect = respond(new)
        try:
            self.gesture(instruction="First", single_click="left")
            self.assertTrue(old.ending_session_ids)
            self.connection = new
            timing = self.gesture(instruction="Second", single_click="left", timeout=1)
            self.assertFalse(timing["connection_reused"])
            self.assertEqual(timing["connection_action"], "reopen")
            self.assertEqual(timing["connection_before"], "pending_release_end")
            self.assertEqual(timing["session_end_wait_ms"], 0)
            self.assertEqual(timing["session_end_wait_limit_ms"], 0)
            self.assertTrue(closing.wait(1))
            self.assertTrue(self.dexter.can_reuse())
            old.send_instruction.assert_called_once_with("First", 0)
            new.send_instruction.assert_called_once_with("Second", 0)
            self.assertEqual(self.open.call_count, 2)
        finally:
            resume.set()

    def test_age_requires_first_down_send_timestamp_inside_callback(self):
        rows = ((.5, .5, 1, 0, 0), (.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0))

        def observe(jpeg, state, frame, captured_at, *, request):
            if frame == 0:
                self.connection.route(ActionsMessage(self.connection.session_id, rows, 0, 0, 1, StepStatus.COMPLETE))
            return True

        def emit(*args):
            self.emit(*args)
            if len(self.sent) == 1:
                return stamp
            return perf_counter()

        self.connection.send_obs.side_effect = observe
        with patch("vla_client.session.LiveClock") as clock:
            clock.return_value.seconds_until.return_value = .001
            for stamp in (None, True, float("nan"), perf_counter() - .02, perf_counter() + 60):
                with self.subTest(stamp=stamp):
                    clock.return_value.frame_at.side_effect = range(4)
                    self.sent.clear()
                    timing = self.gesture(single_click="left", emit=emit, initial_captured_at=perf_counter() - .1)
                    self.assertIsNone(timing["press_frame_age_ms"])

    def locate_client(self):
        self.enterContext(patch.object(StreamSession, "open", autospec=True, side_effect=self.open.side_effect))
        self.enterContext(patch.object(sky_frame_access, "stopped", Event()))
        client = Dexter()
        self.addCleanup(client.close)
        return client

    def test_locate_timeout_and_stop_before_setup_and_from_sdk(self):
        client = self.locate_client()
        for stopped, error in ((False, LocateTimeout), (True, LocateStopped)):
            if stopped:
                self.stop.set()
            with self.assertRaises(error):
                client.locate(self.image, "dot", self.stop, 0, None)
            self.assertIsNone(client.session)
        self.stop.clear()
        for how, error in ((PointerHow.TIMED_OUT, LocateTimeout), (PointerHow.STOPPED, LocateStopped)):
            with (patch.object(StreamSession, "play_pointer", return_value=PointerEnd(how, 0)),
                  self.assertRaises(error)):
                client.locate(self.image, "dot", self.stop, 2, None)
            self.assertIsNone(client.session)

    def test_locate_expiry_at_send_yields_to_stop_and_real_access_loss(self):
        client = self.locate_client()
        expired = Event()

        def clock():
            return perf_counter() + (10 if expired.is_set() and get_ident() != self.owner else 0)

        def send(*args, **kwargs):
            if cause in ("access", "both"):
                access.revoked.set()
            if cause == "source":
                client.session.stream.source.revoke()
            if cause == "stop":
                self.stop.set()
            if cause == "valid":
                self.access = False
            if cause != "access":
                expired.set()
            return True

        for cause, code in (("timer", "locate_timeout"), ("access", "locate_invalidated"),
                            ("both", "locate_invalidated"), ("source", "locate_invalidated"), ("valid", "locate_invalidated"),
                            ("stop", "locate_stopped")):
            expired.clear()
            self.access = True
            self.connection = self.make_connection()
            self.connection.send_obs.side_effect = send
            access = sky_frame_access.FrameAccess(FrameScope(1, (0, 0, *self.image.size)), lambda: True)
            with (self.subTest(cause=cause), sky_frame_access.bind(access, perf_counter()),
                  patch("desktop.dexter.perf_counter", side_effect=clock), self.assertRaises(RuntimeError) as caught):
                client.locate(self.image, "dot", self.stop, 2, None, capture=self.capture, valid=lambda: self.access)
            self.assertEqual(caught.exception.code, code)
            self.assertIsNone(client.session)
            self.assertFalse(client.pointer.press)
            self.connection.send_obs.assert_called_once()

    def test_locate_deadline_after_projection_blocks_publication_and_cancels_sdk(self):
        client = self.locate_client()
        expired, cancelled = Event(), Event()
        encode = FrameEncoder.encode

        def project(encoder, image):
            jpeg = encode(encoder, image)
            if image is not self.image:
                expired.set()
            return jpeg

        def play(instruction, display, timeout, cancel, rule):
            if cancel.wait(2):
                cancelled.set()
            return PointerEnd(PointerHow.STOPPED, 0)

        def clock():
            return perf_counter() + (10 if expired.is_set() else 0)

        with (patch.object(StreamSession, "play_pointer", side_effect=play),
              patch.object(FrameEncoder, "encode", project), patch("desktop.dexter.perf_counter", side_effect=clock),
              self.assertRaises(LocateTimeout)):
            client.locate(self.image, "dot", self.stop, 2, None, capture=self.capture, valid=lambda: True)
        self.assertTrue(expired.is_set())
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(client.session)

    def test_locate_sdk_timeout_does_not_revoke_source_during_concurrent_publish(self):
        client = self.locate_client()
        capturing, expired, finishing, published = Event(), Event(), Event(), Event()
        publish = LiveFrames.publish
        end = StreamSession.end_remote

        def clock():
            return perf_counter() + (10 if expired.is_set() and get_ident() != self.owner else 0)

        def capture():
            capturing.set()
            self.assertTrue(finishing.wait(2))
            return self.capture()

        def send(*args, **kwargs):
            self.assertTrue(capturing.wait(2))
            expired.set()
            return True

        def finish(session, connection):
            finishing.set()
            self.assertTrue(published.wait(2))
            end(session, connection)

        def race(stream, image, jpeg, **kwargs):
            frame = publish(stream, image, jpeg, **kwargs)
            if frame.number == 2:
                published.set()
            return frame

        self.connection.send_obs.side_effect = send
        with (patch.object(StreamSession, "end_remote", finish), patch.object(LiveFrames, "publish", race),
              patch("desktop.dexter.perf_counter", side_effect=clock), self.assertRaises(LocateTimeout)):
            client.locate(self.image, "dot", self.stop, 3, None, capture=capture, valid=lambda: True)
        self.assertTrue(published.is_set())
        self.connection.send_obs.assert_called_once()
        self.assertIsNone(client.session)
        self.assertFalse(client.pointer.press)

    def test_full_sdk_queue_rejects_intermediate_frame_before_click_or_gesture(self):
        from queue import Queue

        rows = ((.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0))
        for mode in ("locate", "gesture"):
            with self.subTest(mode=mode):
                dexter = Dexter() if mode == "locate" else self.dexter
                self.addCleanup(dexter.close)
                self.connection = connection = self.make_connection()
                connection.outbound = Queue(maxsize=1)
                attempts, observed, previews = [], [], []
                self.sent.clear()

                def send(jpeg, state, frame, captured_at, *, request):
                    sent = Connection.send_obs(connection, jpeg, state, frame, captured_at, request=request)
                    attempts.append((frame, request, sent, jpeg))
                    if frame == 1:
                        connection.outbound.get_nowait()
                    if frame in (0, 1):
                        fresh = Image.new("RGB", self.image.size, "blue" if frame == 0 else "red")
                        dexter.session.stream.publish(fresh, Projection(fresh).jpeg)
                    if frame == 2:
                        connection.route(ActionsMessage(connection.session_id, rows, 3, 1, 1, StepStatus.COMPLETE))
                    return sent

                connection.send_obs.side_effect = send
                with (
                    patch.object(StreamSession, "open", autospec=True, side_effect=self.open.side_effect),
                    patch("desktop.dexter.sky_frame_access.observer", return_value=observed.append),
                    patch("vla_client.session.LiveClock") as clock,
                    self.assertLogs("vla_client.session", level="WARNING"),
                ):
                    clock.return_value.seconds_until.return_value = .001
                    clock.return_value.frame_at.side_effect = range(5)
                    clock.return_value.time_s.return_value = .01
                    if mode == "locate":
                        with patch.object(dexter.pointer, "apply", wraps=dexter.pointer.apply) as apply:
                            with self.assertRaisesRegex(RuntimeError, "непрочитанный кадр"):
                                dexter.locate(self.image, "dot", self.stop, 2, previews.append,
                                              capture=self.capture, fps=1, valid=lambda: True)
                            apply.assert_not_called()
                    else:
                        with self.assertRaisesRegex(RuntimeError, "непрочитанный кадр"):
                            self.gesture(fps=1, single_click="left")
                        self.assertFalse(self.sent)
                self.assertEqual([row[:3] for row in attempts], [(0, True, True), (1, False, False), (2, False, True)])
                self.assertEqual(len({row[3] for row in attempts}), 3)
                self.assertEqual([frame.number for frame in observed], [1, 3])
                self.assertEqual([frame.jpeg for frame in observed], [attempts[0][3], attempts[2][3]])
                if mode == "locate":
                    self.assertEqual(previews, [frame.jpeg for frame in observed])

    def test_age_uses_exact_read_frame_not_newest_and_never_guesses(self):
        rows = ((.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0))
        second = Event()

        def preview(jpeg):
            if self.previews:
                second.set()
            self.preview(jpeg)

        def observe(jpeg, state, frame, captured_at, *, request):
            if frame == 0:
                self.assertTrue(second.wait(1))
            if frame == 2:
                self.connection.actions.put(ActionsMessage("play", rows, 2, read_id, 1, StepStatus.COMPLETE))
            return True

        sent_at = []

        def emit(x, y, left, right, ticks):
            self.emit(x, y, left, right, ticks)
            if left:
                Event().wait(.025)
                sent_at.append(perf_counter())
                Event().wait(.01)
                return sent_at[-1]

        self.connection.send_obs.side_effect = observe
        with patch("vla_client.session.LiveClock") as clock:
            clock.return_value.seconds_until.return_value = .01
            for read_id, stamp in ((0, perf_counter() - .25), (0, None), (1, perf_counter() - .25)):
                clock.return_value.frame_at.side_effect = [0, 2, 3, 4]
                second.clear()
                self.previews.clear()
                self.sent.clear()
                if read_id == 1:
                    with self.assertRaisesRegex(RuntimeError, "непрочитанный кадр"):
                        self.gesture(fps=10, single_click="left", initial_captured_at=stamp, preview=preview, emit=emit)
                    self.assertFalse(self.sent)
                    continue
                timing = self.gesture(fps=10, single_click="left", initial_captured_at=stamp, preview=preview, emit=emit)
                self.assertGreater(timing["stream_frame_number"], 1)
                self.assertEqual(timing["press_frame_number"], 1)
                if stamp:
                    self.assertEqual(timing["press_frame_age_ms"], round((sent_at[-1] - stamp) * 1000, 3))
                else:
                    self.assertIsNone(timing["press_frame_age_ms"])

    def test_pending_down_precedes_due_capture_and_no_frames_until_up(self):
        def play(session, *args):
            for down in (False, True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), down, False, 0))
            return PointerEnd(PointerHow.RELEASED, 0)

        acknowledge = GesturePointer.acknowledge

        def wait_for_pending(pointer):
            acknowledge(pointer)
            if len(self.sent) == 1:
                with pointer.changed:
                    self.assertTrue(pointer.changed.wait_for(lambda: pointer.pending is not None, 1))
                Event().wait(.06)

        self.play(play)
        capture = Mock(side_effect=self.capture)
        with patch.object(GesturePointer, "acknowledge", wait_for_pending):
            timing = self.gesture(single_click="left", capture=capture, fps=20)
        self.assertEqual([cmd[2] for cmd in self.sent], [False, True, False])
        capture.assert_not_called()
        self.assertGreaterEqual(timing["press_wait_ms"], 55)

    def test_press_arriving_during_capture_preempts_encoding(self):
        started = Event()

        def capture():
            started.set()
            pointer = self.dexter.session.desktop
            with pointer.changed:
                self.assertTrue(pointer.changed.wait_for(lambda: pointer.pending is not None, 1))
            return self.capture()

        def play(session, *args):
            self.assertTrue(started.wait(1))
            for down in (True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), down, False, 0))
            return PointerEnd(PointerHow.RELEASED, 0)

        self.play(play)
        with patch("desktop.dexter.Projection", wraps=Projection) as project:
            self.gesture(capture=capture, single_click="left")
        self.assertEqual([cmd[2] for cmd in self.sent], [True, False])
        self.assertNotIn((0, 0, 255), [call.args[0].getpixel((0, 0)) for call in project.call_args_list])
        self.assertEqual(len(self.previews), 1)

    def test_continuous_moves_do_not_starve_capture(self):
        def play(session, *args):
            for _ in range(10):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), False, False, 0))
            for down in (True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), down, False, 0))
            return PointerEnd(PointerHow.RELEASED, 0)

        def emit(*args):
            Event().wait(.012)
            self.emit(*args)

        self.play(play)
        self.gesture(fps=30, single_click="left", emit=emit)
        self.assertGreater(len(self.previews), 1)
        self.assertEqual(len(self.sent), 12)

    def test_held_single_click_stops_without_another_capture(self):
        finished = Event()

        def play(session, instruction, display, timeout, cancel, rule):
            session.desktop.apply(MouseCommand(ScreenPoint(683, 384), True, False, 0))
            if cancel.wait(1):
                finished.set()
            return PointerEnd(PointerHow.STOPPED, 0)

        self.play(play)
        capture = Mock(side_effect=self.capture)
        with patch.object(self.dexter, "SINGLE_CLICK_HOLD_S", .08), self.assertRaisesRegex(RuntimeError, "не отпустил"):
            self.gesture(single_click="left", capture=capture, fps=20)
        capture.assert_not_called()
        self.assertTrue(finished.wait(1))
        self.assertIsNone(self.dexter.session)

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
        with self.assertRaises(GestureInvalidated):
            self.gesture(capture=capture)
        self.assertTrue(finished.wait(1))
        self.assertFalse(self.sent)

    def test_deadline_during_setup_rechecks_stop_and_frame_access(self):
        for cause, error in (("timer", GestureTimeout), ("stop", GestureCancelled), ("access", GestureInvalidated)):
            self.stop.clear()
            access = sky_frame_access.FrameAccess(FrameScope(1, (0, 0, *self.image.size)), lambda: True)
            ticks = iter((0., 1.))

            def clock():
                now = next(ticks)
                if now and cause == "stop":
                    self.stop.set()
                if now and cause == "access":
                    access.revoked.set()
                return now

            with (self.subTest(cause=cause), patch.object(sky_frame_access, "stopped", Event()),
                  sky_frame_access.bind(access, perf_counter()), patch("desktop.dexter.perf_counter", side_effect=clock),
                  self.assertRaises(error)):
                self.gesture(timeout=1)
        self.open.assert_not_called()
        self.assertFalse(self.sent)

    def test_revoked_source_blocks_both_clicks_even_if_task_stays_valid(self):
        def play(session, *args):
            session.stream.source.revoke()
            for left in (True, False, True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), left, False, 0))
            return PointerEnd(PointerHow.COMPLETE, 0)

        self.play(play)
        with self.assertRaises(GestureInvalidated):
            self.gesture(instruction="Double click")
        self.assertFalse(self.sent)

    def test_only_requested_cancellation_can_confirm_held(self):
        cancel = Event()

        def play(session, *args):
            for left in (True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), left, False, 0))
            return PointerEnd(PointerHow.COMPLETE, 0)

        def emit(*args):
            self.emit(*args)
            cancel.set()
            if cause == "access":
                access.revoked.set()
            elif cause == "source":
                self.dexter.session.stream.source.revoke()
            elif cause == "stop":
                self.stop.set()

        self.play(play)
        for cause, code in (("requested", "gesture_aborted"), ("access", "gesture_invalidated"),
                            ("source", "gesture_invalidated"), ("stop", "gesture_cancelled")):
            cancel.clear()
            self.sent.clear()
            access = sky_frame_access.FrameAccess(FrameScope(1, (0, 0, *self.image.size)), lambda: True)
            with (self.subTest(cause=cause), patch.object(sky_frame_access, "stopped", Event()),
                  sky_frame_access.bind(access, perf_counter()), self.assertRaises(RuntimeError) as caught):
                self.gesture(emit=emit, cancel=cancel)
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(self.sent, [(192, 192, True, False, 0)])

    def test_slow_target_check_blocks_late_first_and_second_press(self):
        from . import sky_gesture

        box = (0, 0, *self.image.size)
        pixel = Mock(box=box, mouse=(192, 192))
        pixel.window.client_box.return_value = box
        user = self.enterContext(patch.object(sky_gesture, "user"))
        self.enterContext(patch.object(sky_gesture, "desktop_bounds", return_value=box))
        user.GetAncestor.return_value = pixel.window.hwnd = 1
        user.GetAsyncKeyState.side_effect = lambda key: 0x8000 if key == 1 and output.left else 0
        user.GetDoubleClickTime.return_value = 500

        def play(session, *args):
            for left in (True, False, True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), left, False, 0))
            return PointerEnd(PointerHow.COMPLETE, 0)

        def verify(x, y):
            nonlocal now
            if output.presses == completed:
                if cause == "close":
                    self.dexter.close()
                if cause == "source":
                    self.dexter.session.stream.source.revoke()
                if cause == "late":
                    now = .136

        self.play(play)
        pixel.verify.side_effect = verify
        for completed in (0, 1):
            for cause, error in (("close", GestureCancelled), ("source", GestureInvalidated), ("late", GestureTimeout)):
                now = 0.
                output = sky_gesture.MouseOutput(pixel, "Double click")
                output.send = Mock(side_effect=lambda data, flags: now)
                with (self.subTest(completed=completed, cause=cause), patch("desktop.dexter.perf_counter", lambda: now),
                      patch("desktop.dexter_stream.perf_counter", lambda: now), patch.object(sky_gesture, "perf_counter", lambda: now),
                      self.assertRaises(error)):
                    self.gesture(emit=output.emit, timeout=.105)
                self.assertIsNone(sky_gesture.input_guard.get())
                self.assertEqual([call.args[1] for call in output.send.call_args_list], [2, 4] * completed)
                self.assertFalse(output.left)

    def test_revocation_while_building_native_event_stops_first_or_second_click(self):
        from . import sky_gesture

        box = (0, 0, *self.image.size)
        pixel = Mock(box=box, mouse=(192, 192))
        pixel.window.client_box.return_value = box
        user = self.enterContext(patch.object(sky_gesture, "user"))
        self.enterContext(patch.object(sky_gesture, "desktop_bounds", return_value=box))
        self.enterContext(patch.object(sky_frame_access, "stopped", Event()))
        user.GetAncestor.return_value = pixel.window.hwnd = 1
        user.GetAsyncKeyState.side_effect = lambda key: 0x8000 if key == 1 and output.left else 0
        user.GetDoubleClickTime.return_value = 5000

        def play(session, *args):
            for left in (True, False, True, False):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), left, False, 0))
            return PointerEnd(PointerHow.COMPLETE, 0)

        mouse = sky_gesture.Mouse

        def prepare(x, y, data, flags):
            event = mouse(x, y, data, flags)
            if flags == target and len(sent) == index and not output.releasing:
                if cause == "source":
                    self.dexter.session.stream.source.revoke()
                else:
                    access.revoked.set()
            return event

        def send(count, event, size):
            sent.append((event._obj.mouse.flags, output.releasing))
            return 1

        self.play(play)
        user.SendInput.side_effect = send
        self.enterContext(patch.object(sky_gesture, "Mouse", side_effect=prepare))
        for cause in ("source", "access"):
            for index, target in ((0, 2), (2, 2), (1, 4)):
                sent = []
                output = sky_gesture.MouseOutput(pixel, "Double click")
                access = sky_frame_access.FrameAccess(FrameScope(1, box), lambda: True)
                with self.subTest(cause=cause, index=index):
                    try:
                        with sky_frame_access.bind(access, perf_counter()), self.assertRaises(GestureInvalidated):
                            self.gesture(emit=output.emit)
                    finally:
                        output.release()
                    expected = [(2, False), (4, index == 1)] if index else []
                    self.assertEqual(sent, expected)
                    self.assertFalse(output.left)

    def test_sdk_deadline_during_live_frame_delivery(self):
        expired = Event()

        def clock():
            return perf_counter() + (10 if expired.is_set() and get_ident() != self.owner else 0)

        def observe(*args, **kwargs):
            self.assertNotEqual(get_ident(), self.owner)
            expired.set()
            return True

        self.connection.send_obs.side_effect = observe
        access = sky_frame_access.FrameAccess(FrameScope(1, (0, 0, *self.image.size)), lambda: True)
        with (patch.object(sky_frame_access, "stopped", Event()),
              sky_frame_access.bind(access, perf_counter()),
              patch("desktop.dexter.perf_counter", side_effect=clock),
              self.assertRaises(GestureTimeout) as caught):
            self.gesture()
        self.assertEqual(caught.exception.code, "gesture_timeout")
        self.assertTrue(expired.is_set())
        self.assertFalse(self.sent)
        self.assertIsNone(self.dexter.session)
        self.connection.send_obs.assert_called_once()

    def test_timeout_after_down_never_replays_and_yields_to_stop_and_revocation(self):
        expired = Event()

        def clock():
            return perf_counter() + (10 if expired.is_set() else 0)

        def play(session, *args):
            for down in (True, False, True):
                session.desktop.apply(MouseCommand(ScreenPoint(683, 384), down, False, 0))

        def emit(*args):
            self.emit(*args)
            if cause == "stop":
                self.stop.set()
            if cause in ("stop", "invalid"):
                self.access = False
            if cause == "source":
                self.dexter.session.stream.source.revoke()
            expired.set()

        self.play(play)
        for cause, error in (("timer", GestureTimeout), ("invalid", GestureInvalidated),
                             ("source", RuntimeError), ("stop", GestureCancelled)):
            self.sent.clear()
            expired.clear()
            self.access = True
            access = sky_frame_access.FrameAccess(FrameScope(1, (0, 0, *self.image.size)), lambda: True)
            with (self.subTest(cause=cause), patch.object(sky_frame_access, "stopped", Event()),
                  sky_frame_access.bind(access, perf_counter()),
                  patch("desktop.dexter.perf_counter", side_effect=clock),
                  self.assertRaises(error) as caught):
                self.gesture(emit=emit)
            if cause == "source":
                self.assertIn("отозван", str(caught.exception))
            self.assertEqual(self.sent, [(192, 192, True, False, 0)])
            self.assertIsNone(self.dexter.session)

    def test_expired_before_play_and_explicit_sdk_end_are_distinct(self):
        for cancelled, error in ((False, GestureTimeout), (True, GestureCancelled)):
            pointer = GesturePointer(DISPLAY)
            if cancelled:
                pointer.stop()
            session = Mock()
            pointer._play(session, "Drag", 0)
            self.assertIsInstance(pointer.result.exception(), error)
            session.play_pointer.assert_not_called()
        play = self.play(lambda *_: PointerEnd(PointerHow.TIMED_OUT, 0))
        with self.assertRaises(GestureTimeout):
            self.gesture()
        play.side_effect = lambda *_: PointerEnd(PointerHow.STOPPED, 0)
        with self.assertRaises(GestureCancelled):
            self.gesture()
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
            with self.assertRaises(GestureTimeout):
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
        with self.assertRaises(GestureCancelled):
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

    def test_transport_loss_while_held_aborts_before_sdk_phase_changes(self):
        def play(session, *args):
            session.desktop.apply(MouseCommand(ScreenPoint(683, 384), True, False, 0))
            session.link.connection.closed = CloseInfo(None, "lost")
            session.desktop.apply(MouseCommand(ScreenPoint(683, 384), False, False, 0))

        self.play(play)
        with self.assertRaisesRegex(RuntimeError, "Связь"):
            self.gesture(single_click="left")
        self.assertEqual(self.sent, [(192, 192, True, False, 0)])
        self.assertIsNone(self.dexter.session)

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
