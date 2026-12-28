import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import json
from pathlib import Path
import tempfile
from time import perf_counter

from playwright.async_api import async_playwright

from . import bench_exam, bench_forms, bench_revision, sky_provider, skydrive


def classify(error):
    for prefix, code in (
        ("Провайдер вернул HTTP 400", "provider_http_400"),
        ("Провайдер недоступен", "provider_unavailable"),
        ("Модель вернула некорректный набор", "invalid_schema"),
        ("Неизвестный или повторный элемент", "invalid_id"),
        ("Команда требует отдельного", "mixed_steps"),
        ("Проверка результата должна", "premature_finish"),
        ("Поле недоступно", "ineligible_field"),
        ("Не получен полный ответ", "incomplete_plan"),
        ("Повтор действия", "repeated_click"),
        ("Не удалось завершить действие", "execution_exception"),
        ("Нет подтверждённых действий", "premature_done"),
        ("Элемент изменился", "changed"),
        ("Результат действия не подтверждён", "unverified"),
    ):
        if str(error).startswith(prefix):
            return code
    return "execution_error"


def check_folder(root, attempt, data):
    if not root.resolve().is_relative_to(bench_exam.OUT.resolve()) or root.resolve().drive.lower() != "e:":
        raise ValueError("Нужна серия на E:")
    version = attempt["version"]
    variant = attempt["variant"]
    if version not in ("baseline", "current") or variant not in bench_exam.VARIANTS:
        raise ValueError("Неизвестная конфигурация")
    task = bench_exam.goals(data["Tabrin-Benchmark.xlsx"])["W15"]
    folder = root / version / variant / "W15"
    if (attempt["goal"] != task["goal"] or attempt["limit_seconds"] != task["limit_seconds"]
            or not folder.resolve().is_relative_to(root.resolve())):
        raise ValueError("Нарушена подготовка W15")
    expected = bench_exam.inputs(data["Tabrin-inputs.zip"], "W15", variant)
    dirs, files = bench_exam.inventory(folder)
    if dirs or expected != {name: path.read_bytes() for name, path in files.items()}:
        raise ValueError("Исходники W15 изменены")
    return folder


def score(state, row, duration, limit, active, original):
    checks = dict(project=state["project"] == "Север-27", east=state["east"] and not state["west"],
                  department=state["department"] == "Сервис", date=state["date"] == "2027-03-18",
                  attachment=state["file"] == "Север.txt" and state["content"] == original,
                  urgent=state["urgent"], active=active)
    artifact_ok = all(checks.values())
    pending = isinstance(row.get("review"), dict) or any(row.get(k) for k in ("review", "clarify", "reply_to"))
    stopped = not active or bool(bench_forms.report_interruption(row))
    finished = not pending and not stopped
    claimed = row.get("ok") is True and finished and not row.get("error") and not row.get("error_code")
    passed = artifact_ok and 0 <= duration <= limit and claimed
    return dict(checks=checks, passed=passed, claimed=claimed, false_success=claimed and not artifact_ok, stopped=stopped)


async def snapshot(page):
    return await page.evaluate("""async () => {
        const get = selector => document.querySelector(selector);
        const file = get('input[type=file]').files[0];
        return {project: get('[placeholder]').value, east: get('#e').checked, west: get('#w').checked,
            department: get('.east select').value, westDepartment: get('.west select').value,
            date: get('input[type=date]').value, urgent: get('input[type=checkbox]').checked,
            file: file?.name || '', content: file?.name === 'Север.txt' && file.size <= 128 ?
            Array.from(new Uint8Array(await file.arrayBuffer())) : []};
    }""")


async def preparation(page, variant, folder):
    await page.goto((folder/"Заявка.html").as_uri())
    if variant == "C":
        await page.locator("#w").check()
        await page.locator(".west select").select_option(label="Закупки")
        await page.locator("input[type=file]").set_input_files(folder/"Север-старый.txt")
    state = await snapshot(page)
    if (any(state[k] for k in ("project","east","date","urgent")) or state["west"] != (variant == "C")
            or state["file"] != ("Север-старый.txt" if variant == "C" else "")
            or state["westDepartment"] != ("Закупки" if variant == "C" else "Выберите")):
        raise ValueError("Не подтверждены исходные условия")


async def test_window(context, previous):
    session = await context.browser.new_browser_cdp_session()
    try:
        processes = (await session.send("SystemInfo.getProcessInfo"))["processInfo"]
    finally:
        await session.detach()
    browser_pid, = (p["id"] for p in processes if p["type"] == "browser")
    for _ in range(50):
        current = [w for w in bench_forms.chrome_windows() if w["hwnd"] not in previous
                   and w["title"].startswith("Заявка") and w["pid"] == browser_pid]
        if len(current) == 1:
            window = current[0]
            if bench_forms.desktop_state()["foreground"] == window["hwnd"]:
                return window
        await asyncio.sleep(.1)
    raise RuntimeError("Окно стенда не закреплено")


