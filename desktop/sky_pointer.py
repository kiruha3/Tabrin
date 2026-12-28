from ctypes import wintypes as w
from dataclasses import dataclass
from io import BytesIO
from time import perf_counter
from typing import Literal
from weakref import ref

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .quick import Step, elapsed
from .sky_frame_access import page_frames, window_frames
from .sky_metrics import check_cursor, mark
from .vision import verify_scene
from .win_ui import (
    NativeInput, InputSent, automation, bounds, cursor, foreground, guard, require, resolve_overlay, title, uia, user, wait_for,
)


PROMPT = """Управляй одним окном. Выбери app из apps, учитывая previous_app и опечатки.
Верни только JSON {"action":"point","app":"имя.exe","targets":["the green button labeled 'Run'"]}.
Составь сразу весь план targets. Для клика укажи строку с визуальным описанием цели на английском.
Различай номер на самом элементе и позицию на экране. Если названы номера целей, в том числе словами при диктовке, передай их как цифровые подписи (labeled '7'). Порядковые слова о расположении сохраняй как позиции. Текст для ввода не преобразуй.
Если пользователь явно назвал, что должно появиться после клика, вместо строки используй {"action":"click","target":"Click the button labeled 'Run'","appears":"точная ожидаемая надпись"}. Так можно дождаться следующей кнопки перед следующим кликом. Не выдумывай надпись. Для отправки и поиска используй только submit и select.
Для ввода в поле укажи объект {"action":"fill","target":"описание поля на английском","text":"точный текст"}.
Для поиска и выбора человека или объекта используй один объект {"action":"select","target":"the search field","text":"поисковый запрос","variants":["вариант имени"]}. Не добавляй отдельный клик по результату.
Запрос — имя в именительном падеже, при наличии фамилии используй фамилию. Для уменьшительного имени включи полную форму в variants. Не выдумывай фамилии. Ссылку на уже открытый чат обозначь select с text="@current".
Для отправки последним шагом укажи {"action":"submit","target":"the send button"}. Для сообщения нужны select, fill и submit, для черновика только select и fill. Текст сообщения не включает имя получателя или команду.
«Спроси перед отправкой» — настройка подтверждения пользователя, её выполняет Tabrin. Включай submit для запрошенной отправки. Для «не отправляй» и «только черновик» исключи submit.
Для остальных полей достаточно fill. Соблюдай указанный порядок. Пропускай запрещённые пользователем действия. Надписи сохраняй дословно. Не передавай координаты, id или команды.
Если нужно только показать приложение, action=focus. Для запуска нового браузера action=browser без app.
Если нельзя выбрать окно, action=unknown. Вне point опускай targets."""


class InputStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["select", "fill", "submit"]
    target: str = Field(min_length=1, max_length=180)
    text: str = Field(default="", max_length=800)
    variants: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def check_fields(self):
        if (self.action != "submit") != bool(self.text.strip()):
            raise ValueError("Нужен текст для ввода или поиска")
        if not self.target.isprintable() or self.text and not self.text.isprintable():
            raise ValueError("Недопустимый ввод")
        if self.variants and (self.action != "select" or any(not v.isprintable() or not 0 < len(v) <= 100 for v in self.variants)):
            raise ValueError("Недопустимый вариант поиска")
        return self


