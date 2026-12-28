import asyncio
import base64
import re
from collections import deque
from contextvars import ContextVar
from io import BytesIO
from threading import Lock
from time import perf_counter

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field


active = ContextVar("skydrive_progress", default=None)
sessions = {}
used_keys = set()


class Cursor(BaseModel):
    model_config = ConfigDict(extra="forbid")
    after: int = Field(default=0, ge=0, strict=True)


def run_key(request):
    headers = getattr(request, "headers", {})
    key = headers.get("x-tabrin-run")
    if key is not None and not re.fullmatch("[0-9a-f]{32}", key):
        raise HTTPException(400, "Неверный идентификатор запуска")
    return key


def cancellation(entry):
    reply = {"cancelled": True}
    timeline = getattr(entry, "timeline", None)
    if timeline and timeline.end is not None:
        reply.update(task_id=timeline.task_id, attempt=timeline.attempt,
                     task_calls=timeline.task_calls, task_tokens=timeline.task_tokens,
                     task_ms=round(timeline.duration * 1000, 1),
                     user_wait_ms=round((timeline.wait + timeline.clock() - timeline.end) * 1000, 1))
    return reply


def begin(request, resume):
    key = run_key(request)
    progress = getattr(getattr(resume, "timeline", None), "progress", None)
    if resume and (progress is not None or key):
        if not progress or progress is not sessions.get(key) or progress.state != "waiting":
            raise HTTPException(409, "Продолжение для этого запуска недоступно")
    if not key:
        return None
    if not resume:
        if key in used_keys:
            raise HTTPException(409, "Повторный запуск отклонён")
        used_keys.add(key)
        while len(sessions) >= 64:
            del sessions[next(iter(sessions))]
        progress = sessions[key] = Progress()
    progress.start(request.headers.get("x-tabrin-preview") == "1")
    return progress


def jpeg(image):
    if isinstance(image, bytes):
        return base64.b64encode(image).decode("ascii")
    small = image.copy()
    small.thumbnail((720, 420))
    output = BytesIO()
    small.convert("RGB").save(output, "JPEG", quality=72)
    return base64.b64encode(output.getvalue()).decode("ascii")


class Progress:
    def __init__(self):
        self.lock = Lock()
        self.events = deque(maxlen=256)
        self.count = 0
        self.state = "running"
        self.preview = False
        self.latest = None
        self.encoding = False
        self.cached = None
        self.selected_app = None

    def start(self, preview):
        with self.lock:
            self.state = "running"
            self.preview = preview

    def emit(self, event, attempt, image=None, *, captured_at=None, available=None):
        with self.lock:
            if self.state != "running":
                return
            self.count += 1
            self.events.append(dict(event, seq=self.count, attempt=attempt))
            if self.preview and image is not None:
                at = perf_counter() if captured_at is None else captured_at
                self.latest = self.count, event["frame_id"], at, image, available, event.get("source_number")

    def active_frame(self):
        if self.latest and self.latest[4] and not self.latest[4]():
            self.latest = self.cached = None
        return self.latest

    def finish(self, state):
        with self.lock:
            self.latest = self.cached = None
            self.preview = False
            if self.state != "cancelled":
                self.state = state

    async def read(self, after):
        with self.lock:
            target = self.active_frame()
            encode = target and not self.encoding and (not self.cached or self.cached[0] != target[0])
            if encode:
                self.encoding = True
        if encode:
            try:
                encoded = await asyncio.to_thread(jpeg, target[3])
                with self.lock:
                    if self.active_frame() is target:
                        self.cached = (*target[:3], encoded)
            except (ValueError, OSError):
                pass
            finally:
                with self.lock:
                    self.encoding = False
        with self.lock:
            frame = None
            if self.cached and self.active_frame() and self.cached[0] == self.latest[0]:
                _, number, at, encoded = self.cached
                frame = dict(number=number, age_ms=round((perf_counter() - at) * 1000), jpeg=encoded)
                if self.latest[5] is not None:
                    frame["source_number"] = self.latest[5]
            return dict(state=self.state, frame=frame, selected_app=self.selected_app,
                        events=[e for e in self.events if e["seq"] > after])
