import importlib.util
import unittest
from threading import Event
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
from pydantic import ValidationError

from .quick import Plan, Step
from .vision import Vision, area_box, locate_sample, predict_stream, verify_scene, wait_effect
from .window import DesktopTarget


HAS_SDK = importlib.util.find_spec("vla_client") is not None
HAS_CV = importlib.util.find_spec("cv2") is not None


def scene():
    image = Image.new("RGB", (380, 220), "white")
    ImageDraw.Draw(image).ellipse((90, 60, 110, 80), "green")
    return image


class VisualTests(unittest.TestCase):
    def setUp(self):
        cursor = patch("desktop.vision.cursor", return_value=(10, 10))
        cursor.start()
        self.addCleanup(cursor.stop)
        self.window = Mock(hwnd=23, pid=9)
        self.window.capture.return_value = ((-460, 103, -80, 323), scene())
        self.window.elements.return_value = []
        self.native = Mock()
        self.vision = Vision()

    def test_validate_action(self):
        for scope, step in [
            ("browser", dict(action="locate", target="Apply")),
            ("desktop", dict(action="visual_click", target="Apply")),
            ("desktop", dict(action="locate", target="Apply", point=[4, 5])),
            ("desktop", dict(action="locate", area=[0, 0, 9, 9])),
            ("desktop", dict(action="click", name="Save", target="Apply")),
            ("desktop", dict(action="remember", sample="dot", area=[0, 0, -12, 9])),
        ]:
            with self.assertRaises(ValidationError):
                Plan(scope=scope, steps=[step])
        Plan(scope="desktop", steps=[dict(action="visual_click", target="Apply", expect={"name": "Done"})])
        Plan(steps=[dict(action="click", name="Apply")])

    def test_crop_and_negative_screen_position(self):
        step = Step(action="locate", target="dot", area=(50, 20, 70, 70))
        crop = scene().crop((50, 20, 120, 90))
        self.window.capture.return_value = ((-460, 103, -80, 323), crop)
        with patch.object(self.vision, "predict", return_value=(50, 50)) as predict, patch("desktop.vision.guard"):
            result = self.vision.run(self.window, self.native, step, lambda: True)
        self.window.capture.assert_called_once_with(area=step.area)
        self.assertIs(predict.call_args.args[0], crop)
        self.assertEqual(result["client_point"], (100, 70))
        self.native.click.assert_not_called()
        with self.assertRaises(RuntimeError):
            area_box((380, 220), (320, 80, 80, 80))

    def test_frame_limits_without_stream_only_apply_to_sample_search(self):
        for values in ({"fps": 0}, {"fps": 61}, {"fps": 2.5}, {"max_frames": True}, {"max_frames": 121}):
            with self.assertRaises(ValidationError):
                Plan(scope="desktop", steps=[dict(action="locate", sample="dot", **values)])
        for step in (dict(action="locate", target="dot"), dict(action="click", name="Apply"),
                     dict(action="remember", sample="dot", area=[0, 0, 12, 12])):
            with self.assertRaises(ValidationError):
                Plan(scope="desktop", steps=[dict(step, fps=5)])

    def test_stream_requires_explicit_text_target_and_limits(self):
        base = dict(action="locate", target="dot", stream=True)
        for values in ({"fps": 31}, {"max_frames": 2}, {"sample": "dot"}, {"name": "dot"},
                       {"target": None}, {"action": "click"}, {"stream": 1}, {"action": "visual_click"}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                Plan(scope="desktop", steps=[dict(base, **values)])
        plan = Plan(scope="desktop", steps=[base, dict(base, action="visual_click", fps=30, expect={"name": "OK"}),
                                            dict(action="locate", target="dot")])
        self.assertEqual([s.stream for s in plan.steps], [True, True, False])

    def test_stream_compares_against_decision_frame(self):
        step = Step(action="visual_click", target="dot", stream=True, expect={"name": "OK"}, area=(20, 10, 120, 100))
        box = (0, 0, 380, 220)
        first = Image.new("RGB", (120, 100), "white")
        decision = scene().crop((20, 10, 140, 110))
        self.window.client_box.return_value = box
        self.window.capture.side_effect = [(box, first), (box, decision), (box, decision)]
        self.window.elements.side_effect = [[], [], [object()]]

        def predict(image, action, valid, *, capture):
            self.assertIs(image, first)
            return (80, 60), capture()

        with (
            patch("desktop.vision.guard"), patch("desktop.vision.foreground", return_value=23),
            patch("desktop.vision.automation"), patch("desktop.vision.Control.from_element") as make,
            patch.object(self.vision, "predict", side_effect=predict),
        ):
            result = self.vision.run(self.window, self.native, step, lambda: True)
        self.assertTrue(result["verified"])
        self.native.click.assert_called_once_with(make.return_value, 100, 70)
        self.assertTrue(all(call.kwargs == {"area": step.area} for call in self.window.capture.call_args_list))

    def test_visual_click_checks_original_access_after_scene_verification(self):
        from .sky_frame_access import FrameAccess, bind

        self.window.client_box.return_value = self.window.capture.return_value[0]
        for stream in (False, True):
            step = Step(action="visual_click", target="dot", stream=stream, expect={"name": "OK"})
            access = FrameAccess(None, lambda: True)
            point = (100, 70)
            prediction = (point, scene()) if stream else point
            with (
                self.subTest(stream=stream),
                patch("desktop.vision.guard"), patch("desktop.vision.foreground", return_value=23),
                patch("desktop.vision.automation"), patch("desktop.vision.Control.from_element"),
                patch("desktop.sky_frame_access.window_frames", return_value=bind(access, 0)),
                patch.object(self.vision, "predict", return_value=prediction),
                patch("desktop.vision.verify_scene", side_effect=lambda *a: access.revoked.set()),
                self.assertRaisesRegex(RuntimeError, "условия захвата"),
            ):
                self.vision.run(self.window, self.native, step, lambda: True)
        self.native.click.assert_not_called()

    def test_stream_stops_on_focus_cursor_or_window_change(self):
        step = Step(action="visual_click", target="dot", stream=True, expect={"name": "OK"})
        box = (0, 0, 380, 220)
        for reason, hwnd, mouse in (("фокус", 99, (10, 10)), ("Курсор", 23, (11, 10)), ("переместилось", 23, (10, 10))):
            self.window.capture.side_effect = [(box, scene()), ((1, 0, 381, 220), scene())]
            with (
                self.subTest(reason=reason), patch("desktop.vision.guard"),
                patch("desktop.vision.foreground", side_effect=[23, hwnd]),
                patch("desktop.vision.cursor", side_effect=[(10, 10), (10, 10), mouse]),
                patch.object(self.vision, "predict", side_effect=lambda *args, capture: capture()),
                self.assertRaisesRegex(RuntimeError, reason),
            ):
                self.vision.run(self.window, self.native, step, lambda: True)
        self.native.click.assert_not_called()

    def test_stream_rechecks_stale_prediction_with_remaining_time(self):
        first = scene()
        second = Image.new("RGB", first.size, "white")
        ImageDraw.Draw(second).ellipse((200, 60, 220, 80), "green")
        dexter = Mock(timing={"press_frame_id": 0})
        dexter.locate.side_effect = [((100, 70), first), ((210, 70), second)]
        point, reference = predict_stream(dexter, first, "dot", Event(), 1, Mock(),
                                          capture=lambda: second, fps=15, valid=lambda: True)
        self.assertEqual(point, (210, 70))
        self.assertIs(reference, second)
        self.assertEqual(dexter.timing["discarded_prediction"]["point"], (100, 70))
        self.assertIs(dexter.locate.call_args.args[0], second)
        self.assertLessEqual(dexter.locate.call_args.args[3], dexter.locate.call_args_list[0].args[3])

    def test_stream_never_rechecks_twice_or_after_stop(self):
        first = scene()
        second = Image.new("RGB", first.size, "white")
        for cancel in (True, False):
            stop = Event()
            dexter = Mock(timing={})
            dexter.locate.return_value = (100, 70), first

            def capture():
                if cancel:
                    stop.set()
                return second

            with self.subTest(cancel=cancel), self.assertRaises(RuntimeError):
                predict_stream(dexter, first, "dot", stop, 1, Mock(), capture=capture, fps=15, valid=lambda: True)
            self.assertEqual(dexter.locate.call_count, 1 if cancel else 2)

    def test_sample_series_stops_on_match(self):
        step = Step(action="locate", sample="dot", fps=30, max_frames=5, target="dot")
        self.vision.samples[23, 9, "dot"] = scene()
        with (
            patch("desktop.vision.locate_sample", side_effect=[None, (55, 62)]),
            patch.object(self.vision, "predict") as predict,
            patch("desktop.vision.guard"),
        ):
            result = self.vision.run(self.window, self.native, step, lambda: True)
        self.assertEqual(self.window.capture.call_count, 2)
        self.assertEqual((result["frames"], result["fps_limit"]), (2, 30))
        self.assertEqual(result["client_point"], (55, 62))
        predict.assert_not_called()

    def test_only_last_frame_reaches_predict(self):
        self.vision.samples[23, 9, "dot"] = scene()
        step = Step(action="locate", sample="dot", fps=60, max_frames=3, target="dot")
        frames = [Image.new("RGB", (380, 220), color) for color in ("red", "white", "blue")]
        self.window.capture.side_effect = [((0, 0, 380, 220), frame) for frame in frames]
        with (
            patch("desktop.vision.locate_sample", return_value=None),
            patch.object(self.vision, "predict", return_value=(55, 62)) as predict,
            patch("desktop.vision.guard"),
        ):
            self.vision.run(self.window, self.native, step, lambda: True)
        self.assertEqual(self.window.capture.call_count, 3)
        predict.assert_called_once()
        self.assertEqual(predict.call_args.args[0], frames[-1])

    def test_default_and_short_timeout_take_one_frame(self):
        self.vision.samples[23, 9, "dot"] = scene()
        for settings in ({}, {"fps": 1, "max_frames": 5, "timeout_ms": 100}):
            self.window.capture.reset_mock()
            step = Step(action="locate", sample="dot", **settings)
            with patch("desktop.vision.locate_sample", return_value=None), self.assertRaisesRegex(RuntimeError, "не найдена"):
                self.vision.run(self.window, self.native, step, lambda: True)
            self.window.capture.assert_called_once()

    def test_series_stops_when_revoked(self):
        self.vision.samples[23, 9, "dot"] = scene()
        step = Step(action="locate", sample="dot", fps=60, max_frames=5)
        with (
            patch("desktop.vision.locate_sample", return_value=None),
            patch("desktop.vision.guard"),
            self.assertRaisesRegex(RuntimeError, "отозван"),
        ):
            self.vision.run(self.window, self.native, step, Mock(side_effect=[True, False]))
        self.window.capture.assert_called_once()

    @unittest.skipUnless(HAS_CV, "OpenCV")
    def test_sample_moves_and_duplicates(self):
        sample = scene().crop((84, 54, 116, 86))
        image = Image.new("RGB", (380, 220), "white")
        self.assertIsNone(locate_sample(image, sample))
        image.paste(sample, (124, 134))
        self.assertEqual(locate_sample(image, sample), (140, 150))
        image.paste(sample, (60, 90))
        with self.assertRaisesRegex(RuntimeError, "похожих"):
            locate_sample(image, sample)

    def test_scene_changed(self):
        box, image = self.window.capture()
        other = image.copy()
        other.putpixel((102, 69), (1, 2, 3))
        self.window.capture.return_value = (box, other)
        with self.assertRaisesRegex(RuntimeError, "изменилось"):
            verify_scene(self.window, box, image, (100, 70), (0, 0))
        with self.assertRaisesRegex(RuntimeError, "переместилось"):
            verify_scene(self.window, (0, 0, 380, 220), image, (100, 70), (0, 0))

    def test_recheck_uses_local_point_in_capture_area(self):
        box, image = self.window.capture.return_value
        area = (80, 40, 60, 70)
        crop = image.crop((80, 40, 140, 110))
        changed = crop.copy()
        changed.putpixel((20, 30), (1, 2, 3))
        self.window.capture.return_value = (box, changed)
        with self.assertRaisesRegex(RuntimeError, "изменилось"):
            verify_scene(self.window, box, crop, (100, 70), (0, 0), area)
        self.window.capture.assert_called_once_with(area=area)

    def test_expect_already_exists(self):
        self.window.elements.return_value = [object()]
        step = Step(action="visual_click", target="Apply", expect={"name": "Done"})
        with self.assertRaisesRegex(RuntimeError, "уже существует"):
            self.vision.run(self.window, self.native, step, lambda: True)
        self.window.capture.assert_not_called()
        self.native.click.assert_not_called()

    def test_timeout_and_revocation(self):
        with self.assertRaisesRegex(RuntimeError, "не подтверждён"):
            wait_effect(self.window, {"name": "Done"}, lambda: True, 0)
        with self.assertRaisesRegex(RuntimeError, "отозван"):
            wait_effect(self.window, {"name": "Done"}, lambda: False, 100)

    def test_failure_stops_remaining_steps(self):
        target = DesktopTarget()
        target.visual_window = Mock(return_value=self.window)
        target.act = Mock()
        self.vision.run = Mock(side_effect=RuntimeError("TIMED_OUT"))
        with patch("desktop.window.NativeInput"):
            result = target.execute(
                [Step(action="locate", target="Apply"), Step(action="press", key="Enter")],
                lambda: True, self.vision,
            )
        self.assertEqual(result["failed_step"], 1)
        self.assertFalse(result["ok"])
        target.act.assert_not_called()

    def test_selector_avoids_capture_and_model(self):
        step = Step(action="locate", name="Apply", target="the Apply button")
        self.window.client_box.return_value = (-460, 103, -80, 323)
        self.window.elements.return_value = [(Mock(), {"enabled": True, "role": "button"})]
        with patch("desktop.vision.Control.from_element") as make, patch("desktop.vision.guard"):
            make.return_value.rect = (-400, 163, -320, 183)
            result = self.vision.run(self.window, self.native, step, lambda: True)
        self.assertEqual(result["source"], "uia")
        self.assertEqual(result["client_point"], (100, 70))
        self.assertEqual(result["capture_ms"], 0)
        self.window.capture.assert_not_called()

    def test_unconfirmed_click_is_reported_once_and_stops_queue(self):
        target = DesktopTarget()
        target.visual_window = Mock(return_value=self.window)
        target.act = Mock()
        self.window.client_box.return_value = (0, 0, 380, 220)
        self.window.elements.side_effect = [
            [], [(Mock(), {"enabled": True, "role": "button"})], [], [],
        ]
        steps = [
            Step(action="visual_click", name="Apply", expect={"name": "Done"}, timeout_ms=0),
            Step(action="press", key="Enter"),
        ]
        with (
            patch("desktop.window.NativeInput") as native,
            patch("desktop.vision.Control.from_element") as make,
            patch("desktop.vision.guard"),
            patch("desktop.vision.cursor", return_value=(10, 10)),
        ):
            make.return_value.rect = (50, 50, 80, 80)
            result = target.execute(steps, lambda: True, self.vision)
        self.assertFalse(result["ok"])
        self.assertTrue(result["input_sent"])
        self.assertEqual(result["failed_action"], "visual_click")
        native.return_value.__enter__.return_value.click.assert_called_once()
        target.act.assert_not_called()

    def test_disabled_model(self):
        with patch.dict("os.environ", {"TABRIN_DEXTER": "0"}):
            with self.assertRaisesRegex(RuntimeError, "отключён"):
                self.vision.predict(scene(), Step(action="locate", target="dot"), lambda: True)


@unittest.skipUnless(HAS_SDK, "Dexter SDK")
class DexterTests(unittest.TestCase):
    def test_frame_lookup_between_requests_and_cleanup(self):
        from .dexter import DISPLAY, LiveFrames

        preview = Mock()
        stream = LiveFrames(DISPLAY, 10, preview, lambda: True)
        for i in range(6):
            image = SimpleNamespace(width=2048, height=1536)
            stream.publish(image, bytes([i]))
            stream.observation = i * 3, True
            stream.newest(DISPLAY)
            stream.observation = i * 3 + 1, False
            stream.newest(DISPLAY)
        self.assertEqual((len(stream.recent), len(stream.requests)), (4, 2))
        self.assertEqual((stream.observations, stream.captures, stream.changes), (12, 6, 5))
        self.assertEqual(preview.call_count, 6)
        stream.note_read(16)
        self.assertIs(stream.decisions[16], image)
        stream.note_read(1)
        self.assertIsNone(stream.decisions[1])
        stream.reset_play()
        self.assertFalse(stream.read_ids or stream.decisions or stream.requests or stream.recent)
        stream.clear()
        self.assertIsNone(stream.latest)
        self.assertIsNone(stream.previous)

    def test_stop_timeout_and_revocation_cancel_sdk(self):
        from .dexter import DISPLAY, LiveFrames

        for reason in ("stop", "timeout", "revoked"):
            session = SimpleNamespace(stream=None)
            stop = Event()
            if reason == "stop":
                stop.set()
            deadline = perf_counter() + (0 if reason == "timeout" else 1)
            stream = LiveFrames(DISPLAY, 15, Mock(), lambda: reason != "revoked")
            capture = Mock()
            action = Mock(side_effect=lambda cancel: cancel.wait(1))
            with self.subTest(reason=reason), self.assertRaises(RuntimeError):
                stream.play(session, action, capture, stop, deadline)
            self.assertIsNone(session.stream)
            self.assertTrue(action.call_args.args[0].is_set())
            capture.assert_not_called()

    def test_stream_fails_closed_without_reference_then_static_works(self):
        from .dexter import Dexter, PointerHow

        dexter = Dexter()
        dexter.ready = Mock()
        session = Mock()
        dexter.session = session

        def play(*args):
            command = SimpleNamespace(position=dexter.pointer.cursor, left_down=True, right_down=False, scroll_ticks=0)
            dexter.pointer.apply(command)
            command.left_down = False
            dexter.pointer.apply(command)
            return SimpleNamespace(how=PointerHow.COMPLETE)

        session.play_pointer.side_effect = play
        with self.assertRaisesRegex(RuntimeError, "исходного кадра"):
            dexter.locate(scene(), "dot", Event(), 1, Mock(), capture=scene, valid=lambda: True)
        self.assertIsNone(session.stream)
        dexter.session = session
        dexter.locate(scene(), "dot", Event(), 1, Mock())
        self.assertNotIn("stream", dexter.timing)

    def test_forbidden_gestures(self):
        from .dexter import ScreenPoint, VirtualPointer

        pointer = VirtualPointer()
        command = SimpleNamespace(position=ScreenPoint(5, 6), left_down=False, right_down=True, scroll_ticks=0)
        with self.assertRaises(RuntimeError):
            pointer.apply(command)
        command.right_down = False
        command.left_down = True
        pointer.apply(command)
        command.position = ScreenPoint(200, 300)
        with self.assertRaises(RuntimeError):
            pointer.apply(command)

    def test_incomplete_or_failed_predictions(self):
        from .dexter import Dexter, PointerHow, ScreenPoint

        for how in (PointerHow.COMPLETE, PointerHow.IMPOSSIBLE, PointerHow.TIMED_OUT, PointerHow.STOPPED):
            dexter = Dexter()
            dexter.session = Mock()
            dexter.ready = Mock()
            def play(*args):
                dexter.pointer.press = ScreenPoint(800, 300)
                dexter.pointer.released = how != PointerHow.COMPLETE
                return SimpleNamespace(how=how)
            dexter.session.play_pointer.side_effect = play
            with self.assertRaises(RuntimeError):
                dexter.locate(scene(), "dot", Event(), 1, Mock())
            self.assertEqual(dexter.frame.jpeg, dexter.frame.blank)

    def test_timing_of_completed_click(self):
        from .dexter import Dexter, PointerHow, ScreenPoint

        dexter = Dexter()
        dexter.session = Mock()
        dexter.ready = Mock()

        def play(*args):
            command = SimpleNamespace(position=dexter.pointer.cursor, left_down=False, right_down=False, scroll_ticks=0)
            dexter.pointer.apply(command)
            command.position = ScreenPoint(800, 300)
            command.left_down = True
            dexter.pointer.apply(command)
            command.left_down = False
            dexter.pointer.apply(command)
            return SimpleNamespace(how=PointerHow.COMPLETE)

        dexter.session.play_pointer.side_effect = play
        dexter.locate(scene(), "dot", Event(), 1, Mock())
        times = [dexter.timing[key] for key in ("first_command_ms", "first_move_ms", "virtual_press_ms", "prediction_ms")]
        self.assertEqual(times, sorted(times))
        dexter.pointer.reset()
        self.assertIsNone(dexter.pointer.first_move)

    def test_letterbox(self):
        from .dexter import Projection, ScreenPoint

        project = Projection(Image.new("RGB", (768, 768)))
        self.assertEqual(project.original(ScreenPoint(683, 384)), (384, 384))
        with self.assertRaises(RuntimeError):
            project.original(ScreenPoint(0, 0))
