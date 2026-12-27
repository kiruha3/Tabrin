from contextvars import ContextVar
from secrets import token_hex
from threading import Lock
from time import perf_counter


current = ContextVar("skydrive_metrics", default=None)


class Timeline:
    def __init__(self, previous=None, clock=perf_counter):
        self.clock = clock
        self.start = clock()
        self.task_id = previous.task_id if previous else token_hex(12)
        self.attempt = previous.attempt + 1 if previous else 1
        self.offset = previous.duration if previous else 0
        self.wait = previous.wait + self.start - previous.end if previous else 0
        self.task_calls = previous.task_calls if previous else 0
        self.task_tokens = previous.task_tokens if previous else 0
        self.end = None
        self.events = []
        self.first = {}
        self.lock = Lock()
        self.expected_cursor = None
        self.frame = 0
        self.step = 0
        self.dexter = 0
        self.mark("start")

    def mark(self, event):
        with self.lock:
            if self.end is not None:
                return
            at = round((self.clock() - self.start) * 1000, 1)
            if event == "frame":
                self.frame += 1
            if event == "prediction":
                self.dexter += 1
            if event == "step":
                self.step += 1
            self.first.setdefault(event, at)
            self.events.append(dict(event=event, ms=at, step_id=self.step, frame_id=self.frame))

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


def mark(event):
    timeline = current.get()
    if timeline is not None:
        timeline.mark(event)
