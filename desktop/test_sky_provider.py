import asyncio
import unittest
from unittest.mock import patch

import httpx

from . import sky_provider as provider, skydrive


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addAsyncCleanup(provider.shutdown)

    async def test_unpooled_and_shutdown(self):
        async with provider.client_for("ollama") as single:
            self.assertFalse(single.is_closed)
        self.assertTrue(single.is_closed)
        await provider.startup()
        async with provider.client_for("ollama") as pooled:
            self.assertFalse(pooled.trust_env)
        self.assertFalse(pooled.is_closed)
        await provider.startup()
        async with provider.client_for("ollama") as same:
            self.assertIs(same, pooled)
        await provider.shutdown()
        self.assertTrue(pooled.is_closed)
        async with provider.client_for("ollama") as single:
            self.assertIsNot(single, pooled)
        self.assertTrue(single.is_closed)
        with self.assertRaises(ValueError):
            async with provider.client_for("other"):
                self.fail()

    async def test_rotation_waits_for_last_user_and_separates_credentials(self):
        await provider.startup()
        with patch.dict("os.environ", {"DREAM_API_KEY": "original"}), patch.object(
            httpx.AsyncHTTPTransport, "handle_async_request", side_effect=AssertionError("unexpected network")
        ):
            async with provider.client_for("ollama") as local, provider.client_for("dream") as old:
                self.assertIsNot(local, old)
                for client in (local, old):
                    self.assertNotIn("Authorization", client.headers)
                with patch.dict("os.environ", {"DREAM_API_KEY": "replacement"}):
                    async with provider.client_for("dream") as fresh:
                        self.assertIsNot(fresh, old)
                        self.assertFalse(old.is_closed)
                        with self.assertRaisesRegex(RuntimeError, "Настройки"):
                            await skydrive.request(old, "dream", "/models")
                        with self.assertRaisesRegex(RuntimeError, "Настройки"):
                            await skydrive.request(local, "dream", "/models")
            self.assertTrue(old.is_closed)
            self.assertFalse(fresh.is_closed)
            async with provider.client_for("dream") as restored:
                self.assertTrue(fresh.is_closed)
                self.assertIsNot(old, restored)
        await provider.shutdown()
        self.assertTrue(local.is_closed)
        self.assertTrue(restored.is_closed)

    async def test_models_and_generation_reuse_tcp_without_sharing_cookies_or_prompts(self):
        requests = []
        closed = asyncio.Event()

        async def serve(reader, writer):
            try:
                while True:
                    headers = await reader.readuntil(b"\r\n\r\n")
                    length = next((int(line.split(b":")[1]) for line in headers.lower().splitlines()
                                   if line.startswith(b"content-length:")), 0)
                    requests.append((writer, headers, await reader.readexactly(length)))
                    writer.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: chat=old; Path=/\r\nContent-Length: 2\r\n\r\n{}")
                    await writer.drain()
            except asyncio.IncompleteReadError:
                pass
            finally:
                writer.close()
                await writer.wait_closed()
                closed.set()

        await provider.startup()
        async with await asyncio.start_server(serve, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with patch.object(skydrive, "LOCAL", f"http://127.0.0.1:{port}/v1"):
                async with provider.client_for("ollama", timeout=8) as models:
                    self.assertEqual(models.timeout.read, 8)
                    await skydrive.request(models, "ollama", "/models")
                for goal in ("previous", "current"):
                    async with provider.client_for("ollama") as client:
                        self.assertEqual(client.timeout.read, 22)
                        await skydrive.request(client, "ollama", "/chat/completions", {"goal": goal})
                await provider.shutdown()
                await asyncio.wait_for(closed.wait(), 2)
        self.assertEqual(len(requests), 3)
        self.assertEqual(len({writer for writer, _, _ in requests}), 1)
        self.assertIn(b"previous", requests[1][2])
        self.assertNotIn(b"previous", requests[2][2])
        for _, headers, _ in requests:
            self.assertNotIn(b"cookie:", headers.lower())
            self.assertNotIn(b"authorization:", headers.lower())

    async def test_cancelled_lease_is_released(self):
        await provider.startup()
        started = asyncio.Event()

        async def borrow():
            async with provider.client_for("ollama") as client:
                self.borrowed = client
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(borrow())
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        with patch.object(skydrive, "LOCAL", "http://127.0.0.1:1/v1"):
            async with provider.client_for("ollama"):
                self.assertTrue(self.borrowed.is_closed)
