import importlib.util
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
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

    def test_masked_capture_precedes_jpeg_and_publication(self):
        scope = FrameScope(1, (-16, 20, 112, 84))
        mask = (39, 49, 56)
        secret = (255, 0, 0)

        def masked_capture():
            image = Image.new("RGB", scope.size, "white")
            image.paste(secret, (24, 24, 80, 40))
            image.paste(mask, (20, 20, 84, 44))
            return image

        def encode(image):
            self.assertIsNone(source.latest())
            self.assertEqual(image.getpixel((40, 30)), mask)
            output = BytesIO()
            image.save(output, "JPEG", quality=90)
            return output.getvalue()

        source = FrameSource(scope, lambda: scope, encode=encode)
        frame = source.capture(masked_capture)
        self.assertIs(source.latest(), frame)
        self.assertEqual(frame.image.getpixel((40, 30)), mask)
        with Image.open(BytesIO(frame.jpeg)) as decoded:
            color = decoded.getpixel((40, 30))
            self.assertLess(max(abs(a - b) for a, b in zip(color, mask)), 6)

    def test_failed_or_wrong_capture_revokes_history_before_encode(self):
        for capture, error in (
            (Mock(side_effect=RuntimeError("mask changed")), "mask changed"),
            (lambda: Image.new("RGB", (6, 8)), "RGB"),
            (lambda: Image.new("RGBA", SCOPE.size), "RGB"),
        ):
            with self.subTest(error=error):
                encode = Mock()
                source = FrameSource(SCOPE, lambda: SCOPE, encode=encode)
                image = ref(source.publish(sample(), b"old").image)
                with self.assertRaisesRegex(RuntimeError, error):
                    source.capture(capture)
                encode.assert_not_called()
                self.assertIsNone(image())
                with self.assertRaises(RuntimeError):
                    source.get(1)

    def test_encode_then_publish_reuses_only_verified_identical_rgb(self):
        encoder = Mock(side_effect=[b"original", b"delta", b"retry", b"external replacement"])
        source = FrameSource(SCOPE, lambda: SCOPE, encode=encoder)

        def publish(image):
            return source.publish(image, source.encode(image), captured_at=perf_counter())

        first = publish(sample())
        second = publish(sample())
        self.assertIs(first.jpeg, second.jpeg)
        self.assertEqual(second.number, 2)
        self.assertEqual(encoder.call_count, 1)
        changed = sample()
        changed.putpixel((7, 5), (254, 255, 255))
        self.assertEqual(publish(changed).jpeg, b"delta")
        self.assertEqual(publish(changed.copy()).jpeg, b"delta")
        with patch("PIL.ImageChops.difference", side_effect=ValueError("not comparable")):
            self.assertEqual(publish(changed.copy()).jpeg, b"retry")
        external = changed.copy()
        source.publish(external, b"different encoder")
        self.assertEqual(publish(external.copy()).jpeg, b"external replacement")
        self.assertEqual(encoder.call_count, 4)

    def test_encode_never_trusts_aliases_non_rgb_or_mismatched_pairs(self):
        encoder = Mock(side_effect=lambda image: bytes([encoder.call_count]))
        source = FrameSource(SCOPE, lambda: SCOPE, encode=encoder)
        image = sample()
        source.publish(image, source.encode(image))
        image.putpixel((0, 0), (0, 0, 0))
        self.assertEqual(source.encode(image), bytes([2]))
        other = sample()
        source.publish(other, source.encode(image))
        self.assertEqual(source.encode(other.copy()), bytes([4]))
        source.publish(other, b"swapped")
        self.assertEqual(source.encode(other.copy()), bytes([5]))
        gray = other.convert("L")
        source.publish(gray, source.encode(gray))
        self.assertEqual(source.encode(gray.copy()), bytes([7]))

    def test_encode_does_not_publish_or_retain_unpublished_image(self):
        source = FrameSource(SCOPE, lambda: SCOPE, encode=lambda image: b"projection")
        image = sample()
        weak = ref(image)
        self.assertEqual(source.encode(image), b"projection")
        del image
        self.assertIsNone(weak())
        self.assertIsNone(source.latest())
        source.revoke()
        with self.assertRaises(RuntimeError):
            source.encode(sample())

    def test_encode_rechecks_access_after_projection_and_comparison(self):
        for reuse in (False, True):
            with self.subTest(reuse=reuse):
                entered, resume = Event(), Event()

                def wait(*args):
                    entered.set()
                    resume.wait(2)
                    return Mock(getbbox=lambda: None) if reuse else b"late"

                source = FrameSource(SCOPE, lambda: SCOPE, encode=(lambda image: b"first") if reuse else wait)
                if reuse:
                    source.capture(sample)
                with patch("PIL.ImageChops.difference", side_effect=wait), ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(source.encode, sample())
                    self.assertTrue(entered.wait(2))
                    source.revoke()
                    resume.set()
                    with self.assertRaises(RuntimeError):
                        future.result()
                self.assertEqual(source.usage(), {"frames": 0, "bytes": 0})

    def test_exact_rgb_reuse_has_a_new_timestamp_and_number(self):
        encode = Mock(return_value=b"same lossy projection")
        source = FrameSource(SCOPE, lambda: SCOPE, encode=encode)
        with patch("desktop.sky_frames.perf_counter", return_value=2) as clock:
            first = source.capture(sample)
            clock.return_value += .5
            second = source.capture(sample)
            self.assertEqual((second.number, second.change_number), (2, 1))
            self.assertIs(first.jpeg, second.jpeg)
            self.assertEqual((first.age_ms, second.age_ms), (500, 0))
            self.assertIsNone(source.get(1, max_age_ms=499))
            self.assertIs(source.get(1, max_age_ms=500), first)
            self.assertIsNone(source.get(1, max_age_ms=float("nan")))
            self.assertIsNone(source.latest(max_age_ms=float("nan")))
            self.assertEqual(encode.call_count, 1)
            changed = sample()
            changed.putpixel((7, 5), (255, 255, 254))
            third = source.capture(lambda: changed)
            self.assertEqual(encode.call_count, 2)
            self.assertIs(third.image, changed)
            source.publish(sample(), b"external")
            self.assertEqual(source.capture(sample).jpeg, b"same lossy projection")
            self.assertEqual(encode.call_count, 3)

    def test_revoke_or_monitor_switch_during_capture_or_encode(self):
        scope = replace(SCOPE, monitor="A")
        for stage in ("capture", "encode"):
            with self.subTest(stage=stage):
                current = Mock(return_value=scope)

                def capture():
                    if stage == "capture":
                        current.return_value = replace(scope, monitor="B")
                    return sample()

                def encode(image):
                    source.revoke()
                    return b"too late"

                encoder = Mock(side_effect=encode)
                source = FrameSource(scope, current, encode=encoder)
                source.publish(sample(), b"old")
                with self.assertRaises(RuntimeError):
                    source.capture(capture)
                self.assertEqual(encoder.call_count, int(stage == "encode"))
                self.assertEqual(source.usage(), {"frames": 0, "bytes": 0})
                current.return_value = scope
                with self.assertRaises(RuntimeError):
                    source.latest()

    def test_late_capture_cannot_replace_newer_publication(self):
        entered, resume = Event(), Event()

        def encode(image):
            entered.set()
            resume.wait(2)
            return b"late"

        source = FrameSource(SCOPE, lambda: SCOPE, encode=encode)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(source.capture, sample)
            self.assertTrue(entered.wait(2))
            latest = source.publish(sample(), b"new")
            resume.set()
            self.assertIsNone(future.result())
        self.assertIs(source.latest(), latest)

    def test_evicted_and_revoked_snapshots_are_not_pinned_by_reuse(self):
        source = FrameSource(SCOPE, lambda: SCOPE, max_frames=3, encode=lambda image: b"projection")
        snapshots = [ref(source.capture(sample).image) for _ in range(32)]
        self.assertEqual([i for i, image in enumerate(snapshots) if image() is not None], [29, 30, 31])
        source.revoke()
        self.assertTrue(all(image() is None for image in snapshots))
        capture = Mock()
        with self.assertRaises(RuntimeError):
            source.capture(capture)
        capture.assert_not_called()

    def test_bad_encoder_or_geometry_cannot_seed_reuse(self):
        for encoder, error in ((None, RuntimeError), (lambda image: bytearray(b"jpeg"), ValueError)):
            with self.subTest(error=error):
                source = FrameSource(SCOPE, lambda: SCOPE, encode=encoder)
                with self.assertRaises(error):
                    source.encode(sample())
                self.assertIsNone(source.latest())
        encoder = Mock()
        source = FrameSource(SCOPE, lambda: SCOPE, encode=encoder)
        source.publish(sample(), b"old")
        with self.assertRaises(RuntimeError):
            source.encode(Image.new("RGB", (6, 8)))
        encoder.assert_not_called()
        self.assertEqual(source.usage()["frames"], 0)

    def test_invalid_scope_and_limits(self):
        for kwargs in (dict(area=(190, 0, 20, 1)), dict(scale=0), dict(scale=float("nan")), dict(monitor="")):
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

    def make_player(self):
        from vla_client.screen import ScreenPoint
        from vla_client.session import EndRule
        from vla_protocol import CombineRule, CombineRuleName, ImageSchedule, PlayNumbers, Rect, ServerConfigMessage
        from .dexter_stream import StreamPlayer

        play = SimpleNamespace(
            config=ServerConfigMessage(
                20, ImageSchedule(1, 1, 1, True), PlayNumbers(.5, 0, .1, 1), CombineRule(CombineRuleName.PLAY_STEPS, {})
            ),
            capture_rect=Rect(0, 0, *SCOPE.size), desktop=Mock(press=None), end_rule=EndRule.STATUS,
        )
        self.player = StreamPlayer(play, self.stream)
        self.position = ScreenPoint(4, 3)

    def sdk_observe(self, frame_id):
        self.player.observe(frame_id, self.position)
        return self.stream.newest(SCOPE.box)

    def sdk_click(self, read_id, start=3):
        from vla_protocol import ActionsMessage, StepStatus

        rows = ((.5, .5, 1, 0, 0), (.5, .5, 0, 0, 0))
        action = ActionsMessage("play", rows, start, read_id, 1, StepStatus.COMPLETE)
        self.player.take_step(ActionsMessage.from_map(action.to_map()), start)
        self.player.tick(start)
        self.player.tick(start + 1)

    def test_missing_sdk_id_never_reaches_mouse(self):
        self.make_player()
        self.source.publish(sample(), b"first")
        self.sdk_observe(0)
        self.source.publish(sample(), b"second")
        self.sdk_observe(2)
        with self.assertRaisesRegex(RuntimeError, "непрочитанный кадр"):
            self.sdk_click(1)
        self.assertFalse(self.player.steps)
        self.player.mouse.apply.assert_not_called()
        self.assertIsNone(self.stream.decisions.get(1))
        self.assertIsNone(self.stream.reference)

    def test_same_pixels_allow_only_ids_actually_observed(self):
        self.make_player()
        first = self.source.publish(sample(), b"same")
        self.sdk_observe(0)
        self.sdk_observe(2)
        self.assertFalse(self.stream.observation[1])
        self.sdk_observe(4)
        with self.assertRaises(RuntimeError):
            self.sdk_click(3, 5)
        self.player.mouse.apply.assert_not_called()
        self.sdk_click(2, 5)
        self.assertEqual(self.player.mouse.apply.call_count, 2)
        self.assertIs(self.stream.decisions[2], first.image)
        self.stream.note_press(2)
        self.assertIs(self.stream.reference, first.image)
        self.assertEqual(self.stream.press_captured_at, first.captured_at)

    def test_missing_sdk_id_after_first_press_also_blocks_input(self):
        self.make_player()
        self.source.publish(sample(), b"first")
        self.sdk_observe(0)
        self.sdk_click(0, 1)
        self.stream.note_press(0)
        self.player.mouse.apply.reset_mock()
        self.source.publish(sample(), b"second")
        self.sdk_observe(4)
        with self.assertRaises(RuntimeError):
            self.sdk_click(3, 5)
        self.player.mouse.apply.assert_not_called()
        self.sdk_click(4, 5)
        self.assertEqual(self.player.mouse.apply.call_count, 2)
        self.assertEqual(self.stream.metrics()["press_frame_number"], 1)

    def test_sdk_ids_do_not_survive_reset_or_map_to_a_new_image(self):
        self.make_player()
        self.source.publish(sample(), b"first")
        self.sdk_observe(0)
        self.stream.reset_play()
        self.make_player()
        self.source.publish(sample(), b"second")
        self.sdk_observe(2)
        with self.assertRaises(RuntimeError):
            self.sdk_click(0)
        self.player.mouse.apply.assert_not_called()
        self.stream.observation = 2, False
        self.source.publish(sample(), b"third")
        with self.assertRaises(RuntimeError):
            self.stream.newest(SCOPE.box)
        with self.assertRaises(RuntimeError):
            self.sdk_click(2)
        self.player.mouse.apply.assert_not_called()

    def test_evicted_queued_step_never_reaches_mouse(self):
        from vla_protocol import ActionsMessage, StepStatus

        self.make_player()
        self.source.publish(sample(), b"first")
        self.sdk_observe(0)
        rows = ((.5, .5, 1, 0, 0),)
        self.player.take_step(ActionsMessage("play", rows, 1, 0, 1, StepStatus.COMPLETE), 1)
        self.source.publish(sample(), b"second")
        self.source.publish(sample(), b"third")
        with self.assertRaises(RuntimeError):
            self.player.tick(1)
        self.player.mouse.apply.assert_not_called()

    def test_only_accepted_observations_can_be_read_or_previewed(self):
        self.make_player()
        self.stream.display = self.player.rect
        self.player.mouse.position.return_value = self.position
        connection = Mock()
        connection.send_obs.side_effect = [False, True, False, True, True]
        observed = []
        self.stream.on_observed = observed.append

        first = self.source.publish(sample(), b"first")
        self.player.capture(connection, 0, 0.)
        self.assertFalse(self.player.awaiting_step)
        self.assertFalse(observed)
        self.preview.assert_not_called()
        self.player.capture(connection, 1, .05)
        self.assertTrue(self.player.awaiting_step)
        second = self.source.publish(sample(), b"second")
        self.player.capture(connection, 2, .10)
        self.assertTrue(self.player.awaiting_step)
        self.assertEqual(observed, [first])
        self.assertEqual(self.stream.last_number, first.number)
        self.preview.assert_called_once_with(first.jpeg)
        self.player.capture(connection, 3, .15)
        self.player.capture(connection, 4, .20)

        calls = connection.send_obs.call_args_list
        self.assertEqual([call.kwargs["request"] for call in calls], [True, True, False, False, False])
        self.assertEqual([call.args[2] for call in calls], list(range(5)))
        self.assertEqual(observed, [first, second])
        self.assertEqual(self.preview.call_count, 2)
        self.preview.assert_called_with(second.jpeg)
        self.assertEqual(self.stream.metrics()["sdk_observations"], 3)
        for missing in (0, 2):
            with self.assertRaisesRegex(RuntimeError, "непрочитанный кадр"):
                self.sdk_click(missing, 5)
        self.player.mouse.apply.assert_not_called()
        self.sdk_click(4, 5)
        self.assertEqual(self.player.mouse.apply.call_count, 2)
        self.assertIs(self.stream.decisions[4], second.image)

    def test_failed_resend_cannot_leave_an_old_mapping_under_the_same_id(self):
        self.source.publish(sample(), b"first")
        self.observe(0)
        self.assertEqual(self.stream.note_read(0), 1)
        self.stream.observation = 0, False
        self.assertIsNone(self.stream.newest(SCOPE.box, send=lambda jpeg: False))
        self.assertIsNone(self.stream.note_read(0))
        with self.assertRaises(RuntimeError):
            self.stream.require_observation(0)
        self.assertFalse(self.stream.requests)

    def test_confirmation_keeps_exact_frame_if_newer_one_arrives_during_send(self):
        self.make_player()
        self.stream.display = self.player.rect
        self.player.mouse.position.return_value = self.position
        first = self.source.publish(sample(), b"original")
        observed = []
        self.stream.on_observed = observed.append
        connection = Mock()

        def send(jpeg, state, frame, captured_at, *, request):
            self.assertIs(jpeg, first.jpeg)
            self.assertFalse(observed)
            self.assertIsNone(self.stream.note_read(frame))
            self.source.publish(sample(), b"new")
            return True

        connection.send_obs.side_effect = send
        self.player.capture(connection, 0, 0.)
        self.assertEqual(observed, [first])
        self.assertEqual(self.stream.note_read(0), first.number)
        self.assertIs(self.stream.decisions[0], first.image)
        self.preview.assert_called_once_with(first.jpeg)

    def test_interrupt_during_send_does_not_confirm_or_preview(self):
        from .dexter_stream import LiveFrames

        for reason in ("revoke", "clear", "reset", "error"):
            with self.subTest(reason=reason):
                source = FrameSource(SCOPE, lambda: SCOPE)
                observed = Mock()
                stream = LiveFrames(SCOPE.box, 30, self.preview, lambda: True, source=source, on_observed=observed)
                source.publish(sample(), b"private")
                stream.observation = 0, True

                def send(jpeg):
                    if reason == "revoke":
                        source.revoke()
                    elif reason == "clear":
                        stream.clear()
                    elif reason == "reset":
                        stream.reset_play()
                    else:
                        raise RuntimeError("transport error")
                    return True

                with self.assertRaises(RuntimeError):
                    stream.newest(SCOPE.box, send=send)
                observed.assert_not_called()
                self.preview.assert_not_called()
                self.assertIsNone(stream.note_read(0))

    def test_failed_or_dropped_observation_cannot_authorize_step(self):
        self.make_player()
        self.source.publish(sample(), b"first")
        self.sdk_observe(0)
        self.player.request_dropped()
        with self.assertRaises(RuntimeError):
            self.sdk_click(0)
        self.stream.on_observed = Mock(side_effect=RuntimeError("preview denied"))
        self.source.publish(sample(), b"second")
        with self.assertRaisesRegex(RuntimeError, "preview denied"):
            self.sdk_observe(2)
        with self.assertRaises(RuntimeError):
            self.sdk_click(2)
        self.player.mouse.apply.assert_not_called()

    def test_on_observed_follows_read_numbers_including_static_frames(self):
        from .dexter_stream import LiveFrames

        observed = []

        def notify(frame):
            self.assertEqual(frame.number, self.stream.last_number)
            observed.append(frame)

        self.stream = LiveFrames(SCOPE.box, 30, self.preview, lambda: True, source=self.source, on_observed=notify)
        self.source.publish(sample(), b"skipped")
        first = self.source.publish(sample(), b"same")
        self.assertFalse(observed)
        self.assertIs(self.observe(1), first.jpeg)
        self.assertIs(self.observe(2), first.jpeg)
        self.stream.reset_play()
        self.assertIs(self.observe(3), first.jpeg)
        second = self.source.publish(sample(), b"same")
        self.stream.observation = 4, False
        self.assertIs(self.stream.newest(SCOPE.box), second.jpeg)
        self.stream.preview_fps = 0
        third = self.source.publish(sample(), b"other")
        self.assertIs(self.observe(5), third.jpeg)
        self.assertEqual(observed, [first, second, third])
        self.assertEqual(self.preview.call_count, 2)

    def test_failed_notification_prevents_delivery_even_on_retry(self):
        self.stream.on_observed = Mock(side_effect=ValueError("denied"))
        first = self.source.publish(sample(), b"private")
        with self.assertRaisesRegex(ValueError, "denied"):
            self.observe(1)
        with self.assertRaises(RuntimeError):
            self.observe(2)
        self.stream.on_observed.assert_called_once_with(first)
        self.preview.assert_not_called()

    def test_notification_rechecks_shared_access_and_source(self):
        from .dexter_stream import LiveFrames

        for reason in ("revoke", "invalid", "clear"):
            with self.subTest(reason=reason):
                valid = Mock(return_value=True)
                source = FrameSource(SCOPE, lambda: SCOPE)

                def notify(frame):
                    if reason == "revoke":
                        source.revoke()
                    elif reason == "invalid":
                        valid.return_value = False
                    else:
                        self.stream.clear()

                self.stream = LiveFrames(SCOPE.box, 30, self.preview, valid, source=source, on_observed=notify)
                first = source.publish(sample(), b"private")
                with self.assertRaises(RuntimeError):
                    self.observe(1)
                self.preview.assert_not_called()
                if reason == "clear":
                    self.assertIsNone(self.stream.on_observed)
                    self.assertIs(source.latest(), first)

    def test_clear_during_observation_or_preview_prevents_sdk_delivery(self):
        from .dexter_stream import LiveFrames

        for step in ("notification", "preview"):
            with self.subTest(step=step):
                entered, resume = Event(), Event()

                def wait(frame):
                    entered.set()
                    resume.wait(2)

                self.stream = LiveFrames(
                    SCOPE.box, 30, wait if step == "preview" else self.preview, lambda: True,
                    on_observed=wait if step == "notification" else None,
                )
                self.stream.publish(sample(), b"private")
                source = self.stream.source
                with ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(self.observe, 1)
                    self.assertTrue(entered.wait(2))
                    self.stream.clear()
                    resume.set()
                    with self.assertRaises(RuntimeError):
                        future.result()
                self.preview.assert_not_called()
                self.assertIsNone(self.stream.latest)
                self.assertEqual(source.usage(), {"frames": 0, "bytes": 0})
                with self.assertRaises(RuntimeError):
                    self.observe(2)

    def test_clear_during_shared_access_check_detaches_reader(self):
        from .dexter_stream import LiveFrames

        for attribute in ("latest", "previous", "reference"):
            with self.subTest(attribute=attribute):
                current = Mock(return_value=SCOPE)
                source = FrameSource(SCOPE, current)
                self.stream = LiveFrames(SCOPE.box, 30, None, lambda: True, source=source)
                first = source.publish(sample(), b"frame")
                self.observe(1)
                self.stream.note_read(1)
                self.stream.note_press(1)

                def detach():
                    self.stream.clear()
                    return SCOPE

                current.side_effect = detach
                self.assertIsNone(getattr(self.stream, attribute))
                current.side_effect = None
                self.assertIs(source.latest(), first)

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

    def test_preview_rate_does_not_change_executor_reads(self):
        from .dexter_stream import LiveFrames

        for fps, previews in ((0, 0), (1, 3), (2, 6), (None, 24)):
            with self.subTest(fps=fps):
                source = FrameSource(SCOPE, lambda: SCOPE, max_frames=2)
                preview = Mock()
                stream = LiveFrames(SCOPE.box, 8, preview, lambda: True, source=source, preview_fps=fps)
                with patch("desktop.dexter_stream.perf_counter") as clock:
                    for i in range(24):
                        clock.return_value = 10 + i / 8
                        frame = source.publish(sample(), bytes([i]))
                        stream.observation = i, i % 4 == 0
                        self.assertIs(stream.newest(SCOPE.box), frame.jpeg)
                        if i % 4 == 0:
                            stream.note_read(i)
                            self.assertIs(stream.decisions[i], source.get(stream.last_number).image)
                self.assertEqual(stream.read_ids, list(range(0, 24, 4)))
                self.assertEqual((stream.observations, stream.captures, stream.skipped), (24, 24, 0))
                self.assertEqual(preview.call_count, previews)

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
