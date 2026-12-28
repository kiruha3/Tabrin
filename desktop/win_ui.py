import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep

from comtypes import COMError
from comtypes.client import CreateObject, GetModule


user = c.WinDLL("user32", use_last_error=True)
kernel = c.WinDLL("kernel32", use_last_error=True)
dwm = c.WinDLL("dwmapi")
dwm.DwmGetWindowAttribute.argtypes = [w.HWND, w.DWORD, c.c_void_p, w.DWORD]
gdi = c.WinDLL("gdi32")
gdi.CreateRectRgn.restype = w.HANDLE
gdi.DeleteObject.argtypes = [w.HANDLE]
user.GetWindowRgn.argtypes = [w.HWND, w.HANDLE]
user.GetWindow.argtypes = [w.HWND, w.UINT]
user.GetWindow.restype = w.HWND
user.SetThreadDpiAwarenessContext(c.c_void_p(-4))
user.WindowFromPoint.argtypes = [w.POINT]
user.WindowFromPoint.restype = w.HWND
user.GetAncestor.argtypes = [w.HWND, w.UINT]
user.GetAncestor.restype = w.HWND
user.GetForegroundWindow.restype = w.HWND
user.FindWindowW.restype = w.HWND
kernel.OpenProcess.restype = w.HANDLE
kernel.CloseHandle.argtypes = [w.HANDLE]
kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)]
kernel.CreateMutexW.restype = w.HANDLE
uia = GetModule("UIAutomationCore.dll")
automation = CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
stopped = Event()
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x80
WS_EX_NOACTIVATE = 0x08000000
OBJID_CLIENT = -4
WS_EX_LAYERED = 0x80000
WS_EX_TRANSPARENT = 0x20


class InputSent(RuntimeError):
    input_sent = True


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def watch_escape(done):
    while not done.wait(0.015):
        if user.GetAsyncKeyState(0x1B) & 0x8000:
            stopped.set()


def guard():
    if user.GetAsyncKeyState(0x1B) & 0x8000:
        stopped.set()
    require(not stopped.is_set(), "Остановлено по Esc")


def wait_for(check, reason, seconds=6):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        guard()
        try:
            result = check()
            if result:
                guard()
                if monotonic() >= deadline:
                    break
                return result
        except COMError:
            pass
        sleep(0.08)
    raise RuntimeError(reason)


def cursor():
    point = w.POINT()
    require(user.GetCursorPos(c.byref(point)), "Не удалось проверить курсор")
    return point.x, point.y


def foreground():
    return user.GetForegroundWindow()


def frame_rect(hwnd):
    rect = w.RECT()
    if dwm.DwmGetWindowAttribute(hwnd, 9, c.byref(rect), c.sizeof(rect)) != 0:
        require(user.GetWindowRect(hwnd, c.byref(rect)), "Нет границ окна")
    return rect.left, rect.top, rect.right, rect.bottom


def has_custom_shape(hwnd):
    if user.GetWindowLongW(hwnd, GWL_EXSTYLE) & (WS_EX_LAYERED | WS_EX_TRANSPARENT):
        return True
    region = gdi.CreateRectRgn(0, 0, 0, 0)
    require(region, "Не удалось проверить форму окна")
    try:
        return bool(user.GetWindowRgn(hwnd, region))
    finally:
        gdi.DeleteObject(region)


def process(hwnd):
    pid = w.DWORD()
    user.GetWindowThreadProcessId(hwnd, c.byref(pid))
    handle = kernel.OpenProcess(0x1000, False, pid.value)
    if not handle:
        return ""
    try:
        size = w.DWORD(1024)
        buf = c.create_unicode_buffer(size.value)
        if kernel.QueryFullProcessImageNameW(handle, 0, buf, c.byref(size)):
            return Path(buf.value).name.lower()
        return ""
    finally:
        kernel.CloseHandle(handle)