class CheckedClick(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["click"]
    target: str = Field(min_length=1, max_length=180)
    appears: str = Field(min_length=1, max_length=180)

    @model_validator(mode="after")
    def check_fields(self):
        if not self.target.isprintable() or not self.appears.isprintable():
            raise ValueError("Недопустимый текст проверки")
        return self


class DrawingStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["draw"]
    tool: Literal["pencil"] = "pencil"
    shape: Literal["circle", "ellipse", "rectangle", "square"]


class PointerPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["point", "focus", "browser", "unknown"]
    app: str = Field(default="", max_length=80)
    targets: list[str | InputStep | CheckedClick | DrawingStep] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def targets_match(self):
        if (self.action == "point") != bool(self.targets):
            raise ValueError("Нет целей для наведения")
        for i, t in enumerate(self.targets):
            if isinstance(t, DrawingStep) and (len(self.targets) != 1 or self.app.casefold() != "mspaint.exe"):
                raise ValueError("Для рисунка выберите один холст Paint")
            if isinstance(t, str):
                if not t or len(t) > 200 or not t.isprintable():
                    raise ValueError("Некорректная цель")
            elif t.action == "submit" and i != len(self.targets)-1:
                raise ValueError("Подтверждаемое действие должно быть последним")
        return self


def decode(content):
    try:
        return PointerPlan.model_validate_json(content)
    except (ValidationError, TypeError):
        raise RuntimeError("Не удалось получить описание целей для Dexter") from None


def check_empty_edit(field, x, y):
    from .sky_controls import value_of

    require(field and field.CurrentControlType == 50004 and field.CurrentIsEnabled
            and not field.CurrentIsOffscreen and not field.CurrentIsPassword, "В точке нет доступного поля ввода")
    left, top, right, bottom = bounds(field)
    require(left <= x < right and top <= y < bottom, "Точка вне поля ввода")
    value = value_of(field)
    require(not value.CurrentIsReadOnly and value.CurrentValue == "", "Нужно пустое поле с доступным вводом")


def target_at_point(window, x, y, filling):
    from .sky_direct import is_submit

    element = resolve_overlay(automation.ElementFromPoint(uia.tagPOINT(x, y)), window.hwnd, x, y)
    walker = automation.RawViewWalker
    edit = None
    submit_label = False
    seen = set()
    while element:
        runtime = tuple(element.GetRuntimeId())
        require(runtime and runtime not in seen, "Не удалось проверить цель в окне")
        seen.add(runtime)
        require(not element.CurrentIsPassword, "Точка в защищённом поле")
        kind = element.CurrentControlType
        if runtime == window.identity or kind in (50004, 50008, 50023, 50029, 50030, 50032):
            submit_label = False
        else:
            submit_label = submit_label or bool(is_submit(element.CurrentName))
            action = kind in (50000, 50005, 50011, 50031)
            if submit_label and kind in (50006, 50025, 50026, 50033):
                action = element.GetCurrentPropertyValue(uia.UIA_IsInvokePatternAvailablePropertyId)
            if action:
                require(not submit_label, "Для отправки нужен шаг submit и подтверждение пользователя")
                require(not filling, "В точке действие, а не поле ввода")
        if filling and kind == 50004 and edit is None:
            edit = element
        if runtime == window.identity:
            if filling:
                check_empty_edit(edit, x, y)
                return tuple(edit.GetRuntimeId())
            return None
        element = walker.GetParentElement(element)
    raise RuntimeError("Не удалось подтвердить цель в выбранном окне")


@dataclass
class PixelTarget:
    window: object
    box: tuple
    mouse: tuple
    valid: object
    dpi: int | None = None
    edit_id: tuple | None = None

    def active(self):
        if self.dpi is not None:
            guard()
            require(foreground() == self.window.hwnd, "Окно потеряло фокус во время потока")
            require(self.dpi and user.GetDpiForWindow(self.window.hwnd) == self.dpi, "Изменился масштаб окна")
        return cursor() == self.mouse and self.valid()

    def verify(self, x, y):
        self.window.verify()
        left, top, right, bottom = self.box
        require(self.box == self.window.client_box() and left <= x < right and top <= y < bottom,
                "Границы окна изменились")
        regions = self.window.protected_regions(self.box)
        require(not any(left-4 <= x < right+4 and top-4 <= y < bottom+4 for left, top, right, bottom in regions),
                "Точка в защищённом поле")
        require(target_at_point(self.window, x, y, self.edit_id is not None) == self.edit_id,
                "Поле ввода изменилось до нажатия")
        require(self.window.client_box() == self.box, "Границы окна изменились")
        require(self.active(), "Курсор был перемещён или управление остановлено")
        require(user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == self.window.hwnd,
                "Точку ввода перекрывает другое окно")


def predict(vision, image, target, valid):
    require(valid(), "Задача остановлена")
    return vision.predict(image, Step(action="locate", target=target, timeout_ms=8000), valid)


def stream_prediction(vision, image, target, fps, pixel, started):
    timestamps = {id(image): (ref(image), started)}

    def check():
        require(pixel.active(), "Курсор был перемещён или управление остановлено")
        require(pixel.window.client_box() == pixel.box, "Границы окна изменились")

    def capture():
        check()
        captured_at = perf_counter()
        box, fresh = pixel.window.capture()
        require(box == pixel.box and fresh.size == image.size, "Границы окна изменились")
        check()
        mark("capture")
        timestamps[id(fresh)] = ref(fresh), captured_at
        return fresh

    check()
    step = Step(action="locate", target=target, timeout_ms=8000, stream=True, fps=fps)
    position, reference = vision.predict(image, step, pixel.active, capture=capture)
    check()
    entry = timestamps.get(id(reference))
    require(entry and entry[0]() is reference, "Нет кадра для проверки решения Dexter")
    return position, reference, entry[1]


def point(window, vision, target, valid, text=None):
    started = perf_counter()
    require(valid(), "Задача остановлена")
    require("tabrin" not in title(window.hwnd).casefold(), "Выберите окно приложения")
    fps = getattr(vision, "stream_fps", 0)
    streaming = type(fps) is int and fps > 0
    mouse = cursor()
    check_cursor(mouse)
    dpi = user.GetDpiForWindow(window.hwnd) if streaming else None
    captured_at = perf_counter()
    box, image = window.capture()
    mark("capture")
    capture_ms = elapsed(started)
    pixel = PixelTarget(window, box, mouse, valid, dpi)
    metrics = {}
    with window_frames(window, box, valid, captured_at) as access:
        if streaming:
            position, image, captured_at = stream_prediction(vision, image, target, fps, pixel, captured_at)
            timing = vision.dexter.timing
            fields = ("fps_limit", "sdk_observations", "press_frame_id", "press_frame_number")
            metrics = {key: value for key, value in timing.items() if key.startswith("stream_") or key in fields}
            metrics["stream_reaimed"] = "discarded_prediction" in timing
        else:
            position = predict(vision, image, target, valid)
        require(access is None or access.available(), "Изменились условия захвата окна")
        if access is not None:
            pixel.valid = access.available
    with NativeInput() as native:
        verify_scene(window, box, image, position, mouse)
        x, y = box[0] + position[0], box[1] + position[1]
        pixel.edit_id = target_at_point(window, x, y, text is not None)
        if streaming:
            require(pixel.active(), "Курсор был перемещён или управление остановлено")
            metrics["decision_age_ms"] = elapsed(captured_at)
        require(access is None or access.available(), "Изменились условия захвата окна")
        native.click(pixel, x, y)
        if text is not None:
            from .sky_controls import type_text, value_of

            def focused_field():
                window.verify()
                require(valid() and (access is None or access.available()), "Управление остановлено")
                field = automation.GetFocusedElement()
                if not field or tuple(field.GetRuntimeId()) != pixel.edit_id:
                    return None
                check_empty_edit(field, x, y)
                return field

            try:
                field = wait_for(focused_field, "Выбранное поле ввода не получило фокус", .8)
                type_text(native, field, text)
                wait_for(lambda: value_of(field).CurrentValue == text, "Текст не подтверждён", 1.2)
            except RuntimeError as error:
                raise InputSent(str(error)) from None
    return dict(action="fill" if text is not None else "click", label=target, source="dexter",
                ms=elapsed(started), verified=text is not None, capture_ms=capture_ms,
                prediction_ms=vision.dexter.timing["prediction_ms"], **metrics)


def fill(window, vision, step, valid):
    return point(window, vision, step.target, valid, step.text)


async def browser_click(page, worker, vision, target, valid):
    started = perf_counter()
    image = Image.open(BytesIO(await page.screenshot())).convert("RGB")
    mark("capture")
    capture_ms = elapsed(started)
    with page_frames(page, image.size, valid, started) as access:
        position = await worker(predict, vision, image, target, valid)
    require(access.available(), "Задача остановлена")
    mark("input_started")
    await page.mouse.click(*position)
    mark("input")
    return dict(action="click", label=target, source="dexter", ms=elapsed(started), verified=False,
                capture_ms=capture_ms, prediction_ms=vision.dexter.timing["prediction_ms"])


async def perform(targets, window, report, worker, vision, valid, *, bench_page=None):
    if window:
        window.mask_vision = True
    for target in targets:
        mark("step")
        require(valid(), "Задача остановлена")
        if window:
            step = await worker(point, window, vision, target, valid)
        else:
            step = await browser_click(bench_page, worker, vision, target, valid)
        report["steps"].append(step)
        report["input_sent"] = True
    if bench_page is None:
        report["scene"] = "point"
        report["verified"] = False
        report.pop("input_sent", None)
