import ctypes as c
from ctypes import wintypes as w
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from math import isfinite
import re
from threading import get_ident
from time import monotonic, sleep
from typing import Literal


OPERATIONS = {
    "fill": ("Value", ("Edit",)),
    "invoke": ("Invoke", ("Button",)),
    "toggle": ("Toggle", ("CheckBox",)),
    "select": ("SelectionItem", ("RadioButton", "ListItem")),
    "expand": ("ExpandCollapse", ("TreeItem",)),
    "collapse": ("ExpandCollapse", ("TreeItem",)),
}

CONFIRMATION_NAME = re.compile(
    r"отправ|удал|оплат|купить|опубликов|подписать|перевести|разрешить|оформить заказ|сохранить|"
    r"подтвердить|установить|запустить|поделиться|применить|"
    r"\b(ok|yes|send|delete|pay|buy|publish|submit|allow|transfer|purchase|save|confirm|install|"
    r"run|share|invite|apply)\b|^\s*(да|ок)\s*$",
    re.IGNORECASE,
)


class BackgroundBlocked(RuntimeError):
    pass


class BackgroundUnsupported(RuntimeError):
    pass


@dataclass(frozen=True)
class Target:
    runtime: tuple
    automation_id: str
    control_type: int
    name: str
    review: bool

    @classmethod
    def from_element(cls, element, *, review: bool):
        return cls(tuple(element.GetRuntimeId()), element.CurrentAutomationId, element.CurrentControlType,
                   element.CurrentName, review)


@dataclass(frozen=True)
class Result:
    status: Literal["available", "verified", "unsupported", "blocked", "unverified"]
    reason: str = ""
    input_sent: bool = False


class _WindowsUIA:
    def __init__(self, automation, uia):
        self.automation = automation
        self.uia = uia
        self.user = c.WinDLL("user32", use_last_error=True)
        self.kernel = c.WinDLL("kernel32", use_last_error=True)
        self.user.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
        self.user.GetAncestor.argtypes = [w.HWND, w.UINT]
        self.user.GetAncestor.restype = w.HWND
        self.user.GetForegroundWindow.restype = w.HWND
        for function in (self.user.IsWindow, self.user.IsWindowVisible, self.user.IsIconic, self.user.IsWindowEnabled):
            function.argtypes = [w.HWND]
        self.user.GetWindowTextW.argtypes = [w.HWND, w.LPWSTR, c.c_int]
        self.user.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, c.c_int]
        self.kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        self.kernel.OpenProcess.restype = w.HANDLE
        self.kernel.GetProcessTimes.argtypes = [w.HANDLE] + [c.POINTER(w.FILETIME)] * 4
        self.kernel.CloseHandle.argtypes = [w.HANDLE]

    def process_start(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            raise BackgroundBlocked("Не удалось проверить экземпляр процесса")
        try:
            created, exited, kernel, user = (w.FILETIME() for _ in range(4))
            if not self.kernel.GetProcessTimes(handle, c.byref(created), c.byref(exited),
                                               c.byref(kernel), c.byref(user)):
                raise BackgroundBlocked("Не удалось проверить экземпляр процесса")
            return created.dwHighDateTime, created.dwLowDateTime
        finally:
            self.kernel.CloseHandle(handle)

    def window(self, hwnd):
        user = self.user
        if not user.IsWindow(hwnd):
            raise BackgroundBlocked("Привязанное окно закрыто")
        if not user.IsWindowVisible(hwnd):
            raise BackgroundBlocked("Привязанное окно скрыто")
        if user.GetAncestor(hwnd, 2) != hwnd:
            raise BackgroundBlocked("Привязанное окно больше не является отдельным окном")
        if user.IsIconic(hwnd):
            raise BackgroundBlocked("Привязанное окно свёрнуто")
        if not user.IsWindowEnabled(hwnd):
            raise BackgroundBlocked("Привязанное окно заблокировано, возможно открыто модальное окно")
        pid = w.DWORD()
        thread_id = user.GetWindowThreadProcessId(hwnd, c.byref(pid))
        if not thread_id or not pid.value:
            raise BackgroundBlocked("Не удалось определить процесс окна")
        created = self.process_start(pid.value)
        root = self.automation.ElementFromHandle(hwnd)
        if not root or root.CurrentProcessId != pid.value:
            raise BackgroundBlocked("UI Automation не подтвердил принадлежность окна процессу")
        caption = c.create_unicode_buffer(32768)
        user.GetWindowTextW(hwnd, caption, len(caption))
        return (pid.value, created, thread_id, tuple(root.GetRuntimeId()), caption.value), root

    def window_class(self, hwnd):
        class_name = c.create_unicode_buffer(256)
        if not self.user.GetClassNameW(hwnd, class_name, len(class_name)):
            raise BackgroundBlocked("Не удалось определить класс привязанного окна")
        return class_name.value

    def focus(self):
        hwnd = self.user.GetForegroundWindow()
        element = self.automation.GetFocusedElement()
        if not hwnd or not element:
            raise BackgroundBlocked("Не удалось проверить текущее состояние фокуса")
        pid = element.CurrentProcessId
        runtime = tuple(element.GetRuntimeId() or ())
        if not pid or not runtime or self.user.GetForegroundWindow() != hwnd:
            raise BackgroundBlocked("Не удалось подтвердить стабильный фокус")
        return hwnd, pid, runtime

    def elements(self, root, target):
        condition = self.automation.CreatePropertyCondition(self.uia.UIA_ControlTypePropertyId, target.control_type)
        if target.automation_id:
            automation_id = self.automation.CreatePropertyCondition(self.uia.UIA_AutomationIdPropertyId,
                                                                    target.automation_id)
            condition = self.automation.CreateAndCondition(condition, automation_id)
        matches = root.FindAll(self.uia.TreeScope_Descendants, condition)
        return (matches.GetElement(index) for index in range(matches.Length))

    def belongs_to_window(self, element, hwnd):
        native = element.CurrentNativeWindowHandle
        return not native or self.user.GetAncestor(native, 2) == hwnd

    def pattern(self, element, name):
        try:
            pattern = element.GetCurrentPattern(getattr(self.uia, f"UIA_{name}PatternId"))
            if pattern:
                return pattern.QueryInterface(getattr(self.uia, f"IUIAutomation{name}Pattern"))
        except Exception as error:
            hresult = getattr(error, "hresult", 0)
            if (hresult & 0xFFFFFFFF) not in (0x80004002, 0x80040204):
                raise
        raise BackgroundUnsupported(f"Элемент не поддерживает UIA {name}")


@contextmanager
def _native_uia():
    from comtypes import CoInitialize, CoUninitialize
    from comtypes.client import CreateObject, GetModule

    CoInitialize()
    try:
        uia = GetModule("UIAutomationCore.dll")
        api = _WindowsUIA(CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation), uia)
        try:
            yield api
        finally:
            api.automation = None
    finally:
        CoUninitialize()


