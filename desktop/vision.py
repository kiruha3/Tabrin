from os import environ
from contextlib import nullcontext
from time import perf_counter, sleep

from comtypes import COMError
from PIL import ImageChops, ImageStat

from .feed import LatestReply
from .quick import elapsed
from .sky_metrics import mark
from . import sky_frame_access
from .window import capture_rect
from .win_ui import Control, InputSent, automation, cursor, foreground, guard, require, stopped, title, uia


def area_box(size, area):
    return capture_rect((0, 0, *size), area)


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


def same_patch(image, current, point, area=None):
    x, y = point
    if area:
        x -= area[0]
        y -= area[1]
    require(image.size == current.size and 0 <= x < image.width and 0 <= y < image.height, "Цель вне снимка")
    patch = max(0, x - 24), max(0, y - 24), min(x + 25, image.width), min(y + 25, image.height)
    diff = ImageChops.difference(image.crop(patch), current.crop(patch))
    return diff.getbbox() is None


class TargetChanged(RuntimeError):
    prediction_ms = 0


def verify_patch(image, current, point, area=None):
    if not same_patch(image, current, point, area):
        raise TargetChanged("Изображение цели изменилось. Нажатие отменено")


def predict_stream(dexter, image, target, stop, timeout, preview, *, capture, fps, valid):
    started = perf_counter()
    deadline = started + timeout
    discarded = None
    binding = sky_frame_access.current.get()
    captured_at = binding[1] if binding else started
    while True:
        require(not stop.is_set() and valid() and perf_counter() < deadline, "Поток Dexter остановлен")
        with sky_frame_access.bind(binding[0], captured_at) if binding else nullcontext():
            if discarded:
                mark("prediction_end")
                mark("prediction")
            point, reference = dexter.locate(
                image, target, stop, deadline - perf_counter(), preview, capture=capture, fps=fps, valid=valid
            )
        require(not stop.is_set() and valid() and perf_counter() < deadline, "Поток Dexter остановлен")
        captured_at = perf_counter()
        image = capture()
        require(not stop.is_set() and valid() and perf_counter() < deadline, "Поток Dexter остановлен")
        if same_patch(reference, image, point):
            dexter.timing["stream_elapsed_ms"] = elapsed(started)
            if discarded:
                dexter.timing["discarded_prediction"] = discarded
            return point, reference
        require(discarded is None, "Цель снова изменилась. Нажатие отменено")
        discarded = dict(dexter.timing, point=point)


