import argparse
import json
from datetime import datetime
from io import BytesIO
from pathlib import Path
from threading import Event
from time import perf_counter, sleep

import httpx
from PIL import Image
from playwright.sync_api import sync_playwright

from .win_ui import automation, bounds, foreground, require, user
from .window import Window, windows


FIELD = {"name": "Поле задания", "role": "group"}
STREAM_TARGET = "the green START button"


def trace(image, mode):
    import cv2
    import numpy as np

    rgb = np.asarray(image.convert("RGB"))

    def pixels(color):
        return cv2.inRange(rgb, tuple(c-6 for c in color), tuple(c+6 for c in color))

    def center(color):
        y, x = np.where(pixels(color))
        require(len(x) > 40, "Не найден маркер")
        return (int(x.min()) + int(x.max())) // 2, (int(y.min()) + int(y.max())) // 2

    x, y = center((16, 121, 100))
    end, finish = center((232, 117, 36))
    require(end > x + 80, "Проверьте положение маркеров")
    if mode == "slider":
        return [(int(i), y) for i in np.linspace(x, end, 45)]
    line = pixels((64, 140, 129))
    points = [(x, y)]
    for i in range(x + 24, end - 23, max(4, (end - x) // 180)):
        rows = np.flatnonzero(line[:, i])
        if len(rows):
            points.append((i, int(np.median(rows))))
    points.append((end, finish))
    require(all(b[0] - a[0] < 45 for a, b in zip(points, points[1:])), "Дорожка не распознана")
    return points


def buttons(dexter):
    for i in range(1, 5):
        target = {"target": f'the "{i}" button'} if dexter else {"name": str(i), "role": "button"}
        status = f"Принято {i}" if i < 4 else "Серия пройдена"
        yield dict(action="visual_click", **target, timeout_ms=8000, expect={"name": status, "role": "text"})


def trial(client, page, window, output, variant, number, pause):
    mode = variant if variant in ("slider", "path", "stream") else "buttons"
    page.goto(f"/desktop/bench?mode={mode}")
    page.locator("#field[data-result]").wait_for()
    page.wait_for_timeout(160 + (1200 if pause else 0))
    window.verify()
    record = {"variant": variant, "run": number, "requests": 0, "bytes": 0, "steps": []}
    started = perf_counter()
    if mode == "buttons":
        steps = list(buttons(variant == "dexter"))
        batches = [[step] for step in steps] if variant == "single" else [steps]
    else:
        matches = window.elements(FIELD, 2)
        require(len(matches) == 1, "Не найдено поле задания")
        left, top = window.client_box()[:2]
        x, y, right, bottom = bounds(matches[0][0])
        if mode == "stream":
            batches = [[dict(action="visual_click", target=STREAM_TARGET, stream=True, fps=15,
                             area=[x-left, y-top, right-x, bottom-y], timeout_ms=8000,
                             expect={"name": "Цель нажата", "role": "text"})]]
            page.keyboard.press("r")
        else:
            box = (x-left, y-top, right-left, bottom-top)
            frame = client.get("/api/desktop/screenshot").raise_for_status().content
            points = trace(Image.open(BytesIO(frame)).crop(box), mode)
            record.update(frame_bytes=len(frame), points=len(points), prepare_ms=round((perf_counter()-started)*1000, 1))
            batches = [[dict(action="draw_path", **FIELD, path=points)]]
    for batch in batches:
        reply = client.post("/api/quick", json={"scope": "desktop", "steps": batch}).raise_for_status()
        data = reply.json()
        record["requests"] += 1
        record["bytes"] += len(reply.content)
        record["steps"].extend(data["steps"])
        if not data["ok"]:
            record["error"] = data["error"]
            break
    record["wall_ms"] = round((perf_counter()-started)*1000, 1)
    page.wait_for_timeout(130)
    result = json.loads(page.locator("#field").get_attribute("data-result"))
    record["field"] = result
    print(variant, number, record['wall_ms'], 'ms', result, flush=True)
    name = output / f"{variant}-{number}"
    name.with_suffix(".json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    page.screenshot(path=name.with_suffix(".png"))
    require("error" not in record and result["ok"] is True, record.get("error", "Задание не пройдено"))
    if number == 1:
        frame = client.get("/api/desktop/screenshot").raise_for_status()
        (output / f"{variant}-window.png").write_bytes(frame.content)


def rendered_trial(page, dexter, live, output, number):
    from .vision import predict_stream, verify_patch

    variant = "stream" if live else "static"
    name = output / f"rendered-{variant}-{number}"
    page.goto(f"/desktop/bench?mode=stream&source={variant}")
    page.locator("#field[data-result]").wait_for()
    field = page.locator("#field")
    rect = field.bounding_box()

    def capture():
        return Image.open(BytesIO(page.screenshot(clip=rect))).convert("RGB")

    page.keyboard.press("r")
    started = perf_counter()
    initial = capture()
    require(json.loads(field.get_attribute("data-result")).get("moved_ms") is None, "Первый кадр опоздал")
    if live:
        point, reference = predict_stream(dexter, initial, STREAM_TARGET, Event(), 8, lambda jpeg: None,
                                          capture=capture, fps=15, valid=lambda: True)
    else:
        point = dexter.locate(initial, STREAM_TARGET, Event(), 8, lambda jpeg: None)
        reference = initial
    record = dict(variant=variant, input="chromium", point=point, clicked=False, **dexter.timing)
    try:
        verify_patch(reference, capture(), point)
    except RuntimeError as error:
        record["cancelled"] = str(error)
    else:
        page.mouse.click(rect["x"] + point[0], rect["y"] + point[1])
        record["clicked"] = True
    record["wall_ms"] = round((perf_counter()-started)*1000, 1)
    result = json.loads(field.get_attribute("data-result"))
    record["field"] = result
    print(record, flush=True)
    name.with_suffix(".json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    page.screenshot(path=name.with_suffix(".png"))
    if page.video:
        page.wait_for_timeout(1200)
    if number == 1:
        initial.save(output / f"{variant}-initial.png")
        reference.save(output / f"{variant}-decision.png")
    if live:
        return result["ok"] is True and (record["stream_changes"] > 0 or "discarded_prediction" in record)
    return not record["clicked"] and result.get("moved_ms") is not None


def rendered_test(client, browser, args, output):
    from .dexter import Dexter

    size = {"width": 1200, "height": 900}
    video = {"record_video_dir": output, "record_video_size": size} if args.video else {}
    page = browser.new_page(base_url=str(client.base_url), viewport=size, **video)
    dexter = Dexter()
    results = []
    try:
        for i in range(1, args.repeat + 1):
            for live in (False, True):
                try:
                    results.append(rendered_trial(page, dexter, live, output, i))
                except RuntimeError as error:
                    variant = "stream" if live else "static"
                    record = dict(variant=variant, input="chromium", error=str(error),
                                  field=json.loads(page.locator("#field").get_attribute("data-result")))
                    print(record, flush=True)
                    name = output / f"rendered-{variant}-{i}"
                    name.with_suffix(".json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
                    page.screenshot(path=name.with_suffix(".png"))
                    results.append(False)
    finally:
        dexter.close()
        page.context.close()
        if args.video:
            Path(page.video.path()).rename(output / "comparison.webm")
    require(all(results), "Проверьте результаты сравнения в папке замера")


def run(client, browser, args, output):
    base = str(client.base_url).rstrip("/")
    headers = {"Origin": base, "Sec-Fetch-Site": "same-origin", "X-Tabrin-Panel": "desktop"}

    def panel(endpoint, **body):
        return client.post("/api/desktop/" + endpoint, headers=headers, json=body).raise_for_status().json()

    require(not panel("status")["window"], "Уже есть подключение к Windows")
    before = {item["hwnd"] for item in windows()}
    video = {"record_video_dir": output, "record_video_size": {"width": 1376, "height": 864}} if args.video else {}
    page = browser.new_page(no_viewport=True, base_url=base, **video)
    page.set_default_timeout(4000)
    page.goto("/desktop/bench")
    page.locator(".goal").first.wait_for()
    sleep(.25)
    found = [w["hwnd"] for w in windows() if w["hwnd"] not in before
             and w["title"].startswith("Проверка мыши") and w["app"] in ("chrome.exe", "chromium.exe")]
    require(len(found) == 1, "Не удалось определить окно проверки")
    hwnd = found[0]
    width, height = min(1390, user.GetSystemMetrics(0)-24), min(940, user.GetSystemMetrics(1)-80)
    require(user.SetWindowPos(hwnd, 0, 12, 12, width, height, 0x0040), "Окно недоступно")
    automation.ElementFromHandle(hwnd).SetFocus()
    sleep(.35)
    require(foreground() == hwnd, "Нет фокуса")
    window = Window(hwnd)
    client.headers["Authorization"] = "Bearer " + panel("connect", hwnd=hwnd)["token"]
    try:
        for i in range(1, args.repeat + 1):
            for variant in args.tasks:
                trial(client, page, window, output, variant, i, args.pause)
                page.wait_for_timeout(args.pause * 1000)
    finally:
        if client.post("/api/desktop/feed", headers=headers, json={"scope": "desktop"}).is_success:
            panel("stop")
        page.context.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--video", action="store_true")
    parser.add_argument("--rendered", action="store_true")
    parser.add_argument("--tasks", choices=("single", "batch", "dexter", "slider", "path", "stream"),
                        nargs="+", default=["single", "batch", "slider", "path"])
    parser.add_argument("--repeat", type=int, default=1, choices=range(1, 21))
    parser.add_argument("--pause", type=int, default=0, choices=range(31))
    parser.add_argument("--port", type=int, default=8091)
    args = parser.parse_args()
    if args.rendered and (args.tasks != ["stream"] or args.pause):
        parser.error("--rendered requires --tasks stream without --pause")
    output = Path("output/desktop") / datetime.now().strftime("bench-%Y%m%d-%H%M%S")
    output.mkdir(parents=True)
    print(output, flush=True)
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=70) as client:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=args.rendered, args=[
                "--force-renderer-accessibility", "--disable-crash-reporter", "--window-position=12,12"
            ])
            try:
                if args.rendered:
                    rendered_test(client, browser, args, output)
                else:
                    run(client, browser, args, output)
            finally:
                browser.close()


if __name__ == "__main__":
    main()
