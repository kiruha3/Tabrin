import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass, replace
from os.path import normcase
from pathlib import Path

from .sky_metrics import check_cursor, mark
from .win_ui import InputSent, NativeInput, automation, cursor, foreground, guard, kernel, title, uia, user, wait_for
from .window import pid


_GA_ROOT = 2
_GA_ROOTOWNER = 3
_GW_OWNER = 4
_OPEN_TITLES = {"open", "open file", "открытие", "открытие файла", "открыть"}


class _ProcessEntry(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD), ("heap", c.c_size_t),
        ("module", w.DWORD), ("threads", w.DWORD), ("parent", w.DWORD), ("priority", w.LONG),
        ("flags", w.DWORD), ("name", w.WCHAR * 260),
    ]


user.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, c.c_int]
user.GetWindowThreadProcessId.argtypes = [w.HWND, c.POINTER(w.DWORD)]
for _window_query in (user.IsWindow, user.IsWindowVisible, user.IsWindowEnabled, user.IsIconic):
    _window_query.argtypes = [w.HWND]
kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
kernel.Process32FirstW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
kernel.Process32NextW.argtypes = [w.HANDLE, c.POINTER(_ProcessEntry)]
kernel.GetProcessTimes.argtypes = [w.HANDLE] + [c.POINTER(w.FILETIME)] * 4


class _PickerError(RuntimeError):
    pass


def _check(condition, reason):
    if not condition:
        raise _PickerError(reason)


def _class_name(hwnd):
    name = c.create_unicode_buffer(256)
    user.GetClassNameW(hwnd, name, len(name))
    return name.value


def _owned_dialogs(owner):
    dialogs = set()

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(hwnd, _):
        if user.GetWindow(hwnd, _GW_OWNER) == owner and _class_name(hwnd) == "#32770":
            dialogs.add(hwnd)
        return True

    _check(user.EnumWindows(collect, 0), "Не удалось проверить список окон")
    return dialogs


def _parent_pid(process_id):
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    _check(snapshot and snapshot != c.c_void_p(-1).value, "Не удалось проверить родство процессов")
    try:
        row = _ProcessEntry()
        row.size = c.sizeof(row)
        found = kernel.Process32FirstW(snapshot, c.byref(row))
        while found:
            if row.pid == process_id:
                return row.parent
            found = kernel.Process32NextW(snapshot, c.byref(row))
        return 0
    finally:
        kernel.CloseHandle(snapshot)


def _process_identity(process_id):
    handle = kernel.OpenProcess(0x1000, False, process_id)
    _check(handle, "Не удалось проверить процесс диалога")
    try:
        path = c.create_unicode_buffer(32768)
        size = w.DWORD(len(path))
        created, exited, kernel_time, user_time = (w.FILETIME() for _ in range(4))
        _check(kernel.QueryFullProcessImageNameW(handle, 0, path, c.byref(size))
               and kernel.GetProcessTimes(handle, c.byref(created), c.byref(exited),
                                          c.byref(kernel_time), c.byref(user_time)),
               "Не удалось проверить экземпляр процесса")
        started = (created.dwHighDateTime << 32) | created.dwLowDateTime
        return normcase(path.value), started
    finally:
        kernel.CloseHandle(handle)


@dataclass(frozen=True)
class _Dialog:
    hwnd: int
    pid: int
    caption: str
    runtime: tuple
    process_identity: tuple | None


@dataclass(frozen=True)
class _Controls:
    editor: object
    button: object
    value: object
    invoke: object
    signature: tuple


def _runtime(element):
    return tuple(element.GetRuntimeId() or ())


def _pattern(element, name):
    provider = element.GetCurrentPattern(getattr(uia, f"UIA_{name}PatternId"))
    _check(provider, "В диалоге недоступна требуемая операция UI Automation")
    return provider.QueryInterface(getattr(uia, f"IUIAutomation{name}Pattern"))


