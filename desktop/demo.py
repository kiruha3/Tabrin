import argparse
import json
from datetime import datetime
from pathlib import Path
from time import perf_counter, sleep

from PIL import Image

from win_ui import (
    Control,
    NativeInput,
    automation,
    bounds,
    find,
    focused_process,
    foreground,
    process,
    require,
    start_button,
    title,
    uia,
    user,
    w,
    wait_for,
)
from mirror import Mirror


START = "startmenuexperiencehost.exe"
SEARCH = "searchhost.exe"
NOTEPAD = "notepad.exe"
GREETING = "Привет, GPT!"


def start_menu():
    hwnd = focused_process(START, SEARCH)
    if not hwnd or process(hwnd) == START:
        return hwnd
    focus = automation.GetFocusedElement()
    if focus and focus.CurrentAutomationId == "SearchTextBox":
        left, edge_top, edge_right, edge_bottom = bounds(focus)
        owner = user.GetAncestor(
            user.WindowFromPoint(w.POINT((left + edge_right) // 2, (edge_top + edge_bottom) // 2)), 2
        )
        if owner and process(owner) == START:
            return owner


def tiles(menu):
    result = []
    for element in find(menu, uia.UIA_ControlTypePropertyId, uia.UIA_ListItemControlTypeId):
        if not element.CurrentAutomationId.startswith("tile-") or element.CurrentIsOffscreen:
            continue
        if element.CurrentName and element.CurrentIsEnabled:
            result.append(Control.from_element(menu, element))
    return result


def pinned_tile(menu, app_id):
    pinned = tiles(menu)
    targets = [item for item in pinned if item.element.CurrentAutomationId == "tile-P~" + app_id]
    if len(targets) != 1:
        return None
    target = targets[0]
    left, edge_top, edge_right, edge_bottom = target.rect
    if edge_right <= left or edge_bottom <= edge_top:
        return None
    return target, pinned


def launch_pinned(mirror, native, app_id, executable):
    button = start_button()
    require(not start_menu(), "Закройте меню Пуск перед запуском")
    mirror.observe(button)
    mirror.proof("start.png")
    mirror.click(native)
    menu = wait_for(start_menu, "Не обнаружено меню Пуск")
    sleep(0.24)
    require(menu == start_menu(), "Меню закрыто")
    target, pinned = wait_for(
        lambda: pinned_tile(menu, app_id), "Приложение не найдено среди закреплённых плиток"
    )
    others = [button, *(item for item in pinned if item is not target)]
    mirror.observe(target, others)
    mirror.proof("tile.png")
    require(menu == start_menu(), "Меню закрыто")
    mirror.click(native)
    return wait_for(lambda: focused_process(executable), "Приложение не открылось", 10)


def editor(hwnd):
    if hwnd != focused_process(NOTEPAD):
        return None
    elements = find(hwnd, uia.UIA_ControlTypePropertyId, uia.UIA_DocumentControlTypeId)
    visible = [e for e in elements if not e.CurrentIsOffscreen and e.CurrentClassName.startswith("RichEdit")]
    if len(visible) == 1:
        return Control.from_element(hwnd, visible[0], role="textbox")


def read_text(document):
    pattern = document.element.GetCurrentPattern(uia.UIA_TextPatternId)
    text = pattern.QueryInterface(uia.IUIAutomationTextPattern).DocumentRange.GetText(len(GREETING) + 4)
    return text.rstrip("\r\n")


def empty_document(hwnd):
    return title(hwnd) in (
        "Без имени — Блокнот",
        "Без имени - Блокнот",
        "Untitled - Notepad",
        "Untitled — Notepad",
    )


def write_greeting(mirror, native, hwnd):
    wait_for(lambda: editor(hwnd), "Блокнот не готов")
    if not empty_document(hwnd):
        native.new_window(hwnd)
        previous = hwnd

        def new_document():
            active = focused_process(NOTEPAD)
            if active and active != previous and empty_document(active):
                return active

        hwnd = wait_for(new_document, "Новое окно Блокнота не найдено")
    document = wait_for(lambda: editor(hwnd), "Не найден редактор")
    require(not read_text(document), "Документ уже содержит текст")
    controls = [
        Control.from_element(hwnd, e)
        for e in find(hwnd, uia.UIA_ControlTypePropertyId, uia.UIA_ButtonControlTypeId)
        if not e.CurrentIsOffscreen and e.CurrentIsEnabled and e.CurrentName
    ]
    mirror.observe(document, controls)
    mirror.click(native)
    value = mirror.input_text(GREETING)
    require(
        empty_document(hwnd)
        and document.element.CurrentHasKeyboardFocus
        and not read_text(document)
        and tuple(automation.GetFocusedElement().GetRuntimeId()) == document.runtime,
        "Изменились документ или фокус",
    )
    native.fill_empty(document, value)
    wait_for(lambda: read_text(document) == GREETING, "Блокнот не подтвердил точный текст")
    print("UI Automation:", GREETING, flush=True)
    return document


def confirm(mirror, document):
    sleep(0.35)
    hwnd = document.hwnd
    require(
        hwnd == focused_process(NOTEPAD) and read_text(document) == GREETING,
        "Нельзя подтвердить содержимое окна",
    )
    left, edge_top, edge_right, edge_bottom = bounds(document.element)
    top = max(edge_top - 74, bounds(automation.ElementFromHandle(hwnd))[1])
    right, bottom = min(left + 840, edge_right), min(edge_top + 130, edge_bottom)
    for x in range(left + 6, right, 45):
        for y in range(top + 6, bottom, 25):
            require(
                user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == hwnd,
                "Снимок пропущен, Блокнот закрыт другим окном",
            )
    raw = mirror.screen.grab((left, top, right, bottom))
    image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    require(hwnd == foreground() and read_text(document) == GREETING, "Сменился документ")
    image.save(mirror.output / "notepad.png")
    print(mirror.output / "notepad.png", flush=True)


def run():
    parser = argparse.ArgumentParser(description="Tabrin • проверка управления Windows")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--friend", type=int, help="Окно Paint с уже нарисованным смайликом")
    actions.add_argument("--pair", action="store_true", help="Нарисовать обоих в новом окне Paint")
    actions.add_argument("--paint", action="store_true", help="Нарисовать смайлик в новом окне Paint")
    actions.add_argument("--demo", action="store_true", help="Разрешить реальный ввод в новом окне Блокнота")
    parser.add_argument("--fast", action="store_true")
    args = parser.parse_args()
    output = (
        Path(__file__).resolve().parents[1]
        / "output"
        / "desktop"
        / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    )
    output.mkdir(parents=True)
    with Mirror(output, args.fast) as mirror:
        started = perf_counter()
        if args.friend:
            from paint import draw_smile

            with NativeInput() as native:
                hwnd = args.friend
                require(process(hwnd) == "mspaint.exe", "Нужно окно Paint")
                user.SetForegroundWindow(hwnd)
                wait_for(lambda: foreground() == hwnd, "Окно Paint не активно", 2)
                draw_smile(mirror, native, hwnd, friend=True)
        elif args.paint or args.pair:
            from paint import draw_smile, existing_windows

            with NativeInput() as native:
                previous = existing_windows()
                hwnd = launch_pinned(mirror, native, "Microsoft.Paint_8wekyb3d8bbwe!App", "mspaint.exe")
                require(hwnd not in previous, "Paint открыл существующее окно. Рисование отменено")
                draw_smile(mirror, native, hwnd)
                if args.pair:
                    draw_smile(mirror, native, hwnd, friend=True)
        elif args.demo:
            with NativeInput() as native:
                hwnd = launch_pinned(mirror, native, "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App", NOTEPAD)
                document = write_greeting(mirror, native, hwnd)
                confirm(mirror, document)
        else:
            mirror.observe(start_button())
            mirror.proof("start.png")
            mirror.click(None)
        result = {
            "mode": "friend"
            if args.friend
            else "pair"
            if args.pair
            else "paint"
            if args.paint
            else "demo"
            if args.demo
            else "check",
            "actions": mirror.events,
            "fast": args.fast,
            "text_verified": args.demo,
            "elapsed_ms": round((perf_counter() - started) * 1000),
        }
        (output / "run.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print("OK", result["elapsed_ms"], "ms", output)


if __name__ == "__main__":
    run()
