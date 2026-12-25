import asyncio
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

import app as tabrin


class ExpectedElement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=256)
    role: str | None = Field(default=None, min_length=1, max_length=40)
    test_id: str | None = Field(default=None, min_length=1, max_length=256)


VISUAL = {"locate", "visual_click", "remember"}


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal[
        "observe",
        "wait",
        "navigate",
        "click",
        "fill",
        "select",
        "press",
        "scroll",
        "back",
        "reveal",
        "draw_path",
        "focus",
        "windows",
        "read",
        "locate",
        "visual_click",
        "remember",
    ]
    name: str | None = Field(default=None, min_length=1, max_length=256)
    role: str | None = Field(default=None, min_length=1, max_length=40)
    test_id: str | None = Field(default=None, min_length=1, max_length=256)
    region: str | None = Field(default=None, min_length=1, max_length=160)
    value: str | None = Field(default=None, max_length=8000)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    key: (
        Literal["Enter", "Escape", "Tab", "ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Space"] | None
    ) = None
    pixels: int = Field(default=500, ge=-1200, le=1200)
    timeout_ms: int = Field(default=1200, ge=0, le=8000)
    path: list[tuple[int, int]] | None = Field(default=None, min_length=2, max_length=512)
    point: tuple[int, int] | None = None
    hwnd: int | None = Field(default=None, gt=0, le=0xFFFFFFFF)

    target: str | None = Field(default=None, min_length=1, max_length=200)
    sample: str | None = Field(default=None, min_length=1, max_length=60)
    stream: bool = Field(default=False, strict=True)
    fps: int = Field(default=10, ge=1, le=60, strict=True)
    max_frames: int = Field(default=1, ge=1, le=120, strict=True)
    area: tuple[int, int, int, int] | None = None
    expect: ExpectedElement | None = None

    def selector(self):
        return {k: getattr(self, k) for k in ("name", "role", "test_id", "region") if getattr(self, k)}


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["browser", "desktop"] = "browser"
    steps: list[Step] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def validate_steps(self):
        for s in self.steps:
            a = s.action
            if "stream" in s.model_fields_set and not (
                a in {"locate", "visual_click"} and s.target and not s.sample and not s.selector()
            ):
                raise ValueError("Для потока Dexter укажите только текстовую цель без образца и селектора")
            if s.stream and ("max_frames" in s.model_fields_set or s.fps > 30):
                raise ValueError("Для потока Dexter задайте до 30 кадр/с и timeout_ms вместо max_frames")
            if not s.stream and {"fps", "max_frames"} & s.model_fields_set and not (
                a in {"locate", "visual_click"} and s.sample
            ):
                raise ValueError("Частоту и лимит кадров можно задать только для поиска по образцу")
            if a in VISUAL:
                allowed = {
                    "action", "name", "role", "test_id", "area", "target", "sample",
                    "timeout_ms", "expect", "fps", "max_frames", "stream",
                }
                if self.scope != "desktop" or s.model_fields_set - allowed:
                    raise ValueError("Визуальная команда требует окно Windows")
                if s.area and (min(s.area[:2]) < 0 or min(s.area[2:]) < 8):
                    raise ValueError("Укажите область [x, y, ширина, высота] внутри окна")
                if (a == "visual_click") != bool(s.expect):
                    raise ValueError("Для visual_click укажите новый элемент expect")
                if a == "remember":
                    if not s.sample or not s.area or s.target or s.selector():
                        raise ValueError("Для remember укажите sample и area")
                elif not (s.target or s.sample or s.selector()):
                    raise ValueError("Задайте селектор, образец или описание цели")
                if s.target and not s.target.strip():
                    raise ValueError("Пустое описание цели")
                if s.selector() and not (s.name or s.test_id):
                    raise ValueError("Одной роли недостаточно для выбора цели")
                continue
            if any(field is not None for field in (s.target, s.sample, s.area, s.expect)):
                raise ValueError("Параметры визуального поиска неприменимы к этому действию")
            if self.scope == "browser" and (
                a in {"draw_path", "focus", "read", "windows"} or s.point is not None or s.hwnd
            ):
                raise ValueError("Координаты рабочего стола нельзя применять на сайте")
            if s.hwnd and a != "focus":
                raise ValueError("Окно можно указать только для focus")
            if self.scope == "desktop" and s.key == "Escape":
                raise ValueError("Для остановки используйте Esc на компьютере")
            if self.scope == "desktop" and (a in {"navigate", "back", "select", "reveal"} or s.region):
                raise ValueError("Недоступная команда для окна Windows")
            if (
                a in {"click", "wait", "fill", "select", "reveal", "draw_path", "read"}
                and not s.selector()
                and s.point is None
            ):
                raise ValueError("Укажите имя, роль или test_id")
            if a == "navigate" and not s.url or a == "press" and not s.key:
                raise ValueError("Пропущен URL или клавиша")
            if a in {"fill", "select"} and s.value is None or a == "draw_path" and not s.path:
                raise ValueError("Пропущено значение или траектория")
            if s.point is not None and a != "click" or s.path is not None and a != "draw_path":
                raise ValueError("Неверный тип координат")
            if a in {"scroll", "navigate", "back", "press", "focus", "windows"} and s.selector():
                raise ValueError("Действие применяется ко всему окну")
        return self


