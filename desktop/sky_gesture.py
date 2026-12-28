import ctypes as c
import re
from contextvars import ContextVar
from ctypes import wintypes as w
from os import environ
from time import perf_counter

from .quick import elapsed
from .sky_frame_access import window_frames
from .sky_metrics import check_cursor, mark, mark_press_frame, moved_to
from .sky_pointer import PixelTarget
from .win_ui import (
    Input, InputSent, Mouse, NativeInput, absolute_axis, cursor, desktop_bounds, guard,
    require, stopped, title, user,
)


input_guard = ContextVar("gesture_input_guard", default=None)


def gesture_instruction(instruction):
    match = re.match(r"^scroll\s+(up|down)\b", instruction, re.I)
    if not match or re.search(r"\bwheel\b", instruction, re.I):
        return instruction
    target = instruction[match.end():].strip()
    target = re.sub(r"^(?:inside|in|within|on)\s+", "over ", target, flags=re.I)
    return f"Scroll {match.group(1).lower()} using the mouse wheel {target}".rstrip()


def wheel_delta(ticks):
    lines = c.c_uint()
    if not user.SystemParametersInfoW(0x0068, 0, c.byref(lines), 0) or not 1 <= lines.value <= 120:
        return 120 * ticks
    return round(120 * ticks / lines.value)


class MouseOutput:
    def __init__(self, pixel, instruction="Click"):
        self.press_limit = 2 if re.match(r"double[ -]?click\b", instruction, re.I) else 1
        self.scroll = re.match(r"^scroll\b(?:\s+(up|down)\b)?", instruction, re.I)
        self.pixel = pixel
        self.left = self.right = self.releasing = False
        self.presses = self.right_presses = self.moves = self.scroll_ticks = 0
        self.held_moves = 0
        self.send_time = self.check_time = 0.0
        self.first_press = None
        self.double_origin = None
        self.screen = desktop_bounds()

    def send(self, data, flags):
        event = Input()
        if flags == 0xC001:
            x, y = data
            left, top, width, height = self.screen
            event.mouse = Mouse(absolute_axis(x, left, width), absolute_axis(y, top, height), 0, flags)
        else:
            event.mouse = Mouse(0, 0, data, flags)
        pointer, size = c.byref(event), c.sizeof(Input)
        check = input_guard.get()
        if not self.releasing and check is not None:
            check(quick=flags in (4, 16, 20))
        start = perf_counter()
        count = user.SendInput(1, pointer, size)
        self.send_time += perf_counter() - start
        if not count:
            raise InputSent("Windows не подтвердила событие мыши")
        return start

    def send_checked(self, data, flags):
        check = input_guard.get()
        if check is not None:
            check(quick=True)
        mark("input_started")
        return self.send(data, flags)

    def release(self):
        if not (self.left or self.right):
            return
        flags = (4 if self.left else 0) | (16 if self.right else 0)
        self.releasing = True
        try:
            try:
                self.send(0, flags)
            except InputSent:
                self.send(0, flags)
            self.left = self.right = False
        finally:
            self.releasing = False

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
        x0, y0, x1, y1 = pixel.box
        x, y = x0 + x, y0 + y
        require(x0 <= x < x1 and y0 <= y < y1, "Движение за пределы окна")
        if self.scroll:
            require(not (left or right), "Dexter предложил нажатие вместо прокрутки")
            direction = (self.scroll.group(1) or "").lower()
            require(not ticks or not direction or (ticks > 0) == (direction == "up"),
                    "Dexter предложил противоположное направление прокрутки")
        if self.press_limit == 2:
            require(not right and not ticks, "Dexter предложил другой жест вместо двойного клика")
            if self.left or (left and self.presses == 1):
                require((x, y) == self.double_origin, "Точка двойного клика изменилась")
        down_left = left and not self.left
        down_right = right and not self.right
        require(self.presses + int(down_left) + int(down_right) <= self.press_limit,
                "Dexter предложил лишнее нажатие")
        if self.press_limit == 2 and self.presses == 2 and not self.left:
            require(pixel.active(), "Управление остановлено")
            return
        if (x, y) == pixel.mouse and (left, right) == (self.left, self.right) and not ticks:
            require(pixel.active(), "Пользователь перехватил управление")
            return
        if (x, y) != pixel.mouse:
            self.check_position(x, y)
            self.send_checked((x, y), 0xC001)
            self.moves += 1
            self.held_moves += int(self.left or self.right)
            moved_to(x, y)
            pixel.mouse = x, y
        pressed_at = None
        flags = 0
        if left != self.left:
            flags |= 2 if left else 4
        if right != self.right:
            flags |= 8 if right else 16
        for data, event_flags in ((0, flags), (wheel_delta(ticks) if ticks else 0, 0x0800 if ticks else 0)):
            if not event_flags:
                continue
            self.check_position(x, y, verify=bool(event_flags & (2 | 8 | 0x0800)))
            if self.press_limit == 2 and down_left and self.presses == 1:
                require((perf_counter() - self.first_press) * 1000 < user.GetDoubleClickTime(),
                        "Истёк интервал двойного клика")
            sent_at = self.send_checked(data, event_flags)
            if event_flags & (2 | 8):
                pressed_at = sent_at
            if event_flags == 0x0800:
                self.scroll_ticks += abs(ticks)
            else:
                self.left, self.right = left, right
                self.presses += int(down_left) + int(down_right)
                self.right_presses += int(down_right)
            if self.first_press is None:
                self.first_press = sent_at
                if self.press_limit == 2:
                    self.double_origin = x, y
            mark("input")
        return pressed_at


