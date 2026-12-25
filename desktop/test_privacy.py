import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image
from pydantic import ValidationError

from .server import Choice, DisplayChoice
from .window import Window, capture_rect, check_uncovered, redact


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.window = object.__new__(Window)
        self.window.monitor = None
        self.window.pid = 14
        self.window.info = {"allow_password": True}
        self.window.password_id = (4, 5)
        self.window.verify = Mock()
        self.window.client_box = Mock(return_value=(-200, 30, -80, 110))
        self.field = Mock(
            CurrentProcessId=14, CurrentIsPassword=True, CurrentIsEnabled=True,
            CurrentIsOffscreen=False, CurrentHasKeyboardFocus=True,
            CurrentBoundingRectangle=SimpleNamespace(left=-190, top=40, right=-160, bottom=65),
        )
        self.field.GetRuntimeId.return_value = (4, 5)
        self.writer = self.field.GetCurrentPattern.return_value.QueryInterface.return_value
        self.writer.CurrentIsReadOnly = False
        self.window.protected_fields = Mock(return_value=[self.field])

    def test_existing_grants_are_strict(self):
        choice = Choice(hwnd=1)
        self.assertFalse(choice.mask_screenshots or choice.mask_vision or choice.allow_password)
        with self.assertRaises(ValidationError):
            DisplayChoice(monitor="a" * 20, allow_password=True)
        with self.assertRaises(ValidationError):
            Choice(hwnd=1, allow_password="false")

    def test_masks_are_clipped_and_opaque(self):
        box = self.window.client_box()
        image = Image.new("RGB", (120, 80), "white")
        redact(image, box, self.window.protected_regions(box) + [(-90, 90, 40, 200)])
        self.assertEqual(image.crop((10, 10, 40, 35)).getcolors(), [(750, (39, 49, 56))])
        self.assertEqual(image.getpixel((119, 79)), (39, 49, 56))
        self.assertEqual(image.getpixel((70, 50)), (255, 255, 255))

    def test_invalid_bounds_block_capture(self):
        self.field.CurrentBoundingRectangle.right = -190
        with self.assertRaises(RuntimeError):
            self.window.protected_regions(self.window.client_box())

    @patch("desktop.window.check_uncovered")
    @patch("mss.MSS")
    def test_native_capture_only_reads_requested_pixels(self, mss, check):
        self.window.mask_vision = True
        self.window.hwnd = 12
        grab = mss.return_value.__enter__.return_value.grab
        grab.return_value = SimpleNamespace(size=(50, 30), bgra=bytes([255] * 50 * 30 * 4))
        box, image = self.window.capture(area=(30, 20, 50, 30))
        self.assertEqual(box, self.window.client_box())
        grab.assert_called_once_with((-170, 50, -120, 80))
        self.assertEqual(check.call_count, 2)
        self.assertEqual(self.window.protected_fields.call_count, 2)
        self.assertEqual(image.getpixel((0, 0)), (39, 49, 56))
        self.assertEqual(image.getpixel((20, 20)), (255, 255, 255))
        with self.assertRaises(RuntimeError):
            self.window.capture(area=(30, 20, 100, 30))
        grab.assert_called_once()

    def test_masks_outside_area_and_at_edges(self):
        image = Image.new("RGB", (10, 10), "white")
        box = capture_rect(self.window.client_box(), (60, 50, 10, 10))
        redact(image, box, [(-190, 40, -160, 65), (-129, 80, -110, 90)])
        self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
        self.assertEqual(image.getpixel((9, 0)), (39, 49, 56))

    @patch("desktop.window.frame_rect", return_value=(16, 16, 28, 28))
    @patch("desktop.window.user")
    def test_overlay_between_old_grid_points(self, user, frame):
        user.GetWindow.side_effect = [8, 0]
        user.IsWindowVisible.return_value = True
        user.IsIconic.return_value = False
        with patch("desktop.window.dwm.DwmGetWindowAttribute", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "перекрыто"):
                check_uncovered(7, (0, 0, 200, 200))

    @patch("desktop.window.user")
    def test_window_order_cycle_cancels_capture(self, user):
        user.GetWindow.return_value = 7
        with self.assertRaisesRegex(RuntimeError, "Порядок окон"):
            check_uncovered(7, (0, 0, 200, 200))

    @patch("desktop.window.NativeInput")
    def test_password_is_write_only_and_one_shot(self, native):
        self.window.fill_password("example", lambda: True)
        self.writer.SetValue.assert_called_once_with("example")
        self.assertFalse(self.window.info["allow_password"])
        with self.assertRaises(RuntimeError):
            self.window.fill_password("again", lambda: True)
        self.writer.SetValue.assert_called_once()

    @patch("desktop.window.NativeInput")
    def test_unconfirmed_write_consumes_permission(self, native):
        self.writer.SetValue.side_effect = OSError()
        with self.assertRaises(OSError):
            self.window.fill_password("example", lambda: True)
        self.assertFalse(self.window.info["allow_password"])
        self.assertIsNone(self.window.password_id)

    @patch("desktop.window.NativeInput")
    def test_ambiguous_changed_or_revoked_target(self, native):
        for fields in ([], [self.field, self.field]):
            self.window.protected_fields.return_value = fields
            with self.assertRaises(RuntimeError):
                self.window.fill_password("example", lambda: True)
        self.window.protected_fields.return_value = [self.field]
        with self.assertRaises(RuntimeError):
            self.window.fill_password("example", Mock(side_effect=[True, False]))
        self.field.GetRuntimeId.return_value = (9, 7)
        with self.assertRaises(RuntimeError):
            self.window.fill_password("example", lambda: True)
        self.writer.SetValue.assert_not_called()
