import re
from math import cos, sin, tau
from time import perf_counter

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from . import sky_controls as ui
from .quick import elapsed
from .sky_agent import Action
from .sky_frame_access import checked_control
from .sky_metrics import check_cursor, mark, moved_to
from .vision import TargetChanged
from .win_ui import Control, NativeInput, bounds, cursor, find, guard, require, title, uia, wait_for


SHAPES = {"circle": "Круг", "ellipse": "Овал", "square": "Квадрат", "rectangle": "Прямоугольник"}
NAMES = {"circle": r"круг|окружность|circle", "ellipse": r"овал|эллипс|ellipse|oval",
         "square": r"квадрат|square", "rectangle": r"прямоугольник|rectangle"}


def verify_plan(goal, steps):
    from .sky_pointer import DrawingStep

    shapes = [shape for shape, pattern in NAMES.items() if re.search(rf"\b(?:{pattern})\b", goal, re.I)]
    if shapes or drawing_forbidden(goal) or any(isinstance(step, DrawingStep) for step in steps):
        require(drawing_requested(goal) and len(steps) == 1 and isinstance(steps[0], DrawingStep)
                and shapes == [steps[0].shape], "План рисования не соответствует запрошенной фигуре")


def drawing_forbidden(goal):
    negative = re.search(r"\b(?:не|нельзя|без|нет|запрещено|don['’]?t|not|never|no|without)\b", goal, re.I)
    drawing = re.search(r"\b(?:\w*рис\w*|\w*черт\w*|draw\w*|sketch\w*|trac(?:e|ing))\b", goal, re.I)
    return bool(negative and drawing)


def drawing_requested(goal):
    if drawing_forbidden(goal):
        return False
    return bool(re.search(r"\b(?:(?:на|до|за|по|пере|вы)?(?:рисуй(?:те)?|рисовать|черти(?:те)?|чертить)|draw|sketch|trace)\b",
                          goal, re.I))


def drawing_context(goal, context):
    if drawing_requested(goal):
        context["drawing"] = (
            'Для одной геометрической фигуры карандашом в Paint выбери mspaint.exe, action=point. '
            'Единственная цель в targets — объект {"action":"draw","tool":"pencil","shape":"название"}. '
            'Укажи shape по запросу: circle, ellipse, square или rectangle. Действие само выбирает карандаш. '
            'Не добавляй Click, Drag или другие шаги. Для остальных задач действуют обычные команды.')


