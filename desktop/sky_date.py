from dataclasses import dataclass
from datetime import date
from ctypes.wintypes import POINT
import re

from comtypes import COMError

from .sky_metrics import check_cursor, mark
from .win_ui import (
    InputSent, NativeInput, at_point, automation, bounds, cursor, key_event, require, title, uia, user, wait_for,
)
from .window import check_uncovered, overlaps


_DATE_TYPES = {"date picker", "окно выбора даты", "поле выбора даты"}
_SEGMENT_NAMES = {"year": "year", "month": "month", "day": "day",
                  "год": "year", "месяц": "month", "день": "day"}
_ORDER = ("year", "month", "day")
_UNREADABLE = ("occupied", b"")


@dataclass(frozen=True)
class _Segment:
    element: object
    runtime: tuple
    name: str
    minimum: int
    maximum: int
    value: int
    read_only: bool


def _parse(text):
    if isinstance(text, str):
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            parts = text.split("-")
        elif re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4}", text):
            parts = reversed(text.split("."))
        else:
            parts = ()
        if parts:
            try:
                return date(*map(int, parts))
            except ValueError:
                pass
    raise RuntimeError("Укажите допустимую дату в формате ГГГГ-ММ-ДД или ДД.ММ.ГГГГ")


def date_fingerprint(text):
    from .sky_controls import fingerprint

    return fingerprint(_parse(text).isoformat())


def _is_date(element):
    return (element.CurrentControlType == uia.UIA_EditControlTypeId
            and (element.CurrentLocalizedControlType or "").strip().casefold() in _DATE_TYPES)


def _available(element, pid):
    return (element.CurrentProcessId == pid and element.CurrentIsEnabled
            and not element.CurrentIsOffscreen and not element.CurrentIsPassword)


def _segments(parent):
    pid = parent.CurrentProcessId
    require(_available(parent, pid), "Поле даты недоступно")
    spinner = uia.UIA_SpinnerControlTypeId
    condition = automation.CreatePropertyCondition(uia.UIA_ControlTypePropertyId, spinner)
    children = parent.FindAll(uia.TreeScope_Descendants, condition)
    require(children.Length == len(_ORDER), "Сегменты даты не распознаны")

    found = {}
    seen = {tuple(parent.GetRuntimeId())}
    for index in range(children.Length):
        element = children.GetElement(index)
        name = (element.CurrentName or "").strip()
        part = _SEGMENT_NAMES.get(name.split(maxsplit=1)[0].casefold()) if name else None
        runtime = tuple(element.GetRuntimeId())
        require(part and part not in found and runtime and runtime not in seen
                and element.CurrentControlType == spinner and _available(element, pid),
                "Сегмент даты изменился или недоступен")
        provider = element.GetCurrentPattern(uia.UIA_RangeValuePatternId)
        require(provider, "Значение сегмента даты недоступно")
        data = provider.QueryInterface(uia.IUIAutomationRangeValuePattern)
        numbers = (data.CurrentMinimum, data.CurrentMaximum, data.CurrentValue)
        require(all(float(number).is_integer() for number in numbers), "Недопустимый диапазон сегмента даты")
        minimum, maximum, value = map(int, numbers)
        lower_max, upper_max = {"year": (32, 275760), "month": (12, 12), "day": (28, 31)}[part]
        require(1 <= minimum <= maximum and lower_max <= maximum <= upper_max
                and (value == 0 or minimum <= value <= maximum),
                "Недопустимый диапазон сегмента даты")
        found[part] = _Segment(element, runtime, name, minimum, maximum, value, data.CurrentIsReadOnly)
        seen.add(runtime)
    return tuple(found[part] for part in _ORDER)


def _belongs_to_date(element, runtime, pid):
    for _ in range(16):
        element = automation.RawViewWalker.GetParentElement(element)
        if not element or element.CurrentProcessId != pid:
            return False
        if _is_date(element):
            return tuple(element.GetRuntimeId()) == runtime
    return False

def _require_window_at(hwnd, point):
    handle = user.WindowFromPoint(point)
    require(handle and user.GetAncestor(handle, 2) == hwnd, "Сегмент даты перекрыт")


def _hit_segment(window, parent, segment):
    left, top, right, bottom = box = bounds(segment.element)
    pl, pt, pr, pb = parent_box = bounds(parent)
    x, y = (left + right) // 2, (top + bottom) // 2
    require(pl <= left < x < right <= pr and pt <= top < y < bottom <= pb,
            "Сегмент вышел за границы поля даты")
    point = POINT(x, y)

    _require_window_at(window.hwnd, point)
    parent_hit = not at_point(x, y, segment.runtime, window.hwnd)
    if parent_hit:
        require(at_point(x, y, tuple(parent.GetRuntimeId()), window.hwnd),
                "Windows нашла другую цель под указателем")
    return box, parent_box, point, parent_hit


def date_state(element):
    from .sky_controls import fingerprint

    try:
        if not _is_date(element):
            return None
        values = tuple(segment.value for segment in _segments(element))
        if not any(values):
            return "empty", b""
        if all(values):
            return "occupied", fingerprint(date(*values).isoformat())
    except (COMError, RuntimeError, TypeError, ValueError):
        pass
    return _UNREADABLE


