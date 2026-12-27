from io import BytesIO
from os import environ
from threading import Event, Lock, Thread
from time import perf_counter
from typing import Literal

from PIL import Image, ImageOps
from vla_client.screen import ScreenPoint
from vla_client.session import EndRule, FixedEndpoint, Phase, PointerHow
from vla_protocol import Platform, Rect

from .dexter_stream import GesturePointer, GestureSession, LiveFrames, StreamSession


DISPLAY = Rect(0, 0, 1366, 768)
ENDPOINT = "ws://127.0.0.1:8765/ws"


class Projection:
    def __init__(self, source):
        self.size = source.size
        fitted = ImageOps.contain(source, (DISPLAY.w, DISPLAY.h))
        self.width, self.height = fitted.size
        self.left = (DISPLAY.w - self.width) // 2
        self.top = (DISPLAY.h - self.height) // 2
        canvas = Image.new("RGB", (DISPLAY.w, DISPLAY.h), "#26282c")
        canvas.paste(fitted, (self.left, self.top))
        buffer = BytesIO()
        canvas.save(buffer, "JPEG", quality=88)
        self.jpeg = buffer.getvalue()

    def original(self, point):
        x, y = point.x - self.left, point.y - self.top
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise RuntimeError("Dexter указал точку вне снимка")
        return x * self.size[0] // self.width, y * self.size[1] // self.height


