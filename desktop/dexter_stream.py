from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from functools import partial
from threading import Condition, Event, Lock, Thread
from time import perf_counter

from vla_client.screen import ScreenPoint
from vla_client.session import EndRule, Phase, PointerHow, StepPlayer, ThinSession
from vla_protocol import MessageType

from .sky_frames import FrameScope, FrameSource


class StreamSession(ThinSession):
    stream = None

    def new_play(self, *args, **kwargs):
        play = super().new_play(*args, **kwargs)
        if self.stream is not None:
            self.stream.reset_play()
            play.frames = self.stream
            play.player = StreamPlayer(play, self.stream)
            play.capture = partial(play.player.capture, play.connection)
        return play


class LocateTimeout(RuntimeError):
    code = "locate_timeout"

    def __init__(self):
        super().__init__("Dexter не подтвердил действие (timed out)")


class LocateStopped(RuntimeError):
    code = "locate_stopped"

    def __init__(self):
        super().__init__("Задача остановлена во время поиска Dexter")


class LocateInvalidated(RuntimeError):
    code = "locate_invalidated"

    def __init__(self):
        super().__init__("Доступ отозван или изменилась геометрия кадра")


class GestureTimeout(RuntimeError):
    code = "gesture_timeout"

    def __init__(self):
        super().__init__("Истекло время выполнения жеста Dexter")


class GestureCancelled(RuntimeError):
    code = "gesture_cancelled"

    def __init__(self):
        super().__init__("Задача остановлена во время жеста Dexter")


class GestureAborted(GestureCancelled):
    code = "gesture_aborted"


class GestureInvalidated(RuntimeError):
    code = "gesture_invalidated"

    def __init__(self):
        super().__init__("Задача остановлена. Доступ отозван во время жеста Dexter")


