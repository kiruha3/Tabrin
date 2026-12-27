import json
import re
from time import perf_counter

import httpx

from . import sky_pointer, skydrive
from .quick import elapsed
from .sky_pointer import InputStep, PointerPlan


def _prompt():
    instructions = [line for line in sky_pointer.PROMPT.splitlines()
                    if not line.startswith(("Верни только JSON ", "Составь сразу весь план targets."))]
    instructions.extend([
        'Верни только JSON Lines версии 1, по одному объекту на строку, без Markdown.',
        'Для point сразу начни с первого действия, без focus. От 1 до 12 строк действий.',
        'В каждой строке повторяй одно приложение, указывай ровно одну цель и номер n подряд с 1.',
        'Для клика укажи строку с визуальным описанием цели на английском. Пример двух действий:',
        '{"v":1,"n":1,"action":"point","app":"имя.exe","targets":["the green button labeled \'Run\'"]}',
        '{"v":1,"n":2,"action":"point","app":"имя.exe","targets":[{"action":"fill","target":"the title field","text":"Заголовок"}]}',
        '{"end":2}',
        'Для focus, browser или unknown верни одну строку действия с v=1 и n=1, app только для focus.',
        'Всегда закончи отдельной строкой {"end":N}, где N — номер последнего действия.',
    ])
    return "\n".join(instructions)


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError()
    return obj