def _find(root, automation_id, control_type):
    condition = automation.CreateAndCondition(
        automation.CreatePropertyCondition(uia.UIA_AutomationIdPropertyId, automation_id),
        automation.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, control_type),
    )
    matches = root.FindAll(uia.TreeScope_Descendants, condition)
    _check(matches.Length <= 1, "Элемент диалога неоднозначен")
    return matches.GetElement(0) if matches.Length else None


def _usable(element, dialog, class_name, automation_id, control_type):
    hwnd = element.CurrentNativeWindowHandle
    return (hwnd and user.GetAncestor(hwnd, _GA_ROOT) == dialog.hwnd
            and element.CurrentProcessId == dialog.pid
            and element.CurrentClassName == class_name and element.CurrentAutomationId == automation_id
            and element.CurrentControlType == control_type and element.CurrentFrameworkId == "Win32"
            and element.CurrentIsEnabled and not element.CurrentIsOffscreen and not element.CurrentIsPassword)


def _usable_controls(editor, button, dialog):
    return (_usable(editor, dialog, "Edit", "1148", uia.UIA_EditControlTypeId)
            and _usable(button, dialog, "Button", "1", uia.UIA_ButtonControlTypeId)
            and (button.CurrentName or "").replace("&", "").strip().casefold() in {"open", "открыть"})


