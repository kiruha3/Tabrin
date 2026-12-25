from dataclasses import dataclass
from io import BytesIO
from time import perf_counter
from typing import Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .quick import Step, elapsed
from .vision import verify_scene
from .win_ui import NativeInput, InputSent, automation, bounds, cursor, require, title, wait_for


PROMPT = """Управляй одним окном. Выбери app из apps, учитывая previous_app и опечатки.
Верни только JSON {"action":"point","app":"имя.exe","targets":["the green button labeled 'Run'"]}.
Составь сразу весь план targets. Для клика укажи строку с визуальным описанием цели на английском.
Для ввода в поле укажи объект {"action":"fill","target":"описание поля на английском","text":"точный текст"}.
Для поиска и выбора человека или объекта используй один объект {"action":"select","target":"the search field","text":"поисковый запрос","variants":["вариант имени"]}. Не добавляй отдельный клик по результату.
Запрос — имя в именительном падеже, при наличии фамилии используй фамилию. Для уменьшительного имени включи полную форму в variants. Не выдумывай фамилии. Ссылку на уже открытый чат обозначь select с text="@current".
Для отправки последним шагом укажи {"action":"submit","target":"the send button"}. Для сообщения нужны select, fill и submit, для черновика только select и fill. Текст сообщения не включает имя получателя или команду.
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


class PointerPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: Literal["point", "focus", "browser", "unknown"]
    app: str = Field(default="", max_length=80)
    targets: list[str | InputStep] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def targets_match(self):
        if (self.action == "point") != bool(self.targets):
            raise ValueError("Нет целей для наведения")
        for i, t in enumerate(self.targets):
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


@dataclass
class PixelTarget:
    window: object
    box: tuple
    mouse: tuple
    valid: object

    def verify(self, x, y):
        self.window.verify()
        left, top, right, bottom = self.box
        require(self.box == self.window.client_box() and left <= x < right and top <= y < bottom,
                "Границы окна изменились")
        require(not any(l-4 <= x < r+4 and t-4 <= y < b+4 for l, t, r, b in self.window.protected_regions(self.box)),
                "Точка в защищённом поле")
        require(cursor() == self.mouse and self.valid(), "Курсор был перемещён или управление остановлено")


def predict(vision, image, target, valid):
    require(valid(), "Задача остановлена")
    return vision.predict(image, Step(action="locate", target=target, timeout_ms=8000), valid)


def point(window, vision, target, valid, text=None):
    started = perf_counter()
    require(valid(), "Задача остановлена")
    require("tabrin" not in title(window.hwnd).casefold(), "Выберите окно приложения")
    mouse = cursor()
    box, image = window.capture()
    capture_ms = elapsed(started)
    position = predict(vision, image, target, valid)
    with NativeInput() as native:
        verify_scene(window, box, image, position, mouse)
        native.click(PixelTarget(window, box, mouse, valid), box[0]+position[0], box[1]+position[1])
        if text is not None:
            from .sky_controls import type_text, value_of

            def focused_field():
                window.verify()
                require(valid(), "Управление остановлено")
                field = automation.GetFocusedElement()
                if not field or field.CurrentIsPassword or field.CurrentControlType != 50004:
                    return None
                l, t, r, b = bounds(field)
                if l <= box[0]+position[0] < r and t <= box[1]+position[1] < b:
                    return field

            field = wait_for(focused_field, "Не удалось установить фокус в поле ввода", .8)
            type_text(native, field, text)
            try:
                wait_for(lambda: value_of(field).CurrentValue == text, "Текст не подтверждён", 1.2)
            except RuntimeError as error:
                raise InputSent(str(error)) from None
    return dict(action="fill" if text is not None else "click", label=target, source="dexter",
                ms=elapsed(started), verified=text is not None, capture_ms=capture_ms,
                prediction_ms=vision.dexter.timing["prediction_ms"])


def fill(window, vision, step, valid):
    return point(window, vision, step.target, valid, step.text)


async def browser_click(page, worker, vision, target, valid):
    started = perf_counter()
    image = Image.open(BytesIO(await page.screenshot())).convert("RGB")
    capture_ms = elapsed(started)
    position = await worker(predict, vision, image, target, valid)
    require(valid(), "Задача остановлена")
    await page.mouse.click(*position)
    return dict(action="click", label=target, source="dexter", ms=elapsed(started), verified=False,
                capture_ms=capture_ms, prediction_ms=vision.dexter.timing["prediction_ms"])


async def perform(targets, window, report, worker, vision, valid, *, bench_page=None):
    if window:
        window.mask_vision = True
    for target in targets:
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
