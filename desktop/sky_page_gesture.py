import asyncio
from io import BytesIO
from os import environ
import re
from time import perf_counter

from PIL import Image

from .quick import elapsed
from .sky_frame_access import page_frames
from .sky_gesture import input_guard
from .sky_metrics import mark, mark_press_frame
from .win_ui import require, stopped


class BenchSurface:
    def __init__(self, page, canvas, scene, run_id):
        self.page = page
        self.canvas = canvas
        self.scene = scene
        self.run_id = run_id
        self.url = page.url

    @classmethod
    async def pin(cls, page, scene, url):
        canvas = await page.locator("#field canvas").element_handle()
        run_id = await canvas.evaluate("c => JSON.parse(c.parentElement.dataset.result).run_id || null")
        require(page.url == url and (scene == "canvas" or run_id), "Не удалось закрепить поле стенда")
        return cls(page, canvas, scene, run_id)

    async def check(self, count, point=None):
        allowed = await self.canvas.evaluate("""(canvas, {scene, id, count, point}) => {
            const field = document.getElementById('field');
            if (!canvas.isConnected || canvas.parentElement !== field || field.dataset.mode !== scene) return false;
            const state = JSON.parse(field.dataset.result);
            return (state.run_id || null) === id && state.attempts.length === count
                && (!point || (state.ok === null && document.elementFromPoint(...point) === canvas));
        }""", dict(scene=self.scene, id=self.run_id, count=count, point=point))
        require(allowed and self.url == self.page.url, "Поле стенда изменилось или точка вне области ввода")


class PageClick:
    def __init__(self, page, valid, surface, count):
        self.page = page
        self.valid = valid
        self.surface = surface
        self.count = count
        box = page.viewport_size
        self.size = box["width"], box["height"]
        self.pressed_at = None
        self.held = False
        self.moves = 0
        self.capture_ms = 0
        self.started = perf_counter()

    def check(self):
        require(self.valid() and not stopped.is_set() and not self.page.is_closed()
                and self.surface.url == self.page.url, "Вкладка стенда изменилась или задача остановлена")
        box = self.page.viewport_size
        require(box and self.size == (box["width"], box["height"]), "Изменились размеры вкладки")

    async def capture(self):
        self.check()
        start = perf_counter()
        image = Image.open(BytesIO(await self.page.screenshot(timeout=2200))).convert("RGB")
        self.check()
        require(image.size == self.size, "Размер кадра отличается от размера вкладки")
        self.capture_ms += elapsed(start)
        mark("capture")
        return image

    async def emit(self, x, y, left, right, ticks):
        self.check()
        require(not right and not ticks and 0 <= x < self.size[0] and 0 <= y < self.size[1],
                "Ожидается одиночный левый клик в пределах вкладки")
        guard = input_guard.get()
        if self.pressed_at is not None:
            require(self.held and not left and (x, y) == self.pressed_at, "Повтор или перетаскивание вместо клика")
            if guard:
                guard(quick=True)
            mark("input_started")
            await self.page.mouse.up()
            self.held = False
            mark("input")
            return
        if guard:
            guard(quick=False)
        await self.page.mouse.move(x, y)
        self.moves += 1
        if left:
            await self.surface.check(self.count, [x, y])
            self.check()
            if guard:
                guard(quick=False)
            self.pressed_at = x, y
            self.held = True
            mark("input_started")
            self.first_press_ms = elapsed(self.started)
            sent_at = perf_counter()
            await self.page.mouse.down()
            mark("input")
            return sent_at

    async def release(self):
        if self.held and not self.page.is_closed():
            async with asyncio.timeout(2):
                await self.page.mouse.up()
            self.held = False


async def finish(task):
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    if interrupted:
        raise asyncio.CancelledError
    return task.result()


async def click(surface, count, worker, vision, target, valid):
    require(environ.get("TABRIN_DEXTER") == "1", "Dexter отключён")
    require(not re.match(r"^(?:(?:double|right)[ -]?click|drag|scroll|press|hold|move)\b", target, re.I),
            "Стенд принимает только одиночные клики")
    instruction = target if re.match(r"^(?:left[ -]?)?click\b", target, re.I) else "Click " + target
    loop = asyncio.get_running_loop()
    page = surface.page
    output = PageClick(page, valid, surface, count)
    if vision.gestures is None:
        from .dexter import GestureDexter

        vision.gestures = GestureDexter()
    image = await output.capture()
    with page_frames(page, image.size, valid, output.started) as access:
        async def dispatch(method, args):
            async with asyncio.timeout(3):
                require(access.available(), "Задача остановлена")
                return await method(*args)

        def invoke(method, *args):
            return asyncio.run_coroutine_threadsafe(dispatch(method, args), loop).result()

        def gesture():
            return vision.gestures.gesture(
                image, instruction, stopped, 12, None, capture=lambda: invoke(output.capture),
                fps=vision.stream_fps or 10, valid=access.available, single_click="left",
                initial_captured_at=output.started, emit=lambda *args: invoke(output.emit, *args))

        mark("prediction")
        pending = asyncio.create_task(worker(gesture))
        try:
            timing = await asyncio.shield(pending)
            output.check()
            require(output.pressed_at is not None and not output.held, "Нет завершённого клика во вкладке")
            if access.revoked.is_set():
                from .dexter_stream import GestureInvalidated

                raise GestureInvalidated()
            mark_press_frame(timing)
        except asyncio.CancelledError:
            access.revoked.set()
            await finish(asyncio.gather(pending, return_exceptions=True))
            raise
        finally:
            mark("prediction_end")
            if output.held:
                await finish(asyncio.create_task(output.release()))
    return dict(action="gesture", source="dexter_gesture", label=instruction, verified=False,
                ms=elapsed(output.started), first_press_ms=output.first_press_ms, presses=1,
                moves=output.moves, held_moves=0, right_presses=0, scroll_ticks=0,
                capture_ms=round(output.capture_ms, 2), **timing)
