from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from math import isfinite
from threading import Lock
from time import perf_counter
from weakref import ref


@dataclass(frozen=True, slots=True)
class FrameScope:
    version: int | str
    box: tuple[int, int, int, int]
    scale: float = 1.0
    area: tuple[int, int, int, int] | None = None
    monitor: str | None = None

    def __post_init__(self):
        if type(self.version) not in (int, str):
            raise ValueError("Нужна версия доступа")
        if self.monitor is not None and (not isinstance(self.monitor, str) or not self.monitor):
            raise ValueError("Нужен идентификатор монитора")
        for rect in (self.box, self.area):
            if rect is not None and (not isinstance(rect, tuple) or any(type(n) is not int for n in rect)):
                raise ValueError("Нужен кортеж целых координат")
        left, top, right, bottom = self.box
        x, y, w, h = self.area if self.area is not None else (0, 0, right - left, bottom - top)
        if not (0 <= x < x + w <= right - left and 0 <= y < y + h <= bottom - top):
            raise ValueError("Область вне границ кадра")
        if not isfinite(self.scale) or self.scale <= 0:
            raise ValueError("Недопустимый масштаб")

    @property
    def size(self):
        if self.area is not None:
            return self.area[2:]
        left, top, right, bottom = self.box
        return right - left, bottom - top


@dataclass(frozen=True, slots=True, eq=False)
class Frame:
    number: int
    captured_at: float
    scope: FrameScope
    image: object = field(repr=False)
    jpeg: bytes = field(repr=False)
    change_number: int

    @property
    def byte_size(self):
        width, height = self.scope.size
        return width * height * 4 + len(self.jpeg)

    @property
    def age_ms(self):
        return (perf_counter() - self.captured_at) * 1000


class FrameSource:
    def __init__(
        self, scope: FrameScope, current: Callable[[], FrameScope | None], *,
        max_frames=32, max_bytes=52 * 1024 * 1024, encode=None,
    ):
        if not isinstance(scope, FrameScope):
            raise ValueError("Нужны действующие границы и версия доступа")
        if any(type(n) is not int or n < 1 for n in (max_frames, max_bytes)):
            raise ValueError("Нужны положительные целые лимиты кадров и байт")
        self.scope = scope
        self.max_frames = max_frames
        self.max_bytes = max_bytes
        self._current = current
        self._encode = encode
        self._encoded_number = 0
        self._pending = None
        self._lock = Lock()
        self._frames = OrderedDict()
        self._number = self._bytes = 0

    def revoke(self):
        with self._lock:
            self._current = self._encode = self._pending = None
            self._frames.clear()
            self._bytes = 0

    def check(self):
        current = self._current
        try:
            if current is None or current() != self.scope:
                raise RuntimeError("Доступ отозван или изменилась геометрия кадра")
        except Exception:
            self.revoke()
            raise
        self._require_active()

    def _require_active(self):
        if self._current is None:
            raise RuntimeError("Доступ к кадрам отозван")

    def capture(self, masked_capture):
        self.check()
        if self._encode is None:
            raise RuntimeError("Для захвата нужен кодировщик JPEG")
        captured_at = perf_counter()
        try:
            image = masked_capture()
            if image.mode != "RGB" or image.size != self.scope.size:
                raise RuntimeError("Нужен RGB-снимок разрешённой области")
        except Exception:
            self.revoke()
            raise
        return self.publish(image, self.encode(image), captured_at=captured_at)

    def encode(self, image) -> bytes:
        from PIL import Image, ImageChops

        self.check()
        if (image.width, image.height) != self.scope.size:
            self.revoke()
            raise RuntimeError("Размер снимка не соответствует области")
        with self._lock:
            self._require_active()
            encode = self._encode
            if encode is None:
                raise RuntimeError("Для захвата нужен кодировщик JPEG")
            previous = self._frames.get(self._number) if self._encoded_number == self._number else None
            self._pending = None
        rgb = isinstance(image, Image.Image) and image.mode == "RGB"
        same = False
        if (
            rgb and previous and image is not previous.image
            and previous.image.mode == "RGB" and previous.image.size == image.size
        ):
            try:
                same = ImageChops.difference(image, previous.image).getbbox() is None
            except (TypeError, ValueError, OSError, RuntimeError):
                same = False
        self._require_active()
        jpeg = previous.jpeg if same else encode(image)
        self.check()
        if not isinstance(jpeg, bytes) or not jpeg:
            raise ValueError("Нужен готовый JPEG")
        with self._lock:
            self._require_active()
            if rgb and len(jpeg) <= self.max_bytes:
                self._pending = ref(image), jpeg
            return jpeg

    def publish(self, image, jpeg: bytes, *, captured_at=None):
        self.check()
        if (image.width, image.height) != self.scope.size:
            self.revoke()
            raise RuntimeError("Размер снимка не соответствует области")
        with self._lock:
            self._require_active()
            pending, self._pending = self._pending, None
            if not isinstance(jpeg, bytes) or not jpeg:
                raise ValueError("Нужен готовый JPEG")
            now = perf_counter()
            if captured_at is None:
                captured_at = now
            if not isfinite(captured_at) or captured_at > now:
                raise ValueError("Недопустимое время снимка")
            previous = self._frames.get(self._number)
            if previous and captured_at < previous.captured_at:
                return None
            number = self._number + 1
            encoded = pending and pending[0]() is image and pending[1] is jpeg
            change_number = number
            if previous and jpeg == previous.jpeg:
                jpeg = previous.jpeg
                change_number = previous.change_number
            frame = Frame(number, captured_at, self.scope, image, jpeg, change_number)
            if frame.byte_size > self.max_bytes:
                raise RuntimeError("Кадр превышает лимит памяти")
            while len(self._frames) >= self.max_frames or self._bytes + frame.byte_size > self.max_bytes:
                self._bytes -= self._frames.popitem(last=False)[1].byte_size
            self._frames[number] = frame
            self._number = number
            self._encoded_number = number if encoded else 0
            self._bytes += frame.byte_size
            return frame

    def latest(self, *, after=0, max_age_ms=None):
        self.check()
        with self._lock:
            self._require_active()
            frame = self._frames.get(self._number)
            if frame is None or frame.number <= after:
                return None
            return frame if max_age_ms is None or frame.age_ms <= max_age_ms else None

    def get(self, number, *, max_age_ms=None):
        self.check()
        with self._lock:
            self._require_active()
            frame = self._frames.get(number)
            return frame if frame is None or max_age_ms is None or frame.age_ms <= max_age_ms else None

    @property
    def oldest_number(self):
        with self._lock:
            return self._number - len(self._frames) + 1

    def usage(self):
        with self._lock:
            return {"frames": len(self._frames), "bytes": self._bytes}
