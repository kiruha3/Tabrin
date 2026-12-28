import asyncio
import ctypes as c
import re
from ctypes import wintypes as w
from threading import Event, Thread
from time import perf_counter


CAPTION = "Tabrin · Подтвердите действие"
MB_YESNO = 0x4
MB_ICONQUESTION = 0x20
MB_DEFBUTTON2 = 0x100
MB_SETFOREGROUND = 0x10000
MB_TOPMOST = 0x40000
IDYES = 6
WM_COMMAND = 0x111
IDNO = 7


def requests_review(goal):
    text = goal.casefold()
    instruction = r'\b(?:перед отправкой|сначала|обязательно|сначала меня|потом)[\s:,.—–-]+(?:«спроси»|“спроси”|"спроси")'
    text = re.sub(instruction, " спроси ", text)
    text = re.sub(r"«[^»]*»|\"[^\"]*\"|“[^”]*”", " ", text)
    text = re.sub(r"\bне\s+спрашивай\b|\bбез\s+подтверждения\b", "", text)
    return bool(re.search(
        r"\b(?:спроси(?:те)?|переспроси|спрашивай|уточни у меня|согласуй|с подтверждением|"
        r"(?:запроси|попроси|дождись|после) (?:моего )?подтверждени[ея]|покажи перед|ask me|confirm first)\b", text
    ))


def question(review):
    lines = [review["target"], ""]
    if review.get("send_after_fill"):
        lines.append("Заменить черновик и отправить сообщение?" if review["replace"] else "Отправить сообщение?")
    elif review["action"] == "fill":
        lines.append("Заменить черновик?" if review["replace"] else "Ввести текст в поле «" + review["label"] + "»?")
    else:
        lines.append("Нажать «" + review["label"] + "»?")
    text = review.get("text") or review.get("draft")
    if text:
        lines.extend(("", text))
    return "\n".join(lines)


def update_dialog(thread_id, close=False):
    user = c.windll.user32
    behind = None

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def update(hwnd, unused):
        nonlocal behind
        name = c.create_unicode_buffer(128)
        user.GetWindowTextW(w.HWND(hwnd), name, len(name))
        if name.value == CAPTION:
            if close:
                user.PostMessageW(w.HWND(hwnd), WM_COMMAND, IDNO, 0)
            elif not user.GetWindowLongW(w.HWND(hwnd), -20) & 8:
                handle = w.HWND(hwnd)
                user.SetWindowPos(handle, w.HWND(-1), 0, 0, 0, 0, 0x13)
                if user.IsWindowVisible(handle) and not user.GetWindowLongW(handle, -20) & 8:
                    behind = handle
        return True

    user.EnumThreadWindows(thread_id, update, 0)
    return behind


def focus_dialog(handle, thread_id):
    from .win_ui import COMError, automation, user

    if user.GetWindowThreadProcessId(handle, None) != thread_id:
        return
    try:
        automation.ElementFromHandle(handle).SetFocus()
    except (COMError, OSError, ValueError):
        return
    if user.GetWindowThreadProcessId(handle, None) == thread_id:
        user.SetForegroundWindow(handle)
        user.SetWindowPos(handle, w.HWND(-1), 0, 0, 0, 0, 0x13)


async def ask(review, expires, active, disconnected):
    finished = Event()
    result = []

    def prompt():
        try:
            flags = MB_YESNO | MB_ICONQUESTION | MB_DEFBUTTON2 | MB_SETFOREGROUND | MB_TOPMOST
            result.append(c.windll.user32.MessageBoxW(None, question(review), CAPTION, flags))
        finally:
            finished.set()

    if not active() or perf_counter() >= expires or await disconnected():
        return False
    thread = Thread(target=prompt, daemon=True, name="tabrin-confirm")
    thread.start()
    focused = False
    try:
        while not finished.is_set():
            if not active() or perf_counter() >= expires or await disconnected():
                return False
            behind = update_dialog(thread.native_id)
            if behind and not focused and not finished.is_set():
                focused = True
                focus_dialog(behind, thread.native_id)
            await asyncio.sleep(.1)
        if not active() or perf_counter() >= expires or await disconnected():
            return False
        if not result or not result[0]:
            return None
        return result[0] == IDYES
    finally:
        if not finished.is_set():
            for _ in range(10):
                update_dialog(thread.native_id, close=True)
                if finished.is_set():
                    break
                await asyncio.sleep(.03)
