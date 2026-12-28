import asyncio
import json
import ssl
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

    async def test_batch_without_pool_or_model_warmup(self):
        requests = []

        async def send(transport, request):
            requests.append(request)
            choice = dict(message=dict(content='{"buttons":["A"]}'), finish_reason="stop")
            return httpx.Response(200, json=dict(choices=[choice], usage=dict(total_tokens=7)))

        with patch.dict("os.environ", {"DREAM_API_KEY": "synthetic"}), patch.object(
            httpx.AsyncHTTPTransport, "handle_async_request", send
        ):
            for name in ("dream", "ollama"):
                task = skydrive.Task(goal="Нажми A", provider=name)
                calls = []
                async with provider.client_for(name) as client:
                    result = await skydrive.decide(client, task, ["A", "B"], [], calls)
                self.assertTrue(client.is_closed)
                self.assertEqual(result, ["A"])
                self.assertEqual([c["tokens"] for c in calls], [7])
        self.assertEqual([str(r.url) for r in requests],
                         [base + "/chat/completions" for base in (skydrive.DREAM, skydrive.LOCAL)])
        for request in requests:
            body = json.loads(request.content)
            self.assertEqual(request.method, "POST")
            self.assertFalse(body["stream"])
            self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertNotIn("Authorization", requests[1].headers)

    async def test_switch_provider_during_cancelled_dream_request(self):
        started = asyncio.Event()
        requests = []

        async def send(request):
            requests.append(request)
            if len(requests) == 1:
                started.set()
                await asyncio.Event().wait()
            return httpx.Response(200, json={"data": [{"id": "gpt-test"}]})

        await provider.startup()
        with patch.dict("os.environ", {"DREAM_API_KEY": "synthetic"}), patch.object(
            httpx, "AsyncHTTPTransport", side_effect=lambda **kwargs: httpx.MockTransport(send)
        ) as create:
            pending = asyncio.create_task(skydrive.models("dream"))
            try:
                await asyncio.wait_for(started.wait(), 1)
                self.assertEqual(await asyncio.wait_for(skydrive.models("ollama"), 1), ["gpt-test"])
                self.assertFalse(pending.done())
            finally:
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(pending, 1)
            self.assertEqual(await asyncio.wait_for(skydrive.models("dream"), 1), ["gpt-test"])
            self.assertEqual(create.call_count, 2)
        self.assertEqual([str(r.url) for r in requests],
                         [base + "/models" for base in (skydrive.DREAM, skydrive.LOCAL, skydrive.DREAM)])
        first, local, last = requests
        for request in (first, last):
            self.assertEqual(request.headers["Authorization"], "Bearer synthetic")
        self.assertNotEqual(first.headers["X-Conversation-Id"], last.headers["X-Conversation-Id"])
        self.assertNotIn("Authorization", local.headers)
        self.assertNotIn("X-Conversation-Id", local.headers)

    async def test_codex_is_rejected_before_provider_selection(self):
        with patch.dict("os.environ", {"DREAM_API_KEY": "synthetic"}), patch.object(skydrive, "connection") as select:
            with self.assertRaises(ValueError):
                skydrive.Task(goal="test", provider="codex")
            with self.assertRaises(ValueError):
                await skydrive.models("codex")
            select.assert_not_called()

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

    async def test_shutdown_closes_active_retired_and_current_transports(self):
        await provider.startup()
        with patch.dict("os.environ", {"DREAM_API_KEY": "original"}):
            async with provider.client_for("dream", 8) as models, provider.client_for("dream") as old:
                with patch.dict("os.environ", {"DREAM_API_KEY": "replacement"}):
                    async with provider.client_for("dream") as fresh:
                        self.assertFalse(old.is_closed or models.is_closed)
                        await provider.shutdown()
                        self.assertTrue(old.is_closed and models.is_closed and fresh.is_closed)

    async def test_tls_disconnect_and_recovery_keep_requests_isolated(self):
        requests = []
        tls = httpx.ConnectError("private")
        tls.__cause__ = ssl.SSLCertVerificationError("private")

        def send(request):
            requests.append(request)
            if len(requests) == 1:
                raise tls
            if len(requests) == 2:
                raise httpx.RemoteProtocolError("private")
            data = dict(choices=[dict(message=dict(content='{"buttons":[]}'), finish_reason="stop")])
            return httpx.Response(200, json=data, headers={"set-cookie": "prior=private; Path=/"})

        await provider.startup()
        with patch.dict("os.environ", {"DREAM_API_KEY": "synthetic"}), patch.object(
            httpx, "AsyncHTTPTransport", return_value=httpx.MockTransport(send)
        ):
            for number in range(4):
                task = skydrive.Task(goal=f"task {number}")
                async with provider.client_for("dream") as client:
                    if number < 2:
                        with self.assertRaises(RuntimeError) as caught:
                            await skydrive.decide(client, task, ["A"], [], [])
                        self.assertNotIn("private", str(caught.exception))
                    else:
                        self.assertEqual(await skydrive.decide(client, task, ["A"], [], []), [])
            await provider.shutdown()
        self.assertTrue(client.is_closed)
        self.assertEqual(len(requests), 4)
        self.assertEqual(len({r.headers["X-Conversation-Id"] for r in requests}), 4)
        for number, request in enumerate(requests):
            self.assertNotIn("Cookie", request.headers)
            body = json.loads(request.content)
            self.assertEqual(len(body["messages"]), 2)
            self.assertEqual(json.loads(body["messages"][1]["content"]),
                             dict(goal=f"task {number}", visible=["A"], pressed=[]))
            self.assertFalse(body["stream"])

    async def test_cancellation_during_io_releases_connection_without_retry(self):
        started = asyncio.Event()
        stopped = asyncio.Event()
        attempts = []

        async def send(request):
            attempts.append(request.url.path)
            if len(attempts) == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            return httpx.Response(200, json={"data": [{"id": "test"}]})

        await provider.startup()
        with patch.object(httpx, "AsyncHTTPTransport", return_value=httpx.MockTransport(send)):
            task = asyncio.create_task(skydrive.models("ollama"))
            await asyncio.wait_for(started.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            self.assertTrue(stopped.is_set())
            self.assertEqual(len(attempts), 1)
            self.assertEqual(await asyncio.wait_for(skydrive.models("ollama"), 1), ["test"])
            self.assertEqual(len(attempts), 2)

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
