import argparse
import asyncio
import secrets
from contextlib import asynccontextmanager
from contextvars import copy_context
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, perf_counter, time

from fastapi import HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field

import app as tabrin
from .feed import CaptureReplies, FeedQuery, LatestReply, browser_reply
from .quick import Plan, run_browser
from . import skydrive, sky_provider, sky_progress
from .sky_agent import Answer, Approval, pending, take
from .sky_speech import LocalSpeech


app = tabrin.app
original_lifespan = app.router.lifespan_context
speech = LocalSpeech()


@asynccontextmanager
async def desktop_lifespan(application):
    async with original_lifespan(application) as state:
        await sky_provider.startup()
        try:
            await speech.start()
            yield state
        finally:
            speech.engine = None
            await sky_provider.shutdown()


app.router.lifespan_context = desktop_lifespan
app.state.desktop_enabled = True
app.add_middleware(CaptureReplies)
pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tabrin-window")
history = deque(maxlen=50)
locks = set()
grant = None


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hwnd: int = Field(gt=0, le=0xFFFFFFFF)
    mask_screenshots: bool = Field(default=False, strict=True)
    mask_vision: bool = Field(default=False, strict=True)
    allow_password: bool = Field(default=False, strict=True)


class DisplayChoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    monitor: str = Field(pattern=r"^[a-f0-9]{20}$")


async def monitor(connection):
    global grant
    from .win_ui import user

    while grant is connection and active() is connection:
        if user.GetAsyncKeyState(0x1B) & 0x8000:
            break
        await asyncio.sleep(0.04)
    if grant is connection:
        connection["stop"].set()
        grant = None
    await worker(connection["vision"].close)


async def worker(func, *args):
    return await asyncio.get_running_loop().run_in_executor(pool, copy_context().run, func, *args)


def protect(request):
    if (
        request.headers.get("origin") != tabrin.BASE_URL
        or request.headers.get("sec-fetch-site") != "same-origin"
        or request.headers.get("x-tabrin-panel") != "desktop"
    ):
        raise HTTPException(403, "Нужна панель Tabrin")


def active():
    if grant and monotonic() < grant["until"] and not grant["stop"].is_set():
        return grant
    return None


def authorize(request):
    current = active()
    if not current or not secrets.compare_digest(
        request.headers.get("authorization", ""), "Bearer " + current["token"]
    ):
        raise HTTPException(403, "Нет доступа к Windows")
    return current


def record(scope, result):
    history.appendleft(
        {
            "at": round(time() * 1000),
            "scope": scope,
            "ok": result["ok"],
            "ms": result["elapsed_ms"],
            "actions": [s["action"] for s in result["steps"]] + ([result["failed_action"]] if result.get("failed_action") else []),
            "error": result.get("error"),
        }
    )


def win_backend():
    from . import window

    return window


def monitor_backend():
    from . import monitor

    return monitor


@app.get("/desktop")
async def panel():
    return FileResponse(
        Path(__file__).with_name("panel.html"),
        headers={
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'self' 'unsafe-inline'; img-src blob:; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'",
        },
    )


@app.get("/skydrive")
@app.get("/skydrive.js")
async def sky_panel(request: Request):
    script = request.url.path.endswith(".js")
    return FileResponse(
        Path(__file__).with_name("skydrive.js" if script else "skydrive.html"),
        media_type="text/javascript" if script else "text/html",
        headers={
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; img-src data:; frame-ancestors 'none'",
        },
    )


@app.get("/sky_voice_local.js")
@app.get("/sky_audio_worklet.js")
async def speech_script(request: Request):
    name = "sky_voice_local.js" if request.url.path == "/sky_voice_local.js" else "sky_audio_worklet.js"
    return FileResponse(Path(__file__).with_name(name), media_type="text/javascript")


@app.get("/api/skydrive/speech")
async def speech_status():
    return {"available": speech.engine is not None}


@app.websocket("/api/skydrive/speech")
async def speech_session(socket: WebSocket):
    await speech.listen(socket, tabrin.BASE_URL)


