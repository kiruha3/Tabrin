import ctypes as c
from math import cos, sin, pi
from time import sleep, perf_counter

from PIL import Image, ImageDraw

from win_ui import (
    Control,
    automation,
    bounds,
    find,
    focused_process,
    foreground,
    guard,
    process,
    require,
    title,
    uia,
    user,
    w,
    wait_for,
)


def existing_windows():
    windows = set()

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(hwnd, _):
        if process(hwnd) == "mspaint.exe":
            windows.add(hwnd)
        return True

    user.EnumWindows(collect, 0)
    return windows


def ellipse(x, y, rx, ry, steps=48):
    return [(x + rx * cos(i * 2 * pi / steps), y + ry * sin(i * 2 * pi / steps)) for i in range(steps)]


def arc(x, y, rx, ry, start, end, steps=30):
    return [
        (x + rx * cos(a), y + ry * sin(a))
        for a in (pi * (start + (end - start) * i / steps) / 180 for i in range(steps + 1))
    ]


def sparkle(x, y, size):
    return [
        (x + a * size, y + b * size)
        for a, b in [
            (0, -1),
            (0.24, -0.26),
            (0.8, 0),
            (0.24, 0.26),
            (0, 1),
            (-0.24, 0.26),
            (-0.8, 0),
            (-0.24, -0.26),
        ]
    ]


def design():
    yield "Черный", [(ellipse(0, 0, 180, 180, 100), (0, 0))]
    yield (
        "Золотистый",
        [
            (ellipse(0, 0, 171, 171, 100), (0, 0)),
            (sparkle(-228, -94, 32), (-228, -94)),
            (sparkle(226, 74, 25), (226, 74)),
        ],
    )
    yield (
        "Черный",
        [
            (ellipse(-61, -26, 20, 32), (-61, -26)),
            (ellipse(61, -26, 20, 32), (61, -26)),
            (arc(0, 24, 94, 12, 180, 0) + arc(0, 24, 94, 90, 0, 180, 44), (0, 55)),
        ],
    )
    yield (
        "Розовый",
        [
            (ellipse(-113, 30, 27, 15), (-113, 30)),
            (ellipse(113, 30, 27, 15), (113, 30)),
            (arc(0, 89, 52, 22, 180, 360) + arc(0, 82, 52, 26, 8, 172), (0, 87)),
        ],
    )
    yield (
        "Белый",
        [
            (ellipse(-67, -38, 7, 9, 24), (-67, -38)),
            (ellipse(55, -38, 7, 9, 24), (55, -38)),
            (arc(0, 0, 154, 154, 212, 258) + arc(0, 0, 142, 142, 258, 212), (-95, -113)),
        ],
    )


def cat_head(rx, ry, inset):
    edge = 93 - inset
    tip = 121 - inset * 1.7
    return (
        arc(0, 0, rx, ry, 330, 570, 64)
        + [(-edge - 3, -tip + 9), (-edge - 1, -tip + 2), (-edge + 4, -tip), (-edge + 10, -tip + 2)]
        + arc(0, 0, rx, ry, 251, 289, 14)
        + [(edge - 10, -tip + 2), (edge - 4, -tip), (edge + 1, -tip + 2), (edge + 3, -tip + 9)]
    )


def heart(x, y, radius):
    return [
        (
            x + radius * sin(a) ** 3,
            y - radius * (13 * cos(a) - 5 * cos(2 * a) - 2 * cos(3 * a) - cos(4 * a)) / 16,
        )
        for a in (2 * pi * i / 60 for i in range(60))
    ]