class GestureSession(StreamSession):
    released_session_id = None

    def reuse_state(self):
        with self.lock:
            if self.current.phase != Phase.READY or self.link is None:
                return "not_ready"
            if self.stream is not None or self.play is not None:
                return "active"
            connection = self.link.connection
            with connection.awaited_lock:
                if connection.closed is not None:
                    return "closed"
                if connection.session_id is not None:
                    return "active"
                if not connection.actions.empty():
                    return "queued_actions"
                if not connection.outbound.empty():
                    return "queued_output"
                if not connection.awaited and not connection.ending_session_ids:
                    return "idle"
                released = self.released_session_id
                if (released and connection.ending_session_ids == {released}
                        and connection.awaited.keys() == {(MessageType.SESSION_ENDED, released)}):
                    return "pending_release_end"
                return "pending_replies"

    def idle(self):
        return self.reuse_state() == "idle"

    def play_once(self, *args, **kwargs):
        self.released_session_id = None
        try:
            end = super().play_once(*args, **kwargs)
            if end.how == PointerHow.RELEASED and self.play is not None and self.play.end_rule == EndRule.RELEASE:
                self.released_session_id = self.play.session_id
            return end
        finally:
            with self.play_lock:
                if self.play is not None and self.play.ended:
                    self.play = None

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
        self.pending_at = None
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
            if self.cancel.is_set():
                raise GestureCancelled()
            if self.result.done() or self.pending is not None:
                raise RuntimeError("Жест Dexter остановлен или занят")
            self.pending_at = perf_counter()
            self.pending = command
            self.changed.notify_all()
            self.changed.wait_for(lambda: self.pending is None or self.cancel.is_set())
            if self.cancel.is_set():
                raise GestureCancelled()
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
            if self.cancel.is_set():
                raise GestureCancelled()
            if remaining <= 0:
                raise GestureTimeout()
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

    def prioritizes_input(self, overdue):
        with self.changed:
            command = self.pending
            return command is not None and (not overdue or command.left_down or command.right_down)

    def acknowledge(self):
        with self.changed:
            self.pending = None
            self.changed.notify_all()

    def stop(self):
        with self.changed:
            self.cancel.set()
            self.cursor = ScreenPoint(self.display.w // 2, self.display.h // 2)
            self.press = None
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

    def capture(self, connection, frame, captured_at):
        sample = self.observe(frame, self.mouse.position())

        def send(jpeg):
            return connection.send_obs(jpeg, sample.state, frame, captured_at, request=sample.request)

        if self.stream.newest(self.rect, send=send) is None and sample.request:
            self.request_dropped()

    def request_dropped(self):
        self.stream.drop_observation(self.last_request_frame)
        super().request_dropped()

    def take_step(self, message, frame):
        if self.stream.note_read(message.read_frame_id) is None:
            raise RuntimeError("Dexter сослался на непрочитанный кадр")
        return super().take_step(message, frame)

    def plan(self, frame):
        self.playing_frame = frame
        return super().plan(frame)

    def execute(self, intent):
        step = next(s for s in self.steps if s.start <= self.playing_frame < s.end)
        frame_id = step.source.read_frame_id
        self.stream.require_observation(frame_id)
        super().execute(intent)
        if self.mouse.press is not None and self.stream.press_id is None:
            self.stream.note_press(frame_id)


class LiveFrames:
    def __init__(self, display, fps, preview, valid, *, source=None, preview_fps=None, on_observed=None, guard=None):
        self.display = display
        self.fps = fps
        self.preview = preview
        self.preview_fps = preview_fps
        self.valid = valid
        self.guard = guard
        self.source = source
        self._owns_source = source is None
        self.on_observed = on_observed
        self._state_lock = Lock()
        self._notified = self._confirmed = 0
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
        self.press_id = self.press_captured_at = None
        self._observed = OrderedDict()

    @property
    def latest(self):
        source = self.source
        frame = source.latest() if source else None
        return (frame.image, frame.jpeg) if frame and self.source is source else None

    @property
    def previous(self):
        source = self.source
        frame = source.get(self.last_number) if source and self.last_number else None
        return frame.jpeg if frame and self.source is source else None

    def _decision_image(self, frame_id):
        number = self._decisions.get(frame_id)
        source = self.source
        frame = source.get(number) if source and number is not None else None
        return frame.image if frame and self.source is source else None

    @property
    def decisions(self):
        return {key: self._decision_image(key) for key in self._decisions}

    @property
    def reference(self):
        return self._decision_image(self.press_id)

    def _check_running(self):
        guard = self.guard
        if guard is not None:
            guard()

    def publish(self, image, jpeg, *, captured_at=None):
        self._check_running()
        with self._state_lock:
            if self.source is None:
                valid = self.valid
                if valid is None:
                    raise RuntimeError("Поток остановлен")
                scope = FrameScope(0, (0, 0, image.width, image.height))
                self.source = FrameSource(scope, lambda: scope if valid() else None)
            source = self.source
        frame = source.publish(image, jpeg, captured_at=captured_at)
        self._check_running()
        self._require_source(source)
        return frame

    def _require_source(self, source):
        if source is None or self.source is not source:
            raise RuntimeError("Поток остановлен")

    def _check_access(self, source):
        self._check_running()
        self._require_source(source)
        valid = self.valid
        if valid is None or (not self._owns_source and not valid()):
            raise RuntimeError("Доступ к потоку отозван")

    def newest(self, rect, *, send=None):
        if rect != self.display:
            raise RuntimeError("Изменились границы кадра")
        source = self.source
        self._check_access(source)
        frame = source.latest()
        if frame is None:
            raise RuntimeError("Нет кадра для Dexter")
        with self._state_lock:
            self._require_source(source)
            if frame.number < self.last_number:
                raise RuntimeError("Кадр устарел")
            frame_id, request = self.observation
            if type(frame_id) is not int or frame_id < 0:
                raise RuntimeError("Некорректный номер наблюдения Dexter")
            previous = self._observed.get(frame_id)
            if previous is not None:
                self.drop_observation(frame_id)
                if previous[0] != frame.number:
                    raise RuntimeError("Номер наблюдения Dexter относится к другому кадру")
            observations = self._observed
        self._check_running()
        if send is not None:
            if not send(frame.jpeg):
                self._check_running()
                return None
            self._check_access(source)
            source.check()
            self._check_running()
        with self._state_lock:
            self._require_source(source)
            if observations is not self._observed or frame.number < self.last_number:
                raise RuntimeError("Кадр устарел")
            self._observe(frame, frame_id)
            notify = self.on_observed
            if frame.number == self._notified:
                if frame.number != self._confirmed:
                    raise RuntimeError("Чтение кадра не подтверждено")
                notify = None
            elif notify is not None:
                self._notified = frame.number
        if notify is not None:
            notify(frame)
            self._check_access(source)
            source.check()
            with self._state_lock:
                self._require_source(source)
                if self._notified != frame.number:
                    raise RuntimeError("Кадр устарел")
                self._confirmed = frame.number
        self._preview(frame, source)
        self._check_running()
        with self._state_lock:
            self._require_source(source)
            if observations is not self._observed:
                raise RuntimeError("Поток остановлен")
            self._observed[frame_id] = frame.number, frame.captured_at
            if len(self._observed) > 256:
                self._observed.popitem(last=False)
            if request:
                self.requests[frame_id] = frame.number
                if len(self.requests) > 2:
                    del self.requests[next(iter(self.requests))]
            return frame.jpeg

    def _observe(self, frame, frame_id):
        self.observations += 1
        self.last_age_ms = round(frame.age_ms, 1)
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

    def _preview(self, frame, source):
        preview = self.preview
        if not preview or self.preview_fps == 0 or frame.change_number == self.preview_change:
            return
        now = perf_counter()
        if now < self.preview_due:
            return
        preview(frame.jpeg)
        self._check_access(source)
        source.check()
        with self._state_lock:
            self._require_source(source)
            self.preview_change = frame.change_number
            if self.preview_fps:
                self.preview_due = now + 1 / self.preview_fps

    def drop_observation(self, frame_id):
        self._observed.pop(frame_id, None)
        self.requests.pop(frame_id, None)

    def require_observation(self, frame_id):
        source = self.source
        self._check_access(source)
        observed = self._observed.get(frame_id)
        if observed is None or source.get(observed[0]) is None:
            raise RuntimeError("Нет исходного кадра для команды Dexter")
        self._check_running()
        self._require_source(source)

    def _decision(self, frame_id, number):
        self._decisions[frame_id] = number
        if len(self._decisions) > 2:
            del self._decisions[next(iter(self._decisions))]

    def note_press(self, frame_id):
        observed = self._observed.get(frame_id)
        if observed is None:
            raise RuntimeError("Нет исходного кадра для нажатия Dexter")
        number, self.press_captured_at = observed
        self.press_id = frame_id
        self._decision(frame_id, number)

    def note_read(self, frame_id):
        if type(frame_id) is not int or frame_id < 0:
            return None
        self.read_ids.append(frame_id)
        observed = self._observed.get(frame_id)
        number = observed[0] if observed else None
        if self.press_id is None:
            self._decision(frame_id, number)
        return number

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
                        if stop.is_set():
                            raise LocateStopped()
                        if not self.valid():
                            raise LocateInvalidated()
                        if now >= deadline:
                            raise LocateTimeout()
                        self._check_running()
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
        with self._state_lock:
            if self._owns_source and self.source is not None:
                self.source.revoke()
            self.source = self.preview = self.valid = self.on_observed = self.guard = None
            self.reset_play()