def choose_file(window, valid, open_picker, path, check_file):
    attempted = False
    stage = "Не удалось подготовить выбор файла"
    try:
        _check(isinstance(path, Path) and path.is_absolute() and path.name,
               "Для выбора нужен разрешённый абсолютный путь к файлу")
        text = str(path)
        _check(not any(ord(char) < 32 or char in '"*?' for char in text),
               "Путь нельзя передать системному диалогу")
        owner, owner_pid = window.hwnd, window.pid

        def check_owner(*, active):
            guard()
            window.verify(active=active)
            _check(window.hwnd == owner and window.pid == owner_pid and title(owner) == owner_title,
                   "Исходное окно изменилось")
            point = cursor()
            check_cursor(point)
            _check(point == initial_cursor and valid(), "Управление остановлено или курсор перемещён")

        def check_trusted_file():
            try:
                check_file()
            except Exception:
                raise _PickerError("Файл изменился или стал недоступен") from None

        def owned_by_target(hwnd):
            return (user.GetAncestor(hwnd, _GA_ROOT) == hwnd and user.GetWindow(hwnd, _GW_OWNER) == owner
                    and user.GetAncestor(hwnd, _GA_ROOTOWNER) == owner)

        def native_dialog(hwnd, *, allow_hidden=False):
            _check(hwnd and hwnd != owner and hwnd not in existing
                   and user.IsWindow(hwnd) and (allow_hidden or user.IsWindowVisible(hwnd))
                   and user.IsWindowEnabled(hwnd) and not user.IsIconic(hwnd) and not user.IsWindowEnabled(owner)
                   and owned_by_target(hwnd) and _class_name(hwnd) == "#32770",
                   "Активное окно не является новым диалогом открытия выбранного окна")
            owned = _owned_dialogs(owner)
            visible = {item for item in owned if user.IsWindowVisible(item)}
            _check(hwnd in owned and visible <= {hwnd}, "Уникальность системного диалога не подтверждена")
            shown = hwnd in visible
            _check(allow_hidden or shown, "Системный диалог не виден")
            caption, process_id = title(hwnd), pid(hwnd)
            _check(process_id and caption.strip().casefold() in _OPEN_TITLES and foreground() == hwnd,
                   "Диалог открытия файла не подтверждён")
            return caption, process_id, shown

        def dialog_root(hwnd, process_id, *, allow_unready=False):
            root = automation.ElementFromHandle(hwnd)
            if allow_unready and not root:
                return None
            _check(root and root.CurrentNativeWindowHandle == hwnd and root.CurrentProcessId == process_id
                   and root.CurrentClassName == "#32770" and root.CurrentFrameworkId == "Win32"
                   and root.CurrentControlType == uia.UIA_WindowControlTypeId and root.CurrentIsEnabled
                   and not root.CurrentIsPassword and (allow_unready or not root.CurrentIsOffscreen),
                   "UI Automation не подтвердил системный диалог")
            return root

        def verify_process(dialog):
            if dialog.process_identity is not None:
                _check(_process_identity(owner_pid) == owner_process
                       and _process_identity(dialog.pid) == dialog.process_identity, "Процесс диалога изменился")

        def discover():
            nonlocal pending
            check_owner(active=False)
            hwnd = foreground()
            if pending is None and (not hwnd or hwnd == owner):
                return None
            _check(pending is None or hwnd == pending.hwnd, "Диалог открытия изменился")
            caption, process_id, shown = native_dialog(hwnd, allow_hidden=True)

            if pending is None:
                identity = None
                if process_id != owner_pid:
                    _check(owner_process is not None, "Диалог принадлежит другому процессу")
                    identity = _process_identity(process_id)
                    _check(identity[0] == owner_process[0] and identity[1] >= owner_process[1]
                           and _parent_pid(process_id) == owner_pid, "Диалог принадлежит другому процессу")
                pending = _Dialog(hwnd, process_id, caption, (), identity)
            else:
                _check((caption, process_id) == (pending.caption, pending.pid), "Диалог открытия изменился")
                verify_process(pending)

            root = dialog_root(hwnd, process_id, allow_unready=True)
            runtime = _runtime(root) if root else ()
            _check(not pending.runtime or runtime == pending.runtime, "Диалог открытия изменился")
            if not runtime:
                return None
            if not pending.runtime:
                pending = replace(pending, runtime=runtime)
            ready = shown and not root.CurrentIsOffscreen
            _check(foreground() == hwnd, "Диалог открытия изменился")
            return pending if ready else None

        def verify_identity(dialog):
            verify_process(dialog)
            root = dialog_root(dialog.hwnd, dialog.pid)
            _check(_runtime(root) == dialog.runtime and foreground() == dialog.hwnd,
                   "Диалог открытия изменился")
            return root

        def verify_dialog(dialog):
            check_owner(active=False)
            _check(native_dialog(dialog.hwnd) == (dialog.caption, dialog.pid, True), "Диалог открытия изменился")
            return verify_identity(dialog)

        def read_controls(dialog):
            root = verify_dialog(dialog)
            editor = _find(root, "1148", uia.UIA_EditControlTypeId)
            button = _find(root, "1", uia.UIA_ButtonControlTypeId)
            verify_identity(dialog)
            if editor is None or button is None:
                return None
            signature = _runtime(editor), _runtime(button)
            _check(all(signature) and len({dialog.runtime, *signature}) == 3
                   and _usable_controls(editor, button, dialog), "Элементы диалога изменились")
            value = _pattern(editor, "Value")
            _check(not value.CurrentIsReadOnly, "Поле имени файла доступно только для чтения")
            return _Controls(editor, button, value, _pattern(button, "Invoke"), signature)

        def check_action(dialog, signature, expected):
            controls = read_controls(dialog)
            _check(controls and controls.signature == signature, "Элементы диалога изменились")
            editor, button = controls.editor, controls.button
            focus = automation.GetFocusedElement()
            _check(focus and focus.CurrentProcessId == dialog.pid and _runtime(focus) == controls.signature[0]
                   and editor.CurrentHasKeyboardFocus and automation.CompareElements(editor, focus),
                   "Фокус поля имени файла изменился")
            verify_dialog(dialog)
            _check((_runtime(editor), _runtime(button)) == signature and _usable_controls(editor, button, dialog)
                   and not controls.value.CurrentIsReadOnly, "Поле имени файла или кнопка открытия изменились")
            _check(pid(dialog.hwnd) == dialog.pid and controls.value.CurrentValue == expected,
                   "Поле имени файла или процесс диалога изменились")
            _check(editor.CurrentHasKeyboardFocus, "Фокус поля имени файла изменился")
            guard()
            _check(valid(), "Управление остановлено")
            point = cursor()
            check_cursor(point)
            _check(point == initial_cursor, "Курсор был перемещён")
            _check(owned_by_target(dialog.hwnd) and user.IsWindowVisible(dialog.hwnd)
                   and user.IsWindowEnabled(dialog.hwnd) and not user.IsWindowEnabled(owner)
                   and title(dialog.hwnd) == dialog.caption and foreground() == dialog.hwnd,
                   "Контекст диалога изменился")
            return controls

        def verify_closing_dialog(dialog):
            hwnd = dialog.hwnd
            if not user.IsWindow(hwnd):
                return
            try:
                _check(owned_by_target(hwnd) and pid(hwnd) == dialog.pid and _class_name(hwnd) == "#32770",
                       "Диалог открытия изменился")
                verify_process(dialog)
                root = automation.ElementFromHandle(hwnd)
                if root:
                    _check(root.CurrentNativeWindowHandle == hwnd and root.CurrentProcessId == dialog.pid
                           and _runtime(root) in ((), dialog.runtime), "Диалог открытия изменился")
            except _PickerError:
                if user.IsWindow(hwnd):
                    raise

        def return_foreground(dialog):
            active = foreground()
            _check(not active or active in (owner, dialog.hwnd), "Активировалось другое окно")
            return active

        def returned(dialog):
            check_owner(active=False)
            return_foreground(dialog)
            verify_closing_dialog(dialog)
            _check(not any(item != dialog.hwnd and user.IsWindowVisible(item) for item in _owned_dialogs(owner)),
                   "У исходного окна появился другой системный диалог")
            if return_foreground(dialog) != owner:
                return False
            check_owner(active=True)
            return (return_foreground(dialog) == owner and not user.IsWindowVisible(dialog.hwnd)
                    and user.IsWindowEnabled(owner))

        with NativeInput():
            guard()
            window.verify()
            owner_title = title(owner)
            initial_cursor = cursor()
            check_cursor(initial_cursor)
            check_owner(active=True)
            existing = _owned_dialogs(owner)
            _check(not any(user.IsWindowVisible(item) for item in existing) and user.IsWindowEnabled(owner),
                   "У исходного окна уже открыт диалог")
            owner_process = _process_identity(owner_pid) if _class_name(owner) == "Chrome_WidgetWin_1" else None
            check_trusted_file()
            check_owner(active=True)
            _check(user.IsWindowEnabled(owner) and _owned_dialogs(owner) == existing, "Окна изменились до открытия")
            _check(valid() and foreground() == owner, "Управление остановлено или фокус изменился")
            stage = "Не удалось подтвердить открытие системного диалога"
            pending = None
            attempted = True
            open_picker()
            dialog = wait_for(discover, stage, 3.0)

            stage = "Не удалось подтвердить поле имени файла"
            initial = wait_for(lambda: read_controls(dialog), stage, 1.2)
            previous = initial.value.CurrentValue
            _check(isinstance(previous, str), "Состояние поля имени файла неизвестно")
            mark("input_started")
            controls = check_action(dialog, initial.signature, previous)
            controls.value.SetValue(text)
            mark("input")

            stage = "Не удалось подтвердить выбор файла"
            check_trusted_file()
            mark("input_started")
            controls = check_action(dialog, initial.signature, text)
            controls.invoke.Invoke()
            mark("input")

            stage = "Возврат к исходному окну не подтверждён"
            wait_for(lambda: returned(dialog), stage, 2.5)
    except Exception as error:
        reason = str(error) if isinstance(error, _PickerError) else stage
        if attempted:
            raise InputSent(f"{reason}. Проверьте результат, повтор отключён") from None
        raise RuntimeError(reason) from None
