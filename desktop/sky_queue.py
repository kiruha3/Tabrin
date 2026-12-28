import asyncio
from contextlib import aclosing, asynccontextmanager

from . import sky_provider, sky_stream
from .sky_metrics import mark


def pointer_context(task, apps):
    context = dict(goal=task.goal, apps=apps)
    if task.scene == "window":
        if len(apps) != 1:
            raise RuntimeError("Выбранное окно больше недоступно")
        context["selected_app"] = apps[0]
        context["selection"] = "Пользователь уже выбрал окно для этой команды."
    elif task.scene in ("buttons", "canvas", "moving") and len(apps) == 1:
        context["selected_app"] = apps[0]
        context["selection"] = "Окно для этой команды уже открыто и выбрано."
    elif task.previous_app in apps:
        context["previous_app"] = task.previous_app
    if task.pointer == "gesture" and task.scene in ("auto", "window"):
        context["mouse"] = ("Для действий мыши в targets напиши короткие команды Dexter на английском с глаголом "
                            "Click, Double-click, Right-click, Drag или Scroll. Один жест в строке. "
                            "Для поиска, ввода и отправки сохрани структурированные select, fill, submit.")
    if "mspaint.exe" in apps:
        from .sky_drawing import drawing_context

        drawing_context(task.goal, context)
    return context


class PlanQueue:
    def __init__(self, valid):
        self.queue = asyncio.Queue(maxsize=12)
        self.valid = valid
        self.error = None
        self.closed = False

    def active(self):
        return not self.closed and self.error is None and self.valid()

    async def receive(self):
        if self.error:
            raise self.error
        plan = await self.queue.get()
        if self.error:
            raise self.error
        if not self.active():
            raise RuntimeError("Задача остановлена")
        return plan

    async def targets(self, first):
        plan = first
        while plan is not None:
            if plan.action != "point" or plan.app != first.app:
                raise RuntimeError("Приложение или вид действия изменились")
            for target in plan.targets:
                if not self.active():
                    raise self.error or RuntimeError("Задача остановлена")
                yield target
            plan = await self.receive()

    async def produce(self, task, context, report):
        try:
            async with sky_provider.client_for(task.provider) as client:
                mark("request")
                stream = sky_stream.stream_plan(client, task, context, report["calls"], mark)
                async with aclosing(stream):
                    async for plan in stream:
                        if not self.active():
                            return
                        mark("first_step")
                        await self.queue.put(plan)
        except Exception as error:
            self.error = error if isinstance(error, RuntimeError) else RuntimeError("Ошибка чтения потока")
        finally:
            mark("response")
            if not self.closed:
                await self.queue.put(None)


@asynccontextmanager
async def planning(task, apps, report, valid, batch):
    if task.planning == "batch":
        yield await batch(task, apps, report), None, valid
        return
    context = pointer_context(task, apps)
    report["stream_fallback"] = False
    queue = PlanQueue(valid)
    producer = asyncio.create_task(queue.produce(task, context, report))
    try:
        try:
            first = await queue.receive()
            if first is None:
                raise RuntimeError("Пустой поток")
        except RuntimeError:
            if not valid() or queue.error is None:
                raise
            calls = report["calls"]
            if calls and calls[-1].get("stream_error") in ("timeout", "http_401", "http_403", "http_429"):
                raise
            report["stream_fallback"] = True
            mark("fallback")
            yield await batch(task, apps, report), None, valid
            return
        try:
            yield first, queue.targets(first), queue.active
        except RuntimeError:
            if queue.error is not None:
                raise queue.error from None
            raise
    finally:
        queue.closed = True
        producer.cancel()
        await asyncio.gather(producer, return_exceptions=True)
