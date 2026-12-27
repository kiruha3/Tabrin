import importlib.util
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import Mock, patch
from weakref import ref

from PIL import Image

from .sky_frames import FrameScope, FrameSource


SCOPE = FrameScope(9, (-600, 70, -400, 190), 1.25, (10, 4, 8, 6))


def sample():
    return Image.new("RGB", SCOPE.size, "white")


class FrameTests(unittest.TestCase):
    def test_scoped_frame_and_monotonic_age(self):
        source = FrameSource(SCOPE, lambda: SCOPE)
        self.assertIsNone(source.latest())
        image = sample()
        with patch("desktop.sky_frames.perf_counter", return_value=7):
            frame = source.publish(image, b"jpeg", captured_at=6.75)
            self.assertIs(frame.scope, SCOPE)
            self.assertIs(frame.image, image)
            self.assertEqual(frame.age_ms, 250)
            self.assertIsNone(source.latest(after=1))
            self.assertIsNone(source.latest(max_age_ms=249))
            self.assertIs(source.latest(max_age_ms=250), frame)
            self.assertIsNone(source.publish(sample(), b"old", captured_at=6.5))
            self.assertIs(source.latest(), frame)
            self.assertEqual(source.publish(sample(), b"new").number, 2)
            for timestamp in (8, float("nan"), float("-inf")):
                with self.assertRaises(ValueError):
                    source.publish(sample(), b"x", captured_at=timestamp)

    def test_invalid_scope_and_limits(self):
        for kwargs in (dict(area=(190, 0, 20, 1)), dict(scale=0), dict(scale=float("nan"))):
            with self.assertRaises(ValueError):
                replace(SCOPE, **kwargs)
        for kwargs in (dict(max_frames=0), dict(max_bytes=-1), dict(max_bytes=float("inf"))):
            with self.assertRaises(ValueError):
                FrameSource(SCOPE, lambda: SCOPE, **kwargs)
        source = FrameSource(SCOPE, lambda: SCOPE)
        with self.assertRaises(RuntimeError):
            source.publish(Image.new("RGB", (6, 8)), b"x")
        self.assertEqual(source.usage(), {"frames": 0, "bytes": 0})

    def test_access_check_error_clears_history(self):
        current = Mock(return_value=SCOPE)
        source = FrameSource(SCOPE, current)
        source.publish(sample(), b"private")
        current.side_effect = RuntimeError("closed")
        with self.assertRaisesRegex(RuntimeError, "closed"):
            source.get(1)
        self.assertEqual(source.usage()["frames"], 0)

    def test_count_bytes_and_oversize(self):
        size = 8 * 6 * 4 + 1
        for count, budget in ((2, 10 * size), (10, 2 * size)):
            source = FrameSource(SCOPE, lambda: SCOPE, max_frames=count, max_bytes=budget)
            for i in range(100):
                source.publish(sample(), bytes([i]))
            self.assertEqual(source.usage(), {"frames": 2, "bytes": 2 * size})
            self.assertIsNone(source.get(98))
            self.assertEqual(source.get(99).number, 99)
            self.assertEqual(source.latest(after=1).number, 100)
            with self.assertRaises(RuntimeError):
                source.publish(sample(), bytes(budget))
            self.assertEqual(source.latest().number, 100)

    def test_reuses_jpeg_without_substituting_raw_pixels(self):
        source = FrameSource(SCOPE, lambda: SCOPE)
        first = source.publish(sample(), bytes(8))
        next_image = sample()
        next_image.putpixel((0, 0), (254, 254, 254))
        second = source.publish(next_image, bytes(8))
        self.assertIs(first.jpeg, second.jpeg)
        self.assertEqual(second.change_number, first.number)
        self.assertIs(second.image, next_image)
        self.assertEqual(source.publish(sample(), b"changed").change_number, 3)

    def test_revoke_on_scope_change_is_permanent(self):
        for changed in (
            None, replace(SCOPE, version=10), replace(SCOPE, box=(-599, 70, -399, 190)),
            replace(SCOPE, area=(11, 4, 8, 6)), replace(SCOPE, scale=1.5),
        ):
            with self.subTest(changed=changed):
                current = Mock(return_value=SCOPE)
                source = FrameSource(SCOPE, current)
                image = ref(source.publish(sample(), b"private").image)
                current.return_value = changed
                with self.assertRaises(RuntimeError):
                    source.latest()
                self.assertIsNone(image())
                self.assertEqual(source.usage()["bytes"], 0)
                current.return_value = SCOPE
                with self.assertRaises(RuntimeError):
                    source.get(1)
                with self.assertRaises(RuntimeError):
                    source.publish(sample(), b"late")

    def test_revocation_during_access_check(self):
        entered, resume = Event(), Event()

        def current():
            entered.set()
            resume.wait(2)
            return SCOPE

        source = FrameSource(SCOPE, current)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(source.publish, sample(), b"x")
            self.assertTrue(entered.wait(2))
            source.revoke()
            resume.set()
            with self.assertRaises(RuntimeError):
                future.result()
        self.assertEqual(source.usage()["frames"], 0)