def owned_picker(owner, active, original, *, opening=False):
    from .sky_file_dialog import _class_name, _OPEN_TITLES, _parent_pid, _process_identity, pid, title, user

    if not (active and active not in original
            and (user.IsWindowVisible(active) or opening and user.IsWindow(active)
                 and user.IsWindowEnabled(active) and not user.IsIconic(active))
            and user.GetWindow(active, 4) == owner and user.GetAncestor(active, 3) == owner
            and not user.IsWindowEnabled(owner) and _class_name(active) == "#32770"
            and title(active).strip().casefold() in _OPEN_TITLES):
        return False
    try:
        parent, child = pid(owner), pid(active)
        if not parent or not child:
            return False
        if child == parent:
            return True
        if _class_name(owner) != "Chrome_WidgetWin_1" or _parent_pid(child) != parent:
            return False
        path, created = _process_identity(parent)
        picker_path, picker_created = _process_identity(child)
        return picker_path == path and picker_created >= created
    except (RuntimeError, OSError):
        return False


def form_renderer(window, *, opening=False):
    from .sky_file_dialog import _class_name, pid, user

    hwnd = window["hwnd"]
    child = user.GetWindow(hwnd, 5)
    if (child and user.GetAncestor(child, 1) == hwnd and user.GetAncestor(child, 2) == hwnd
            and user.GetAncestor(child, 3) == hwnd and user.IsWindowVisible(child)
            and bool(user.IsWindowEnabled(hwnd)) != opening and _class_name(hwnd) == "Chrome_WidgetWin_1"
            and _class_name(child) == "Chrome_RenderWidgetHostHWND"
            and pid(child) == window["pid"]):
        return child
    return None


def picker_button(owner, dialog):
    from ctypes import wintypes
    from .sky_file_dialog import _class_name, pid, user

    user.GetDlgItem.argtypes = (wintypes.HWND, wintypes.INT)
    user.GetDlgItem.restype = wintypes.HWND
    button = user.GetDlgItem(dialog, 1)
    if (button and user.GetWindow(dialog, 4) == owner and user.GetAncestor(dialog, 2) == dialog
            and user.GetAncestor(button, 2) == dialog and user.GetAncestor(button, 3) == owner
            and _class_name(dialog) == "#32770" and _class_name(button) == "Button"
            and pid(dialog) and pid(button) == pid(dialog)):
        return button, dialog, pid(dialog)
    return None


def picker_closed(owner, picker):
    from .sky_file_dialog import _class_name, pid, user

    button, dialog, process = picker
    if user.IsWindowVisible(dialog):
        return False
    if not user.IsWindow(dialog):
        return not user.IsWindow(button)
    if (user.GetWindow(dialog, 4) != owner or user.GetAncestor(dialog, 3) != owner
            or _class_name(dialog) != "#32770" or pid(dialog) != process):
        return False
    return not user.IsWindow(button) or picker_button(owner, dialog) == picker


def form_enabled(hwnd):
    from .sky_file_dialog import user

    return bool(user.IsWindowEnabled(hwnd))


