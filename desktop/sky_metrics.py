from collections import deque
from contextvars import ContextVar
from math import isfinite
import re
from secrets import token_hex
from threading import Lock
from time import perf_counter

from . import sky_progress


current = ContextVar("skydrive_metrics", default=None)


HISTORY_EVENTS = frozenset("history_editor history_draft history_unknown history_pending history_failed history_candidate".split())
EVENTS = HISTORY_EVENTS | frozenset("start window_ready request first_token first_step response step frame prediction prediction_end "
                   "capture input_started input press_frame effect bench_received fallback clarify review stop end".split())


def diagnostics(report):
    def numbers(row, names):
        return {key: value if type(value := row.get(key)) in (int, float) and isfinite(value) and value >= 0 else None
                for key in names.split()}

    summary = numbers(report, "attempt task_ms user_wait_ms total_ms task_calls task_tokens planner_calls "
                              "decision_calls dexter_calls tokens first_action_ms first_token_ms first_step_ms "
                              "omitted_frame_events")
    task_id = report.get("task_id")
    if isinstance(task_id, str) and re.fullmatch("[0-9a-f]{24}", task_id):
        summary["task_id"] = task_id
    summary["status"] = ("stopped" if report.get("cancelled") or report.get("error_code") == "stopped"
                         else "waiting" if report.get("review") or report.get("clarify")
                         else "unknown" if report.get("input_status") == "unknown"
                         else "failed" if not report.get("ok")
                         else "verified" if report.get("verified") is True or (report.get("steps") and
                               all(step.get("verified") is True for step in report["steps"])) else "unverified")
    summary["events"] = [dict(event=e["event"], **numbers(e, "ms step_id frame_id source_number decision_frame_id"))
                         for e in report.get("events", []) if e.get("event") in EVENTS]
    summary["calls"] = [numbers(call, "ms input_tokens output_tokens cached_tokens tokens")
                        for call in report.get("calls", [])]
    summary["steps"] = [numbers(step, "ms capture_ms prediction_ms effect_ms send_input_ms input_checks_ms")
                        for step in report.get("steps", [])]
    if report.get("field"):
        summary["browser"] = numbers(report["field"], "first_ms total_ms pressed_ms released_ms")
    return summary


class Timeline:
    def __init__(self, previous=None, clock=perf_counter):
        self.progress = sky_progress.active.get()
        self.clock = clock
        self.start = clock()
        self.task_id = previous.task_id if previous else token_hex(12)
        self.attempt = previous.attempt + 1 if previous else 1
        self.offset = previous.duration if previous else 0
        self.wait = previous.wait + self.start - previous.end if previous else 0
        self.task_calls = previous.task_calls if previous else 0
        self.task_tokens = previous.task_tokens if previous else 0
        self.end = None
        self._records = {}
        self._recent_frames = deque()
        self._sequence = 0
        self.omitted_frame_events = 0
        self.first = {}
        self.lock = Lock()
        self.expected_cursor = None
        self.frame = 0
        self.step = 0
        self.dexter = 0
        self.mark("start")

    @property
    def events(self):
        return list(self._records.values())

    def _decision_frame(self, number):
        if type(number) is not int or number <= 0 or not self.step:
            return None
        frame_id = None
        pressed = False
        for event in reversed(self._records.values()):
            kind = event["event"]
            if kind in ("step", "press_frame", "prediction_end", "stop"):
                return None
            if kind == "prediction":
                return frame_id
            if kind == "input":
                pressed = True
            if kind == "frame" and event.get("source_number") == number:
                if frame_id is not None or not pressed:
                    return None
                frame_id = event["frame_id"]
        return None

    def mark(self, event, image=None, *, captured_at=None, source_number=None, available=None):
        with self.lock:
            if self.end is not None:
                return
            if event == "press_frame":
                decision = self._decision_frame(source_number)
                if decision is None:
                    return
            at = round((self.clock() - self.start) * 1000, 1)
            if event == "frame":
                self.frame += 1
            if event == "prediction":
                self.dexter += 1
            if event == "step":
                self.step += 1
            first = event not in self.first
            self.first.setdefault(event, at)
            record = dict(event=event, ms=at, step_id=self.step, frame_id=self.frame)
            if event == "press_frame":
                record["decision_frame_id"] = decision
            if source_number is not None:
                record["source_number"] = source_number
            self._sequence += 1
            if not first and event in ("frame", "capture"):
                if len(self._recent_frames) >= 512:
                    del self._records[self._recent_frames.popleft()]
                    self.omitted_frame_events += 1
                self._recent_frames.append(self._sequence)
            self._records[self._sequence] = record
            if self.progress:
                self.progress.emit(record, self.attempt, image, captured_at=captured_at, available=available)

    def finish(self, report):
        self.mark("end")
        with self.lock:
            self.end = self.clock()
            self.duration = self.offset + self.end - self.start
            self.task_calls += len(report["calls"])
            if report["calls"]:
                if self.task_tokens is None or report.get("tokens") is None:
                    self.task_tokens = None
                else:
                    self.task_tokens += report["tokens"]
            report.update(task_calls=self.task_calls, task_tokens=self.task_tokens,
                          task_id=self.task_id, attempt=self.attempt, events=self.events,
                          omitted_frame_events=self.omitted_frame_events,
                          task_ms=round(self.duration * 1000, 1), user_wait_ms=round(self.wait * 1000, 1),
                          planner_calls=len(report["calls"]), decision_calls=0, dexter_calls=self.dexter,
                          first_token_ms=self.first.get("first_token"), first_step_ms=self.first.get("first_step"),
                          first_action_ms=self.first.get("input"))


def check_cursor(position):
    timeline = current.get()
    if timeline is not None:
        if timeline.expected_cursor is not None and timeline.expected_cursor != position:
            raise RuntimeError("Курсор был перемещён между действиями")
        timeline.expected_cursor = position


def moved_to(x, y):
    timeline = current.get()
    if timeline is not None:
        timeline.expected_cursor = x, y


def mark_press_frame(timing):
    timeline = current.get()
    if timeline is not None:
        timeline.mark("press_frame", source_number=timing.get("press_frame_number"))


def mark(event, image=None):
    timeline = current.get()
    if timeline is not None:
        timeline.mark(event, image)


if __name__ == "__main__":
    import json
    import sys

    rows = json.load(sys.stdin)
    print(json.dumps([diagnostics(row) for row in rows] if isinstance(rows, list) else diagnostics(rows), indent=2))