@contextmanager
def open_background(hwnd, pid, *, context, expected_context, valid, api=None):
    provider = _native_uia() if api is None else nullcontext(api)
    with provider as connected:
        window = _BackgroundWindow(connected, hwnd, pid, context, expected_context, valid)
        try:
            yield window
        finally:
            window.api = None


class _BackgroundWindow:
    def __init__(self, api, hwnd, pid, context, expected_context, valid):
        self.api = api
        self.hwnd = hwnd
        self.pid = pid
        self.context = context
        self.expected_context = expected_context
        self.valid = valid
        self.owner = get_ident()
        self.uncertain = False
        self.identity = None
        try:
            self.identity, _ = self._inspect_window()
        except BackgroundBlocked:
            raise
        except Exception as error:
            raise BackgroundBlocked("Не удалось прочитать состояние привязанного окна через UI Automation") from error

    def _inspect_window(self):
        if self.api is None or get_ident() != self.owner:
            raise BackgroundBlocked("Фоновое окно недоступно в текущем потоке")
        if not self.valid():
            raise BackgroundBlocked("Доступ к окну отозван")
        identity, root = self.api.window(self.hwnd)
        if identity[0] != self.pid or not identity[3] or (self.identity is not None and identity != self.identity):
            raise BackgroundBlocked("Изменился экземпляр окна, процесса или заголовок")
        if self.context(root) != self.expected_context:
            raise BackgroundBlocked("Изменился контекст выбранного окна")
        if not self.valid():
            raise BackgroundBlocked("Доступ к окну отозван")
        return identity, root

    def root(self):
        return self._inspect_window()[1]

    def _check_element(self, element, target, *, before):
        if (tuple(element.GetRuntimeId()) != target.runtime or element.CurrentProcessId != self.pid
                or not self.api.belongs_to_window(element, self.hwnd)
                or element.CurrentControlType != target.control_type
                or element.CurrentAutomationId != target.automation_id):
            raise BackgroundBlocked("Изменилась принадлежность элемента выбранному окну")
        if element.CurrentIsPassword:
            raise BackgroundUnsupported("Ввод в парольное поле недоступен")
        if element.CurrentIsOffscreen:
            raise BackgroundBlocked("Элемент вне отображаемой области")
        if before and (not element.CurrentIsEnabled or element.CurrentName != target.name):
            raise BackgroundBlocked("Изменилась подпись или доступность элемента")

    def _resolve(self, root, target, *, before):
        matches = [element for element in self.api.elements(root, target)
                   if tuple(element.GetRuntimeId()) == target.runtime]
        if len(matches) != 1:
            raise BackgroundBlocked("Элемент исчез или его идентификатор неоднозначен")
        element = matches[0]
        self._check_element(element, target, before=before)
        return element

    def _read_and_write(self, operation, pattern, text, effect):
        if operation == "fill":
            return lambda current, value: value.CurrentValue, lambda: pattern.SetValue(text), "", text
        if operation == "invoke":
            return lambda current, value: effect(current), pattern.Invoke, False, True
        if operation == "toggle":
            state = pattern.CurrentToggleState
            if state not in (0, 1):
                raise BackgroundUnsupported("Переключатель находится в неопределённом состоянии")
            return lambda current, value: value.CurrentToggleState, pattern.Toggle, state, 1 - state
        if operation == "select":
            return lambda current, value: value.CurrentIsSelected, pattern.Select, False, True
        read = lambda current, value: value.CurrentExpandCollapseState
        if operation == "expand":
            return read, pattern.Expand, 0, 1
        return read, pattern.Collapse, (1, 2), 0

    def perform(self, operation, target, *, text=None, effect=None, dry_run=False, timeout=0.8):
        attempted = False
        try:
            if self.uncertain:
                raise BackgroundBlocked("Сначала вручную проверьте эффект предыдущего действия")
            if operation not in OPERATIONS:
                raise BackgroundUnsupported("У операции нет адресного UIA действия")
            if target.review is not False or (operation != "fill" and CONFIRMATION_NAME.search(target.name or "")):
                raise BackgroundUnsupported("Действие требует подтверждения")
            if not target.runtime:
                raise BackgroundBlocked("У элемента нет идентификатора UI Automation")
            if operation == "fill" and (not isinstance(text, str) or not text.strip() or not text.isprintable()):
                raise BackgroundUnsupported("Для заполнения нужна непустая строка без управляющих символов")
            if operation == "invoke" and not callable(effect):
                raise BackgroundUnsupported("Для Invoke требуется проверяемый эффект на том же элементе")
            if not isfinite(timeout) or timeout < 0:
                raise BackgroundUnsupported("Некорректное время проверки")
            root = self.root()
            if operation == "fill" and self.api.window_class(self.hwnd) == "Chrome_WidgetWin_1":
                raise BackgroundUnsupported("Фоновое заполнение Chromium недоступно: UIA SetValue может перевести фокус")
            focus = self.api.focus()
            element = self._resolve(root, target, before=True)
            pattern_name, control_types = OPERATIONS[operation]
            if target.control_type not in {getattr(self.api.uia, f"UIA_{name}ControlTypeId") for name in control_types}:
                raise BackgroundUnsupported(f"Тип элемента не поддерживается для UIA {pattern_name}")
            pattern = self.api.pattern(element, pattern_name)
            read, write, before, expected = self._read_and_write(operation, pattern, text, effect)
            self.root()
            self._check_element(element, target, before=True)
            if operation == "fill" and pattern.CurrentIsReadOnly:
                raise BackgroundUnsupported("Поле доступно только для чтения")
            state = read(element, pattern)
            permitted = before if isinstance(before, tuple) else (before,)
            if state not in permitted:
                raise BackgroundBlocked("Начальное состояние изменилось, поле занято или эффект уже достигнут")
            if self.api.focus() != focus:
                raise BackgroundBlocked("Фокус изменился до действия")
            if not self.valid():
                raise BackgroundBlocked("Доступ к окну отозван")
            if dry_run:
                return Result("available")

            attempted = True
            self.uncertain = True
            write()
            deadline = monotonic() + timeout
            while True:
                if self.api.focus() != focus:
                    raise BackgroundBlocked("Изменилось состояние фокуса")
                current = self._resolve(self.root(), target, before=False)
                verification = None if operation == "invoke" else self.api.pattern(current, pattern_name)
                if read(current, verification) == expected:
                    self.root()
                    if self.api.focus() != focus:
                        raise BackgroundBlocked("Изменилось состояние фокуса")
                    self.uncertain = False
                    return Result("verified", input_sent=True)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise BackgroundBlocked("UI Automation не подтвердил ожидаемый результат")
                sleep(min(0.04, remaining))
        except BackgroundUnsupported as error:
            status, reason = "unsupported", str(error)
        except BackgroundBlocked as error:
            status, reason = "blocked", str(error)
        except Exception:
            status, reason = "blocked", "Не удалось выполнить операцию или прочитать состояние через UI Automation"
        if attempted:
            return Result("unverified", reason, input_sent=True)
        return Result(status, reason)