@app.post("/api/skydrive/models")
async def sky_models(request: Request, provider: str = "dream"):
    protect(request)
    if provider not in ("dream", "ollama"):
        raise HTTPException(400, "Неизвестный провайдер")
    try:
        return {"models": await skydrive.models(provider)}
    except RuntimeError as error:
        raise HTTPException(503, str(error)) from None


@app.post("/api/skydrive/progress")
async def sky_status(request: Request, cursor: sky_progress.Cursor, response: Response):
    protect(request)
    response.headers["Cache-Control"] = "no-store"
    session = sky_progress.sessions.get(sky_progress.run_key(request))
    if not session:
        raise HTTPException(404, "Запуск не найден")
    return await session.read(cursor.after)


class FileTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hwnd: int = Field(gt=0, le=0xFFFFFFFF, strict=True)
    label: str = Field(min_length=1, max_length=220)


@app.post("/api/skydrive/file-target")
async def file_target(request: Request, target: FileTarget):
    protect(request)
    from .sky_attachment import bind_target

    try:
        return {"key": await worker(bind_target, target.hwnd, target.label)}
    except Exception:
        raise HTTPException(409, "Выберите заново окно с одной открытой формой") from None


@app.post("/api/skydrive/run")
async def sky_run(request: Request, task: skydrive.Task | Approval | Answer):
    protect(request)
    if grant is not None or "desktop" in locks:
        raise HTTPException(409, "Управление Windows уже занято")
    resume = None
    continuation = isinstance(task, (Approval, Answer))
    entry = pending.get(task.token) if continuation else None
    if continuation and not entry:
        raise HTTPException(409, "Ответ уже использован или истёк")
    progress = sky_progress.begin(request, entry)
    if continuation:
        try:
            resume = take(task.token, task.answer if isinstance(task, Answer) else None)
        except RuntimeError as error:
            if progress:
                progress.finish("cancelled")
            raise HTTPException(409, str(error)) from None
        if isinstance(task, Approval) and not task.approve:
            if progress:
                progress.finish("cancelled")
            return sky_progress.cancellation(resume)
        task = resume.task
    if not continuation:
        for older in pending.values():
            previous = getattr(older.timeline, "progress", None)
            if previous:
                previous.finish("cancelled")
        pending.clear()
    progress_token = sky_progress.active.set(progress)
    state = "cancelled"
    locks.update(("desktop", "skydrive"))
    try:
        from . import sky_confirm
        from .win_ui import stopped, user

        if not continuation and task.file_id:
            task._uploads = app.state.browser.files_root / "uploads"
        while True:
            result = await skydrive.run(task, worker, app.state.chromium, tabrin.BASE_URL, request.is_disconnected, resume)
            if task.confirmation != "ask" or not result.get("review"):
                if result.get("review") or result.get("reply_to"):
                    state = "waiting"
                elif result.get("error_code") != "stopped":
                    state = "finished"
                return result
            review = result["review"]
            token = review["token"]
            entry = pending.get(token)

            def active_review():
                return (pending.get(token) is entry and not stopped.is_set()
                        and not user.GetAsyncKeyState(0x1B) & 0x8000)

            if entry is None:
                return {"cancelled": True}
            try:
                if progress:
                    progress.finish("waiting")
                accepted = await sky_confirm.ask(review, entry.expires, active_review, request.is_disconnected)
                if accepted is None and active_review():
                    state = "waiting"
                    return result
                if not accepted or not active_review() or perf_counter() >= entry.expires:
                    pending.pop(token, None)
                    return sky_progress.cancellation(entry)
                resume = take(token)
                if progress:
                    progress.start(request.headers.get("x-tabrin-preview") == "1")
            except BaseException:
                pending.pop(token, None)
                raise
    finally:
        try:
            await worker(lambda: None)
        finally:
            if progress:
                progress.finish(state)
            sky_progress.active.reset(progress_token)
            locks.difference_update(("desktop", "skydrive"))