@unittest.skipUnless(importlib.util.find_spec("vla_client"), "Dexter SDK")
class LiveTests(unittest.TestCase):
    def setUp(self):
        from .dexter_stream import LiveFrames

        self.source = FrameSource(SCOPE, lambda: SCOPE, max_frames=2)
        self.preview = Mock()
        self.stream = LiveFrames(SCOPE.box, 30, self.preview, lambda: True, source=self.source)

    def observe(self, frame_id):
        self.stream.observation = frame_id, True
        return self.stream.newest(SCOPE.box)

    def test_shared_source_without_capture_loop(self):
        session = SimpleNamespace(stream=None)
        published = self.source.publish(sample(), b"frame")

        def action(cancel):
            self.assertIs(session.stream, self.stream)
            return self.observe(1)

        result = self.stream.play(session, action, None, Event(), perf_counter() + 2)
        self.assertIs(result, published.jpeg)
        self.assertIsNone(session.stream)
        self.stream.clear()
        self.assertIs(self.source.latest(), published)

    def test_no_extra_pixel_references_in_sdk_buffers(self):
        image = ref(self.stream.publish(sample(), b"original").image)
        self.observe(40)
        self.stream.note_read(40)
        self.stream.press_id = 40
        self.assertIs(self.stream.reference, image())
        self.source.publish(sample(), b"new")
        self.source.publish(sample(), b"newer")
        self.assertIsNone(image())
        self.assertIsNone(self.stream.decisions[40])
        self.assertIsNone(self.stream.reference)
        self.stream.clear()
        self.assertIsNone(self.stream.latest)
        self.assertEqual(self.source.latest().number, 3)

    def test_slow_preview_does_not_queue_frames(self):
        entered, resume = Event(), Event()

        def preview(jpeg):
            entered.set()
            resume.wait(2)

        self.preview.side_effect = preview
        self.source.publish(sample(), b"first")
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.observe, 1)
            self.assertTrue(entered.wait(2))
            for i in range(20):
                last = self.source.publish(sample(), bytes([i]))
            resume.set()
            self.assertEqual(future.result(), b"first")
        self.assertIs(self.observe(2), last.jpeg)
        self.assertEqual(self.preview.call_count, 2)
        self.assertEqual(self.stream.metrics()["stream_skipped"], 19)
        self.assertEqual(self.stream.metrics()["stream_frame_number"], 21)

    def test_preview_throttle_hidden_preview_and_static_scene(self):
        self.stream.preview_fps = 2
        with patch("desktop.dexter_stream.perf_counter", return_value=1) as clock:
            for i, jpeg in enumerate((b"a", b"a", b"b", b"c")):
                self.source.publish(sample(), jpeg)
                self.assertEqual(self.observe(i), jpeg)
            self.assertEqual(self.preview.call_count, 1)
            clock.return_value += .5
            self.observe(4)
            self.preview.assert_called_with(b"c")
            self.stream.preview_fps = 0
            self.source.publish(sample(), b"d")
            self.assertEqual(self.observe(5), b"d")
        self.assertEqual(self.preview.call_count, 2)
        self.assertEqual((self.stream.captures, self.stream.changes, self.stream.observations), (5, 3, 6))

    def test_revocation_in_preview_stops_sdk_delivery(self):
        self.stream.publish(sample(), b"private")
        self.preview.side_effect = lambda _: self.source.revoke()
        with self.assertRaises(RuntimeError):
            self.observe(1)

    def test_revoked_stream_has_no_readable_decision(self):
        self.stream.publish(sample(), b"frame")
        self.observe(7)
        self.stream.note_read(7)
        self.stream.press_id = 7
        self.source.revoke()
        with self.assertRaises(RuntimeError):
            self.observe(8)
        with self.assertRaises(RuntimeError):
            _ = self.stream.reference
        with self.assertRaises(RuntimeError):
            _ = self.stream.latest
