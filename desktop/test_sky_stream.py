import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from . import sky_pointer, sky_provider, sky_queue, skydrive
from .sky_pointer import InputStep, PointerPlan
from .sky_stream import stream_plan


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def point(n, target="the blue button", app="test.exe"):
    return encode(dict(v=1, n=n, action="point", app=app, targets=[target])) + "\n"


def document(*targets):
    return encode(dict(action="point", app="test.exe", targets=targets))


def event(delta, finish=None):
    choice = dict(index=0, delta=delta, finish_reason=finish)
    return ("data: " + encode(dict(choices=[choice])) + "\r\n\r\n").encode()


def content(text):
    return event(dict(content=text))


STOP = event({}, "stop")
DONE = b"data: [DONE]\n\n"
USAGE = (b'data: {"choices":[],\ndata: "usage":{"total_tokens":47,"prompt_tokens":35,'
         b'"completion_tokens":12,"prompt_tokens_details":{"cached_tokens":30}}}\n\n')
SUBMIT = dict(action="submit", target="the send button")


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, tuple):
                reached, release = chunk
                reached.set()
                await release.wait()
            elif isinstance(chunk, asyncio.Event):
                await chunk.wait()
            elif isinstance(chunk, Exception):
                raise chunk
            else:
                yield chunk

    async def aclose(self):
        self.closed = True


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict("os.environ", {"DREAM_API_KEY": "synthetic"}))
        self.context = dict(goal="Задача", apps=["test.exe", "other.exe"], previous_app="test.exe")
        self.calls = []
        self.marks = []
        self.requests = []
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.send), follow_redirects=True)
        self.addAsyncCleanup(self.client.aclose)

    def send(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, stream=self.stream, headers={
            "Content-Type": self.mime, "Location": "https://example.invalid"
        })

    def generate(self, chunks, provider="ollama", status=200, mime="text/event-stream; charset=utf-8"):
        self.status = status
        self.mime = mime
        self.stream = Chunks(chunks)
        task = skydrive.Task(goal=self.context["goal"], provider=provider)
        return stream_plan(self.client, task, self.context, self.calls, self.marks.append)

    async def test_byte_splitting_and_whole_response_match(self):
        targets = [
            "the blue button", dict(action="select", target="search", text="Документ", variants=["Файл"]),
            dict(action="fill", target="title", text='Текст "🎯"'), SUBMIT
        ]
        lines = "".join(point(i, t) for i, t in enumerate(targets, 1)) + '{"end":4}'
        wire = b": ping\r\n\r\n" + event({"role": "assistant", "content": None}) + content("  \n")
        wire += b"".join(content(lines[i:i+7]) for i in range(0, len(lines), 7)) + STOP + USAGE + DONE
        for chunks in ([wire], (wire[i:i+1] for i in range(len(wire))), [wire.replace(b"\r\n", b"\r")]):
            self.marks.clear()
            plans = [plan async for plan in self.generate(chunks)]
            expected = [PointerPlan(action="point", app="test.exe", targets=[target]) for target in targets]
            self.assertEqual(plans, expected)
            self.assertIsInstance(plans[2].targets[0], InputStep)
            self.assertEqual(self.marks, ["first_token"])
            self.assertEqual(self.calls[-1]["tokens"], 47)
            self.assertEqual(self.calls[-1]["input_tokens"], 35)
            self.assertEqual(self.calls[-1]["output_tokens"], 12)
            self.assertEqual(self.calls[-1]["cached_tokens"], 30)
            self.assertGreaterEqual(self.calls[-1]["ms"], 0)
            self.assertTrue(self.stream.closed)
        self.assertEqual(len(self.calls), 3)

    async def test_dream_session_header_changes_without_reopening_pool(self):
        await sky_provider.startup()
        self.addAsyncCleanup(sky_provider.shutdown)
        transport = httpx.MockTransport(self.send)
        with patch.object(httpx, "AsyncHTTPTransport", return_value=transport) as create, patch.dict(
            "os.environ", {"DREAM_API_KEY": "synthetic"}
        ):
            for _ in range(2):
                async with sky_provider.client_for("dream") as self.client:
                    wire = content(document("button")) + STOP + DONE
                    plans = [plan async for plan in self.generate([wire], "dream")]
                    self.assertEqual(len(plans), 1)
        create.assert_called_once()
        sessions = [request.headers["X-Conversation-Id"] for request in self.requests]
        self.assertEqual(len(set(sessions)), 2)

    async def test_request_and_terminal_routes(self):
        for action in ("focus", "browser", "unknown"):
            record = dict(action=action)
            if action == "focus":
                record["app"] = "test.exe"
            provider = "dream" if action == "focus" else "ollama"
            text = encode(record) if provider == "dream" else encode(dict(v=1, n=1, **record)) + '\n{"end":1}\n'
            wire = content(text) + STOP + DONE
            plans = [plan async for plan in self.generate([wire], provider)]
            base, headers = skydrive.connection(provider)
            self.assertEqual(plans, [PointerPlan(action=action, app=record.get("app", ""))])
            request = self.requests[-1]
            self.assertEqual(request.method, "POST")
            self.assertEqual(str(request.url), base + "/chat/completions")
            self.assertEqual(request.headers.get("Authorization"), headers.get("Authorization"))
            body = json.loads(request.content)
            self.assertTrue(body["stream"])
            if provider == "dream":
                self.assertEqual(body["response_format"], {"type": "json_object"})
                self.assertEqual(body["messages"][0]["content"], sky_pointer.PROMPT)
                self.assertEqual(body["max_completion_tokens"], 320)
            else:
                self.assertNotIn("response_format", body)
                self.assertIn("JSON Lines", body["messages"][0]["content"])
            self.assertIn("variants", body["messages"][0]["content"])
            self.assertEqual(json.loads(body["messages"][1]["content"]), self.context)
            self.assertEqual("max_completion_tokens" in body, provider == "dream")
            self.assertIsNone(self.calls[-1]["tokens"])

    async def test_dream_first_delta_releases_click_before_reading_second(self):
        gen = self.generate([
            content('{"action":"point","app":"test.exe","targets":["A",'),
            content('"B"]}'), STOP, DONE
        ], "dream")
        first = await anext(gen)
        self.assertEqual(first, PointerPlan(action="point", app="test.exe", targets=["A"]))
        self.assertEqual(self.calls[0]["content_chunks"], 1)
        self.assertFalse(self.stream.closed)
        self.assertEqual([step.targets async for step in gen], [["B"]])
        self.assertTrue(self.stream.closed)
        self.assertEqual(self.calls[0]["content_chunks"], 2)

    async def test_dream_one_delta_waits_for_complete_stream_and_reports_content_time(self):
        waiting, release = asyncio.Event(), asyncio.Event()
        wire = event({"role": "assistant", "content": None}) + content("") + content(document("A", "B"))
        gen = self.generate([wire, (waiting, release), STOP, USAGE, DONE], "dream")
        task = asyncio.create_task(anext(gen))
        await asyncio.wait_for(waiting.wait(), 1)
        self.assertFalse(task.done())
        self.assertEqual(self.marks, ["first_token"])
        self.assertEqual(self.calls[0]["content_chunks"], 1)
        last = self.calls[0]["last_content_ms"]
        self.assertGreaterEqual(last, 0)
        release.set()
        first = await asyncio.wait_for(task, 1)
        self.assertTrue(self.stream.closed)
        self.assertEqual(first.targets, ["A"])
        self.assertEqual([p.targets async for p in gen], [["B"]])
        self.assertEqual(self.calls[0]["last_content_ms"], last)
        self.assertGreaterEqual(self.calls[0]["ms"], last)
        self.assertEqual(self.calls[0]["tokens"], 47)

    async def test_dream_early_click_needs_comma_and_input_blocks_later_clicks(self):
        first = 'Кнопка ", 🎯" ]}'
        field = dict(action="fill", target="title", text="Тест")
        before_comma, comma = asyncio.Event(), asyncio.Event()
        before_end, end = asyncio.Event(), asyncio.Event()
        gen = self.generate([
            content('{"action":"point","app":"test.exe","targets":['),
            content(encode(first)), (before_comma, comma), content(' , "B",'),
            content(encode(field) + ',"C",'), content(encode(SUBMIT) + ']}'),
            STOP, (before_end, end), DONE
        ], "dream")
        pending = asyncio.create_task(anext(gen))
        await asyncio.wait_for(before_comma.wait(), 1)
        self.assertFalse(pending.done())
        comma.set()
        self.assertEqual((await asyncio.wait_for(pending, 1)).targets, [first])
        self.assertEqual((await anext(gen)).targets, ["B"])
        self.assertEqual(self.calls[0]["content_chunks"], 3)
        pending = asyncio.create_task(anext(gen))
        await asyncio.wait_for(before_end.wait(), 1)
        self.assertFalse(pending.done())
        end.set()
        self.assertEqual((await asyncio.wait_for(pending, 1)).targets, [InputStep(**field)])
        self.assertEqual([p.targets async for p in gen], [["C"], [InputStep(**SUBMIT)]])
        self.assertEqual(self.calls[0]["content_chunks"], 5)
        self.assertEqual(self.marks, ["first_token"])

    async def test_dream_reordered_keys_wait_for_validation(self):
        for start, tail in [
            ('{"app":"test.exe","action":"point","targets":[', '"B"]}'),
            ('{"targets":[', '"B"],"app":"test.exe","action":"point"}'),
        ]:
            reached, release = asyncio.Event(), asyncio.Event()
            gen = self.generate([content(start), content('"A",'), (reached, release), content(tail), STOP, DONE], "dream")
            pending = asyncio.create_task(anext(gen))
            await asyncio.wait_for(reached.wait(), 1)
            self.assertFalse(pending.done())
            release.set()
            self.assertEqual((await asyncio.wait_for(pending, 1)).targets, ["A"])
            self.assertTrue(self.stream.closed)
            self.assertEqual([p.targets async for p in gen], [["B"]])

    async def test_dream_bad_document_or_sse_cannot_release_unverified_steps(self):
        whole = document("A", "B")
        head = '{"action":"point","app":"test.exe","targets":['
        for parts, ending, count in [
            ([whole + whole], STOP + DONE, 0), ([whole, "junk" + whole], STOP + DONE, 0),
            ([whole, whole], STOP + DONE, 0), ([head + '"A",'], STOP + DONE, 1),
            ([head + '"A"'], STOP + DONE, 0), ([head + '"A,'], STOP + DONE, 0),
            ([head + '"A",', '"B"]}'], STOP, 1),
            ([head + '"A",', '"B"],"app":"other.exe"}'], STOP + DONE, 1),
            ([head + encode(SUBMIT) + ','], STOP + DONE, 0),
            ([whole], STOP, 0), ([whole], event({}, "length") + DONE, 0),
            ([whole[:-1] + ',"app":"test.exe"}'], STOP + DONE, 0),
            ([head + '{"action":"fill","target":"field","text":"a","text":"b"}]}'], STOP + DONE, 0),
            ([document(SUBMIT, "B")], STOP + DONE, 0), ([document(*(["A"] * 13))], STOP + DONE, 0),
            ([head.replace("test.exe", "unknown.exe"), '"A",', '"B"]}'], STOP + DONE, 0),
            ([head, '"A",', '"B"],"app":"other.exe"}'], STOP + DONE, 1),
            ([head, '"A",', '"B"]}'], STOP, 1), ([head, '"A",', '"B"'], STOP + DONE, 1),
            ([head, '"A",', encode(SUBMIT) + ']}'], event({}, "length") + DONE, 1),
        ]:
            with self.subTest(parts=parts, ending=ending):
                seen = []
                wire = b"".join(content(part) for part in parts) + ending
                with self.assertRaises(RuntimeError):
                    async for step in self.generate([wire], "dream"):
                        seen.append(step.targets)
                self.assertEqual(seen, [["A"]] * count)
                self.assertTrue(self.stream.closed)

    async def test_dream_every_character_is_a_delta_without_duplicate_clicks(self):
        targets = ['Текст, "😀"', "B", "C", "D"]
        text = document(*targets)
        wire = b"".join(content(char) for char in text) + STOP + DONE
        for chunks in ([wire], (wire[i:i+1] for i in range(len(wire)))):
            self.marks.clear()
            plans = [plan async for plan in self.generate(chunks, "dream")]
            self.assertEqual([plan.targets for plan in plans], [[value] for value in targets])
            self.assertEqual(self.calls[-1]["content_chunks"], len(text))
            self.assertEqual(self.marks, ["first_token"])

    async def test_no_partial_action_and_no_submit_before_success(self):
        finish_line, finish_stream = asyncio.Event(), asyncio.Event()
        waiting_line, waiting_stream = asyncio.Event(), asyncio.Event()
        first = point(1)
        gen = self.generate([
            event({"role": "assistant"}), content(first[:-1]), (waiting_line, finish_line),
            content("\n" + point(2, SUBMIT) + '{"end":2}\n'), STOP, (waiting_stream, finish_stream), DONE
        ])
        first_step = asyncio.create_task(anext(gen))
        await asyncio.wait_for(waiting_line.wait(), 1)
        self.assertEqual(self.marks, ["first_token"])
        self.assertFalse(first_step.done())
        finish_line.set()
        self.assertEqual((await asyncio.wait_for(first_step, 1)).targets, ["the blue button"])
        last_step = asyncio.create_task(anext(gen))
        await asyncio.wait_for(waiting_stream.wait(), 1)
        self.assertFalse(last_step.done())
        finish_stream.set()
        self.assertEqual((await asyncio.wait_for(last_step, 1)).targets[0].action, "submit")
        self.assertTrue(self.stream.closed)
        with self.assertRaises(StopAsyncIteration):
            await anext(gen)

    async def test_invalid_records_never_emit_offending_action(self):
        first = point(1)
        for text, count in [
            ("", 0), ('{"end":0}', 0), ("plain text", 0), (first, 1), (first[:-2], 0),
            (first + point(1), 1), (first + point(3), 1), (point(True), 0), (point(1.0), 0),
            (first.replace('"v":1', '"v":2'), 0), (first.replace('"n":1', '"n":2,"n":1'), 0),
            (first.replace('"v":1', '"v":true'), 0), (first.replace('"point"', '"execute"'), 0),
            (first.replace('"point"', '"point","extra":42'), 0), (first + '{"end":true}', 1),
            (first + point(2, app="other.exe"), 1), (point(1, app="unknown.exe"), 0),
            (first + '{"end":2}', 1), (first + '{"end":1}\n' + point(2), 1),
            (first.replace('["the blue button"]', '["A","B"]'), 0), (point(1, "x" * 201), 0),
            (point(1, dict(action="fill", target="field")), 0), (point(1, {"action": "press"}), 0),
            (point(1, SUBMIT) + point(2), 0), (point(1, SUBMIT) + '{"end":1}\n{"end":1}', 0),
            ('{"v":1,"n":1,"action":"focus","app":"test.exe"}\n' + point(2), 0),
            ("".join(point(i) for i in range(1, 14)), 12)
        ]:
            with self.subTest(text=text):
                seen = []
                with self.assertRaises(RuntimeError):
                    async for step in self.generate([content(text) + STOP + DONE]):
                        seen.append(step)
                self.assertEqual(len(seen), count)
                self.assertTrue(self.stream.closed)

    async def test_failure_after_submit_never_releases_it(self):
        plan = content(point(1, SUBMIT) + '{"end":1}\n')
        for tail in [
            b"", DONE, STOP, STOP + DONE[:-1], STOP + DONE + DONE, event({}, "length") + DONE,
            b"data: \xff\n\n", b'data: {"error":"private"}\n\n', b"event: error\ndata: private\n\n",
            content("junk") + STOP + DONE, event({"refusal": "private"}) + STOP + DONE,
            httpx.ReadTimeout("private"), httpx.RemoteProtocolError("private")
        ]:
            with self.subTest(tail=tail), self.assertRaises(RuntimeError) as caught:
                await anext(self.generate([plan, tail]))
            self.assertNotIn("private", str(caught.exception))
            reason = "invalid_stream"
            if isinstance(tail, httpx.HTTPError):
                reason = "timeout" if isinstance(tail, httpx.TimeoutException) else "transport"
            self.assertEqual(self.calls[-1]["stream_error"], reason)
            self.assertTrue(self.stream.closed)

    async def test_non_stream_provider_and_redirect(self):
        for status in (200, 307, 401):
            with self.assertRaises(RuntimeError) as caught:
                await anext(self.generate([b'{"private":true}'], status=status, mime="application/json"))
            self.assertNotIn("private", str(caught.exception))
            self.assertEqual(self.calls[-1]["stream_error"], "not_sse" if status == 200 else f"http_{status}")
            self.assertTrue(self.stream.closed)
        self.assertEqual(len(self.requests), 3)
        self.assertEqual(self.marks, [])

    async def test_queue_fallback_keeps_original_batch_format_and_reason(self):
        requests = []

        def send(request):
            body = json.loads(request.content)
            requests.append(body)
            choice = dict(finish_reason="stop", message=dict(content=document("Пуск 🚀", "Готово")))
            return httpx.Response(200, json=dict(choices=[choice]))

        def client_for(provider):
            return httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False)

        for provider in ("dream", "ollama"):
            report = dict(calls=[])
            task = skydrive.Task(goal="Нажми кнопки", scene="auto", engine="direct", provider=provider, planning="stream")
            with patch.object(sky_provider, "client_for", side_effect=client_for):
                async with sky_queue.planning(task, ["test.exe"], report, lambda: True, skydrive.plan_pointer) as result:
                    plan, stream, _ = result
                    self.assertIsNone(stream)
                    self.assertEqual(plan.targets, ["Пуск 🚀", "Готово"])
            self.assertTrue(report["stream_fallback"])
            self.assertEqual(report["calls"][0]["stream_error"], "not_sse")
            self.assertNotIn("stream_error", report["calls"][1])
            self.assertEqual([body["stream"] for body in requests], [True, False])
            self.assertEqual(requests[1]["messages"][0]["content"], sky_pointer.PROMPT)
            self.assertEqual(requests[1]["response_format"], {"type": "json_object"})
            requests.clear()

    async def test_queue_does_not_repeat_a_delivered_step_on_timeout(self):
        resume = asyncio.Event()
        self.status, self.mime = 200, "text/event-stream"
        self.stream = Chunks([content(point(1, "Пуск 🚀")), resume, httpx.ReadTimeout("private")])
        task = skydrive.Task(goal="Нажми кнопки", scene="auto", engine="direct", provider="ollama", planning="stream")
        report = dict(calls=[])
        batch = AsyncMock()
        seen = []
        with patch.object(sky_provider, "client_for", return_value=self.client), self.assertRaises(RuntimeError):
            async with sky_queue.planning(task, ["test.exe"], report, lambda: True, batch) as (_, stream, active):
                seen.append(await anext(stream))
                resume.set()
                await asyncio.wait_for(anext(stream), 1)
        self.assertEqual(seen, ["Пуск 🚀"])
        self.assertFalse(active())
        self.assertFalse(report["stream_fallback"])
        self.assertEqual(report["calls"][0]["stream_error"], "timeout")
        self.assertTrue(self.stream.closed)
        batch.assert_not_awaited()

    async def test_size_limits_apply_to_whole_and_split_events(self):
        for wire in (b":" + b"x" * 65536 + b"\n\n", content(" " * 32769 + "\n"),
                     b": ping\n\n" * 131073):
            for chunks in ([wire], [wire[:12000], wire[12000:]]):
                with self.assertRaises(RuntimeError):
                    await anext(self.generate([*chunks, content(point(1)), STOP, DONE]))
                self.assertTrue(self.stream.closed)

    async def test_cancel_and_early_close(self):
        for cancel in (True, False):
            gen = self.generate([content(point(1)), asyncio.Event()])
            await anext(gen)
            if cancel:
                pending = asyncio.create_task(anext(gen))
                await asyncio.sleep(0)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
            else:
                await gen.aclose()
            self.assertTrue(self.stream.closed)
        self.assertEqual(len(self.calls), 2)
