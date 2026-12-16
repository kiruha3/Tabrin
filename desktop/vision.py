import ctypes as c
from ctypes import wintypes as w
from os import environ
from time import perf_counter, sleep

from comtypes import COMError
from PIL import ImageChops, ImageStat

from .feed import LatestReply
from .quick import elapsed
from .win_ui import Control, InputSent, automation, guard, require, stopped, title, uia, user


def cursor():
    point = w.POINT()
    require(user.GetCursorPos(c.byref(point)), "Не удалось проверить курсор")
    return point.x, point.y


def area_box(size, area):
    width, height = size
    x, y, dx, dy = area or (0, 0, width, height)
    require(0 <= x < x + dx <= width and 0 <= y < y + dy <= height, "Область вне клиентской части окна")
    return x, y, x + dx, y + dy


def locate_sample(image, sample):
    try:
        import cv2
        import numpy as np
    except ImportError as error:
        raise RuntimeError("Установите OpenCV для поиска образца") from error

    w0, h0 = sample.size
    if w0 > image.width or h0 > image.height:
        return None
    scores = cv2.matchTemplate(np.asarray(image), np.asarray(sample), cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    if score < 0.94:
        return None
    scores[max(0, y - h0 // 2):y + h0 // 2 + 1, max(0, x - w0 // 2):x + w0 // 2 + 1] = -1
    require(cv2.minMaxLoc(scores)[1] < score - 0.045, "Несколько похожих целей. Уточните область")
    return x + w0 // 2, y + h0 // 2


def verify_scene(window, box, image, point, mouse):
    current_box, current = window.capture()
    require(box == current_box, "Окно переместилось. Нажатие отменено")
    x, y = point
    patch = max(0, x - 24), max(0, y - 24), min(x + 25, image.width), min(y + 25, image.height)
    diff = ImageChops.difference(image.crop(patch), current.crop(patch))
    require(diff.getbbox() is None, "Изображение цели изменилось. Нажатие отменено")
    require(cursor() == mouse, "Курсор был перемещён. Нажатие отменено")


def wait_effect(window, selector, valid, timeout_ms):
    start = perf_counter()
    while True:
        require(valid(), "Доступ отозван")
        found = window.elements(selector, 2)
        require(len(found) <= 1, "Неоднозначный результат. Не повторяйте клик")
        if found:
            return
        require(elapsed(start) < timeout_ms, "Эффект клика не подтверждён. Не повторяйте клик")
        sleep(0.045)


class Vision:
    def __init__(self):
        self.samples = {}
        self.preview = LatestReply()
        self.dexter = None

    def close(self):
        self.samples.clear()
        self.preview = LatestReply()
        if self.dexter:
            self.dexter.close()
            self.dexter = None

    def predict(self, image, step, valid):
        require(environ.get("TABRIN_DEXTER") == "1", "Dexter отключён. Запустите сервер с -Dexter")
        if not self.dexter:
            try:
                from .dexter import Dexter
            except ImportError as error:
                raise RuntimeError("Клиент Dexter не установлен") from error
            self.dexter = Dexter()

        def preview(jpeg):
            require(valid(), "Доступ отозван")
            self.preview.publish("Dexter", 200, "image/jpeg", jpeg, start)

        start = perf_counter()
        timeout = step.timeout_ms / 1000 if "timeout_ms" in step.model_fields_set else 6
        return self.dexter.locate(image, step.target.strip(), stopped, timeout, preview)

    def resolve(self, window, image, area, step, valid):
        left, top = area[:2]
        crop = image.crop(area)
        if step.sample:
            key = window.hwnd, window.pid, step.sample
            sample = self.samples.get(key)
            require(sample is not None, "Образец не записан для этого окна")
            match = locate_sample(crop, sample)
            if match:
                return (left + match[0], top + match[1]), "sample"
        require(step.target, "Цель не найдена")
        require(valid(), "Доступ отозван")
        x, y = self.predict(crop, step, valid)
        return (left + x, top + y), "dexter"

    def run(self, window, native, step, valid):
        require("tabrin" not in title(window.hwnd).casefold(), "Управление панелью Tabrin недоступно")
        expected = step.expect.model_dump(exclude_none=True) if step.expect else None
        if expected:
            require(not window.elements(expected, 1), "Ожидаемый элемент уже существует. Нажатие отменено")
        mouse = cursor()
        start = perf_counter()
        matches = window.elements(step.selector(), 2) if step.selector() else []
        require(len(matches) < 2, "Неоднозначная цель Windows")
        control = None
        image = None
        timing = {"capture_ms": 0}
        if matches:
            element, details = matches[0]
            require(details["enabled"], "Цель недоступна")
            control = Control.from_element(window.hwnd, element, details["role"])
            box = window.client_box()
            area = area_box((box[2] - box[0], box[3] - box[1]), step.area)
            left, top, right, bottom = control.rect
            point = (left + right) // 2 - box[0], (top + bottom) // 2 - box[1]
            source = "uia"
        else:
            require(step.sample or step.target, "Цель не найдена")
            capture_start = perf_counter()
            box, image = window.capture()
            area = area_box(image.size, step.area)
            timing["capture_ms"] = elapsed(capture_start)
        if step.action == "remember":
            require(max(step.area[2:]) <= 256, "Образец больше 256 × 256")
            sample = image.crop(area)
            require(max(ImageStat.Stat(sample).stddev) >= 10, "Недостаточно деталей для поиска")
            key = window.hwnd, window.pid, step.sample
            require(key in self.samples or len(self.samples) < 32, "Лимит образцов для этого подключения")
            self.samples[key] = sample
            return {"sample": step.sample, "size": sample.size, **timing}
        if image is not None:
            point, source = self.resolve(window, image, area, step, valid)
        timing["locate_ms"] = max(0, round(elapsed(start) - timing["capture_ms"], 1))
        x, y = point
        require(area[0] <= x < area[2] and area[1] <= y < area[3], "Цель вне указанной области")
        result = {"source": source, "client_point": point, "hwnd": window.hwnd, "clicked": False}
        start = perf_counter()
        guard()
        require(valid(), "Доступ отозван")
        window.verify()
        if step.action == "visual_click":
            require(not window.elements(expected, 1), "Интерфейс изменился до клика")
            if image is not None:
                verify_scene(window, box, image, point, mouse)
            px, py = box[0] + x, box[1] + y
            if not control:
                control = Control.from_element(window.hwnd, automation.ElementFromPoint(uia.tagPOINT(px, py)))
            window.verify()
            require(valid() and window.client_box() == box and cursor() == mouse, "Нажатие отменено")
            native.click(control, px, py)
            result["clicked"] = True
            try:
                wait_effect(window, expected, valid, step.timeout_ms)
            except (RuntimeError, COMError, OSError) as exc:
                raise InputSent("Клик отправлен, результат не подтверждён. Не повторяйте клик") from exc
            result["verified"] = True
        timing["check_ms"] = elapsed(start)
        return {**result, **timing}
