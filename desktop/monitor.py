import ctypes as c
from ctypes import wintypes as w
from hashlib import sha256
from io import BytesIO

import mss
from PIL import Image

from .win_ui import Control, automation, foreground, guard, process, require, title, uia, user
from .window import DesktopTarget, Window, windows


dwm = c.WinDLL("dwmapi")
dwm.DwmGetWindowAttribute.argtypes = [w.HWND, w.DWORD, c.c_void_p, w.DWORD]


def displays():
    with mss.MSS() as capture:
        return [
            {
                "monitor": sha256(
                    repr(
                        (m.get("unique_id"), m.get("name"), m["left"], m["top"], m["width"], m["height"])
                    ).encode()
                ).hexdigest()[:20],
                "number": index,
                "primary": bool(m.get("is_primary")),
                **{key: m[key] for key in ("left", "top", "width", "height")},
            }
            for index, m in enumerate(capture.monitors[1:], 1)
        ]


def frame_rect(hwnd):
    rect = w.RECT()
    if dwm.DwmGetWindowAttribute(hwnd, 9, c.byref(rect), c.sizeof(rect)) != 0:
        require(user.GetWindowRect(hwnd, c.byref(rect)), "Нет границ окна")
    return rect.left, rect.top, rect.right, rect.bottom


class Monitor(DesktopTarget):
    def __init__(self, identity):
        self.identity = identity
        display = self.lookup()
        self.left = display["left"]
        self.top = display["top"]
        self.width = display["width"]
        self.height = display["height"]
        require(0 < self.width * self.height <= 10000000, "Размер монитора не поддерживается")
        self.info = {
            **display,
            "app": "Монитор " + str(display["number"]),
            "title": f"{self.width} × {self.height}",
        }
        self.current = None

    def lookup(self):
        display = next((m for m in displays() if m["monitor"] == self.identity), None)
        require(display, "Монитор отключён или изменился. Выберите его заново")
        return display

    def covers(self, rect):
        left, top, right, bottom = rect
        return (
            self.left <= left < right <= self.left + self.width
            and self.top <= top < bottom <= self.top + self.height
        )

    def point(self, x, y):
        require(0 <= x < self.width and 0 <= y < self.height, "Точка вне выбранного монитора")
        return self.left + x, self.top + y

    def check_window(self, hwnd):
        require(hwnd and user.IsWindowVisible(hwnd) and not user.IsIconic(hwnd), "Окно недоступно")
        cloaked = w.DWORD()
        dwm.DwmGetWindowAttribute(hwnd, 14, c.byref(cloaked), c.sizeof(cloaked))
        require(
            not cloaked.value and self.covers(frame_rect(hwnd)),
            "Окно должно целиком помещаться на выбранном мониторе",
        )
        require("Tabrin" not in title(hwnd), "Управление панелью Tabrin недоступно")

    def window_info(self, hwnd):
        self.check_window(hwnd)
        return {"hwnd": hwnd, "title": title(hwnd)[:100], "app": process(hwnd)}

    def available_windows(self):
        items = []
        for win in windows():
            try:
                self.check_window(win["hwnd"])
            except RuntimeError:
                continue
            items.append(dict(win, active=win["hwnd"] == foreground()))
        return items

    def visual_window(self):
        guard()
        self.lookup()
        hwnd = foreground()
        self.check_window(hwnd)
        return Window(hwnd, self)

    def act(self, native, step):
        guard()
        self.lookup()
        if step.action == "windows":
            return {"windows": self.available_windows()}
        if step.action == "click" and not step.selector():
            x, y = self.point(*step.point)
            hwnd = user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2)
            self.check_window(hwnd)
            element = automation.ElementFromPoint(uia.tagPOINT(x, y))
            control = Control.from_element(hwnd, element)
            self.check_window(hwnd)
            native.click(control, x, y)
            return {"hwnd": hwnd}
        hwnd = step.hwnd or foreground()
        self.check_window(hwnd)
        if not self.current or self.current.hwnd != hwnd:
            self.current = Window(hwnd, self)
        result = self.current.act(native, step)
        return {"hwnd": hwnd, **result}

    def screenshot(self):
        self.lookup()
        box = (self.left, self.top, self.left + self.width, self.top + self.height)
        with mss.MSS() as capture:
            raw = capture.grab(box)
        self.lookup()
        require(raw.size == (self.width, self.height), "Изменился размер монитора")
        output = BytesIO()
        Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX").save(output, "PNG", compress_level=1)
        return output.getvalue()