def _object(text):
    obj = json.loads(text, object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError()
    return obj


def _validated(record, apps):
    plan = PointerPlan.model_validate(record, strict=True)
    if plan.action in ("point", "focus"):
        if not plan.app or plan.app.casefold() not in apps:
            raise ValueError()
    elif "app" in record:
        raise ValueError()
    if plan.action != "point" and "targets" in record:
        raise ValueError()
    return plan


class _JsonLines:
    def __init__(self, apps):
        self.apps = {app.casefold() for app in apps}
        self.app = None
        self.count = 0
        self.pending = None
        self.ended = False
        self.buffer = ""

    def feed(self, text):
        *lines, self.buffer = (self.buffer + text).split("\n")
        if len(self.buffer) > 32768:
            raise ValueError()
        for line in lines:
            if len(line) > 32768:
                raise ValueError()
            if line.strip():
                step = self.add(line)
                if step is not None:
                    yield step

    def finish(self):
        if self.buffer.strip():
            self.add(self.buffer)
        if not self.ended:
            raise ValueError()
        return [self.pending] if self.pending is not None else []

    def add(self, line):
        record = _object(line)
        if self.ended:
            raise ValueError()
        if "end" in record:
            if len(record) != 1 or type(record["end"]) is not int or not self.count or record["end"] != self.count:
                raise ValueError()
            self.ended = True
            return
        version, number = record.pop("v", None), record.pop("n", None)
        if type(version) is not int or version != 1 or self.pending is not None:
            raise ValueError()
        if type(number) is not int or number != self.count + 1 or number > 12:
            raise ValueError()
        plan = _validated(record, self.apps)
        if self.app not in (None, plan.app):
            raise ValueError()
        self.app = plan.app
        if plan.action != "point":
            if self.count:
                raise ValueError()
            self.pending = plan
        else:
            if len(plan.targets) != 1:
                raise ValueError()
            target = plan.targets[0]
            if isinstance(target, InputStep) and target.action == "submit":
                self.pending = plan
        self.count = number
        if self.pending is None:
            return plan


class _DreamPlan:
    decoder = json.JSONDecoder(object_pairs_hook=_unique)

    def __init__(self, apps):
        self.apps = {app.casefold() for app in apps}
        self.document = ""
        self.prefix = []
        self.position = 0
        self.app = None

    def feed(self, text):
        self.document += text
        if len(self.document) > 32768:
            raise ValueError()
        if "}" in self.document:
            try:
                self.decoder.raw_decode(self.document.lstrip(" \r\n\t"))
            except json.JSONDecodeError:
                pass
            else:
                return
        if not self.position:
            start = self.document.find("[")
            if start < 0:
                return
            try:
                header = _object(self.document[:start] + "[]}")
            except json.JSONDecodeError:
                return
            if list(header) != ["action", "app", "targets"] or header["action"] != "point":
                return
            self.app = header["app"]
            self.position = start + 1
        while True:
            tail = self.document[self.position:].lstrip(" \r\n\t")
            if not tail.startswith('"'):
                return
            try:
                target, end = self.decoder.raw_decode(tail)
            except json.JSONDecodeError:
                return
            rest = tail[end:].lstrip(" \r\n\t")
            if not rest.startswith(","):
                return
            if len(self.prefix) >= 11:
                raise ValueError()
            step = _validated(dict(action="point", app=self.app, targets=[target]), self.apps)
            self.app = step.app
            self.prefix.append(step.targets[0])
            self.position = len(self.document) - len(rest) + 1
            yield step

    def finish(self):
        plan = _validated(_object(self.document), self.apps)
        count = len(self.prefix)
        if count and (plan.app != self.app or plan.targets[:count] != self.prefix):
            raise ValueError()
        if plan.action != "point":
            return [plan]
        return [PointerPlan(action="point", app=plan.app, targets=[target]) for target in plan.targets[count:]]


async def _lines(response):
    newline = re.compile(rb"\r\n?|\n")
    buffer = bytearray()
    size = 0
    after_cr = False
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > 1_048_576:
            raise ValueError()
        start = 1 if after_cr and chunk.startswith(b"\n") else 0
        after_cr = chunk.endswith(b"\r")
        for match in newline.finditer(chunk, start):
            buffer.extend(chunk[start:match.start()])
            if len(buffer) > 65536:
                raise ValueError()
            yield buffer.decode("utf-8")
            buffer.clear()
            start = match.end()
        buffer.extend(chunk[start:])
        if len(buffer) > 65536:
            raise ValueError()
    if buffer:
        raise ValueError()


async def _events(response):
    data = []
    async for line in _lines(response):
        if not line:
            if data:
                yield "\n".join(data)
                data.clear()
            continue
        field, _, value = line.partition(":")
        if field == "event" and value.strip() == "error":
            raise ValueError()
        if field == "data":
            data.append(value.removeprefix(" "))
    if data:
        raise ValueError()


async def _content(response, metrics):
    stopped = done = False
    async for event in _events(response):
        if done:
            raise ValueError()
        if event == "[DONE]":
            if not stopped:
                raise ValueError()
            done = True
            continue
        chunk = _object(event)
        if chunk.get("error") is not None:
            raise ValueError()
        usage = chunk.get("usage")
        if usage is not None:
            details = usage.get("prompt_tokens_details")
            for key, value in (("tokens", usage.get("total_tokens")), ("input_tokens", usage.get("prompt_tokens")),
                               ("output_tokens", usage.get("completion_tokens")),
                               ("cached_tokens", details.get("cached_tokens") if isinstance(details, dict) else None)):
                if type(value) is int and value >= 0:
                    metrics[key] = value
        choices = chunk["choices"]
        if choices == [] and usage is not None:
            continue
        if stopped or not isinstance(choices, list) or len(choices) != 1:
            raise ValueError()
        choice = choices[0]
        delta = choice["delta"]
        index = choice.get("index", 0)
        if type(index) is not int or index != 0 or choice.get("finish_reason") not in (None, "stop"):
            raise ValueError()
        if delta.get("refusal") or delta.get("tool_calls") or delta.get("function_call"):
            raise ValueError()
        stopped = choice.get("finish_reason") == "stop"
        text = delta.get("content")
        if text is not None:
            if not isinstance(text, str):
                raise ValueError()
            yield text
    if not done:
        raise ValueError()


async def stream_plan(client, task, context, calls, mark):
    base, headers = skydrive.connection(task.provider)
    prompt = sky_pointer.PROMPT if task.provider == "dream" else _prompt()
    messages = [dict(role="system", content=prompt), dict(role="user", content=json.dumps(context, ensure_ascii=False))]
    body = dict(model=task.model, messages=messages, stream=True, stream_options={"include_usage": True})
    if task.provider == "dream":
        body.update(max_completion_tokens=320, reasoning_effort="low", response_format={"type": "json_object"})
        plan = _DreamPlan(context["apps"])
    else:
        body.update(max_tokens=1024, temperature=0)
        plan = _JsonLines(context["apps"])
    metrics = dict(ms=0, tokens=None, content_chunks=0, last_content_ms=None)
    calls.append(metrics)
    started = perf_counter()
    first = True
    try:
        async with client.stream("POST", base + "/chat/completions", headers=headers, json=body,
                                 follow_redirects=False) as response:
            if response.status_code != 200:
                metrics["stream_error"] = f"http_{response.status_code}"
                raise RuntimeError(f"Провайдер вернул HTTP {response.status_code}")
            if response.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/event-stream":
                metrics["stream_error"] = "not_sse"
                raise RuntimeError("Провайдер не вернул поток SSE")
            async for text in _content(response, metrics):
                if not text:
                    continue
                metrics["content_chunks"] += 1
                metrics["last_content_ms"] = elapsed(started)
                if first and text.strip():
                    mark("first_token")
                    first = False
                for step in plan.feed(text):
                    yield step
            remaining = plan.finish()
    except httpx.TimeoutException:
        metrics["stream_error"] = "timeout"
        raise RuntimeError("Превышено время ожидания потока модели") from None
    except httpx.HTTPError:
        metrics["stream_error"] = "transport"
        raise RuntimeError("Прервано соединение с провайдером") from None
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        metrics["stream_error"] = "invalid_stream"
        raise RuntimeError("Неполный или некорректный поток плана") from None
    finally:
        metrics["ms"] = elapsed(started)
    for step in remaining:
        yield step