def cat_design():
    def at(x, y):
        return 350 + x, y

    def shape(points, x, y):
        return [at(px, py) for px, py in points], at(x, y)

    yield "Черный", [shape(cat_head(108, 90, 0), 0, 0)]
    yield "Розовый", [shape(cat_head(101, 83, 7), 0, 0)]
    ears = [shape([(side * 79, -98), (side * 80, -68), (side * 58, -81)], side * 73, -82) for side in (-1, 1)]
    yield (
        "Красный",
        [
            *ears,
            (heart(217, -103, 26), (217, -103)),
            *(shape(ellipse(side * 64, 28, 16, 8, 32), side * 64, 28) for side in (-1, 1)),
        ],
    )
    wink = arc(42, 1, 20, 16, 180, 360, 26) + arc(42, 1, 13, 9, 360, 180, 22)
    mouth = (
        [(-31, 22), (-24, 22)]
        + arc(-14, 22, 10, 9, 180, 0, 20)
        + [(-4, 21), (-10, 14), (-8, 11), (8, 11), (10, 14), (4, 21)]
        + arc(14, 22, 10, 9, 180, 0, 20)
        + [(31, 22)]
        + arc(14, 22, 17, 16, 0, 145, 22)
        + arc(-14, 22, 17, 16, 35, 180, 22)
    )
    whiskers = []
    for side in (-1, 1):
        for y, dy in [(6, -7), (21, 9)]:
            whiskers.append(
                shape(
                    [
                        (side * 113, y - 2.6),
                        (side * 135, y + dy - 2.6),
                        (side * 135, y + dy + 2.6),
                        (side * 113, y + 2.6),
                    ],
                    side * 124,
                    y + dy / 2,
                )
            )
    yield (
        "Черный",
        [shape(ellipse(-40, -7, 14, 20), -40, -7), shape(wink, 42, -12), shape(mouth, 0, 16), *whiskers],
    )
    yield "Белый", [shape(ellipse(-44, -14, 5, 6, 24), -44, -14), (ellipse(205, -112, 4, 4, 20), (205, -112))]


def capture(screen, box):
    raw = screen.grab(box)
    return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")


