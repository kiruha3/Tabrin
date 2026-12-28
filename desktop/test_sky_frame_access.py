import asyncio
import base64
import importlib.util
import unittest
from time import perf_counter
from unittest.mock import patch, Mock

from PIL import Image

from . import sky_frame_access as access, sky_metrics, sky_progress
from .feed import LatestReply
from .sky_frames import FrameSource


BOX = (-50, 25, 270, 225)


class FrameAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.geo = self.enterContext(patch.object(access, "geometry", return_value=(BOX, 1.25, "test-monitor")))
        self.allowed = Mock(return_value=True)
        self.enterContext(patch.object(access, "stopped", asyncio.Event()))
        self.link = access.WindowAccess(3, 5, BOX, self.allowed)
        self.frame_source = FrameSource(self.link.scope, self.link.active_scope)
        self.panel = sky_progress.Progress()
        self.panel.start(True)
        self.addCleanup(sky_progress.active.reset, sky_progress.active.set(self.panel))
        self.timeline = sky_metrics.Timeline()
        self.addCleanup(sky_metrics.current.reset, sky_metrics.current.set(self.timeline))
        self.image = Image.new("RGB", self.link.scope.size)
        self.started = perf_counter() - .22

    async def test_close_monitor_scale_move_revoke_and_stop_invalidate_cached_output(self):
        for cause in ("close", "monitor", "scale", "move", "revoke", "stop"):
            with self.subTest(cause=cause):
                geometry = (BOX, 1.25, "test-monitor")
                self.geo.return_value = geometry
                self.allowed.return_value = True
                access.stopped.clear()
                link = access.WindowAccess(3, 5, BOX, self.allowed)
                source = FrameSource(link.scope, link.active_scope)
                frame = source.publish(self.image, b"private", captured_at=self.started)
                with access.bind(link, self.started):
                    access.observer()(frame)
                initial = (await self.panel.read(0))["frame"]
                self.assertGreaterEqual(initial["age_ms"], 200)
                self.assertEqual(initial["source_number"], 1)
                legacy = LatestReply()
                legacy.publish("Dexter", 200, "image/jpeg", frame.jpeg, self.started, available=link.available)
                if cause == "close":
                    self.geo.return_value = None
                if cause == "monitor":
                    self.geo.return_value = (BOX, 1.25, "other")
                if cause == "scale":
                    self.geo.return_value = (BOX, 1, "test-monitor")
                if cause == "move":
                    self.geo.return_value = ((0, 0, 320, 200), 1.25, "test-monitor")
                if cause == "revoke":
                    self.allowed.return_value = False
                if cause == "stop":
                    access.stopped.set()
                self.assertIsNone((await self.panel.read(0))["frame"])
                self.assertIsNone(self.panel.latest)
                self.assertIsNone(self.panel.cached)
                self.assertEqual(legacy.read("").status_code, 204)
                self.assertIsNone(legacy.body)
                self.geo.return_value = geometry
                self.allowed.return_value = True
                access.stopped.clear()
                with self.assertRaises(RuntimeError):
                    source.latest()
                self.assertEqual(source.usage(), {"bytes": 0, "frames": 0})
                self.assertFalse(link.available())

    def test_monitor_lease_must_survive_before_and_after_binding(self):
        display = Mock()
        display.lookup.side_effect = RuntimeError("Замена монитора")
        with self.assertRaises(RuntimeError):
            access.WindowAccess(3, 5, BOX, self.allowed, monitor=display)
        display.lookup.side_effect = None
        link = access.WindowAccess(3, 5, BOX, self.allowed, monitor=display)
        self.assertTrue(link.available())
        display.lookup.side_effect = RuntimeError("Замена монитора")
        self.assertFalse(link.available())
        display.lookup.side_effect = None
        self.assertFalse(link.available())

    def test_stop_during_geometry_check_invalidates_access_permanently(self):
        self.geo.side_effect = lambda *_: access.stopped.set() or (BOX, 1.25, "test-monitor")
        self.assertFalse(self.link.available())
        access.stopped.clear()
        self.geo.side_effect = None
        self.assertFalse(self.link.available())

    def test_control_cannot_restore_revoked_frame(self):
        control = Mock()
        checked = access.checked_control(control, self.link)
        control.verify.side_effect = lambda *_: self.link.revoked.set()
        with self.assertRaises(RuntimeError):
            checked.verify(5, 6)
        with self.assertRaises(RuntimeError):
            access.checked_control(control, self.link)

    def test_long_stream_keeps_first_read_inputs_and_recent_frames(self):
        for i in range(5000):
            self.timeline.mark("capture")
            self.timeline.mark("frame", source_number=i + 1)
            if i == 100:
                self.timeline.mark("input")
        report = {"calls": []}
        self.timeline.finish(report)
        events = report["events"]
        self.assertEqual(len(events), 517)
        self.assertEqual([row["event"] for row in events[:4]], ["start", "capture", "frame", "input"])
        self.assertEqual(events[2]["source_number"], 1)
        self.assertEqual(events[-2]["source_number"], 5000)
        self.assertEqual(events[-1]["event"], "end")
        self.assertEqual(sky_metrics.diagnostics(report)["omitted_frame_events"], 9486)
        self.assertEqual(len(self.panel.events), 256)

    async def test_revocation_while_formatting_drops_the_only_frame(self):
        async def late(func, payload):
            self.link.revoked.set()
            return func(payload)

        with access.bind(self.link, self.started):
            frame = self.frame_source.publish(self.image, b"original", captured_at=self.started)
            access.observer()(frame)
        with patch.object(asyncio, "to_thread", late):
            self.assertIsNone((await self.panel.read(0))["frame"])
        self.assertIsNone(self.panel.cached)
        self.assertIsNone(self.panel.latest)

    @unittest.skipUnless(importlib.util.find_spec("vla_client"), "Dexter SDK")
    async def test_skipped_capture_is_never_previewed_and_bytes_are_identical(self):
        from .dexter import DISPLAY, FrameEncoder, LiveFrames

        with access.bind(self.link, self.started):
            encoder = FrameEncoder()
            stream = LiveFrames(DISPLAY, 10, None, self.link.available, source=encoder.source,
                                on_observed=encoder.observed)
            stream.publish(self.image, encoder.encode(self.image))
            next_image = Image.new("RGB", self.link.scope.size, "#ffcc66")
            stream.publish(next_image, encoder.encode(next_image))
            self.assertIsNone((await self.panel.read(0))["frame"])
            stream.observation = 31, True
            used = await asyncio.to_thread(stream.newest, DISPLAY)
            stream.note_read(31)
            stream.note_press(31)
            self.assertIs(stream.reference, next_image)
            self.assertIs(stream.newest(DISPLAY), used)
            reply = await self.panel.read(0)
            self.assertEqual(len([e for e in reply["events"] if e["event"] == "frame"]), 1)
            self.assertEqual(reply["frame"]["number"], 1)
            self.assertEqual(reply["frame"]["source_number"], 2)
            self.assertEqual(reply["frame"]["source_number"], stream.metrics()["press_frame_number"])
            self.assertEqual(base64.b64decode(reply["frame"]["jpeg"]), used)
            self.assertNotIn(reply["frame"]["jpeg"], str(sky_metrics.diagnostics(dict(events=self.timeline.events))))
            stream.clear()
            encoder.close()

    @unittest.skipUnless(importlib.util.find_spec("vla_client"), "Dexter SDK")
    async def test_static_read_refresh_and_old_context_rejection(self):
        from .dexter import DISPLAY, FrameEncoder, StaticFrame

        with access.bind(self.link, self.started):
            encoder = FrameEncoder()
            static = StaticFrame()
            static.encoder = encoder
            preview = static.preview = Mock()
            encoder.source.publish(self.image, encoder.encode(self.image), captured_at=self.started)
            self.assertIsNone(self.panel.latest)
            preview.assert_not_called()
            sent = static.newest(DISPLAY)
            self.assertEqual(static.newest(DISPLAY), sent)
            preview.assert_called_once_with(sent)
            self.assertEqual(base64.b64decode((await self.panel.read(0))["frame"]["jpeg"]), sent)
            self.allowed.return_value = False
            with self.assertRaises(RuntimeError):
                static.newest(DISPLAY)
            self.assertIsNone((await self.panel.read(0))["frame"])
            static.stop()
            encoder.close()