class VirtualPointer:
    def __init__(self):
        self.reset()

    def reset(self):
        self.cursor = ScreenPoint(DISPLAY.w // 2, DISPLAY.h // 2)
        self.press = None
        self.released = False
        self.first_command = None
        self.first_move = None
        self.first_press = None

    def display_rects(self):
        return (DISPLAY,)

    def list_windows(self):
        return ()

    def position(self):
        return self.cursor

    def apply(self, command):
        if self.first_command is None:
            self.first_command = perf_counter()
        if command.right_down or command.scroll_ticks:
            raise RuntimeError("Dexter предложил запрещённую кнопку или прокрутку")
        if self.first_move is None and self.cursor != command.position:
            self.first_move = perf_counter()
        if command.left_down:
            if self.released or self.press and self.press != command.position:
                raise RuntimeError("Разрешён только одиночный клик без перетаскивания")
            self.first_press = self.first_press or perf_counter()
            self.press = command.position
        elif self.press:
            self.released = True
        self.cursor = command.position

    def release_all(self):
        pass


class StaticFrame:
    def __init__(self):
        self.blank = Projection(Image.new("RGB", (DISPLAY.w, DISPLAY.h))).jpeg
        self.jpeg = self.blank

    def start(self, display):
        if display != DISPLAY:
            raise RuntimeError("Неподдерживаемый экран Dexter")

    def newest(self, rect):
        if rect != DISPLAY:
            raise RuntimeError("Изменились границы кадра Dexter")
        return self.jpeg

    def check(self):
        pass

    def restarts(self):
        return ()

    def stop(self):
        self.jpeg = self.blank


class Dexter:
    def __init__(self):
        self.pointer = VirtualPointer()
        self.frame = StaticFrame()
        self.session = None

    def close(self):
        session, self.session = self.session, None
        if session:
            session.close()

    def ready(self, stop, deadline):
        if self.session and self.session.state().phase == Phase.FAILED:
            self.close()
        if not self.session:
            self.session = StreamSession(
                FixedEndpoint(ENDPOINT, environ.get("DEXTER_SERVER_KEY")),
                self.pointer, self.frame, Platform.WINDOWS, "0.1.2",
            )
            self.session.open()
        while self.session.state().phase != Phase.READY:
            if self.session.state().phase in (Phase.FAILED, Phase.CLOSED):
                raise RuntimeError("Сервер Dexter недоступен")
            if perf_counter() >= deadline or stop.wait(0.02):
                raise RuntimeError("Остановлено или истекло время подключения к Dexter")

    def locate(self, image, target, stop: Event, timeout, preview, *, capture=None, fps=10, valid=None):
        started = perf_counter()
        deadline = started + timeout
        projection = Projection(image)
        encoded = perf_counter()
        stream = None
        try:
            self.ready(stop, deadline)
            if stop.is_set() or perf_counter() >= deadline:
                raise RuntimeError("Поиск остановлен до отправки кадра")
            self.pointer.reset()

            def action(cancel):
                return self.session.play_pointer(
                    "Click " + target, DISPLAY, deadline - perf_counter(), cancel, EndRule.STATUS
                )

            def next_frame():
                fresh = capture()
                if fresh.size != image.size:
                    raise RuntimeError("Размер кадра Dexter изменился")
                return fresh, Projection(fresh).jpeg

            sent = perf_counter()
            if capture is None:
                self.frame.jpeg = projection.jpeg
                preview(projection.jpeg)
                end = action(stop)
            else:
                stream = LiveFrames(DISPLAY, fps, preview, lambda: not stop.is_set() and perf_counter() < deadline and valid())
                stream.publish(image, projection.jpeg)
                end = stream.play(self.session, action, next_frame, stop, deadline)
            if end.how != PointerHow.COMPLETE or stop.is_set() or perf_counter() > deadline:
                raise RuntimeError(f"Dexter не подтвердил действие ({end.how.value})")
            if not self.pointer.press or not self.pointer.released:
                raise RuntimeError("Dexter не предложил завершённый клик")
            self.timing = {
                "jpeg_ms": round((encoded - started) * 1000, 1),
                "ready_ms": round((sent - encoded) * 1000, 1),
                "first_command_ms": round((self.pointer.first_command - sent) * 1000, 1),
                "first_move_ms": round((self.pointer.first_move - sent) * 1000, 1) if self.pointer.first_move else None,
                "virtual_press_ms": round((self.pointer.first_press - sent) * 1000, 1),
                "prediction_ms": round((perf_counter() - sent) * 1000, 1),
            }
            point = projection.original(self.pointer.press)
            if stream:
                self.timing.update(stream.metrics())
                if stream.reference is None:
                    raise RuntimeError("Нет исходного кадра для проверки решения Dexter")
                return point, stream.reference
            return point
        except Exception as error:
            self.close()
            if isinstance(error, RuntimeError):
                raise
            raise RuntimeError("Ошибка связи с локальной моделью Dexter") from error
        finally:
            if stream:
                stream.clear()
            self.frame.stop()


class GestureDexter:
    def __init__(self):
        self.session = None
        self.busy = Lock()

    def close(self):
        session, self.session = self.session, None
        if session is not None:
            session.desktop.stop()
            Thread(target=session.close, name="dexter-disconnect", daemon=True).start()

    def gesture(
        self, image, instruction, stop, timeout, preview, *, capture, fps, valid, emit,
        single_click: Literal["left", "right"] | None = None,
    ):
        if single_click not in (None, "left", "right"):
            raise ValueError("Для одиночного клика укажите left или right")
        if not self.busy.acquire(blocking=False):
            raise RuntimeError("Уже выполняется жест Dexter")
        try:
            return self._gesture(image, instruction, stop, timeout, preview, capture, fps, valid, emit, single_click)
        except BaseException:
            self.close()
            raise
        finally:
            self.busy.release()

    def _ready(self, pointer, stop, deadline, check):
        if self.session is not None and self.session.state().phase != Phase.READY:
            self.close()
        if self.session is None:
            self.session = GestureSession(
                FixedEndpoint(ENDPOINT, environ.get("DEXTER_SERVER_KEY")),
                pointer, StaticFrame(), Platform.WINDOWS, "0.1.2",
            )
            self.session.open()
        else:
            self.session.desktop = pointer
        session = self.session
        while session.state().phase != Phase.READY:
            if session.state().phase in (Phase.FAILED, Phase.CLOSED):
                raise RuntimeError("Сервер Dexter недоступен")
            check()
            stop.wait(min(.02, max(0, deadline - perf_counter())))
        return session

    def _gesture(self, image, instruction, stop, timeout, preview, capture, fps, valid, emit, single_click):
        started = perf_counter()
        deadline = started + timeout
        if not instruction.strip() or not 0 < fps < float("inf"):
            raise ValueError("Нужны инструкция и положительная частота кадров")
        rule = EndRule.STATUS if single_click is None else EndRule.RELEASE
        pointer = GesturePointer(DISPLAY, end_rule=rule)
        size = image.size

        def active():
            return not stop.is_set() and not pointer.cancel.is_set() and perf_counter() < deadline

        def check():
            if not active() or not valid() or not active():
                raise RuntimeError("Жест Dexter остановлен или истекло время")

        check()
        session = self._ready(pointer, stop, deadline, check)

        def check_play():
            check()
            if session.state().phase != Phase.READY:
                raise RuntimeError("Связь с Dexter прервана, повтор жеста отключён")

        def publish(fresh, captured_at):
            check_play()
            if fresh.size != size:
                raise RuntimeError("Размер кадра Dexter изменился")
            projected = Projection(fresh)
            check_play()
            if not pointer.result.done():
                frame = stream.publish(fresh, projected.jpeg, captured_at=captured_at)
                if preview and frame.change_number == frame.number:
                    preview(frame.jpeg)
            return projected

        check_play()
        ready = perf_counter()
        interval = 1 / fps
        stream = LiveFrames(DISPLAY, fps, None, active)
        session.stream = stream
        try:
            if ready - started >= interval:
                started_frame = perf_counter()
                image = capture()
            else:
                started_frame = started
            encoding = perf_counter()
            projection = publish(image, started_frame)
            encoded = perf_counter()
            check_play()
            sent = perf_counter()
            pointer.start(session, instruction, deadline)
            due = sent + interval
            count = 0
            first = None
            held = False
            pressed_at = None
            while not pointer.result.done():
                check_play()
                now = perf_counter()
                command = pointer.receive(max(0, min(.02, due - now, deadline - now)))
                if command is not None:
                    check_play()
                    x, y = projection.original(command.position)
                    if single_click is not None:
                        other_down = command.right_down if single_click == "left" else command.left_down
                        if other_down or command.scroll_ticks:
                            raise RuntimeError("Dexter предложил другую кнопку или прокрутку")
                        if pressed_at is not None and (not held or pressed_at != (x, y)):
                            raise RuntimeError("Dexter предложил повтор или перетаскивание вместо одиночного клика")
                    if first is None:
                        first = perf_counter()
                    emit(x, y, command.left_down, command.right_down, command.scroll_ticks)
                    count += 1
                    held = command.left_down or command.right_down
                    if held and pressed_at is None:
                        pressed_at = x, y
                    check_play()
                    pointer.acknowledge()
                if not pointer.result.done() and perf_counter() >= due:
                    check_play()
                    captured_at = perf_counter()
                    publish(capture(), captured_at)
                    due = captured_at + interval
            end = pointer.result.result()
            check_play()
            expected = PointerHow.COMPLETE if single_click is None else PointerHow.RELEASED
            if end.how != expected:
                raise RuntimeError(f"Dexter не подтвердил жест ({end.how.value})")
            if single_click is not None and pressed_at is None:
                raise RuntimeError("Dexter не нажал ожидаемую кнопку")
            if not count or held:
                raise RuntimeError("Dexter не завершил жест или не отпустил кнопку")
            return dict(
                stream.metrics(), commands=count, end_rule=rule.value, pointer_how=end.how.value,
                ready_ms=round((ready - started) * 1000, 1),
                initial_frame_ms=round((encoded - encoding) * 1000, 1), first_command_ms=round((first - sent) * 1000, 1),
                prediction_ms=round((perf_counter() - sent) * 1000, 1),
            )
        finally:
            pointer.stop()
            session.stream = None
            stream.clear()
