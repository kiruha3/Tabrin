import importlib.util
import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
from pydantic import ValidationError

from .quick import Plan, Step
from .vision import Vision, area_box, locate_sample, verify_scene, wait_effect
from .window import DesktopTarget


HAS_SDK = importlib.util.find_spec("vla_client") is not None
HAS_CV = importlib.util.find_spec("cv2") is not None


def scene():
    image = Image.new("RGB", (380, 220), "white")
    ImageDraw.Draw(image).ellipse((90, 60, 110, 80), "green")
    return image


class VisualTests(unittest.TestCase):
    def setUp(self):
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
        with patch.object(self.vision, "predict", return_value=(50, 50)), patch("desktop.vision.guard"):
            result = self.vision.run(self.window, self.native, step, lambda: True)
        self.assertEqual(result["client_point"], (100, 70))
        self.native.click.assert_not_called()
        with self.assertRaises(RuntimeError):
            area_box((380, 220), (320, 80, 80, 80))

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

    def test_letterbox(self):
        from .dexter import Projection, ScreenPoint

        project = Projection(Image.new("RGB", (768, 768)))
        self.assertEqual(project.original(ScreenPoint(683, 384)), (384, 384))
        with self.assertRaises(RuntimeError):
            project.original(ScreenPoint(0, 0))
