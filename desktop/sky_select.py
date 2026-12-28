from ctypes.wintypes import POINT
from dataclasses import dataclass

from .sky_metrics import mark


GA_ROOT = 2
GA_ROOTOWNER = 3
GW_OWNER = 4


@dataclass(frozen=True)
class _Combo:
    element: object
    entry: object
    expansion: object
    state: int
    value: str


def select_option(window, valid, source, selected, text, caption):
    from .sky_controls import Accessible, controls, fingerprint, middle, value_of
    from .win_ui import (
        Control, InputSent, NativeInput, automation, bounds, frame_rect, require, title, uia, user, wait_for,
    )
    from .window import pid

    require(type(source) is Accessible and selected is not None
            and selected.role == "combobox" and selected.review is False
            and selected.label == selected.public and selected.label.strip()
            and selected.runtime and selected.state in ("", "collapsed", "expanded"),
            "Список недоступен для адресного выбора")
    require(isinstance(text, str) and text.strip() and text.isprintable() and caption is not None,
            "Не удалось подтвердить параметры выбора")

    collapsed = uia.ExpandCollapseState_Collapsed
    expanded = uia.ExpandCollapseState_Expanded
    states = {collapsed: "collapsed", expanded: "expanded"}
    attempted = False
    observed_expanded = False
    focus_scoped = False
    option_ids = {}

    def check_window():
        window.verify()
        require(valid(), "Управление остановлено")
        require(source.context_key(title(window.hwnd)) == caption, "Контекст окна изменился")

    def focused_element():
        element = automation.GetFocusedElement()
        require(element and element.CurrentProcessId == window.pid, "Фокус списка не подтверждён")
        runtime = tuple(element.GetRuntimeId())
        require(runtime, "Фокус списка не подтверждён")
        return element, runtime

    def check_context():
        check_window()
        require(source.documents(window) == documents, "Открытый документ изменился")
        check_window()

    def pattern(element, pattern_id, interface):
        provider = element.GetCurrentPattern(pattern_id)
        require(provider, "UI Automation не поддерживает выбор из списка")
        return provider.QueryInterface(interface)

    def read_combo(transition=None):
        check_context()
        initial_focus = focused_element()
        if transition is None:
            check_focus(initial_focus)
        matches = [(element, entry) for element, entry in controls(window, valid, source)
                   if entry.runtime == selected.runtime]
        require(len(matches) == 1, "Элемент списка изменился")
        element, entry = matches[0]
        require(entry.role == selected.role and entry.label == entry.public == selected.label
                and entry.review is False and tuple(element.GetRuntimeId()) == selected.runtime
                and element.CurrentControlType == uia.UIA_ComboBoxControlTypeId
                and (element.CurrentName or "").strip() == selected.label
                and element.CurrentProcessId == window.pid and element.CurrentIsEnabled
                and not element.CurrentIsOffscreen and not element.CurrentIsPassword,
                "Элемент списка изменился")
        expansion = pattern(element, uia.UIA_ExpandCollapsePatternId, uia.IUIAutomationExpandCollapsePattern)
        state = expansion.CurrentExpandCollapseState
        require(state in states and entry.state in ("", states[state]), "Состояние списка изменилось")
        value = value_of(element).CurrentValue
        require(isinstance(value, str) and entry.fingerprint == fingerprint(value),
                "Предыдущее значение списка изменилось")
        combo = _Combo(element, entry, expansion, state, value)
        check_context()
        if transition is not None:
            check_focus(initial_focus, combo, transition)
        check_focus(focused_element(), combo, transition)
        return combo

    def verify_hit(element, runtime, role, rect=None):
        control = Control.from_element(window.hwnd, element, role)
        require(control.runtime == runtime and control.pid == window.pid
                and (rect is None or control.rect == rect), "Цель выбора изменилась")
        x, y = middle(control.rect)
        if role != "option":
            control.verify(x, y)
            return
        point = POINT(x, y)
        hit = user.WindowFromPoint(point)
        popup = user.GetAncestor(hit, GA_ROOT) if hit else None
        if popup == window.hwnd:
            control.verify(x, y)
            return

        def owns_popup():
            return (popup and user.GetWindow(popup, GW_OWNER) == window.hwnd
                    and user.GetAncestor(popup, GA_ROOTOWNER) == window.hwnd
                    and user.IsWindowVisible(popup) and pid(popup) == pid(hit) == window.pid)

        require(owns_popup(), "Пункт списка перекрыт или принадлежит другому окну")
        popup_rect = frame_rect(popup)
        left, top, right, bottom = popup_rect
        x1, y1, x2, y2 = control.rect
        require(left <= x1 <= x < x2 <= right and top <= y1 <= y < y2 <= bottom,
                "Пункт списка вышел за пределы окна списка")

        def check_popup(*, hit_test=False, current=element):
            if hit_test:
                require(user.WindowFromPoint(point) == hit, "Окно списка изменилось")
                require(bounds(current) == control.rect and tuple(current.GetRuntimeId()) == runtime
                        and current.CurrentProcessId == window.pid and current.CurrentIsEnabled
                        and not current.CurrentIsOffscreen and not current.CurrentIsPassword
                        and current.CurrentName == text and belongs_to_combo(current),
                        "Пункт списка изменился")
            require(user.GetAncestor(hit, GA_ROOT) == popup and frame_rect(popup) == popup_rect and owns_popup(),
                    "Окно списка изменилось")

        check_popup(hit_test=True)
        return check_popup

    def combo_ancestor(element):
        for _ in range(32):
            element = automation.RawViewWalker.GetParentElement(element)
            if not element:
                return None
            if element.CurrentControlType == uia.UIA_ComboBoxControlTypeId:
                return element
        return None

    def target_combo(element):
        return bool(element and element.CurrentProcessId == window.pid
                    and tuple(element.GetRuntimeId()) == selected.runtime)

    def belongs_to_combo(option):
        return target_combo(combo_ancestor(option))

    def visible_option(combo, name, *, optional=False):
        matches = combo.element.FindAll(uia.TreeScope_Descendants, option_type)
        options = [matches.GetElement(index) for index in range(matches.Length)]
        named = [option for option in options if option.CurrentControlType == uia.UIA_ListItemControlTypeId
                 and not option.CurrentIsOffscreen and not option.CurrentIsPassword
                 and option.CurrentName == name and belongs_to_combo(option)]
        if not named or (optional and len(named) != 1):
            return None
        require(len(named) == 1, "Подходящий пункт списка неоднозначен")
        option = named[0]
        runtime = tuple(option.GetRuntimeId())
        usable = (runtime and option.CurrentIsEnabled and option.CurrentProcessId == window.pid
                  and sum(tuple(item.GetRuntimeId()) == runtime for item in options) == 1)
        if optional and not usable:
            return None
        require(usable, "Пункт списка изменился или недоступен")
        return option, runtime

    def remember_option(name, runtime):
        require(option_ids.get(name, runtime) == runtime, "Пункт списка изменился")
        option_ids[name] = runtime

    def remember_previous(combo):
        if original.value in option_ids:
            return
        previous = visible_option(combo, original.value, optional=True)
        if previous:
            raw = previous[0].GetCurrentPattern(uia.UIA_SelectionItemPatternId)
            if raw and raw.QueryInterface(uia.IUIAutomationSelectionItemPattern).CurrentIsSelected:
                remember_option(original.value, previous[1])

    def check_focus(sample, combo=None, transition=None):
        nonlocal focus, focus_scoped
        element, runtime = sample
        if runtime == focus and not focus_scoped:
            return
        require(runtime == focus or transition is not None, "Фокус изменился")
        if runtime == selected.runtime:
            require(element.CurrentControlType == uia.UIA_ComboBoxControlTypeId
                    and (element.CurrentName or "").strip() == selected.label and not element.CurrentIsPassword,
                    "Фокус списка не подтверждён")
        else:
            require(element.CurrentControlType == uia.UIA_ListItemControlTypeId
                    and not element.CurrentIsPassword and belongs_to_combo(element), "Фокус изменился")
            name = element.CurrentName
            if transition == "expand" and combo.value == original.value:
                if name == original.value:
                    remember_previous(combo)
                elif name == text and name not in option_ids:
                    wanted = visible_option(combo, name)
                    if wanted:
                        remember_option(name, wanted[1])
            require(option_ids.get(name) == runtime, "Фокус изменился")
        focus = runtime
        focus_scoped = True

    def previous_value(state=None, transition=None):
        combo = read_combo(transition)
        require(combo.value == original.value and (state is None or combo.state == state),
                "Предыдущее значение или состояние списка изменилось")
        return combo

    def open_option():
        nonlocal observed_expanded
        combo = previous_value(transition="expand" if original.state == collapsed else None)
        if combo.state != expanded:
            require(original.state == collapsed and not observed_expanded, "Список закрылся до выбора")
            return None
        observed_expanded = True
        return visible_option(combo, text)

    def confirmed():
        combo = read_combo("select")
        require(combo.value in (original.value, text), "Значение списка изменилось")
        return combo if combo.value == text else None

    def check_selection_focus():
        element, runtime = focused_element()
        check_focus((element, runtime))
        control_type = element.CurrentControlType
        if control_type == uia.UIA_ComboBoxControlTypeId:
            require(runtime == selected.runtime, "Фокус находится в другом списке")
        elif control_type in (uia.UIA_ListControlTypeId, uia.UIA_ListItemControlTypeId):
            require(belongs_to_combo(element), "Фокус находится в другом списке")
        elif control_type == uia.UIA_EditControlTypeId:
            parent = combo_ancestor(element)
            require(not parent or target_combo(parent), "Фокус находится в редакторе другого списка")

    def mutate(callback):
        nonlocal attempted
        require(valid(), "Управление остановлено")
        mark("input_started")
        attempted = True
        callback()
        mark("input")

    def checked_mutation(combo, state, value, callback):
        check_context()
        check_focus(focused_element())
        verify_hit(combo.element, selected.runtime, selected.role, combo.entry.rect)
        require(combo.expansion.CurrentExpandCollapseState == state
                and value_of(combo.element).CurrentValue == value,
                "Предыдущее значение или состояние списка изменилось")
        check_context()
        check_focus(focused_element())
        mutate(callback)

    def select_checked(option, runtime):
        rect = bounds(option)
        check_popup = verify_hit(option, runtime, "option", rect)
        if check_popup is not None:
            check_popup(hit_test=True)

        combo = previous_value(expanded)
        remember_previous(combo)
        latest = visible_option(combo, text)
        require(latest and latest[1] == runtime and bounds(latest[0]) == rect, "Пункт списка изменился")
        remember_option(text, runtime)
        selection = pattern(latest[0], uia.UIA_SelectionItemPatternId, uia.IUIAutomationSelectionItemPattern)
        if check_popup is not None:
            check_popup(hit_test=True, current=latest[0])
        check_context()
        check_selection_focus()
        mutate(selection.Select)

    try:
        with NativeInput():
            check_window()
            documents = source.documents(window)
            require(all(documents) and len(set(documents)) == len(documents)
                    and (source.field_documents is None or source.field_documents == documents),
                    "Открытый документ изменился")
            _, focus = focused_element()
            original = read_combo()
            require(original.entry.state == selected.state
                    and original.entry.fingerprint == selected.fingerprint,
                    "Предыдущее значение или состояние списка изменилось")
            if original.value == text:
                return dict(source="uia_select", changed=False)

            option_type = automation.CreatePropertyCondition(uia.UIA_ControlTypePropertyId,
                                                             uia.UIA_ListItemControlTypeId)
            if original.state == collapsed:
                checked_mutation(original, collapsed, original.value, original.expansion.Expand)

            option, runtime = wait_for(open_option, "Видимый пункт списка не найден", .8)
            select_checked(option, runtime)
            result = wait_for(confirmed, "Новое значение списка не подтверждено", .8)
            if original.state == collapsed and result.state == expanded:
                checked_mutation(result, expanded, text, result.expansion.Collapse)

                def closed():
                    combo = read_combo("collapse")
                    require(combo.value == text, "Значение списка изменилось")
                    return combo.state == collapsed

                wait_for(closed, "Закрытие списка не подтверждено", .8)
            return dict(source="uia_select", changed=True)
    except Exception as error:
        if attempted:
            raise InputSent("Не удалось подтвердить выбор из списка. Проверьте результат без повтора") from None
        if isinstance(error, RuntimeError):
            raise
        raise RuntimeError("Не удалось подтвердить доступность списка") from None
