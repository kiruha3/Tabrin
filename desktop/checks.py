import unittest
from types import SimpleNamespace
from unittest.mock import patch

from feed import CaptureReplies, LatestReply, browser_reply
from mirror import physical_point
from win_ui import absolute_axis


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.monitor = {"left": 2560, "top": 278, "width": 1920, "height": 1080}
        self.hit = {"x": 0.5, "y": 0.5, "id": "current", "key": "editor"}

    def test_second_monitor_with_offset(self):
        self.assertEqual(physical_point(self.hit, "current", "editor", self.monitor), (3520, 818))

    def test_negative_coordinates(self):
        self.monitor.update(left=-1920, top=-360)
        self.assertEqual(physical_point(self.hit, "current", "editor", self.monitor), (-960, 180))

    def test_stale_or_wrong_target(self):
        for frame, key in [("previous", "editor"), ("current", "other"), (None, "editor")]:
            with self.assertRaises(RuntimeError):
                physical_point(self.hit, frame, key, self.monitor)

    def test_outside_monitor(self):
        for x in (-0.01, 1, float("nan")):
            with self.assertRaises(RuntimeError):
                physical_point(dict(self.hit, x=x), "current", "editor", self.monitor)

    def test_windows_absolute_mapping(self):
        for origin, width in [(0, 4480), (-1920, 4480), (-300, 1440)]:
            for x in range(origin, origin + width):
                value = absolute_axis(x, origin, width)
                self.assertEqual(origin + (value * width // 65536), x)


class Session:
    control_owner = "agent"


class ReplyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sessions = {"main": Session(), "second": Session()}

    async def publish(self, path, body, mime="application/json", status=200, session="main", slot=None):
        scope = {
            "type": "http",
            "app": SimpleNamespace(state=SimpleNamespace(sessions=self.sessions)),
            "path": path,
            "query_string": ("session=" + session).encode(),
            "state": {},
        }
        received = []

        async def handler(scope, receive, send):
            if slot is not None:
                scope["state"]["reply"] = slot
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [(b"content-type", mime.encode())],
                }
            )
            await send({"type": "http.response.body", "body": body[:1], "more_body": True})
            await send({"type": "http.response.body", "body": body[1:]})

        async def collect(message):
            received.append(message.get("body", b""))

        await CaptureReplies(handler)(scope, None, collect)
        self.assertEqual(b"".join(received), body)

    async def test_only_latest_reply_in_one_session(self):
        await self.publish("/api/observe", b'{"ok":true}', session="second")
        slot = browser_reply(self.sessions["second"])
        initial = slot.read("")
        cursor = initial.headers["x-reply-id"]
        self.assertEqual(initial.body, b'{"ok":true}')
        self.assertEqual(slot.read(cursor).status_code, 204)
        self.assertEqual(browser_reply(self.sessions["main"]).read("").status_code, 204)
        image = bytes(range(256))
        await self.publish("/api/screenshot", image, "image/jpeg", session="second")
        await self.publish("/api/preview", b"{}", session="second")
        await self.publish("/api/act", b"invalid arguments", status=422, session="second")
        self.assertEqual(slot.read(cursor).body, image)
        self.assertEqual(slot.read(cursor).headers["content-type"], "image/jpeg")

    async def test_quick_uses_explicit_window_grant(self):
        slot = LatestReply()
        await self.publish("/api/quick", b'{"ok":true}', slot=slot)
        await self.publish("/api/quick", b"denied", status=403)
        self.assertEqual(slot.read("").body, b'{"ok":true}')
        self.assertEqual(browser_reply(self.sessions["main"]).read("").status_code, 204)
        self.assertEqual(LatestReply().read("").status_code, 204)

    async def test_manual_control_drops_previous_response(self):
        browser = self.sessions["main"]
        await self.publish("/api/observe", b"{}")
        browser.control_owner = "human"
        await self.publish("/api/control", b"{}")
        browser.control_owner = "agent"
        self.assertEqual(browser_reply(browser).read("").status_code, 204)

    async def test_oversized_reply_replaces_previous_data(self):
        await self.publish("/api/observe", b"{}")
        with patch("feed.MAX_REPLY", 2):
            await self.publish("/api/act", b'{"ok":true}')
        self.assertEqual(browser_reply(self.sessions["main"]).read("").status_code, 413)


if __name__ == "__main__":
    unittest.main()