def outline(rect, shape):
    x, y, right, bottom = rect
    cx, cy = (x + right) // 2, (y + bottom) // 2
    rx = ry = min(right - x, bottom - y) // 3
    require(rx >= 30, "Для рисунка нужно больше места на холсте")
    if shape in ("ellipse", "rectangle"):
        ry = round(rx * .65)
    if shape in ("ellipse", "circle"):
        count = min(480, max(80, round(tau * rx / 3)))
        points = [(cx + round(rx * cos(tau * i / count)), cy + round(ry * sin(tau * i / count)))
                  for i in range(count)]
    else:
        corners = [(cx - rx, cy - ry), (cx + rx, cy - ry), (cx + rx, cy + ry), (cx - rx, cy + ry)]
        count = min(120, max(16, rx // 2))
        points = [(x0 + round((x1 - x0) * i / count), y0 + round((y1 - y0) * i / count))
                  for (x0, y0), (x1, y1) in zip(corners, corners[1:] + corners[:1]) for i in range(count)]
    return points + [points[0]]


def matches(before, after, path):
    if before.size != after.size:
        return False
    delta = ImageChops.difference(before, after)
    changed = delta.convert("L").point(lambda value: 255 if value > 20 else 0)
    expected = Image.new("L", before.size)
    ImageDraw.Draw(expected).line(path, fill=255)
    near = changed.filter(ImageFilter.MaxFilter(7))
    missing = ImageChops.subtract(expected, near)
    allowed = expected.filter(ImageFilter.MaxFilter(13))
    if missing.getbbox() or ImageChops.subtract(changed, allowed).getbbox():
        return False
    center = before.width // 2, before.height // 2
    ImageDraw.floodfill(changed, (0, 0), 127)
    return changed.getpixel(center) == 0


def control(window, key):
    window.verify()
    items = [e for e in find(window.hwnd, uia.UIA_AutomationIdPropertyId, key)
             if not e.CurrentIsOffscreen and e.CurrentIsEnabled and e.CurrentProcessId == window.pid]
    require(len(items) == 1, "Не удалось определить инструмент или холст Paint")
    return Control.from_element(window.hwnd, items[0])


def selected(pencil):
    element = pencil.element
    require(element.GetCurrentPropertyValue(uia.UIA_IsTogglePatternAvailablePropertyId),
            "Paint не показал состояние карандаша")
    return element.GetCurrentPropertyValue(uia.UIA_ToggleToggleStatePropertyId) == 1


def same_control(current, original):
    return current.runtime == original.runtime and current.rect == original.rect and current.pid == original.pid


def select_pencil(window, vision, valid):
    start = perf_counter()
    pencil = control(window, "PencilTool")
    changed = not selected(pencil)
    metrics = dict(source="uia")
    if changed:
        item = ui.item(pencil.element, "button", "Pencil")
        require(item and not item.review, "Карандаш недоступен")
        action = Action(action="click", id=1, target="the Pencil tool icon")
        try:
            point, metrics, access = ui.aim_with_access(window, valid, vision, action, item, True)
        except TargetChanged as previous:
            current = control(window, "PencilTool")
            require(valid() and same_control(current, pencil) and not selected(current), "Инструмент изменился")
            point, metrics, access = ui.aim_with_access(window, valid, vision, action, item, True)
            metrics["prediction_ms"] += previous.prediction_ms
            metrics["reaimed"] = True
        with NativeInput() as native:
            current = control(window, "PencilTool")
            require(valid() and same_control(current, pencil) and not selected(current), "Инструмент изменился")
            native.click(checked_control(current, access), *point)
        wait_for(lambda: valid() and selected(pencil), "Карандаш не выбран", 1.2)
    require(valid(), "Задача остановлена")
    mark("effect")
    return dict(action="tool", label="Карандаш", changed=changed, verified=True, ms=elapsed(start), **metrics)


def document(window):
    canvas = control(window, "image")
    return canvas.runtime, canvas.rect, title(window.hwnd).lstrip("* "), window.client_box()


def draw(window, step, valid, original):
    require(valid(), "Задача остановлена")
    start = perf_counter()
    canvas = control(window, "image")
    box = window.client_box()
    require((canvas.runtime, canvas.rect, title(window.hwnd).lstrip("* "), box) == original,
            "Документ Paint изменился после выбора инструмента")
    left, top, right, bottom = canvas.rect
    visible = max(left, box[0]), max(top, box[1]), min(right, box[2]), min(bottom, box[3])
    points = outline(visible, step.shape)
    xs, ys = zip(*points)
    x, y, r, b = min(xs) - 9, min(ys) - 9, max(xs) + 10, max(ys) + 10
    path = [(px - x, py - y) for px, py in points]
    caption = title(window.hwnd)

    def region():
        guard()
        require(valid() and document(window) == original
                and selected(control(window, "PencilTool")), "Холст или инструмент изменились")
        current_box, image = window.capture()
        require(valid() and current_box == box, "Окно изменилось или задача остановлена")
        return image.crop((x - box[0], y - box[1], r - box[0], b - box[1]))

    with NativeInput() as native:
        before = region()
        require(all(lo == hi == 255 for lo, hi in before.getextrema()), "В центре холста уже есть рисунок")
        require(title(window.hwnd) == caption and bounds(canvas.element) == canvas.rect, "Документ Paint изменился")
        check_cursor(cursor())
        native.stroke(canvas, points, fast=True, valid=lambda: valid() and title(window.hwnd).lstrip("* ") == original[2]
                      and tuple(canvas.element.GetRuntimeId()) == canvas.runtime)
        moved_to(*points[-1])
        mark("input")
    wait_for(lambda: matches(before, region(), path), "Контур не подтверждён. Повторного штриха не было", 2.5)
    require(valid(), "Задача остановлена")
    mark("effect")
    return dict(action="draw", label=SHAPES[step.shape], source="native_stroke", points=len(points),
                verified=True, effect="drawing", ms=elapsed(start))
