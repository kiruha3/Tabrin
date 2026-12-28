import argparse
import asyncio
import base64
import json
import subprocess
from datetime import datetime
from io import BytesIO
from pathlib import Path
from time import perf_counter, process_time

from PIL import Image
from playwright.async_api import async_playwright

from . import sky_frame_access, sky_metrics, sky_progress
from .bench_sky_frames import Memory, p95
from .dexter import DISPLAY, FrameEncoder
from .dexter_stream import LiveFrames
from .skydrive import launch, prepare_window
from .win_ui import require
from .window import windows


FORM = """<!DOCTYPE html><html lang="ru"><meta charset="utf-8"><title>Контроль видеопотока</title>
<style>
body{background:#e8f1ed;color:#0b373c;margin:56px;font:22px Segoe UI}
main{width:680px;background:white;padding:36px;border-radius:20px}
h1{font-size:34px;margin:0 0 22px}p{margin:12px 0}label{font-size:17px}
input{display:block;width:380px;padding:12px;font-size:20px}
section{margin:24px 0 12px;height:60px;background:#def1f1;border-radius:30px}
div{height:60px;width:60px;background:#00836f;border-radius:100%;animation:slide 4s infinite alternate linear}
@keyframes slide{to{transform:translateX(620px)}}
</style><main><h1>Проверка видеопотока</h1>
<p>Идёт измерение задержки и памяти.</p>
<p>Esc или смена окна остановит захват.</p>
<section><div></div></section>
<p id="time"></p><label>Проверка маскирования
<input type="password" value="sample" autocomplete="off"></label>
</main><script>
const start=performance.now();
setInterval(()=>{
let t=(performance.now()-start)/1000;
document.getElementById('time').textContent=Math.floor(t)+' с';
document.querySelector('div').style.animationPlayState=t%20>10?'paused':'running';
},1000);
</script>"""


def gpu():
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=utilization.gpu,memory.used", "--format=csv,noheader,nounits"],
            text=True, timeout=3, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        load, memory = map(int, output.splitlines()[0].split(","))
        return dict(gpu=load, gpu_mib=memory)
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


class Channel:
    def __init__(self, window, box, area, page=None):
        if page is not None:
            with sky_frame_access.page_frames(page, area[2:], lambda: True, perf_counter()) as access:
                self.access = access
        else:
            self.access = sky_frame_access.WindowAccess(window.hwnd, window.pid, box, lambda: True, area)
        self.progress = sky_progress.Progress()
        self.progress.start(True)
        active = sky_progress.active.set(self.progress)
        self.timeline = sky_metrics.Timeline()
        sky_progress.active.reset(active)
        ctx = sky_metrics.current.set(self.timeline)
        with sky_frame_access.bind(self.access, perf_counter()):
            self.encoder = FrameEncoder()
        sky_metrics.current.reset(ctx)
        self.source = self.encoder.source
        self.stream = LiveFrames(DISPLAY, 20, None, self.access.available, source=self.source,
                                 on_observed=self.encoder.observed)
        self.area = area
        self.last_preview = None
        self.ages = []
        self.previews = []
        self.read_count = self.mismatches = self.last_seq = self.peak = 0

    def publish(self, captured_at, full_image):
        x, y, w, h = self.area
        image = full_image if (x, y) == (0, 0) and full_image.size == (w, h) else full_image.crop((x, y, x + w, y + h))
        self.source.publish(image, self.encoder.encode(image), captured_at=captured_at)
        self.peak = max(self.peak, self.source.usage()["bytes"])

    def read(self):
        self.stream.observation = self.read_count, self.read_count % 10 == 0
        self.stream.newest(DISPLAY)
        if self.stream.observation[1]:
            self.stream.note_read(self.read_count)
        self.read_count += 1
        self.ages.append(self.stream.last_age_ms)

    async def preview(self):
        result = await self.progress.read(self.last_seq)
        if not result["frame"]:
            return
        frame = result["frame"]
        if result["events"]:
            self.last_seq = result["events"][-1]["seq"]
        source = self.source.get(frame["source_number"])
        if (not source or source.jpeg != base64.b64decode(frame["jpeg"])
                or not any(event["event"] == "frame" and event["frame_id"] == frame["number"]
                           and event["source_number"] == frame["source_number"] for event in result["events"])
                and self.last_preview != (frame["number"], frame["source_number"])):
            self.mismatches += 1
        self.last_preview = frame["number"], frame["source_number"]
        self.previews.append(frame["age_ms"])
        await asyncio.sleep(.25)

    async def close(self, elapsed):
        self.access.revoked.set()
        try:
            self.source.latest()
        except RuntimeError:
            pass
        cleared = (await self.progress.read(self.last_seq))["frame"] is None
        stats = dict(size=self.area[2:], stream=self.stream.captures, reads=self.read_count,
                     read_fps=round(self.read_count / elapsed, 2), preview_count=len(self.previews),
                     preview_fps=round(len(self.previews) / elapsed, 2), mismatches=self.mismatches,
                     read_age_p95_ms=p95(self.ages), preview_age_p95_ms=p95(self.previews),
                     peak_history=self.peak, after_revoke=self.source.usage(), cleared=cleared,
                     retained_events=len(self.timeline.events), omitted=self.timeline.omitted_frame_events)
        self.progress.finish("finished")
        self.stream.clear()
        self.encoder.close()
        return stats


