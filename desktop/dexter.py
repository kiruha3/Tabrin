from io import BytesIO
from os import environ
from threading import Event, Lock, Thread
from time import perf_counter
from typing import Literal
from weakref import ref

from PIL import Image, ImageOps
from vla_client.screen import ScreenPoint
from vla_client.session import EndRule, FixedEndpoint, Phase, PointerHow
from vla_protocol import Platform, Rect

from . import sky_frame_access
from .sky_frames import FrameSource
from .dexter_stream import (
    GestureAborted, GestureCancelled, GestureInvalidated, GesturePointer, GestureSession, GestureTimeout,
    LiveFrames, LocateInvalidated, LocateStopped, LocateTimeout, StreamSession,
)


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


class FrameEncoder:
    def __init__(self):
        binding = sky_frame_access.current.get()
        self.observed = sky_frame_access.observer()
        self.revoked = binding[0].revoked if binding else None
        self.projection = None
        self.source = None
        self.captured_at = None
        if binding:
            access, self.captured_at = binding
            self.source = FrameSource(access.scope, access.active_scope, encode=self.project)

    def project(self, image):
        self.projection = Projection(image)
        return self.projection.jpeg

    def encode(self, image):
        return self.source.encode(image) if self.source else self.project(image)

    def close(self):
        if self.source:
            self.source.revoke()
        self.projection = None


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
        self.stop()

    def start(self, display):
        if display != DISPLAY:
            raise RuntimeError("Неподдерживаемый экран Dexter")

    def newest(self, rect):
        if rect != DISPLAY:
            raise RuntimeError("Изменились границы кадра Dexter")
        encoder = self.encoder
        if encoder and encoder.source:
            frame = encoder.source.latest()
            if not frame:
                raise RuntimeError("Нет кадра для Dexter")
            if not self.reported:
                if encoder.observed:
                    encoder.observed(frame)
                self.notify(frame.jpeg)
            encoder.source.check()
            return frame.jpeg
        self.notify(self.jpeg)
        return self.jpeg

    def notify(self, jpeg):
        if not self.reported and self.preview:
            self.preview(jpeg)
        self.reported = True

    def check(self):
        pass

    def restarts(self):
        return ()

    def stop(self):
        self.jpeg = self.blank
        self.encoder = None
        self.reported = False
        self.preview = None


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
            remaining = deadline - perf_counter()
            if stop.is_set():
                raise LocateStopped()
            if remaining <= 0:
                raise LocateTimeout()
            if stop.wait(min(.02, remaining)):
                raise LocateStopped()

    def locate(self, image, target, stop: Event, timeout, preview, *, capture=None, fps=10, valid=None):
        started = perf_counter()
        deadline = started + timeout
        encoder = FrameEncoder()
        stream = None

        def remaining():
            left = deadline - perf_counter()
            if stop.is_set():
                raise LocateStopped()
            if not left > 0:
                raise LocateTimeout()
            return left

        def access_allowed():
            if valid is None or not valid():
                raise LocateInvalidated()
            return True

        try:
            remaining()
            initial = encoder.encode(image)
            projection = encoder.projection
            encoded = perf_counter()
            remaining()
            self.ready(stop, deadline)
            remaining()
            self.pointer.reset()

            def action(cancel):
                return self.session.play_pointer(
                    "Click " + target, DISPLAY, remaining(), cancel, EndRule.STATUS
                )

            def next_frame():
                fresh = capture()
                if fresh.size != image.size:
                    raise RuntimeError("Размер кадра Dexter изменился")
                remaining()
                return fresh, encoder.encode(fresh)

            sent = perf_counter()
            if capture is None:
                if encoder.source:
                    encoder.source.publish(image, initial, captured_at=encoder.captured_at)
                    self.frame.encoder = encoder
                self.frame.jpeg = initial
                self.frame.preview = preview
                end = action(stop)
            else:
                stream = LiveFrames(DISPLAY, fps, preview, access_allowed, source=encoder.source,
                                    on_observed=encoder.observed, guard=remaining)
                stream.publish(image, initial, captured_at=encoder.captured_at)
                end = stream.play(self.session, action, next_frame, stop, deadline)
            if end.how == PointerHow.STOPPED:
                raise LocateStopped()
            remaining()
            if end.how == PointerHow.TIMED_OUT:
                raise LocateTimeout()
            if end.how != PointerHow.COMPLETE:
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
                if encoder.source is not None:
                    access_allowed()
                reference = stream.reference
                if reference is None:
                    raise RuntimeError("Нет исходного кадра для проверки решения Dexter")
                remaining()
                return point, reference
            remaining()
            return point
        except Exception as error:
            self.close()
            if isinstance(error, LocateStopped):
                raise
            if stop.is_set():
                raise LocateStopped() from error
            source = stream.source if stream is not None else encoder.source
            try:
                if isinstance(error, LocateTimeout):
                    if valid is not None:
                        access_allowed()
                    if source is not None:
                        source.check()
                elif source is not None:
                    source._require_active()
            except RuntimeError as revoked:
                if stop.is_set():
                    raise LocateStopped() from revoked
                raise LocateInvalidated() from revoked
            if stop.is_set():
                raise LocateStopped() from error
            if isinstance(error, RuntimeError):
                raise
            raise RuntimeError("Ошибка связи с локальной моделью Dexter") from error
        finally:
            if stream:
                stream.clear()
            self.frame.stop()
            encoder.close()