def verify_scene(window, box, image, point, mouse, area=None):
    current_box, current = window.capture(area=area)
    require(box == current_box, "Окно переместилось. Нажатие отменено")
    verify_patch(image, current, point, area)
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
        self.stream_fps = 0
        self.gestures = None
        self.preview = LatestReply()
        self.dexter = None

    def close(self):
        self.samples.clear()
        if self.gestures:
            self.gestures.close()
            self.gestures = None
        self.preview = LatestReply()
        if self.dexter:
            self.dexter.close()
            self.dexter = None

    def predict(self, image, step, valid, *, capture=None):
        require(environ.get("TABRIN_DEXTER") == "1", "Dexter отключён. Запустите сервер с -Dexter")
        if not self.dexter:
            try:
                from .dexter import Dexter
            except ImportError as error:
                raise RuntimeError("Клиент Dexter не установлен") from error
            self.dexter = Dexter()

        binding = sky_frame_access.current.get()

        def preview(jpeg):
            require(valid(), "Доступ отозван")
            self.preview.publish("Dexter", 200, "image/jpeg", jpeg, start,
                                 available=binding[0].available if binding else None)

        start = perf_counter()
        timeout = step.timeout_ms / 1000 if "timeout_ms" in step.model_fields_set else 6
        mark("prediction")
        try:
            if step.stream:
                require(capture is not None, "Нужен источник кадров Dexter")
                return predict_stream(
                    self.dexter, image, step.target.strip(), stopped, timeout, preview, capture=capture, fps=step.fps, valid=valid
                )
            return self.dexter.locate(image, step.target.strip(), stopped, timeout, preview)
        finally:
            mark("prediction_end")

    def resolve(self, window, box, image, area, step, valid, timing, captured_at, mouse):
        left, top = area[:2]
        if step.sample:
            key = window.hwnd, window.pid, step.sample
            sample = self.samples.get(key)
            require(sample is not None, "Образец не записан для этого окна")
            deadline = captured_at + step.timeout_ms / 1000
            for count in range(1, step.max_frames + 1):
                if step.max_frames > 1:
                    timing.update(frames=count, fps_limit=step.fps)
                match = locate_sample(image, sample)
                if match:
                    return (left + match[0], top + match[1]), "sample", image, None
                due = captured_at + 1 / step.fps
                if count == step.max_frames or due >= deadline:
                    break
                guard()
                require(valid(), "Доступ отозван")
                stopped.wait(max(0, due - perf_counter()))
                guard()
                require(valid(), "Доступ отозван")
                captured_at = perf_counter()
                if captured_at >= deadline:
                    break
                current_box, image = window.capture(area=step.area)
                timing["capture_ms"] = round(timing["capture_ms"] + elapsed(captured_at), 1)
                require(current_box == box, "Окно переместилось во время поиска")
        require(step.target, "Цель не найдена")
        require(valid(), "Доступ отозван")
        if step.stream:
            def active():
                guard()
                require(foreground() == window.hwnd, "Окно потеряло фокус во время потока")
                require(cursor() == mouse, "Курсор был перемещён")
                return valid()

            def capture():
                require(active(), "Доступ отозван")
                current_box, fresh = window.capture(area=step.area)
                require(current_box == box, "Окно переместилось во время потока")
                require(active(), "Доступ отозван")
                return fresh

            require(active(), "Доступ отозван")
            with sky_frame_access.window_frames(window, box, valid, captured_at, step.area) as access:
                (x, y), image = self.predict(image, step, active, capture=capture)
            require(active(), "Доступ отозван")
        else:
            with sky_frame_access.window_frames(window, box, valid, captured_at, step.area) as access:
                x, y = self.predict(image, step, valid)
        return (left + x, top + y), "dexter", image, access

    def run(self, window, native, step, valid):
        require("tabrin" not in title(window.hwnd).casefold(), "Управление панелью Tabrin недоступно")
        step_start = perf_counter()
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
            box, image = window.capture(area=step.area)
            area = area_box((box[2] - box[0], box[3] - box[1]), step.area)
            timing["capture_ms"] = elapsed(capture_start)
        if step.action == "remember":
            require(max(step.area[2:]) <= 256, "Образец больше 256 × 256")
            sample = image
            require(max(ImageStat.Stat(sample).stddev) >= 10, "Недостаточно деталей для поиска")
            key = window.hwnd, window.pid, step.sample
            require(key in self.samples or len(self.samples) < 32, "Лимит образцов для этого подключения")
            self.samples[key] = sample
            return {"sample": step.sample, "size": sample.size, **timing}
        access = None
        if image is not None:
            point, source, image, access = self.resolve(window, box, image, area, step, valid, timing, capture_start, mouse)
            require(access is None or access.available(), "Изменились условия захвата окна")
        if source == "dexter" and self.dexter:
            timing.update(self.dexter.timing)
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
                verify_scene(window, box, image, point, mouse, step.area)
            px, py = box[0] + x, box[1] + y
            if not control:
                control = Control.from_element(window.hwnd, automation.ElementFromPoint(uia.tagPOINT(px, py)))
            window.verify()
            require(valid() and window.client_box() == box and cursor() == mouse, "Нажатие отменено")
            native.click(sky_frame_access.checked_control(control, access), px, py)
            timing["sent_ms"] = elapsed(step_start)
            sent = perf_counter()
            result["clicked"] = True
            try:
                wait_effect(window, expected, valid, step.timeout_ms)
            except (RuntimeError, COMError, OSError) as exc:
                raise InputSent("Клик отправлен, результат не подтверждён. Не повторяйте клик") from exc
            timing["confirm_ms"] = elapsed(sent)
            result["verified"] = True
        timing["check_ms"] = elapsed(start)
        return {**result, **timing}