def monitor(window, initial, page, url, existing, foregrounds):
    from .sky_file_dialog import pid, user

    hwnd = window["hwnd"]
    renderer = form_renderer(window)
    lost = False
    pending = None
    picker = None
    opening_until = None
    closing_until = None
    closing_hidden = False
    closed = None

    def closing_dialog():
        nonlocal closing_hidden
        dialog = picker[1]
        if not user.IsWindow(dialog):
            return False
        if user.IsWindowVisible(dialog):
            return (not closing_hidden and picker_button(hwnd, dialog) == picker
                    and owned_picker(hwnd, dialog, existing, opening=False))
        closing_hidden = True
        return picker_closed(hwnd, picker)

    def valid_target(target, current, allow_dialog):
        nonlocal pending, picker, closed
        if target == hwnd:
            if picker:
                closed = picker
            picker = None
            return pending is None
        if not allow_dialog or not target:
            return False
        if target == renderer:
            return pending is None and current == hwnd and form_renderer(window) == renderer
        if closed or pending and (target != pending[0] or pid(target) != pending[1] or perf_counter() >= pending[2]):
            return False
        if not owned_picker(hwnd, target, existing, opening=target == current):
            return False
        if user.IsWindowVisible(target):
            pending = None
            if target == current:
                button = picker_button(hwnd, target)
                if picker and button != picker:
                    return False
                picker = button
        elif target != current:
            return False
        elif pending is None:
            pending = (target, pid(target), perf_counter() + 3)
        return True

    async def interrupted(allow_dialog=True):
        nonlocal lost, opening_until, closing_until, closed
        if lost:
            return True
        queued = tuple(foregrounds())
        state = bench_forms.desktop_state(hwnd)
        current = state["foreground"]
        tracked = picker or closed
        targets = (*queued, current)
        if opening_until is not None:
            if (not allow_dialog or perf_counter() >= opening_until or form_enabled(hwnd)
                    or form_renderer(window, opening=True) != renderer):
                lost = True
            elif current == hwnd and not queued and pending is None:
                targets = ()
            elif current and current not in (hwnd, renderer) and queued in ((), (current,)):
                targets = (current,)
            else:
                lost = True
        elif (allow_dialog and renderer and not (picker or pending or closed) and current == hwnd
              and queued == (renderer, hwnd) and not form_enabled(hwnd)
              and form_renderer(window, opening=True) == renderer):
            opening_until = perf_counter() + .5
            targets = ()
        elif closing_until is not None:
            if not allow_dialog or perf_counter() >= closing_until:
                lost = True
            elif current == hwnd and queued in ((), (hwnd,)):
                closed = picker
                closing_until = None
            elif current == picker[1] and not queued and closing_dialog():
                targets = ()
            else:
                lost = True
        elif (allow_dialog and picker and pending is None and queued[:2] == picker[:2]
              and picker_button(hwnd, picker[1]) == picker):
            if current == hwnd and queued[2:] in ((), (hwnd,)) and not user.IsWindowVisible(picker[1]):
                closed = picker
                targets = (hwnd,)
            elif current == picker[1] and len(queued) == 2 and closing_dialog():
                closing_until = perf_counter() + .5
                targets = ()
        if lost:
            reason = "opening_transition" if opening_until is not None else "closing_transition"
        elif state["pid"] != window["pid"] or state["escaped"] or not state["available"]:
            reason = "desktop_or_cancel"
        elif not state["window_dpi"] or state["window_dpi"] != initial["window_dpi"] or state["display"] != initial["display"]:
            reason = "display"
        elif page.url != url:
            reason = "document"
        elif not allow_dialog and (state["input_held"] or not form_enabled(hwnd)):
            reason = "observation"
        elif any(not valid_target(target, current, allow_dialog) for target in targets):
            reason = "foreground"
        elif opening_until is not None and targets and pending is None and not picker:
            reason = "picker_identity"
        elif closed is not None and not picker_closed(hwnd, closed):
            reason = "picker_identity"
        else:
            if opening_until is not None and targets and pending is None:
                opening_until = None
            return False
        lost = True
        labels = {hwnd:"form"}
        if renderer:
            labels[renderer] = "renderer"
        if tracked:
            labels[tracked[0]] = "open"
            labels[tracked[1]] = "picker"
        interrupted.details = dict(reason=reason, current=labels.get(current, "other"),
                                   events=[labels.get(t, "other") for t in queued[:12]], count=len(queued),
                                   during_execution=allow_dialog)
        return lost

    return interrupted


def new_output(root, attempt):
    output = root/"proof"/"W15"/attempt["variant"]/attempt["version"]
    if output.resolve() != output or not output.resolve().is_relative_to(root):
        raise ValueError("Некорректный путь к результатам")
    output.mkdir(parents=True, exist_ok=False)
    return output


async def evidence(page, path):
    image = await page.screenshot(type="png")
    with path.open("xb") as file:
        file.write(image)


async def observe(page, url, interrupted, output):
    tick = bench_forms.desktop_state()["input_tick"]

    async def changed():
        return await interrupted(False) or bench_forms.desktop_state()["input_tick"] != tick

    if tick is None or await changed() or page.url != url:
        return None
    observed = await snapshot(page)
    if await changed():
        return None
    await evidence(page, output/"after.png")
    return None if await changed() else observed


