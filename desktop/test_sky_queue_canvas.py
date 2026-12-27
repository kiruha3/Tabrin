import asyncio
import json
import os
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import httpx

from . import sky_pointer, sky_provider, skydrive, win_ui
from .test_sky_stream import Chunks, DONE, STOP, content, point


@unittest.skipUnless(os.getenv("TABRIN_TEST_QUEUE_CANVAS") == "1", "Requires local Tabrin and Dexter")
class CanvasQueueTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, chromium, stop_at=None):
        from .server import worker

        first = asyncio.Event()
        chunks = []
        for n in range(1, 5):
            chunks.append(content(point(n, f"the green button labeled '{n}'", "chromium.exe")))
            if n == 1:
                chunks.append(first)
        chunks.extend([content('{"end":4}'), STOP, DONE])
        wire = Chunks(chunks)
        transport = httpx.MockTransport(lambda req: httpx.Response(
            200, stream=wire, headers={"Content-Type": "text/event-stream"}
        ))

        @asynccontextmanager
        async def local_stream(provider):
            async with httpx.AsyncClient(transport=transport) as client:
                yield client

        order = []
        click = sky_pointer.browser_click

        async def record(page, *args):
            result = await click(page, *args)
            field = json.loads(await page.locator("#field").get_attribute("data-result"))
            order.append(field["order"])
            self.assertEqual(field["misses"], 0)
            self.assertEqual(len(field["attempts"]), len(order))
            if len(order) == stop_at:
                win_ui.stopped.set()
            first.set()
            return result

        task = skydrive.Task(goal="Нажми кнопки по порядку", scene="canvas", provider="ollama",
                             planning="stream", surface="browser", seed=101)
        batch = AsyncMock(side_effect=AssertionError("unexpected batch fallback"))
        base = "http://127.0.0.1:" + os.getenv("AGENT_BROWSER_PORT", "8094")
        with patch.object(sky_provider, "client_for", local_stream), patch.object(
            sky_pointer, "browser_click", record
        ), patch.object(skydrive, "plan_pointer", batch):
            result = await asyncio.wait_for(skydrive.run(
                task, worker, chromium, base, AsyncMock(return_value=False)
            ), 25)
        self.assertTrue(wire.closed)
        batch.assert_not_awaited()
        self.assertEqual(order, [list(range(1, n+1)) for n in range(1, (stop_at or 4)+1)], result.get("error"))
        self.assertEqual(result["ok"], stop_at is None)
        if stop_at:
            self.assertEqual(result["error_code"], "stopped")
            self.assertEqual(result["input_status"], "unknown")
        else:
            self.assertTrue(result["field"]["ok"])
            self.assertLess(result["first_action_ms"], next(
                e["ms"] for e in result["events"] if e["event"] == "response"
            ))
        print(json.dumps(dict(stop_after=stop_at, order=order[-1], events=[
            (e["event"], e["ms"]) for e in result["events"] if e["event"] in
            {"first_token", "first_step", "input", "response", "end"}
        ], result=result.get("error_code", "passed"))))

    async def test_real_clicks_and_stop_at_every_boundary(self):
        from playwright.async_api import async_playwright

        self.addCleanup(win_ui.stopped.clear)
        async with async_playwright() as pw:
            for n in (None, 1, 2, 3, 4):
                with self.subTest(stop_after=n):
                    await self.exercise(pw.chromium, n)
