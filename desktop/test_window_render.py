import unittest
from unittest.mock import Mock, patch

from PIL import Image

from . import sky_controls, window
from .sky_agent import Action


class WindowRenderTests(unittest.TestCase):
    def setUp(self):
        self.box = (100, 100, 800, 600)
        self.user = self.enterContext(patch.object(window, "user"))
        self.user.GetWindow.side_effect = [8, 0]
        self.user.IsIconic.return_value = False
        self.user.GetWindowLongW.return_value = window.WS_EX_TOOLWINDOW | window.WS_EX_NOACTIVATE
        self.user.GetAncestor.return_value = 7
        self.frame = self.enterContext(patch.object(window, "frame_rect", return_value=(0, 0, 1920, 1080)))
        self.enterContext(patch.object(window, "has_custom_shape", return_value=False))
        self.enterContext(patch.object(window.dwm, "DwmGetWindowAttribute", return_value=0))
        self.mss = self.enterContext(patch("mss.MSS"))
        self.render = self.enterContext(patch("desktop.window_render.render_client"))
        self.win = object.__new__(window.Window)
        self.win.hwnd = 7
        self.win.client_box = Mock(return_value=self.box)
        self.win.verify = Mock()
        self.win.monitor = None
        self.win.allow_client_render = True
        self.win.mask_vision = self.win.mask_screenshots = True
        self.win.protected_regions = Mock(return_value=[(110, 110, 120, 120)])

    def test_isolated_client_only_with_masking_and_recheck(self):
        self.user.GetWindow.side_effect = [8, 0, 8, 0]
        self.render.return_value = Image.new("RGB", (700, 500), "white")
        box, image = self.win.capture()
        self.assertEqual(self.box, box)
        self.render.assert_called_once_with(7, 700, 500)
        self.mss.assert_not_called()
        self.assertEqual(image.getpixel((13, 13)), (39, 49, 56))
        self.assertEqual(self.win.protected_regions.call_count, 2)

    def test_window_intercepts_input(self):
        self.user.GetAncestor.return_value = 8
        with self.assertRaisesRegex(RuntimeError, "перекрыто"):
            self.win.capture()
        self.render.assert_not_called()
        self.mss.assert_not_called()

    def test_normal_window_and_partial_overlay_still_block(self):
        for style, box in [(0, self.frame.return_value), (window.WS_EX_NOACTIVATE, self.frame.return_value),
                           (window.WS_EX_NOACTIVATE | window.WS_EX_TOOLWINDOW, (110, 110, 123, 123))]:
            self.user.GetWindow.side_effect = [8, 0]
            self.user.GetWindowLongW.return_value = style
            self.frame.return_value = box
            with self.assertRaisesRegex(RuntimeError, "перекрыто"):
                self.win.capture()
        self.render.assert_not_called()
        self.mss.assert_not_called()

    def test_partial_composition_layer_requires_hit_through_and_isolation(self):
        self.user.GetWindowLongW.return_value |= window.WS_EX_NOREDIRECTIONBITMAP
        self.frame.return_value = (400, 300, 1800, 1000)
        self.user.GetWindow.side_effect = [8, 0, 8, 0]
        self.render.return_value = Image.new("RGB", (700, 500), "white")
        self.win.capture()
        self.render.assert_called_once()
        self.mss.assert_not_called()
        self.user.GetWindow.side_effect = [8, 0]
        self.user.GetAncestor.return_value = 8
        with self.assertRaisesRegex(RuntimeError, "перекрыто"):
            self.win.capture()
        self.render.assert_called_once()

    def test_grants_and_crops_keep_strict_capture(self):
        for kwargs in ({"screenshot": True}, {"area": (1, 2, 20, 20)}, {}):
            self.win.allow_client_render = bool(kwargs)
            self.user.GetWindow.side_effect = [8, 0]
            with self.assertRaisesRegex(RuntimeError, "перекрыто"):
                self.win.capture(**kwargs)
        self.render.assert_not_called()
        self.mss.assert_not_called()

    def test_overlay_arriving_during_screen_read_invalidates_frame(self):
        self.user.GetWindow.side_effect = [0, 8, 0]
        with self.assertRaisesRegex(RuntimeError, "появился слой"):
            self.win.capture()
        self.render.assert_not_called()

    @patch("desktop.sky_controls.cursor", return_value=(10, 10))
    @patch("desktop.vision.verify_scene")
    def test_local_search_projection_rechecks_full_frame(self, verify, mouse):
        frame = Image.new("RGB", (700, 500), "white")
        self.win.capture = Mock(return_value=(self.box, frame))
        entry = sky_controls.Item("option", "A", (1,), (400, 300, 610, 380), "result", "", False)
        vision = Mock()
        vision.predict.return_value = (110, 90)
        vision.dexter.timing = {"prediction_ms": 240}
        action = Action(action="click", id=1, target="result")
        point, _ = sky_controls.aim(self.win, lambda: True, vision, action, entry, True)
        self.assertEqual(point, (420, 310))
        self.assertEqual(vision.predict.call_args.args[0].size, (390, 350))
        verify.assert_called_once_with(self.win, self.box, frame, (320, 210), (10, 10))
        vision.predict.return_value = (10, 10)
        with self.assertRaisesRegex(RuntimeError, "не попал"):
            sky_controls.aim(self.win, lambda: True, vision, action, entry, True)