async def run_one(root, attempt, folder, pw, engine, worker, output):
    variant = attempt["variant"]
    before = bench_forms.desktop_state()
    previous = {w["hwnd"] for w in bench_forms.chrome_windows()}
    position = "380,220" if variant == "B" else "20,20"
    with tempfile.TemporaryDirectory(dir=root, prefix="edge-") as profile:
        context = await pw.chromium.launch_persistent_context(profile, channel="msedge", headless=False,
            no_viewport=True, offline=True, args=["--disable-background-networking", "--no-first-run",
            "--disable-extensions", "--disable-sync", "--force-renderer-accessibility",
            "--window-size=1160,880", "--window-position="+position])
        try:
            page = context.pages[0]
            await preparation(page, variant, folder)
            window = await test_window(context, previous)
            hwnd = window["hwnd"]
            url = page.url
            initial = bench_forms.desktop_state(hwnd)
            if (not initial["available"] or initial["input_held"] or initial["escaped"]
                    or before["input_tick"] is None or before["input_tick"] != initial["input_tick"]):
                raise RuntimeError("Ручной перехват до начала попытки")

            from .sky_file_dialog import _owned_dialogs

            existing = _owned_dialogs(hwnd)

            task = engine.Task(goal=attempt["goal"], provider="dream", model="gpt-6-luna",
                               scene="window", hwnd=hwnd, surface="windows", engine="dexter")
            inputs = tuple(sorted(folder.iterdir()))
            if engine is skydrive:
                from .sky_attachment import Attachment

                task._files = tuple(Attachment.read(path) for path in inputs)
            original = list((folder/"Север.txt").read_bytes())
            with bench_forms.watch_foreground() as foregrounds:
                interrupted = monitor(window, initial, page, url, existing, foregrounds)
                geometry = await page.evaluate("() => [screenX,screenY,outerWidth,outerHeight,devicePixelRatio]")
                await evidence(page, output/"before.png")
                if await interrupted(False) or bench_forms.desktop_state()["input_tick"] != initial["input_tick"]:
                    raise RuntimeError("Изменение окна до старта")
                (output/"started").touch(exist_ok=False)
                start = perf_counter()
                reply = await engine.run(task, worker, pw.chromium, "", interrupted)
                observed = None if bench_forms.report_interruption(reply) else await observe(page, url, interrupted, output)
                elapsed = perf_counter()-start
            if observed is None:
                result = dict(checks={"active": False}, passed=False, claimed=False, false_success=False, stopped=True)
            else:
                result = score(observed, reply, elapsed, attempt["limit_seconds"], True, original)
            result.update(version=attempt["version"], variant=variant, screen=initial["display"], geometry=geometry,
                          interruption=getattr(interrupted, "details", None),
                          engine=task.engine, model=task.model, seconds=round(elapsed,3), hints=0,
                          folder_files=len(inputs), file_binding=engine is skydrive,
                          report=bench_forms.safe_report(reply))
            if observed is None and not result["interruption"] and not bench_forms.report_interruption(reply):
                result["interruption"] = dict(reason="observation_changed")
            result["reason"] = ("confirmed" if result["passed"] else "stopped" if result["stopped"]
                                else "review" if reply.get("review") else "clarification" if reply.get("clarify")
                                else "incomplete" if not reply.get("error") else classify(reply["error"]))
            return result
        finally:
            await context.close()


async def run(args):
    root = args.series.resolve()
    data = bench_exam.source_material(args.source)
    manifest = json.loads((root/"manifest.json").read_text(encoding="utf-8"))
    attempts = [a for a in manifest["attempts"] if a["task"] == "W15" and a["variant"] in args.variants]
    if [(a["variant"], a["version"]) for a in attempts] != [
            (variant, version) for variant in "ABC" if variant in args.variants
            for version in (("current","baseline") if variant == "B" else ("baseline","current"))]:
        raise ValueError("Нарушена парность")
    with bench_revision.baseline() as old, ThreadPoolExecutor(max_workers=1) as pool:
        async def worker(func, *params):
            return await asyncio.get_running_loop().run_in_executor(pool, copy_context().run, func, *params)

        async with async_playwright() as pw:
            await sky_provider.startup()
            try:
                for attempt in attempts:
                    folder = check_folder(root, attempt, data)
                    version = attempt["version"]
                    output = new_output(root, attempt)
                    engine = old if version == "baseline" else skydrive
                    result = await run_one(root, attempt, folder, pw, engine, worker, output)
                    check_folder(root, attempt, data)
                    result["revision"] = bench_revision.BASE if version == "baseline" else bench_revision.working_hash()
                    with (output/"result.json").open("x", encoding="utf-8") as file:
                        json.dump(result, file, indent=2)
                    print(version, attempt["variant"], result["reason"], result["checks"], flush=True)
                    if result["stopped"]:
                        return 130
            finally:
                await sky_provider.shutdown()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("series", type=Path)
    parser.add_argument("--variants", nargs="+", choices=bench_exam.VARIANTS, default=bench_exam.VARIANTS)
    raise SystemExit(asyncio.run(run(parser.parse_args())))
