import base64
import io
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import mss
from PIL import Image
from playwright.sync_api import sync_playwright

from win_ui import desktop_bounds, guard, require


HERE = Path(__file__).resolve().parent
DOM_SCRIPT = (HERE.parent / "dom.js").read_text(encoding="utf-8")


def physical_point(hit, frame, key, monitor):
    require(frame and hit and hit["id"] == frame and hit["key"] == key, "Кадр или элемент изменился")
    require(0 <= hit["x"] < 1 and 0 <= hit["y"] < 1, "Точка вне кадра")
    return (
        monitor["left"] + int(hit["x"] * monitor["width"]),
        monitor["top"] + int(hit["y"] * monitor["height"]),
    )


def percent_box(control, monitor):
    return [
        (v - monitor["left"]) * 100 / monitor["width"]
        if i % 2 == 0
        else (v - monitor["top"]) * 100 / monitor["height"]
        for i, v in enumerate(control.rect)
    ]


class Mirror:
    def __init__(self, output, fast=False):
        self.fast = fast
        self.output = output
        self.events = []

    def __enter__(self):
        self.screen = mss.MSS()
        self.pw = sync_playwright().start()
        tmp = os.environ["TEMP"]
        try:
            self.browser = self.pw.chromium.launch(
                headless=True,
                env=dict(os.environ, LOCALAPPDATA=tmp, APPDATA=tmp, USERPROFILE=tmp),
                args=["--disable-crash-reporter", "--disable-background-networking"],
            )
            self.page = self.browser.new_page(offline=True, service_workers="block")
            self.page.set_content((HERE / "screen.html").read_text(encoding="utf-8"))
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        if hasattr(self, "browser"):
            self.browser.close()
        self.pw.stop()
        self.screen.close()

    def observe(self, target, others=()):
        guard()
        self.geometry = desktop_bounds()
        left, top, right, bottom = target.rect
        self.monitor = next(
            (
                m
                for m in self.screen.monitors[1:]
                if m["left"] <= left < right <= m["left"] + m["width"]
                and m["top"] <= top < bottom <= m["top"] + m["height"]
            ),
            None,
        )
        require(self.monitor, "Элемент выходит за границы монитора")
        m = self.monitor
        self.page.set_viewport_size({"width": m["width"], "height": m["height"]})
        start = perf_counter()
        raw = self.screen.grab(m)
        image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=78)
        encoded = perf_counter()
        source = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        controls = [
            {
                "key": "-".join(map(str, control.runtime)),
                "name": control.name,
                "role": control.role,
                "box": percent_box(control, m),
            }
            for control in (target, *others)
        ]
        self.key = controls[0]["key"]
        self.frame = uuid4().hex
        self.page.evaluate(
            "data=>window.display(data)", {"image": source, "id": self.frame, "controls": controls}
        )
        self.snapshot = self.page.evaluate(
            "args=>(" + DOM_SCRIPT + ")(args).snapshot", {"offset": 0, "limit": 100, "query": ""}
        )
        items = [e for e in self.snapshot["elements"] if e.get("test_id") == self.key]
        require(len(items) == 1 and items[0]["actionable"], "Tabrin не видит активную цель")
        self.target = target
        self.locator = self.page.get_by_role(target.role, name=target.name, exact=True).and_(
            self.page.get_by_test_id(self.key)
        )
        self.observed = perf_counter()
        self.current = {
            "target": target.name,
            "role": target.role,
            "id": items[0]["id"],
            "count": self.snapshot["total"],
            "capture_jpeg_ms": round((encoded - start) * 1000),
            "observe_ms": round((self.observed - start) * 1000),
        }
        print("DOM", self.current, flush=True)

    def proof(self, name):
        left, top, right, bottom = self.target.rect
        self.target.verify((left + right) // 2, (top + bottom) // 2)
        self.locator.screenshot(path=self.output / name, timeout=1800)

    def click(self, native, point=None):
        start = perf_counter()
        require(self.frame, "Запросите свежий кадр")
        position = None
        if point:
            left, top, right, bottom = self.target.rect
            position = {"x": point[0] - left, "y": point[1] - top}
        self.locator.click(position=position, timeout=1800)
        hit = self.page.evaluate("window.takeClick()")
        frame, self.frame = self.frame, None
        x, y = physical_point(hit, frame, self.key, self.monitor)
        require(
            perf_counter() - self.observed < 3 and desktop_bounds() == self.geometry,
            "Снимок устарел или изменилось расположение мониторов",
        )
        if point:
            require((x, y) == point, "Точка Playwright изменилась")
        if native is None:
            self.target.verify(x, y)
        else:
            native.click(self.target, x, y)
        event = dict(
            self.current,
            point=[x, y],
            click_ms=round((perf_counter() - start) * 1000),
            mode="input" if native else "check",
        )
        self.events.append(event)
        print("Playwright", event, flush=True)

    def input_text(self, text):
        self.locator.fill(text, timeout=1200)
        value = self.locator.input_value()
        require(value == text, "Не совпадает текст поля Playwright")
        return value

    def drag(self, native, path):
        start = perf_counter()
        require(self.frame and path, "Устаревший кадр")
        x0, y0 = self.monitor["left"], self.monitor["top"]
        mouse = self.page.mouse
        mouse.move(path[0][0] - x0, path[0][1] - y0)
        mouse.down()
        try:
            for x, y in path[1:]:
                mouse.move(x - x0, y - y0)
        finally:
            mouse.up()
        stroke = self.page.evaluate("window.takeStroke()")
        frame, self.frame = self.frame, None
        require(stroke and stroke["id"] == frame and stroke["key"] == self.key, "Запрошен другой элемент")
        points = [
            physical_point(dict(p, id=stroke["id"], key=stroke["key"]), frame, self.key, self.monitor)
            for p in stroke["points"]
        ]
        require(
            points == path and self.geometry == desktop_bounds() and perf_counter() - self.observed < 4,
            "Изменились кадр или траектория",
        )
        native.stroke(self.target, points)
        event = dict(
            self.current, points=len(points), drag_ms=round((perf_counter() - start) * 1000), mode="drag"
        )
        self.events.append(event)
        print("Playwright", event, flush=True)
