from io import BytesIO
from os import environ
from threading import Event
from time import monotonic

from PIL import Image, ImageOps
from vla_client.screen import ScreenPoint
from vla_client.session import EndRule, FixedEndpoint, Phase, PointerHow, ThinSession
from vla_protocol import Platform, Rect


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

    def display_rects(self):
        return (DISPLAY,)

    def list_windows(self):
        return ()

    def position(self):
        return self.cursor

    def apply(self, command):
        if command.right_down or command.scroll_ticks:
            raise RuntimeError("Dexter предложил запрещённую кнопку или прокрутку")
        if command.left_down:
            if self.released or self.press and self.press != command.position:
                raise RuntimeError("Разрешён только одиночный клик без перетаскивания")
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
            self.session = ThinSession(
                FixedEndpoint(ENDPOINT, environ.get("DEXTER_SERVER_KEY")),
                self.pointer, self.frame, Platform.WINDOWS, "0.1.2",
            )
            self.session.open()
        while self.session.state().phase != Phase.READY:
            if self.session.state().phase in (Phase.FAILED, Phase.CLOSED):
                raise RuntimeError("Сервер Dexter недоступен")
            if monotonic() >= deadline or stop.wait(0.02):
                raise RuntimeError("Остановлено или истекло время подключения к Dexter")

    def locate(self, image, target, stop: Event, timeout, preview):
        deadline = monotonic() + timeout
        projection = Projection(image)
        try:
            self.ready(stop, deadline)
            if stop.is_set() or monotonic() >= deadline:
                raise RuntimeError("Поиск остановлен до отправки кадра")
            self.pointer.reset()
            self.frame.jpeg = projection.jpeg
            preview(projection.jpeg)
            end = self.session.play_pointer(
                "Click " + target, DISPLAY, deadline - monotonic(), stop, EndRule.STATUS
            )
            if end.how != PointerHow.COMPLETE or stop.is_set() or monotonic() > deadline:
                raise RuntimeError(f"Dexter не подтвердил действие ({end.how.value})")
            if not self.pointer.press or not self.pointer.released:
                raise RuntimeError("Dexter не предложил завершённый клик")
            return projection.original(self.pointer.press)
        except Exception as error:
            self.close()
            if isinstance(error, RuntimeError):
                raise
            raise RuntimeError("Ошибка связи с локальной моделью Dexter") from error
        finally:
            self.frame.stop()
