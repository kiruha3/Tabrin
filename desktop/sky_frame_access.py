import ctypes as c
from contextlib import contextmanager
from contextvars import ContextVar
from ctypes import wintypes as w
from secrets import token_hex
from threading import Event

from . import sky_metrics
from .sky_frames import FrameScope
from .win_ui import foreground, require, stopped, user
from .window import client_bounds, pid


current = ContextVar("frame_access", default=None)
user.MonitorFromWindow.argtypes = [w.HWND, w.DWORD]
user.MonitorFromWindow.restype = w.HANDLE
user.SetThreadDpiAwarenessContext.argtypes = [c.c_void_p]
user.SetThreadDpiAwarenessContext.restype = c.c_void_p


def geometry(hwnd, process_id):
    previous = user.SetThreadDpiAwarenessContext(c.c_void_p(-4))
    require(previous, "Не удалось проверить масштаб кадра")
    try:
        if foreground() != hwnd or user.IsIconic(hwnd) or not user.IsWindowVisible(hwnd) or pid(hwnd) != process_id:
            return None
        screen = user.MonitorFromWindow(hwnd, 0)
        dpi = user.GetDpiForWindow(hwnd)
        if not screen or not dpi:
            return None
        return client_bounds(hwnd), dpi / 96, str(screen)
    finally:
        user.SetThreadDpiAwarenessContext(previous)


class FrameAccess:
    def __init__(self, scope, valid):
        self.scope = scope
        self.valid = valid
        self.revoked = Event()

    def available(self):
        if self.revoked.is_set():
            return False
        try:
            if not stopped.is_set() and self.valid() and not stopped.is_set():
                return not self.revoked.is_set()
        except (RuntimeError, OSError):
            pass
        self.revoked.set()
        return False

    def active_scope(self):
        return self.scope if self.available() else None


class WindowAccess(FrameAccess):
    def __init__(self, hwnd, process_id, box, valid, area=None, monitor=None):
        if monitor is not None:
            monitor.lookup()
        state = geometry(hwnd, process_id)
        require(state and state[0] == box, "Окно изменилось до передачи кадра")
        scope = FrameScope(token_hex(12), box, state[1], tuple(area) if area else None, state[2])
        def unchanged():
            if monitor is not None:
                monitor.lookup()
            return geometry(hwnd, process_id) == state and valid()

        super().__init__(scope, unchanged)


class FrameControl:
    def __init__(self, control, access):
        self.control = control
        self.access = access

    def verify(self, x, y):
        self.control.verify(x, y)
        require(self.access.available(), "Изменились условия захвата окна")


def checked_control(control, access):
    if access is None:
        return control
    require(access.available(), "Изменились условия захвата окна")
    return FrameControl(control, access)


def page_frames(page, size, valid, captured_at):
    scope = FrameScope(token_hex(12), (0, 0, *size))
    return bind(FrameAccess(scope, lambda: valid() and not page.is_closed()), captured_at)


@contextmanager
def bind(access, captured_at):
    token = current.set((access, captured_at))
    try:
        yield access
    except BaseException:
        access.revoked.set()
        raise
    finally:
        current.reset(token)


@contextmanager
def window_frames(window, box, valid, captured_at, area=None):
    from .window import Window

    if not isinstance(window, Window):
        yield
        return
    with bind(WindowAccess(window.hwnd, window.pid, box, valid, area, window.monitor), captured_at) as access:
        yield access


def observer():
    binding = current.get()
    timeline = sky_metrics.current.get()
    if not binding or timeline is None:
        return None
    access, _ = binding

    def on_observed(frame):
        if access.available():
            timeline.mark("frame", frame.jpeg, captured_at=frame.captured_at,
                          source_number=frame.number, available=access.available)

    return on_observed
