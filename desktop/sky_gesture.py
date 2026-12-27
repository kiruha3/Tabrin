import ctypes as c
import re
from ctypes import wintypes as w
from os import environ
from time import perf_counter

from .quick import elapsed
from .sky_metrics import check_cursor, mark, moved_to
from .sky_pointer import PixelTarget
from .win_ui import (
    Input, InputSent, Mouse, NativeInput, absolute_axis, cursor, desktop_bounds, guard,
    require, stopped, title, user,
)


class MouseOutput:
    def __init__(self, pixel, instruction="Click"):
        self.press_limit = 2 if re.match(r"double[ -]?click\b", instruction, re.I) else 1
        self.pixel = pixel
        self.left = self.right = False
        self.presses = self.right_presses = self.moves = self.scroll_ticks = 0
        self.held_moves = 0
        self.send_time = self.check_time = 0.0
        self.first_press = None
        self.screen = desktop_bounds()

    def send(self, data, flags):
        event = Input()
        if flags == 0xC001:
            x, y = data
            left, top, width, height = self.screen
            event.mouse = Mouse(absolute_axis(x, left, width), absolute_axis(y, top, height), 0, flags)
        else:
            event.mouse = Mouse(0, 0, data, flags)
        start = perf_counter()
        count = user.SendInput(1, c.byref(event), c.sizeof(Input))
        self.send_time += perf_counter() - start
        if not count:
            raise InputSent("Windows не подтвердила событие мыши")

    def release(self):
        if not (self.left or self.right):
            return
        flags = (4 if self.left else 0) | (16 if self.right else 0)
        try:
            self.send(0, flags)
        except InputSent:
            self.send(0, flags)
        self.left = self.right = False

    def check_position(self, x, y, verify=False):
        start = perf_counter()
        pixel = self.pixel
        require(pixel.active(), "Курсор был перемещён или управление остановлено")
        if verify:
            pixel.verify(x, y)
        require(pixel.window.client_box() == pixel.box, "Границы окна изменились")
        require(user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == pixel.window.hwnd,
                "Точку ввода перекрывает другое окно")
        require(not any(user.GetAsyncKeyState(k) & 0x8000 for k in (16, 17, 18, 91, 92))
                and all(bool(user.GetAsyncKeyState(k) & 0x8000) == held
                        for k, held in ((1, self.left), (2, self.right))),
                "Состояние клавиш или кнопок мыши изменилось")
        require(pixel.active(), "Пользователь перехватил управление")
        self.check_time += perf_counter() - start

    def emit(self, x, y, left, right, ticks):
        pixel = self.pixel
        l, t, r, b = pixel.box
        x, y = l + x, t + y
        require(l <= x < r and t <= y < b, "Движение за пределы окна")
        down_left = left and not self.left
        down_right = right and not self.right
        require(self.presses + int(down_left) + int(down_right) <= self.press_limit,
                "Dexter предложил лишнее нажатие")
        if (x, y) == pixel.mouse and (left, right) == (self.left, self.right) and not ticks:
            require(pixel.active(), "Пользователь перехватил управление")
            return
        if (x, y) != pixel.mouse:
            self.check_position(x, y)
            mark("input_started")
            self.send((x, y), 0xC001)
            self.moves += 1
            self.held_moves += int(self.left or self.right)
            moved_to(x, y)
            pixel.mouse = x, y
        flags = 0
        if left != self.left:
            flags |= 2 if left else 4
        if right != self.right:
            flags |= 8 if right else 16
        for data, event_flags in ((0, flags), (120 * ticks, 0x0800 if ticks else 0)):
            if not event_flags:
                continue
            self.check_position(x, y, verify=bool(event_flags & (2 | 8 | 0x0800)))
            mark("input_started")
            self.send(data, event_flags)
            if event_flags == 0x0800:
                self.scroll_ticks += abs(ticks)
            else:
                self.left, self.right = left, right
                self.presses += int(down_left) + int(down_right)
                self.right_presses += int(down_right)
            if self.first_press is None:
                self.first_press = perf_counter()
            mark("input")


def perform(window, vision, instruction, valid):
    require(environ.get("TABRIN_DEXTER") == "1", "Dexter отключён")
    from .dexter import GestureDexter

    started = perf_counter()
    guard()
    require(valid(), "Задача остановлена")
    require("tabrin" not in title(window.hwnd).casefold(), "Выберите окно приложения")
    mouse = cursor()
    check_cursor(mouse)
    pixel = PixelTarget(window, window.client_box(), mouse, valid, user.GetDpiForWindow(window.hwnd))
    capture_time = 0.0

    def capture():
        nonlocal capture_time
        tick = perf_counter()
        require(pixel.active(), "Пользователь перехватил управление")
        box, image = window.capture()
        require(box == pixel.box, "Изменились границы окна")
        mark("frame")
        capture_time += perf_counter() - tick
        return image

    if vision.gestures is None:
        vision.gestures = GestureDexter()
    output = MouseOutput(pixel, instruction)
    click = re.match(r"^(?:(right|left)[ -]?)?click\b", instruction, re.I)
    single_click = (click.group(1) or "left").lower() if click else None
    with NativeInput():
        image = capture()
        mark("prediction")
        sdk_start = perf_counter()
        try:
            timing = vision.gestures.gesture(
                image, instruction, stopped, 12, None, capture=capture,
                fps=vision.stream_fps or 10, valid=valid, emit=output.emit, single_click=single_click,
            )
            require(not (output.left or output.right), "Dexter не закончил жест")
            require(output.presses or output.scroll_ticks, "Dexter переместил курсор без нажатия или прокрутки")
        finally:
            output.release()
            mark("prediction_end")
    return dict(action="gesture", source="dexter_gesture", label=instruction, verified=False,
                ms=elapsed(started), prediction_ms=elapsed(sdk_start),
                first_press_ms=round((output.first_press - started) * 1000, 1),
                presses=output.presses, right_presses=output.right_presses, scroll_ticks=output.scroll_ticks,
                moves=output.moves, held_moves=output.held_moves, capture_ms=round(capture_time * 1000, 2),
                input_checks_ms=round(output.check_time * 1000, 2), send_input_ms=round(output.send_time * 1000, 3),
                end_rule=timing.get("end_rule"), pointer_how=timing.get("pointer_how"),
                first_command_ms=timing.get("first_command_ms"), ready_ms=timing.get("ready_ms"),
                initial_frame_ms=timing.get("initial_frame_ms"),
                stream_frames=timing.get("stream_frames"), stream_fps=timing.get("stream_fps"))