class Discard(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(pattern=r"^[a-zA-Z0-9_-]{43}$")


@app.post("/api/skydrive/discard")
async def sky_discard(request: Request, task: Discard):
    protect(request)
    entry = pending.pop(task.token, None)
    progress = getattr(getattr(entry, "timeline", None), "progress", None)
    if progress:
        progress.finish("cancelled")
    if getattr(getattr(entry, "timeline", None), "end", None) is not None:
        return {"ok": True, **sky_progress.cancellation(entry)}
    return {"ok": True}


@app.post("/api/skydrive/stop")
async def sky_stop(request: Request):
    protect(request)
    pending.clear()
    for progress in sky_progress.sessions.values():
        if progress.state in ("running", "waiting"):
            progress.finish("cancelled")
    if "skydrive" in locks:
        from .win_ui import stopped

        stopped.set()
    return {"ok": True}


@app.get("/desktop/journey")
@app.get("/desktop/bench")
async def bench(request: Request):
    return FileResponse(
        Path(__file__).with_name("journey.html" if request.url.path.endswith("/journey") else "bench.html"),
        headers={
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'none'",
        },
    )


@app.get("/desktop/journey.js")
async def journey_script():
    return FileResponse(Path(__file__).with_name("journey.js"), media_type="text/javascript")


@app.get("/desktop/bench.js")
async def bench_script():
    return FileResponse(Path(__file__).with_name("bench.js"), media_type="text/javascript")


@app.get("/desktop/agent-view.js")
async def agent_view():
    return FileResponse(Path(__file__).with_name("agent_view.js"), media_type="text/javascript")


@app.post("/api/desktop/feed")
async def feed(request: Request, query: FeedQuery):
    protect(request)
    if query.scope == "dexter":
        return authorize(request)["vision"].preview.read(query.after)
    if query.scope == "desktop":
        return authorize(request)["reply"].read(query.after)
    browser, _ = tabrin.browser_scope(request)
    if browser.control_owner != "agent":
        raise HTTPException(409, "Ручное управление")
    return browser_reply(browser).read(query.after)


@app.post("/api/desktop/windows")
async def list_windows(request: Request):
    protect(request)
    return await worker(lambda: win_backend().windows())


@app.post("/api/desktop/monitors")
async def list_monitors(request: Request):
    protect(request)
    return await worker(lambda: monitor_backend().displays())


@app.post("/api/desktop/monitor-preview")
async def preview_monitor(request: Request, choice: DisplayChoice):
    protect(request)
    if "preview" in locks:
        raise HTTPException(409, "Снимок уже запрошен")
    locks.add("preview")
    try:
        image = await worker(lambda: monitor_backend().Monitor(choice.monitor).screenshot())
    except Exception as error:
        raise HTTPException(409, "Монитор недоступен. Обновите список") from error
    finally:
        locks.discard("preview")
    return Response(image, media_type="image/png")


@app.post("/api/desktop/connect")
async def connect(request: Request, choice: Choice | DisplayChoice):
    global grant
    protect(request)
    if active() or "desktop" in locks:
        raise HTTPException(409, "Сначала остановите текущее подключение")
    try:
        if isinstance(choice, DisplayChoice):
            target = await worker(lambda: monitor_backend().Monitor(choice.monitor))
        else:
            target = await worker(lambda: win_backend().Window(**choice.model_dump()))
    except Exception as error:
        if isinstance(choice, Choice) and choice.allow_password:
            raise HTTPException(409, "Выберите окно с одним видимым доступным полем пароля") from error
        raise HTTPException(409, "Выбранное окно или монитор недоступны") from error
    if active() or "desktop" in locks:
        raise HTTPException(409, "Подключение уже занято")
    from .vision import Vision
    from .win_ui import stopped

    stopped.clear()
    grant = {
        "target": target,
        "until": monotonic() + 600,
        "stop": stopped,
        "token": secrets.token_urlsafe(32),
        "reply": LatestReply(),
        "vision": Vision(),
    }
    grant["monitor"] = asyncio.create_task(monitor(grant))
    return {"token": grant["token"], "window": target.info}


@app.post("/api/desktop/stop")
async def stop(request: Request):
    global grant
    protect(request)
    if grant:
        grant["stop"].set()
    grant = None
    return {"ok": True}


@app.post("/api/desktop/status")
async def status(request: Request):
    protect(request)
    current = active()
    return {
        "window": current["target"].info if current else None,
        "seconds": max(0, int(current["until"] - monotonic())) if current else 0,
        "running": "desktop" in locks,
        "window_privacy": True,
        "history": list(history),
    }


@app.post("/api/desktop/password")
async def fill_password(request: Request):
    current = authorize(request)
    target = current["target"]
    if "monitor" in target.info or not target.info.get("allow_password"):
        raise HTTPException(403, "Требуется разовое разрешение для выбранного окна")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "text/plain":
        raise HTTPException(415, "Нужен текст в UTF-8")
    if "desktop" in locks:
        raise HTTPException(409, "Идёт другое действие")
    locks.add("desktop")
    try:
        body = bytearray()
        async for part in request.stream():
            if len(body) + len(part) > 4096:
                raise HTTPException(413, "Слишком длинное значение")
            body.extend(part)
        try:
            value = body.decode("utf-8")
        except UnicodeError:
            raise HTTPException(400, "Неверная кодировка") from None
        if not value or any(char in value for char in "\x00\r\n"):
            raise HTTPException(400, "Нужно одно непустое значение")
        if active() is not current:
            raise HTTPException(403, "Доступ отозван")
        try:
            await worker(target.fill_password, value, lambda: active() is current)
        except Exception:
            raise HTTPException(409, "Проверьте фокус и поле пароля. Не повторяйте ввод автоматически") from None
        return {"ok": True, "input_sent": True}
    finally:
        locks.discard("desktop")


def capture_reply(current):
    from .sky_frame_access import FrameAccess, WindowAccess

    target = current["target"]
    if "monitor" in target.info:
        access = FrameAccess(None, lambda: active() is current and bool(target.lookup()))
    else:
        access = WindowAccess(target.hwnd, target.pid, target.client_box(), lambda: active() is current)
    image = target.screenshot()
    return image, access.available


@app.get("/api/desktop/screenshot")
async def screenshot(request: Request):
    current = authorize(request)
    if "desktop" in locks:
        raise HTTPException(409, "Идёт другое действие")
    request.state.reply = current["reply"]
    locks.add("desktop")
    try:
        image, available = await worker(capture_reply, current)
    except Exception as e:
        message = (
            "Монитор недоступен. Подключите его заново"
            if "monitor" in current["target"].info
            else "Проверьте фокус и видимость окна"
        )
        raise HTTPException(409, message) from e
    finally:
        locks.discard("desktop")
    if active() is not current:
        raise HTTPException(403, "Доступ отозван")
    if not available():
        raise HTTPException(409, "Изменились условия захвата")
    request.state.frame_available = available
    return Response(image, media_type="image/png")


@app.post("/api/quick")
async def quick(request: Request, plan: Plan):
    desktop = plan.scope == "desktop"
    if desktop:
        current = authorize(request)
        request.state.reply = current["reply"]
        key = "desktop"
    else:
        browser, _ = tabrin.browser_scope(request)
        if browser.control_owner == "agent":
            request.state.reply = browser_reply(browser)
        key = "browser:" + browser.session_id
    if key in locks:
        raise HTTPException(409, "Идёт другое действие")
    locks.add(key)
    try:
        if desktop:
            result = await worker(
                current["target"].execute, plan.steps, lambda: active() is current, current["vision"]
            )
            if active() is not current:
                raise HTTPException(403, "Доступ остановлен. Сверьте результат в окне")
        else:
            result = await run_browser(request, plan.steps)
        record(plan.scope, result)
        return result
    finally:
        locks.discard(key)


if __name__ == "__main__":
    import uvicorn

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8091)
    args = parser.parse_args()
    if args.port != tabrin.PORT:
        raise SystemExit("AGENT_BROWSER_PORT не совпадает с портом сервера")
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