def elapsed(started):
    return round((perf_counter() - started) * 1000, 1)


def outcome(results, started, reason=None, **extra):
    result = {
        "ok": reason is None,
        "completed": len(results),
        "elapsed_ms": elapsed(started),
        "steps": results,
        **extra,
    }
    if reason:
        result.update(failed_step=len(results) + 1, error=reason)
    return result


async def run_browser(request, steps):
    browser, activity = tabrin.browser_scope(request)
    started = perf_counter()
    results = []
    snapshot = None
    filtered = None
    for step in steps:
        begin = perf_counter()
        selector = step.selector()
        target = None
        if step.action == "observe" or filtered and filtered != selector:
            snapshot = None
        while True:
            if browser.running_case or browser.running_set or browser.control_owner != "agent":
                return outcome(results, started, "Сессия занята или управление у человека")
            if step.action == "navigate":
                break
            if snapshot is None or selector and snapshot.get("next_offset") is not None:
                async with browser.lock:
                    if browser.control_owner != "agent" or browser.page.is_closed():
                        return outcome(results, started, "Управление недоступно")
                    await browser.sync_tabs()
                    try:
                        async with activity.record("observe") as event:
                            filtered = selector or None
                            snapshot = await browser.observe(target=filtered, limit=100)
                            tabrin.trace_result(event, {"ok": True})
                    except tabrin.ActionError as error:
                        return outcome(results, started, error.code)
                    except tabrin.BrowserError:
                        return outcome(results, started, "Страница недоступна")
            if not selector:
                break
            matches = [e for e in snapshot["elements"] if all(e.get(k) == v for k, v in selector.items())]
            if step.action == "observe":
                break
            if len(matches) > 1:
                return outcome(results, started, "Неоднозначная цель")
            if matches and (matches[0]["actionable"] or step.action in {"wait", "reveal"}):
                target = matches[0]["id"]
                break
            if elapsed(begin) >= step.timeout_ms:
                return outcome(results, started, "Цель не найдена или недоступна")
            await asyncio.sleep(0.06)
            snapshot = None
        if step.action not in {"wait", "observe"}:
            action = tabrin.Action(
                action=step.action,
                element=target,
                snapshot_id=snapshot["snapshot_id"] if snapshot else None,
                url=step.url,
                key=step.key,
                value=step.value,
                pixels=step.pixels,
            )
            result = await tabrin.act(request, action)
            if not isinstance(result, dict) or not result.get("ok"):
                reason = result.get("error", {}).get("code") if isinstance(result, dict) else None
                return outcome(results, started, reason or "Действие отклонено")
            snapshot = result.get("snapshot")
            filtered = None
        row = {"action": step.action, "ms": elapsed(begin)}
        if step.action == "observe":
            row["elements"] = matches if selector else snapshot["elements"]
        results.append(row)
        if not snapshot:
            return outcome(results, started, "Действие выполнено, новый снимок недоступен")
    return outcome(
        results,
        started,
        url=snapshot["url"],
        dialog=snapshot["dialog"],
        messages=snapshot.get("messages", []),
        snapshot_id=snapshot["snapshot_id"],
    )
