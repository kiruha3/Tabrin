from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Event, Lock
from time import perf_counter

from vla_client.session import StepPlayer, ThinSession


class StreamSession(ThinSession):
    stream = None

    def new_play(self, *args, **kwargs):
        play = super().new_play(*args, **kwargs)
        if self.stream is not None:
            self.stream.reset_play()
            play.frames = self.stream
            play.player = StreamPlayer(play, self.stream)
        return play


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
            self.stream.reference = self.stream.decisions.get(self.stream.press_id)


class LiveFrames:
    def __init__(self, display, fps, preview, valid):
        self.display = display
        self.fps = fps
        self.preview = preview
        self.valid = valid
        self.lock = Lock()
        self.latest = None
        self.reset_play()

    def reset_play(self):
        self.previous = None
        self.captures = self.observations = self.changes = 0
        self.first = self.last = None
        self.requests = {}
        self.recent = deque()
        self.decisions = {}
        self.read_ids = []
        self.press_id = self.reference = None

    def publish(self, image, jpeg):
        with self.lock:
            self.latest = image, jpeg

    def newest(self, rect):
        if rect != self.display or not self.valid():
            raise RuntimeError("Поток остановлен или изменились границы кадра")
        with self.lock:
            image, jpeg = self.latest
        frame_id, request = self.observation
        self.observations += 1
        if request and self.press_id is None:
            if len(self.requests) == 2:
                del self.requests[next(iter(self.requests))]
            self.requests[frame_id] = image
        if jpeg is not self.previous:
            if self.press_id is None:
                capacity = max(1, (48 * 1024 * 1024) // (image.width * image.height * 4))
                while len(self.recent) >= capacity:
                    self.recent.popleft()
                self.recent.append((frame_id, image))
            self.captures += 1
            self.last = perf_counter()
            if self.first is None:
                self.first = self.last
            if self.previous is not None and jpeg != self.previous:
                self.changes += 1
            self.previous = jpeg
            self.preview(jpeg)
        return jpeg

    def note_read(self, frame_id):
        self.read_ids.append(frame_id)
        if self.press_id is not None:
            return
        image = self.requests.get(frame_id)
        if image is None:
            image = next((im for first, im in reversed(self.recent) if first <= frame_id), None)
        if len(self.decisions) == 2:
            del self.decisions[next(iter(self.decisions))]
        self.decisions[frame_id] = image

    def restarts(self):
        return ()

    def metrics(self):
        duration = self.last - self.first if self.captures > 1 else 0
        return {
            "stream": True,
            "fps_limit": self.fps,
            "stream_frames": self.captures,
            "stream_changes": self.changes,
            "stream_fps": round((self.captures - 1) / duration, 1) if duration else 0,
            "sdk_observations": self.observations,
            "model_read_ids": self.read_ids,
            "press_frame_id": self.press_id,
        }

    def play(self, session, action, capture, stop, deadline):
        cancel = Event()
        session.stream = self
        try:
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="dexter-play") as pool:
                future = pool.submit(action, cancel)
                try:
                    due = perf_counter() + 1 / self.fps
                    while not future.done():
                        now = perf_counter()
                        if stop.is_set() or now >= deadline or not self.valid():
                            raise RuntimeError("Остановлено или истекло время потока Dexter")
                        if now < due:
                            wait([future], timeout=min(0.02, due - now))
                            continue
                        image, jpeg = capture()
                        if not future.done():
                            self.publish(image, jpeg)
                        due = now + 1 / self.fps
                    return future.result()
                finally:
                    cancel.set()
        finally:
            session.stream = None

    def clear(self):
        self.requests.clear()
        self.recent.clear()
        self.decisions.clear()
        self.latest = self.previous = self.reference = None
        self.preview = self.valid = None