class Paint:
    def __init__(self, mirror, native, hwnd, friend=False):
        self.mirror, self.native, self.hwnd = mirror, native, hwnd
        require(
            title(hwnd).lstrip("* ") in ("Без имени - Paint", "Без имени — Paint", "Untitled - Paint"),
            "Нужен новый документ Paint",
        )
        self.canvas = self.control("image", by_id=True, label="Холст Paint")
        self.pencil = self.control("PencilTool", by_id=True)
        self.bucket = self.control("Заливка")
        self.palette = {
            name: self.control(name)
            for name in dict.fromkeys(name for name, _ in (cat_design() if friend else design()))
        }
        self.controls = [self.canvas, self.pencil, self.bucket, *self.palette.values()]
        left, top, right, bottom = self.canvas.rect
        self.cx, self.cy = (left + right) // 2, (top + bottom) // 2
        self.scale = min(1.05, (right - left - 230) / 540, (bottom - top - 64) / 380)
        require(self.scale >= 0.65, "Увеличьте окно Paint")
        self.area = (*self.xy(-264, -195), *self.xy(264, 195))
        self.ready()
        if friend:
            self.check_smile()
            self.area = (*self.xy(185, -155), *self.xy(493, 125))
            require(self.area[2] < right - 12, "Недостаточно места справа")
            for area in [
                (*self.xy(186, -140), *self.xy(248, -65)),
                (*self.xy(240, -135), *self.xy(491, 47)),
                (*self.xy(248, 47), *self.xy(491, 112)),
            ]:
                require(
                    all(lo >= 250 for lo, hi in capture(mirror.screen, area).getextrema()),
                    "Рядом со смайликом уже есть изображение",
                )
        else:
            blank = capture(mirror.screen, self.area)
            require(all(lo >= 250 for lo, hi in blank.getextrema()), "Область рисунка не пустая")

    def control(self, value, by_id=False, label=None):
        prop = uia.UIA_AutomationIdPropertyId if by_id else uia.UIA_NamePropertyId
        matches = [e for e in find(self.hwnd, prop, value) if not e.CurrentIsOffscreen and e.CurrentIsEnabled]
        require(len(matches) == 1, "Не найдена единственная цель Paint " + value)
        return Control.from_element(self.hwnd, matches[0], label=label)

    def xy(self, x, y):
        return self.cx + round(x * self.scale), self.cy + round(y * self.scale)

    def ready(self):
        guard()
        require(
            focused_process("mspaint.exe") == self.hwnd and bounds(self.canvas.element) == self.canvas.rect,
            "Сменилось окно или положение холста",
        )

    def observe(self, target):
        self.ready()
        self.mirror.observe(target, [e for e in self.controls if e is not target])
        self.ready()

    def click(self, target, point=None):
        if self.mirror.fast:
            self.ready()
            left, top, right, bottom = target.rect
            x, y = point or ((left + right) // 2, (top + bottom) // 2)
            start = perf_counter()
            self.native.click(target, x, y)
            self.mirror.events.append(
                dict(
                    target=target.name,
                    mode="input",
                    point=[x, y],
                    click_ms=round((perf_counter() - start) * 1000),
                )
            )
            sleep(0.035)
        else:
            self.observe(target)
            self.mirror.click(self.native, point)
            sleep(0.065)
        self.ready()

    def outline(self, shape):
        points = [self.xy(x, y) for x, y in shape]
        if self.mirror.fast:
            self.ready()
            start = perf_counter()
            self.native.stroke(self.canvas, points + [points[0]], fast=True)
            self.mirror.events.append(
                dict(
                    target=self.canvas.name,
                    mode="drag",
                    points=len(points) + 1,
                    drag_ms=round((perf_counter() - start) * 1000),
                )
            )
            sleep(0.045)
        else:
            self.observe(self.canvas)
            self.mirror.drag(self.native, points + [points[0]])
            sleep(0.08)

    def fill(self, seed):
        self.ready()
        spot = self.xy(*seed)
        left, top, right, bottom = self.area
        region = capture(self.mirror.screen, self.area)
        local = (spot[0] - left, spot[1] - top)
        original = region.getpixel(local)
        marker = (1, 3, 7)
        require(original != marker, "Не удалось определить цвет области")
        ImageDraw.floodfill(region, local, marker)
        require(
            region.getpixel((0, 0)) != marker
            and region.getpixel((region.width - 1, region.height - 1)) != marker,
            "Контур разомкнут. Заливка отменена",
        )
        self.click(self.canvas, spot)
        pixel = (*spot, spot[0] + 1, spot[1] + 1)
        wait_for(
            lambda: capture(self.mirror.screen, pixel).getpixel((0, 0)) != original,
            "Paint не подтвердил заливку",
            1.5,
        )

    def check_smile(self):
        self.ready()
        area = (*self.xy(-264, -195), *self.xy(264, 195))
        image = capture(self.mirror.screen, area)
        left, top, _, _ = area

        def rgb(x, y):
            px, py = self.xy(x, y)
            return image.getpixel((px - left, py - top))

        def dark(x, y):
            return max(rgb(x, y)) < 60

        def pink(x, y):
            r, g, b = rgb(x, y)
            return r > 215 and g < 200 and b > g

        r, g, b = rgb(0, -95)
        require(
            r > 220
            and g > 154
            and b < 90
            and dark(0, 55)
            and dark(0, -176)
            and all(dark(x, -26) for x in (-61, 61))
            and all(pink(x, 30) for x in (-113, 113))
            and pink(0, 87)
            and min(rgb(-67, -38)) > 220
            and min(rgb(55, -38)) > 220
            and min(rgb(-250, -168)) > 230,
            "Не совпали цвета деталей смайлика",
        )
        return image

    def verify(self, friend=False):
        image = self.check_smile()
        if friend:
            area = (*self.xy(-264, -195), *self.xy(493, 195))
            image = capture(self.mirror.screen, area)

            def pick(x, y):
                a, b = self.xy(x, y)
                return image.getpixel((a - area[0], b - area[1]))

            red = pick(217, -103)
            pink = pick(350, 0)
            require(
                red[0] > 200
                and red[1] < 110
                and pink[0] > 200
                and pink[1] < 200
                and pink[2] > pink[1]
                and max(pick(310, -7)) < 70
                and max(pick(392, -12)) < 70
                and max(pick(350, 16)) < 70
                and min(pick(306, -14)) > 200,
                "Проверка деталей котика не прошла",
            )
        self.ready()
        image.save(self.mirror.output / ("friends.png" if friend else "smile.png"))
        lft, up, rgt, down = bounds(automation.ElementFromHandle(self.hwnd))
        rect = (lft + 8, up + 1, rgt - 8, down - 8)
        for x in range(rect[0] + 4, rect[2], 65):
            for y in range(rect[1] + 6, rect[3], 50):
                require(
                    user.GetAncestor(user.WindowFromPoint(w.POINT(x, y)), 2) == self.hwnd, "Paint перекрыт"
                )
        window = capture(self.mirror.screen, rect)
        require(foreground() == self.hwnd, "Потерян фокус Paint")
        window.save(self.mirror.output / "paint.png")
        print("Проверены контур, фон, глаза, блики, рот и щёки", flush=True)


def draw_smile(mirror, native, hwnd, friend=False):
    wait_for(lambda: find(hwnd, uia.UIA_AutomationIdPropertyId, "image"), "Холст не появился")
    sleep(0.4)
    paint = Paint(mirror, native, hwnd, friend)
    for color, shapes in cat_design() if friend else design():
        paint.click(paint.palette[color])
        paint.click(paint.pencil)
        for shape, _ in shapes:
            paint.outline(shape)
        paint.click(paint.bucket)
        for _, seed in shapes:
            paint.fill(seed)
    paint.verify(friend)