def perform(window, vision, instruction, valid, *, cancel=None):
    require(environ.get("TABRIN_DEXTER") == "1", "Dexter отключён")
    from .dexter import GestureDexter
    from .dexter_stream import GestureAborted, GestureCancelled, GestureInvalidated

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
        mark("capture")
        capture_time += perf_counter() - tick
        return image

    if vision.gestures is None:
        vision.gestures = GestureDexter()
    output = MouseOutput(pixel, instruction)
    click = re.match(r"^(?:(right|left)[ -]?)?click\b", instruction, re.I)
    single_click = (click.group(1) or "left").lower() if click else None
    with NativeInput():
        initial_captured_at = perf_counter()
        image = capture()
        mark("prediction")
        sdk_start = perf_counter()
        try:
            with window_frames(window, pixel.box, valid, initial_captured_at) as access:
                if access is not None:
                    pixel.valid = access.available

                def active():
                    return valid() and (access is None or access.available())

                timing = vision.gestures.gesture(
                    image, gesture_instruction(instruction), stopped, 12, None, capture=capture, initial_captured_at=initial_captured_at,
                    fps=vision.stream_fps or 10, valid=active, emit=output.emit, single_click=single_click, cancel=cancel,
                )
            require(not (output.left or output.right), "Dexter не закончил жест")
            if output.press_limit == 2:
                require(output.presses == 2, "Dexter не завершил двойное нажатие")
            require(output.presses or output.scroll_ticks, "Dexter переместил курсор без нажатия или прокрутки")
            if not valid() or stopped.is_set():
                raise GestureCancelled()
            if cancel is not None and cancel.is_set():
                raise GestureAborted()
            if access is not None and access.revoked.is_set():
                raise GestureInvalidated()
            if output.presses == 1:
                mark_press_frame(timing)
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
                **{key: timing.get(key) for key in (
                    "stream_frames", "stream_fps", "press_frame_number", "press_frame_age_ms",
                    "connection_reused", "connection_before", "connection_after_wait", "connection_action",
                    "session_end_wait_ms", "session_end_wait_limit_ms",
                    "projection_ms", "command_wait_ms", "max_command_wait_ms",
                    "press_wait_ms", "release_wait_ms",
                )})