async def run(pw, seconds, output, headless=False):
    before = set() if headless else {win["hwnd"] for win in windows()}
    browser = await pw.chromium.launch(headless=True) if headless else await launch(pw.chromium, True)
    channels = []
    samples = []
    pending = set()
    error = None
    captures = 0
    try:
        if headless:
            pages = []
            for width, height in ((1366, 768), (1920, 1080)):
                page = await browser.new_page(viewport=dict(width=width, height=height))
                await page.set_content(FORM)
                pages.append(page)
                channels.append(Channel(None, None, (0, 0, width, height), page))

            async def masked_page(page):
                data = await page.screenshot(type="jpeg", quality=90, mask=[page.locator("input")], mask_color="#273138")
                with Image.open(BytesIO(data)) as frame:
                    return frame.convert("RGB")
        else:
            page = await browser.new_page(no_viewport=True)
            await page.set_content(FORM)
            await asyncio.sleep(.5)
            targets = [w["hwnd"] for w in windows() if w["hwnd"] not in before and w["title"].startswith("Контроль видеопотока")]
            require(len(targets) == 1, "Не найдено тестовое окно")
            window = prepare_window(targets[0])
            window.allow_client_render = window.mask_vision = True
            await asyncio.sleep(.6)
            box = window.client_box()
            width, height = box[2]-box[0], box[3]-box[1]
            regions = window.protected_regions(box)
            require(len(regions) == 1, "Не найдено единственное защищённое поле")
            x, y, right, bottom = regions[0]
            require(width >= 960 and height >= 640 and right <= box[0]+960 and bottom <= box[1]+640,
                    "Размер окна не подходит для проверки")
            channels = [Channel(window, box, area) for area in [(0, 0, width, height), (0, 0, 960, 640)]]
        start = perf_counter()
        cpu = process_time()
        capture_due = read_due = preview_due = sample_due = start
        while perf_counter() - start < seconds:
            now = perf_counter()
            for task in tuple(pending):
                if task.done():
                    pending.remove(task)
                    task.result()
            if now >= capture_due:
                if headless:
                    for channel, surface in zip(channels, pages):
                        channel.publish(perf_counter(), await masked_page(surface))
                else:
                    current, image = window.capture()
                    require(current == box, "Изменились границы тестового окна")
                    masked = image.crop((x-box[0], y-box[1], right-box[0], bottom-box[1]))
                    require(masked.getextrema() == ((39,39), (49,49), (56,56)), "Нарушена маска")
                    for channel in channels:
                        channel.publish(now, image)
                captures += 1
                capture_due = now + .125
            if now >= read_due:
                for channel in channels:
                    channel.read()
                read_due = now + .05
            if now >= preview_due and not pending:
                pending = {asyncio.create_task(channel.preview()) for channel in channels}
                preview_due = now + 1/3
            if now >= sample_due:
                samples.append(dict(seconds=round(now-start, 3), captures=captures, cpu=round(process_time()-cpu, 3),
                                    **Memory.read(), **await asyncio.to_thread(gpu)))
                if len(samples) % 12 == 1:
                    print(samples[-1], flush=True)
                sample_due = now + 5
            await asyncio.sleep(.002)
    except RuntimeError as exc:
        error = str(exc)
    finally:
        if channels:
            elapsed = perf_counter()-start
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            data = dict(surface="browser" if headless else "windows",
                        seconds=round(elapsed, 2), cpu_core=round(100*(process_time()-cpu)/elapsed, 2),
                        captures=captures, capture_fps=round(captures/elapsed, 2), error=error,
                        channels=[await channel.close(elapsed) for channel in channels])
            print(data, flush=True)
            data["samples"] = samples
            output.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        await browser.close()
    if error:
        raise RuntimeError(error)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=605)
    parser.add_argument("--headless", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.seconds <= 3600:
        parser.error("Нужна длительность от 1 до 3600 с")
    path = Path("output/desktop/skydrive-waves/acceptance") / datetime.now().strftime("live-frames-%Y%m%d-%H%M%S.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    print(path, flush=True)
    async with async_playwright() as pw:
        await run(pw, args.seconds, path, args.headless)


if __name__ == "__main__":
    asyncio.run(main())