def title(hwnd):
    buf = c.create_unicode_buffer(256)
    user.GetWindowTextW(hwnd, buf, 256)
    return buf.value


def focused_process(*names):
    hwnd = foreground()
    return hwnd if hwnd and process(hwnd) in names else None


def find(hwnd, prop, value):
    root = automation.ElementFromHandle(hwnd)
    matches = root.FindAll(uia.TreeScope_Descendants, automation.CreatePropertyCondition(prop, value))
    return [matches.GetElement(i) for i in range(matches.Length)]


def bounds(element):
    r = element.CurrentBoundingRectangle
    return r.left, r.top, r.right, r.bottom


def accessible_hit(hwnd, x, y):
    accessible = c.POINTER(uia.IAccessible)()
    c.oledll.oleacc.AccessibleObjectFromWindow(
        w.HWND(hwnd), w.DWORD(OBJID_CLIENT), c.byref(uia.IAccessible._iid_), c.byref(accessible)
    )
    for _ in range(16):
        require(bool(accessible), "Нет доступного объекта окна")
        hit = accessible.accHitTest(x, y)
        if type(hit) is int and hit >= 0:
            return automation.ElementFromIAccessible(accessible, hit)
        require(hasattr(hit, "QueryInterface"), "Не удалось уточнить цель в окне")
        accessible = hit.QueryInterface(uia.IAccessible)
    raise RuntimeError("Не удалось определить вложенный элемент")


def resolve_overlay(element, hwnd, x, y):
    if not element or element.CurrentIsPassword:
        return element
    layer = element.CurrentNativeWindowHandle
    if not isinstance(layer, int) or not layer or layer == hwnd:
        return element
    flags = WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_LAYERED
    if user.GetWindowLongW(layer, GWL_EXSTYLE) & flags != flags:
        return element
    require(foreground() == hwnd, "Выбранное окно потеряло фокус")
    under = user.WindowFromPoint(w.POINT(x, y))
    require(under and user.GetAncestor(under, 2) == hwnd, "Окно перекрыто")
    try:
        target = accessible_hit(under, x, y)
    except (COMError, OSError, ValueError, TypeError) as error:
        raise RuntimeError("Не удалось подтвердить цель под прозрачным слоем") from error
    require(target and not target.CurrentIsOffscreen and not target.CurrentIsPassword
            and target.CurrentControlType != 50032,
            "Недоступная цель в выбранном окне")
    left, top, right, bottom = bounds(target)
    require(left <= x < right and top <= y < bottom, "Цель вне точки ввода")
    require(foreground() == hwnd and user.WindowFromPoint(w.POINT(x, y)) == under
            and user.GetAncestor(under, 2) == hwnd, "Цель ввода изменилась")
    return target


def at_point(x, y, runtime, hwnd):
    original = automation.ElementFromPoint(uia.tagPOINT(x, y))
    element = resolve_overlay(original, hwnd, x, y)
    if element is not original:
        return bool(element and tuple(element.GetRuntimeId()) == runtime)
    for _ in range(7):
        if not element or element.CurrentIsPassword:
            break
        if tuple(element.GetRuntimeId()) == runtime:
            return True
        if element.CurrentControlType not in (50006, 50020, 50025, 50026, 50033):
            return False
        if any(element.GetCurrentPropertyValue(pattern) for pattern in (
            uia.UIA_IsInvokePatternAvailablePropertyId, uia.UIA_IsTogglePatternAvailablePropertyId,
            uia.UIA_IsSelectionItemPatternAvailablePropertyId, uia.UIA_IsExpandCollapsePatternAvailablePropertyId,
            uia.UIA_IsRangeValuePatternAvailablePropertyId, uia.UIA_IsValuePatternAvailablePropertyId,
        )):
            return False
        element = automation.RawViewWalker.GetParentElement(element)
    return False


