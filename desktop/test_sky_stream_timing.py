import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from . import sky_metrics, sky_provider, sky_queue, skydrive
from .test_sky_stream import DONE, STOP, content, document, encode, event, point


TARGETS = [f"the button labeled '{name}'" for name in ("Пуск 🚀", "Поиск", "Список", "Готово ✅")]
CASES = [(mode, count) for mode in ("ollama", "dream", "dream-single") for count in (1, 4)]
CASES.append(("dream-split", 2))


def fragments(mode, targets):
    if mode == "dream-single":
        return [document(*targets)]
    if mode == "dream-split":
        first, second = targets
        return ['{"action":"point","app":"test.exe","targets":[' + encode(first) + ",", encode(second) + "]}"]
    if mode == "dream":
        return ['{"action":"point","app":"test.exe","targets":[',
                *(encode(target) + "," for target in targets[:-1]), encode(targets[-1]), "]}"]
    lines = [point(i, target) for i, target in enumerate(targets, 1)]
    split = lines[0].index("Пуск") + 2
    return [lines[0][:split], lines[0][split:], *lines[1:], encode({"end": len(targets)})]


class DelayedResponse(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts

    async def __aiter__(self):
        yield event({"role": "assistant", "content": None})
        for part in self.parts[:-1]:
            await asyncio.sleep(.025)
            yield content(part)
        await asyncio.sleep(.150)
        sky_metrics.mark("last_delta")
        yield content(self.parts[-1])
        await asyncio.sleep(.025)
        yield STOP + DONE


async def measure(mode, count):
    targets = TARGETS[:count]
    parts = fragments(mode, targets)
    provider = "ollama" if mode == "ollama" else "dream"
    task = skydrive.Task(goal="Нажми кнопки по порядку", scene="auto", engine="direct",
                         provider=provider, planning="stream")
    report = dict(calls=[])
    batch = AsyncMock(side_effect=AssertionError("unexpected batch fallback"))

    def send(request):
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=DelayedResponse(parts))

    client = httpx.AsyncClient(transport=httpx.MockTransport(send), trust_env=False)
    timeline = sky_metrics.Timeline()
    token = sky_metrics.current.set(timeline)
    received = []
    try:
        with patch.dict("os.environ", {"DREAM_API_KEY": "synthetic"}), patch.object(
            sky_provider, "client_for", return_value=client
        ):
            async with sky_queue.planning(task, ["test.exe"], report, lambda: True, batch) as (_, stream, _):
                async for target in stream:
                    sky_metrics.mark("received")
                    received.append(target)
    finally:
        sky_metrics.current.reset(token)
        await client.aclose()
    if received != targets or report["stream_fallback"]:
        raise AssertionError(received)
    start = timeline.first["request"]
    return [(e["event"], round(e["ms"] - start, 1)) for e in timeline.events if e["event"] != "start"]


class TimingTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_queue_with_delayed_last_delta(self):
        for mode, count in CASES:
            with self.subTest(mode=mode, count=count):
                events = await asyncio.wait_for(measure(mode, count), 5)
                names = [name for name, _ in events]
                self.assertEqual(names.count("first_token"), 1)
                self.assertEqual(names.count("first_step"), count)
                self.assertEqual(names.count("received"), count)
                self.assertLess(names.index("first_token"), names.index("first_step"))
                expected = {"ollama": count, "dream-single": 0}.get(mode, count - 1)
                before_tail = names[:names.index("last_delta")]
                self.assertEqual(before_tail.count("received"), expected)
                self.assertEqual(before_tail.count("first_step"), expected)
                self.assertLess(names.index("last_delta"), names.index("response"))


async def main():
    for mode, count in CASES:
        events = await measure(mode, count)
        times = " → ".join(f"{name} {ms:.1f}" for name, ms in events)
        print(f"{mode} / {count} / ms    {times}")


if __name__ == "__main__":
    asyncio.run(main())
