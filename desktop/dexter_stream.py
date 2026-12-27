from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from threading import Condition, Event, Thread
from time import perf_counter

from vla_client.screen import ScreenPoint
from vla_client.session import EndRule, StepPlayer, ThinSession

from .sky_frames import FrameScope, FrameSource


class StreamSession(ThinSession):
    stream = None

    def new_play(self, *args, **kwargs):
        play = super().new_play(*args, **kwargs)
        if self.stream is not None:
            self.stream.reset_play()
            play.frames = self.stream
            play.player = StreamPlayer(play, self.stream)
        return play


class GestureSession(StreamSession):
    def require_replay(self, dropped, stopped, deadline, *, replayed):
        raise RuntimeError("Связь с Dexter прервана, повтор жеста отключён")


class GesturePointer:
    def __init__(self, display, *, end_rule=EndRule.STATUS):
        self.display = display
        self.end_rule = end_rule
        self.cursor = ScreenPoint(display.w // 2, display.h // 2)
        self.press = None
        self.changed = Condition()
        self.pending = None
        self.cancel = Event()
        self.result = Future()

    def display_rects(self):
        return (self.display,)

    def list_windows(self):
        return ()

    def position(self):
        return self.cursor

    def apply(self, command):
        with self.changed:
            if self.cancel.is_set() or self.result.done() or self.pending is not None:
                raise RuntimeError("Жест Dexter остановлен или занят")
            self.pending = command
            self.changed.notify_all()
            self.changed.wait_for(lambda: self.pending is None or self.cancel.is_set())
            if self.cancel.is_set():
                raise RuntimeError("Жест Dexter остановлен")
            self.cursor = command.position
            if self.press is None and (command.left_down or command.right_down):
                self.press = self.cursor

    def release_all(self):
        pass

    def start(self, session, instruction, deadline):
        Thread(target=self._play, args=(session, instruction, deadline), name="dexter-gesture", daemon=True).start()

    def _play(self, session, instruction, deadline):
        try:
            remaining = deadline - perf_counter()
            if remaining <= 0 or self.cancel.is_set():
                raise RuntimeError("Жест Dexter остановлен до начала")
            end = session.play_pointer(instruction, self.display, remaining, self.cancel, self.end_rule)
            self.result.set_result(end)
        except BaseException as error:
            self.result.set_exception(error)
        finally:
            with self.changed:
                self.changed.notify_all()

    def receive(self, timeout):
        with self.changed:
            self.changed.wait_for(
                lambda: self.pending is not None or self.result.done() or self.cancel.is_set(), timeout
            )
            return self.pending

    def acknowledge(self):
        with self.changed:
            self.pending = None
            self.changed.notify_all()

    def stop(self):
        with self.changed:
            self.cancel.set()
            self.pending = None
            self.changed.notify_all()


class StreamPlayer(StepPlayer):
    def __init__(self, play, stream):
        super().__init__(play.config, play.capture_rect, play.desktop, play.end_rule)
        self.stream = stream

    def observe(self, frame, position):
        sample = super().observe(frame, position)
        self.stream.observation = frame, sample.request
        return sample

    def take_step(self, message, frame):
        self.stream.note_read(message.read_frame_id)
        return super().take_step(message, frame)

    def plan(self, frame):
        self.playing_frame = frame
        return super().plan(frame)

    def execute(self, intent):
        super().execute(intent)
        if self.mouse.press is not None and self.stream.press_id is None:
            step = next(s for s in self.steps if s.start <= self.playing_frame < s.end)
            self.stream.press_id = step.source.read_frame_id


class LiveFrames:
    def __init__(self, display, fps, preview, valid, *, source=None, preview_fps=None):
        self.display = display
        self.fps = fps
        self.preview = preview
        self.preview_fps = preview_fps
        self.valid = valid
        self.source = source
        self._owns_source = source is None
        self.reset_play()

    def reset_play(self):
        self.last_number = self.last_change = self.preview_change = 0
        self.preview_due = 0
        self.captures = self.observations = self.changes = self.skipped = 0
        self.first = self.last = self.last_age_ms = None
        self.requests = {}
        self.recent = deque()
        self._decisions = {}
        self.read_ids = []
        self.press_id = None

    @property
    def latest(self):
        frame = self.source.latest() if self.source else None
        return (frame.image, frame.jpeg) if frame else None

    @property
    def previous(self):
        frame = self.source.get(self.last_number) if self.last_number else None
        return frame.jpeg if frame else None

    def _decision_image(self, frame_id):
        number = self._decisions.get(frame_id)
        frame = self.source.get(number) if number is not None else None
        return frame.image if frame else None

    @property
    def decisions(self):
        return {key: self._decision_image(key) for key in self._decisions}

    @property
    def reference(self):
        return self._decision_image(self.press_id)

    def publish(self, image, jpeg, *, captured_at=None):
        if self.source is None:
            if self.valid is None:
                raise RuntimeError("Поток остановлен")
            scope = FrameScope(0, (0, 0, image.width, image.height))
            valid = self.valid
            self.source = FrameSource(scope, lambda: scope if valid() else None)
        return self.source.publish(image, jpeg, captured_at=captured_at)

    def newest(self, rect):
        if rect != self.display or self.source is None or (not self._owns_source and not self.valid()):
            raise RuntimeError("Поток остановлен или изменились границы кадра")
        frame = self.source.latest()
        if frame is None:
            raise RuntimeError("Нет кадра для Dexter")
        self._observe(frame)
        self._preview(frame)
        return frame.jpeg

    def _observe(self, frame):
        frame_id, request = self.observation
        self.observations += 1
        self.last_age_ms = round(frame.age_ms, 1)
        if request and self.press_id is None:
            if len(self.requests) == 2:
                del self.requests[next(iter(self.requests))]
            self.requests[frame_id] = frame.number
        if frame.number == self.last_number:
            return
        if self.press_id is None:
            oldest = self.source.oldest_number
            while self.recent and self.recent[0][1] < oldest:
                self.recent.popleft()
            self.recent.append((frame_id, frame.number))
        self.captures += 1
        self.last = perf_counter()
        if self.first is None:
            self.first = self.last
        else:
            self.skipped += frame.number - self.last_number - 1
            if frame.change_number != self.last_change:
                self.changes += 1
        self.last_number = frame.number
        self.last_change = frame.change_number

    def _preview(self, frame):
        if not self.preview or self.preview_fps == 0 or frame.change_number == self.preview_change:
            return
        now = perf_counter()
        if now < self.preview_due:
            return
        self.preview(frame.jpeg)
        self.source.check()
        self.preview_change = frame.change_number
        if self.preview_fps:
            self.preview_due = now + 1 / self.preview_fps

    def note_read(self, frame_id):
        self.read_ids.append(frame_id)
        if self.press_id is not None:
            return
        number = self.requests.get(frame_id)
        if number is None:
            number = next((n for first, n in reversed(self.recent) if first <= frame_id), None)
        if len(self._decisions) == 2:
            del self._decisions[next(iter(self._decisions))]
        self._decisions[frame_id] = number

    def restarts(self):
        return ()

    def metrics(self):
        duration = self.last - self.first if self.captures > 1 else 0
        return {
            "stream": True,
            "fps_limit": self.fps,
            "stream_frames": self.captures,
            "stream_changes": self.changes,
            "stream_skipped": self.skipped,
            "stream_frame_number": self.last_number,
            "stream_frame_age_ms": self.last_age_ms,
            "stream_fps": round((self.captures - 1) / duration, 1) if duration else 0,
            "sdk_observations": self.observations,
            "model_read_ids": self.read_ids,
            "press_frame_id": self.press_id,
            "press_frame_number": self._decisions.get(self.press_id),
        }

    def play(self, session, action, capture, stop, deadline):
        cancel = Event()
        session.stream = self
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="dexter-play") as pool:
                future = pool.submit(action, cancel)
                try:
                    due = perf_counter() + 1 / self.fps if capture is not None else float("inf")
                    while not future.done():
                        now = perf_counter()
                        if stop.is_set() or now >= deadline or not self.valid():
                            raise RuntimeError("Остановлено или истекло время потока Dexter")
                        if now < due:
                            wait([future], timeout=min(0.02, due - now))
                            continue
                        image, jpeg = capture()
                        if not future.done():
                            self.publish(image, jpeg, captured_at=now)
                        del image, jpeg
                        due = now + 1 / self.fps
                    return future.result()
                finally:
                    cancel.set()
        finally:
            session.stream = None

    def clear(self):
        if self._owns_source and self.source is not None:
            self.source.revoke()
        self.source = self.preview = self.valid = None
        self.reset_play()