@dataclass
class Control:
    hwnd: int
    element: object
    name: str
    role: str
    rect: tuple
    runtime: tuple
    pid: int

    @classmethod
    def from_element(cls, hwnd, element, role="button", label=None):
        require(not element.CurrentIsPassword, "Поле с защищённым вводом")
        return cls(
            hwnd,
            element,
            label or element.CurrentName,
            role,
            bounds(element),
            tuple(element.GetRuntimeId()),
            element.CurrentProcessId,
        )

    def verify(self, x, y):
        guard()
        left, top, right, bottom = self.rect
        require(left <= x < right and top <= y < bottom, "Точка вне элемента")
        e = self.element
        require(
            e.CurrentProcessId == self.pid
            and tuple(e.GetRuntimeId()) == self.runtime
            and bounds(e) == self.rect,
            "Элемент изменился",
        )
        require(
            e.CurrentIsEnabled and not e.CurrentIsOffscreen and not e.CurrentIsPassword, "Элемент недоступен"
        )
        under = user.WindowFromPoint(w.POINT(x, y))
        require(under and user.GetAncestor(under, 2) == self.hwnd, "Окно перекрыто")
        require(at_point(x, y, self.runtime, self.hwnd), "Windows нашла другую цель под указателем")


def start_button():
    bar = user.FindWindowW("Shell_TrayWnd", None)
    require(bar and process(bar) == "explorer.exe", "Нет панели задач")
    items = find(bar, uia.UIA_AutomationIdPropertyId, "StartButton")
    require(len(items) == 1, "Не найдена единственная кнопка Пуск")
    return Control.from_element(bar, items[0])


