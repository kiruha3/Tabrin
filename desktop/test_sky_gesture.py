import unittest
from unittest.mock import Mock, patch

from . import sky_gesture as gestures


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

    def test_right_and_wheel(self):
        self.output.emit(0, 0, False, True, 0)
        self.output.emit(0, 0, False, False, -3)
        self.assertEqual(self.events, [8, 16, 0x0800])
        self.assertEqual(self.output.scroll_ticks, 3)
        self.assertEqual(self.output.right_presses, 1)
        self.assertEqual(self.pixel.verify.call_count, 2)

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