def set_date(window, valid, source, selected, text, caption):
    from .sky_controls import Accessible, controls, value_of

    requested = _parse(text)
    target = (requested.year, requested.month, requested.day)
    require(type(source) is Accessible and selected is not None
            and selected.role == "textbox" and getattr(selected, "date", False) is True and selected.review is False
            and selected.label == selected.public and selected.label.strip()
            and selected.runtime and selected.state == "empty" and not selected.fingerprint
            and caption is not None, "Поле даты недоступно для ввода")

    def check_window():
        window.verify()
        require(source.context_key(title(window.hwnd)) == caption, "Контекст окна изменился")
        require(valid(), "Управление остановлено")

    def check_context():
        check_window()
        require(source.documents(window) == documents, "Открытый документ изменился")
        check_window()

    def focused_element():
        element = automation.GetFocusedElement()
        require(element and element.CurrentProcessId == window.pid and not element.CurrentIsPassword,
                "Фокус поля даты не подтверждён")
        runtime = tuple(element.GetRuntimeId())
        require(runtime, "Фокус поля даты не подтверждён")
        return element, runtime

    def check_pointer():
        position = cursor()
        check_cursor(position)
        require(position == initial_cursor, "Курсор был перемещён")

    def find_parent():
        matches = [(element, entry) for element, entry in controls(window, valid, source)
                   if entry.runtime == selected.runtime]
        require(len(matches) == 1, "Поле даты изменилось")
        element, entry = matches[0]
        require(entry.role == selected.role and getattr(entry, "date", False) is True
                and entry.label == entry.public == selected.label and entry.review is False,
                "Поле даты изменилось или недоступно")
        return element

    def read_segments(parent):
        require(tuple(parent.GetRuntimeId()) == selected.runtime
                and (parent.CurrentName or "").strip() == selected.label
                and _is_date(parent) and _available(parent, window.pid)
                and not value_of(parent).CurrentIsReadOnly,
                "Поле даты изменилось или недоступно")
        segments = _segments(parent)
        require(not any(segment.read_only for segment in segments), "Сегменты даты доступны только для чтения")
        return segments

    def read_current(parent):
        segments = read_segments(parent)
        require(tuple((segment.runtime, segment.name) for segment in segments) == signature,
                "Сегменты даты изменились")
        return segments

    def checked_target(index, previous, expected_focus, *, typing=False):
        check_window()
        check_pointer()
        first = read_current(parent)[index]
        box, parent_box, point, parent_hit = _hit_segment(window, parent, first)
        if typing:
            actual, runtime = focused_element()
            require(runtime == first.runtime and first.element.CurrentHasKeyboardFocus
                    and automation.CompareElements(first.element, actual), "Фокус поля даты изменился")

        check_context()
        if typing:
            mark("input_started")
        require(focused_element()[1] in expected_focus, "Фокус поля даты изменился")
        check_context()
        segments = read_current(parent)
        segment = segments[index]
        require(bounds(segment.element) == box and bounds(parent) == parent_box
                and segment.minimum <= target[index] <= segment.maximum
                and _belongs_to_date(segment.element, selected.runtime, window.pid)
                and tuple(item.value for item in segments) == previous,
                "Значение или расположение сегмента даты изменилось")
        if parent_hit:
            require(not any(overlaps(box, bounds(other.element)) for other in segments
                            if other.runtime != segment.runtime),
                    "Сегмент даты перекрыт")
            check_uncovered(window.hwnd, box, allow_client_render=True)
        check_pointer()
        if typing:
            require(segment.element.CurrentHasKeyboardFocus, "Фокус поля даты изменился")
        check_window()
        _require_window_at(window.hwnd, point)
        require(valid(), "Управление остановлено")
        return segment

    attempted = False
    try:
        with NativeInput() as native:
            check_window()
            initial_cursor = cursor()
            check_cursor(initial_cursor)
            documents = source.documents(window)
            require(documents and all(documents) and len(set(documents)) == len(documents)
                    and (source.field_documents is None or source.field_documents == documents),
                    "Документ изменился. Выберите поле заново")
            _, initial_focus = focused_element()
            parent = find_parent()
            original = read_segments(parent)
            check_context()
            signature = tuple((segment.runtime, segment.name) for segment in original)
            inside = {selected.runtime, *(segment.runtime for segment in original)}
            require(not any(segment.value for segment in original), "Поле даты уже заполнено")

            for index, number in enumerate(target):
                previous = target[:index] + (0,) * (len(target) - index)
                expected_focus = inside if index else {initial_focus}
                segment = checked_target(index, previous, expected_focus)
                runtime = segment.runtime
                require(focused_element()[1] in expected_focus, "Фокус поля даты изменился")
                segment.element.SetFocus()

                def has_focus():
                    check_context()
                    actual, current = focused_element()
                    require(current == runtime or current in expected_focus, "Фокус поля даты изменился")
                    return (current == runtime and segment.element.CurrentHasKeyboardFocus
                            and automation.CompareElements(segment.element, actual))

                wait_for(has_focus, "Сегмент даты не получил фокус", .8)
                digits = str(number).zfill(4 if index == 0 else 2)
                events = [key_event(ord(digit), up) for digit in digits for up in (False, True)]
                checked_target(index, previous, {runtime}, typing=True)
                attempted = True
                native._send(events)

                def confirmed():
                    check_context()
                    _, next_focus = focused_element()
                    values = tuple(item.value for item in read_current(parent))
                    require(next_focus in inside and values[:index] == previous[:index]
                            and values[index + 1:] == previous[index + 1:],
                            "Фокус или другие сегменты даты изменились")
                    return values[index] == number

                wait_for(confirmed, "Новое значение сегмента даты не подтверждено", 1.2)

            require(focused_element()[1] in inside, "Контекст поля даты изменился")
            check_context()
            require(tuple(item.value for item in read_current(find_parent())) == target,
                    "Полная дата не подтверждена")
            check_context()
            check_pointer()
            return dict(source="uia_date")
    except Exception as error:
        if attempted:
            raise InputSent("Не удалось подтвердить дату. Проверьте поле, повторный ввод отключён") from None
        if isinstance(error, RuntimeError):
            raise
        raise RuntimeError("Не удалось подтвердить доступность поля даты") from None