class Mouse(c.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("data", w.DWORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("extra", c.c_size_t),
    ]


class Keyboard(c.Structure):
    _fields_ = [
        ("key", w.WORD),
        ("scan", w.WORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("extra", c.c_size_t),
    ]


class Payload(c.Union):
    _fields_ = [("mouse", Mouse), ("keyboard", Keyboard)]


class Input(c.Structure):
    _anonymous_ = ("payload",)
    _fields_ = [("kind", w.DWORD), ("payload", Payload)]


def desktop_bounds():
    return tuple(user.GetSystemMetrics(k) for k in (76, 77, 78, 79))


def absolute_axis(point, origin, size):
    require(origin <= point < origin + size, "Точка вне рабочего стола")
    return ((point - origin) * 65536 + 32768) // size


def key_event(vk, up=False):
    return Input(kind=1, keyboard=Keyboard(vk, 0, 2 if up else 0))


def mark_input():
    if __package__:
        from .sky_metrics import mark
        mark("input")


class NativeInput:
    def __enter__(self):
        c.set_last_error(0)
        self.mutex = kernel.CreateMutexW(None, False, "Local\\TabrinDesktopDemo")
        if self.mutex and c.get_last_error() == 183:
            kernel.CloseHandle(self.mutex)
            raise RuntimeError("Управление уже занято")
        require(self.mutex, "Не удалось получить управление")
        self.done = Event()
        self.watcher = Thread(target=watch_escape, args=(self.done,), daemon=True)
        self.watcher.start()
        return self

    def __exit__(self, *_):
        self.done.set()
        self.watcher.join()
        kernel.CloseHandle(self.mutex)

    def _send(self, events):
        guard()
        require(
            not any(user.GetAsyncKeyState(key) & 0x8000 for key in (1, 2, 16, 17, 18, 91, 92)),
            "Отпустите кнопки мыши и клавиши-модификаторы",
        )
        count = len(events)
        sent = user.SendInput(count, (Input * count)(*events), c.sizeof(Input))
        if sent:
            mark_input()
        if sent != count:
            if sent and events[sent - 1].kind == 0 and events[sent - 1].mouse.flags & 2:
                release = Input(mouse=Mouse(flags=4))
                user.SendInput(1, c.byref(release), c.sizeof(Input))
            held = {}
            for event in events[:sent]:
                if event.kind != 1:
                    continue
                key = event.keyboard
                code = key.key, key.scan
                if key.flags & 2:
                    held.pop(code, None)
                else:
                    held[code] = key.flags
            for (vk, scan), flags in reversed(held.items()):
                release = Input(kind=1, keyboard=Keyboard(vk, scan, flags | 2))
                user.SendInput(1, c.byref(release), c.sizeof(Input))
            raise InputSent("Ввод не подтверждён, повтор отключён")

    def click(self, control, x, y):
        left, top, width, height = desktop_bounds()
        dx, dy = absolute_axis(x, left, width), absolute_axis(y, top, height)
        control.verify(x, y)
        if __package__:
            from .sky_metrics import check_cursor, moved_to
            check_cursor(cursor())
        self._send(
            [Input(mouse=Mouse(dx, dy, 0, 0xC001)), Input(mouse=Mouse(flags=2)), Input(mouse=Mouse(flags=4))]
        )
        if __package__:
            moved_to(x, y)

    def fill_empty(self, control, text):
        guard()
        pattern = control.element.GetCurrentPattern(uia.UIA_ValuePatternId)
        require(pattern, "Редактор не поддерживает адресный ввод")
        field = pattern.QueryInterface(uia.IUIAutomationValuePattern)
        require(
            not field.CurrentIsReadOnly
            and not field.CurrentValue
            and control.hwnd == foreground()
            and not control.element.CurrentIsPassword
            and control.element.CurrentHasKeyboardFocus,
            "Редактор сменился или уже содержит текст",
        )
        field.SetValue(text)
        mark_input()

    def stroke(self, control, points, *, fast=False, valid=None):
        require(
            2 <= len(points) <= 512 and control.hwnd == foreground(),
            "Нет активной области рисования",
        )
        left, top, width, height = desktop_bounds()
        x0, y0, x1, y1 = control.rect
        require(
            all(x0 + 12 < x < x1 - 12 and y0 + 12 < y < y1 - 12 for x, y in points), "Выход за край холста"
        )
        control.verify(*points[0])

        def move(x, y):
            return Input(mouse=Mouse(absolute_axis(x, left, width), absolute_axis(y, top, height), 0, 0xE001))

        require(valid is None or valid(), "Рисование остановлено")
        self._send([move(*points[0])])
        sleep(0.012 if fast else 0.025)
        control.verify(*points[0])
        require(foreground() == control.hwnd, "Окно потеряло фокус")
        require(cursor() == points[0], "Курсор был перемещён. Захват отменён")
        require(valid is None or valid(), "Рисование остановлено")
        try:
            self._send([Input(mouse=Mouse(flags=2))])
            sleep(0.008 if fast else 0.015)
            for index, (x, y) in enumerate(points[1:]):
                guard()
                require(valid is None or valid(), "Рисование остановлено")
                require(
                    foreground() == control.hwnd
                    and user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == control.hwnd,
                    "Рисование прервано из-за смены окна",
                )
                if valid is not None or index % 20 == 0:
                    require(bounds(control.element) == control.rect, "Область рисования сдвинулась")
                require(cursor() == points[index], "Курсор был перемещён. Рисование прервано")
                event = move(x, y)
                require(
                    user.SendInput(1, c.byref(event), c.sizeof(Input)) == 1, "Не удалось переместить мышь"
                )
                sleep(0.0015 if fast else 0.005)
        except RuntimeError as error:
            raise InputSent(str(error)) from error
        finally:
            release = Input(mouse=Mouse(flags=4))
            if user.SendInput(1, c.byref(release), c.sizeof(Input)) != 1:
                require(user.SendInput(1, c.byref(release), c.sizeof(Input)) == 1, "Не удалось отпустить мышь")

    def new_window(self, hwnd):
        require(hwnd == focused_process("notepad.exe"), "Блокнот потерял фокус")
        keys = [0x11, 0x10, 0x4E]
        self._send([key_event(key) for key in keys] + [key_event(key, up=True) for key in reversed(keys)])