def session_end_wait_ms():
    value = environ.get("TABRIN_DEXTER_END_WAIT_MS", "")
    if not value.isascii() or not value.isdecimal() or len(value) > 3:
        return 0
    return min(int(value), 250)


class GestureDexter:
    SINGLE_CLICK_HOLD_S = 1.0

    def __init__(self):
        self.session = None
        self._last_link = None
        self._close_token = object()
        self.busy = Lock()

    def close(self):
        self._close_token = object()
        self._disconnect()

    def _disconnect(self):
        session, self.session = self.session, None
        self._last_link = None
        if session is not None:
            session.desktop.stop()
            Thread(target=session.close, name="dexter-disconnect", daemon=True).start()

    def can_reuse(self):
        if not self.busy.acquire(blocking=False):
            return False
        try:
            session = self.session
            return session is not None and session.idle()
        finally:
            self.busy.release()

    def gesture(
        self, image, instruction, stop, timeout, preview, *, capture, fps, valid, emit,
        single_click: Literal["left", "right"] | None = None, initial_captured_at: float | None = None, cancel=None,
    ):
        if single_click not in (None, "left", "right"):
            raise ValueError("Для одиночного клика укажите left или right")
        if not self.busy.acquire(blocking=False):
            raise RuntimeError("Уже выполняется жест Dexter")
        try:
            return self._gesture(
                image, instruction, stop, timeout, preview, capture, fps, valid, emit, single_click, initial_captured_at, cancel,
            )
        except BaseException:
            self.close()
            raise
        finally:
            self.busy.release()

    def _ready(self, pointer, stop, deadline, check):
        previous = self.session
        link = self._last_link() if self._last_link else None
        limit = session_end_wait_ms()

        def previous_state():
            if previous is None:
                return "none"
            if previous is not self.session:
                raise GestureCancelled()
            state = previous.reuse_state()
            if state in ("idle", "pending_release_end") and (link is None or previous.link is not link):
                return "link_changed"
            return state

        before = state = previous_state()
        waited = 0.
        if limit and state == "pending_release_end":
            start = perf_counter()
            until = min(deadline, start + limit / 1000)
            while True:
                check()
                state = previous_state()
                remaining = until - perf_counter()
                if state != "pending_release_end" or remaining <= 0:
                    break
                stop.wait(min(.005, remaining))
            waited = perf_counter() - start

        if state == "idle" and previous.idle() and previous.link is link:
            session = previous
            session.desktop = pointer
            action = "reuse_after_end" if before == "pending_release_end" else "reuse"
        else:
            if previous is not None:
                self._disconnect()
                check()
            session = GestureSession(
                FixedEndpoint(ENDPOINT, environ.get("DEXTER_SERVER_KEY")),
                pointer, StaticFrame(), Platform.WINDOWS, "0.1.2",
            )
            self.session = session
            session.open()
            action = "reopen" if previous is not None else "open"
        while session.state().phase != Phase.READY:
            if session.state().phase in (Phase.FAILED, Phase.CLOSED):
                raise RuntimeError("Сервер Dexter недоступен")
            check()
            stop.wait(min(.02, max(0, deadline - perf_counter())))
        ready_link = session.link
        if ready_link is None or (session is previous and ready_link is not link):
            raise RuntimeError("Соединение Dexter не готово к новому жесту")
        return session, ready_link, dict(
            connection_before=before, connection_after_wait=state, connection_action=action,
            session_end_wait_ms=round(waited * 1000, 3), session_end_wait_limit_ms=limit,
        )

    def _gesture(
        self, image, instruction, stop, timeout, preview, capture, fps, valid, emit, single_click, initial_captured_at, cancel,
    ):
        from .sky_gesture import input_guard

        close_token = self._close_token
        started = perf_counter()
        deadline = started + timeout
        if not instruction.strip() or not 0 < fps < float("inf"):
            raise ValueError("Нужны инструкция и положительная частота кадров")
        rule = EndRule.STATUS if single_click is None else EndRule.RELEASE
        pointer = GesturePointer(DISPLAY, end_rule=rule)
        size = image.size
        projection_time = 0.0
        hold_until = None

        def check_stop():
            if (stop.is_set() or pointer.cancel.is_set() or self._close_token is not close_token
                    or (session is not None and self.session is not session)):
                raise GestureCancelled()

        def check_access(*, recovering=False):
            check_stop()
            allowed = valid()
            check_stop()
            if not allowed:
                raise GestureInvalidated()
            source = encoder.source if recovering else stream.source
            if source is not None:
                try:
                    source.check()
                except (GestureTimeout, GestureCancelled):
                    raise
                except RuntimeError as error:
                    check_stop()
                    raise GestureInvalidated() from error
                check_stop()
            if cancel is not None and cancel.is_set():
                raise GestureAborted()

        def check_deadline():
            now = perf_counter()
            check_stop()
            if not now < deadline:
                raise GestureTimeout()

        def stream_active():
            check_deadline()
            return True

        def check():
            check_access()
            check_deadline()

        def check_play():
            check()
            if hold_until is not None and perf_counter() >= hold_until:
                raise RuntimeError("Dexter не отпустил кнопку одиночного клика вовремя")
            if (session.state().phase != Phase.READY or session.link is not link
                    or link is None or link.connection.closed is not None):
                raise RuntimeError("Связь с Dexter прервана, повтор жеста отключён")

        def check_input(*, quick):
            if not quick:
                check_play()
            check_deadline()
            source = stream.source
            if source is None or (encoder.revoked is not None and encoder.revoked.is_set()):
                raise GestureInvalidated()
            try:
                source._require_active()
            except RuntimeError as error:
                raise GestureInvalidated() from error
            if cancel is not None and cancel.is_set():
                check_access()

        def publish(fresh, captured_at):
            nonlocal projection_time
            before = perf_counter()
            jpeg = encoder.encode(fresh)
            projection_time += perf_counter() - before
            check_play()
            if not pointer.result.done():
                frame = stream.publish(fresh, jpeg, captured_at=captured_at)
                if preview and encoder.source is None and frame.change_number == frame.number:
                    preview(frame.jpeg)
            return encoder.projection

        def next_image():
            fresh = capture()
            check_play()
            if fresh.size != size:
                raise RuntimeError("Размер кадра Dexter изменился")
            return fresh

        interval = 1 / fps
        encoder = FrameEncoder()
        stream = LiveFrames(DISPLAY, fps, preview if encoder.source else None, stream_active,
                            source=encoder.source, on_observed=encoder.observed)
        session = None
        try:
            check()
            session, link, connection_metrics = self._ready(pointer, stop, deadline, check)
            reused = self._last_link is not None and self._last_link() is link
            check_play()
            ready = perf_counter()
            waited = connection_metrics["session_end_wait_ms"] > 0
            frame_start = initial_captured_at if waited and initial_captured_at is not None else started
            if ready - min(started, frame_start) >= interval:
                initial_captured_at = perf_counter()
                image = next_image()
            encoding = perf_counter()
            projection = publish(image, started if initial_captured_at is None else initial_captured_at)
            encoded = perf_counter()
            check_play()
            if not session.idle() or session.link is not link:
                raise RuntimeError("Соединение Dexter не готово к новому жесту")
            session.stream = stream
            sent = perf_counter()
            pointer.start(session, instruction, deadline)
            due = sent + interval
            count = 0
            first = None
            held = False
            pressed_at = press_time = None
            wait_total = wait_max = 0.0
            press_wait_ms = release_wait_ms = None
            staged = None
            while not pointer.result.done():
                check_play()
                now = perf_counter()
                wake = min(deadline, now + .02)
                if single_click is None or pressed_at is None:
                    wake = min(wake, due)
                elif hold_until is not None:
                    wake = min(wake, hold_until)
                command = pointer.receive(max(0, wake - now))
                if command is not None:
                    check_play()
                    x, y = projection.original(command.position)
                    if single_click is not None:
                        other_down = command.right_down if single_click == "left" else command.left_down
                        if other_down or command.scroll_ticks:
                            raise RuntimeError("Dexter предложил другую кнопку или прокрутку")
                        if pressed_at is not None and (not held or pressed_at != (x, y)):
                            raise RuntimeError("Dexter предложил повтор или перетаскивание вместо одиночного клика")
                    before_emit = perf_counter()
                    token = input_guard.set(check_input)
                    try:
                        sent_at = emit(x, y, command.left_down, command.right_down, command.scroll_ticks)
                    finally:
                        input_guard.reset(token)
                    wait = before_emit - pointer.pending_at
                    wait_total += wait
                    wait_max = max(wait_max, wait)
                    if first is None:
                        first = before_emit
                    count += 1
                    down = command.left_down or command.right_down
                    if down and pressed_at is None:
                        pressed_at = x, y
                        after_emit = perf_counter()
                        if type(sent_at) is float and before_emit <= sent_at <= after_emit:
                            press_time = sent_at
                        press_wait_ms = round(wait * 1000, 3)
                        if single_click is not None:
                            hold_until = (press_time if press_time is not None else after_emit) + self.SINGLE_CLICK_HOLD_S
                            staged = None
                    if held and not down and release_wait_ms is None:
                        release_wait_ms = round(wait * 1000, 3)
                        hold_until = None
                    held = down
                    check_play()
                    pointer.acknowledge()
                if single_click is not None and pressed_at is not None:
                    continue
                if pointer.result.done() or perf_counter() < due:
                    continue
                check_play()
                if staged is None:
                    if single_click and pointer.prioritizes_input(perf_counter() >= due + interval):
                        continue
                    captured_at = perf_counter()
                    staged = next_image()
                if single_click and pointer.prioritizes_input(perf_counter() >= due + interval):
                    continue
                if not pointer.result.done():
                    publish(staged, captured_at)
                staged = None
                due = captured_at + interval
            end = pointer.result.result()
            if end.how == PointerHow.STOPPED:
                raise GestureCancelled()
            check_play()
            if end.how == PointerHow.TIMED_OUT:
                raise GestureTimeout()
            expected = PointerHow.COMPLETE if single_click is None else PointerHow.RELEASED
            if end.how != expected:
                raise RuntimeError(f"Dexter не подтвердил жест ({end.how.value})")
            if single_click is not None and pressed_at is None:
                raise RuntimeError("Dexter не нажал ожидаемую кнопку")
            if not count or held:
                raise RuntimeError("Dexter не завершил жест или не отпустил кнопку")
            self._last_link = ref(link)
            metrics = stream.metrics()
            metrics.update(connection_metrics)
            age_ms = None
            if (press_time is not None and stream.press_captured_at is not None
                    and (metrics["press_frame_number"] != 1 or initial_captured_at is not None)):
                age_ms = round((press_time - stream.press_captured_at) * 1000, 3)
            return dict(
                metrics, commands=count, end_rule=rule.value, pointer_how=end.how.value,
                connection_reused=reused, projection_ms=round(projection_time * 1000, 3),
                command_wait_ms=round(wait_total * 1000, 3), max_command_wait_ms=round(wait_max * 1000, 3),
                press_wait_ms=press_wait_ms, release_wait_ms=release_wait_ms, press_frame_age_ms=age_ms,
                ready_ms=round((ready - started) * 1000, 1),
                initial_frame_ms=round((encoded - encoding) * 1000, 1), first_command_ms=round((first - sent) * 1000, 1),
                prediction_ms=round((perf_counter() - sent) * 1000, 1),
            )
        except GestureTimeout:
            check_access(recovering=True)
            raise
        finally:
            pointer.stop()
            if session is not None and session.stream is stream:
                session.stream = None
            stream.clear()
            encoder.close()
