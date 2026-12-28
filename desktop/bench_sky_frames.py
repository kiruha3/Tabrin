import argparse
import ctypes as c
import json
import os
import sys
from array import array
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from math import ceil
from pathlib import Path
from threading import Event
from time import perf_counter, process_time, sleep

import PIL
from PIL import Image, ImageDraw

from .dexter import DISPLAY, Projection
from .dexter_stream import LiveFrames
from .sky_frames import FrameScope, FrameSource


class Memory(c.Structure):
    _fields_ = [("size", c.c_uint32), ("faults", c.c_uint32)] + [
        (field, c.c_size_t) for field in (
            "peak_rss", "rss", "peak_paged", "paged", "peak_nonpaged", "nonpaged",
            "pagefile", "peak_pagefile", "private",
        )
    ]

    @classmethod
    def read(cls):
        usage = cls()
        usage.size = c.sizeof(usage)
        if not c.windll.psapi.GetProcessMemoryInfo(c.c_void_p(-1), c.byref(usage), usage.size):
            raise c.WinError()
        return {key: getattr(usage, key) for key in ("rss", "peak_rss", "private", "peak_pagefile")}


def scene(size, index):
    image = Image.new("RGB", size, "#e5e9f1")
    draw = ImageDraw.Draw(image)
    for y in range(120, size[1], 48):
        draw.rectangle((42, y, size[0] - 42, y + 32), fill="#ffffff")
        draw.rectangle((62, y + 10, size[0] // 2, y + 22), fill="#7992ac")
    x = 70 + (index * 17) % (size[0] - 240)
    draw.rectangle((x, 74, x + 120, 106), fill="#136bac")
    draw.rectangle((24, 16, 236, 56), fill=(index % 256, 150, 200))
    image.paste((39, 49, 56), (20, 12, 241, 61))
    return image


def p95(values):
    return round(sorted(values)[ceil(len(values) * .95) - 1], 2) if values else None


def run(size, duration):
    scope = FrameScope(1, (0, 0, *size), monitor="synthetic")
    encodes = 0

    def encode(image):
        nonlocal encodes
        encodes += 1
        return Projection(image).jpeg

    source = FrameSource(scope, lambda: scope, encode=encode)
    stream = LiveFrames(DISPLAY, 20, None, lambda: True, source=source)
    selection = None
    samples = []
    peak_frames = peak_bytes = captures = 0
    reads, shown, finished = array("f"), array("f"), array("f")
    missed = mismatches = skipped = decision_errors = 0
    stop = Event()
    started = datetime.now(timezone.utc).isoformat()
    cpu_start = process_time()
    start = perf_counter()
    end = start + duration

    def ticks(interval):
        due = start
        while not stop.wait(max(0, min(due, end) - perf_counter())):
            now = perf_counter()
            if now >= end:
                return
            yield now - start
            due = max(due + interval, now)

    def capture():
        nonlocal peak_frames, peak_bytes, captures
        for elapsed in ticks(1 / 12):
            index = captures if int(elapsed // 10) % 2 == 0 else 0
            source.capture(lambda: scene(size, index))
            captures += 1
            usage = source.usage()
            peak_frames = max(peak_frames, usage["frames"])
            peak_bytes = max(peak_bytes, usage["bytes"])

    def executor():
        nonlocal selection, decision_errors
        for i, _ in enumerate(ticks(1 / 20)):
            if not stream.last_number and not source.usage()["frames"]:
                continue
            request = i % 10 == 0
            stream.observation = i, request
            jpeg = stream.newest(DISPLAY)
            reads.append(stream.last_age_ms)
            selection = stream.last_number, id(jpeg)
            if request:
                stream.note_read(i)
                frame = source.get(stream.last_number)
                if frame is None or stream.decisions[i] is not frame.image:
                    decision_errors += 1
                del frame
            del jpeg

    def preview():
        nonlocal missed, mismatches, skipped
        last = 0
        for _ in ticks(1 / 3):
            selected = selection
            if selected is None or selected[0] == last:
                continue
            number, jpeg_id = selected
            frame = source.get(number)
            if frame is None:
                missed += 1
                continue
            shown.append(frame.age_ms)
            mismatches += int(frame.number != number or id(frame.jpeg) != jpeg_id)
            skipped += max(0, number - last - 1)
            last = number
            with Image.open(BytesIO(frame.jpeg)) as decoded:
                decoded.load()
            sleep(.25)
            finished.append(frame.age_ms)
            del frame

    def sample():
        samples.append(dict(
            seconds=round(perf_counter() - start, 3), cpu_seconds=round(process_time() - cpu_start, 4),
            captures=captures, encodes=encodes, reads=len(reads), previews=len(shown),
            **source.usage(), **Memory.read(),
        ))

    sample()
    with ThreadPoolExecutor(max_workers=3) as pool:
        workers = [pool.submit(fn) for fn in (capture, executor, preview)]
        try:
            for elapsed in ticks(5):
                for worker in workers:
                    if worker.done():
                        worker.result()
                if elapsed >= 1:
                    sample()
                    if len(samples) % 12 == 1:
                        print(size, samples[-1], flush=True)
            for worker in workers:
                worker.result()
        finally:
            stop.set()
    sample()
    elapsed = perf_counter() - start
    cpu = process_time() - cpu_start
    source.revoke()
    try:
        stream.newest(DISPLAY)
    except RuntimeError:
        revoked = True
    else:
        revoked = False
    return dict(
        size=size, started_utc=started, elapsed_s=round(elapsed, 3),
        python=sys.version.split()[0], pillow=PIL.__version__, logical_cpus=os.cpu_count(),
        hashes={name: sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                for name in ("sky_frames.py", "bench_sky_frames.py", "dexter_stream.py", "dexter.py")},
        cpu_core_pct=round(100 * cpu / elapsed, 3), gpu_pct=None,
        captures=captures, capture_fps=round(captures / elapsed, 3), encodes=encodes,
        reads=len(reads), read_fps=round(len(reads) / elapsed, 3), read_age_p95_ms=p95(reads),
        distinct=stream.captures, changes=stream.changes, decisions=len(stream.read_ids),
        decision_errors=decision_errors, previews=len(shown), preview_fps=round(len(shown) / elapsed, 3),
        preview_age_p95_ms=p95(shown), preview_done_p95_ms=p95(finished), preview_skipped=skipped,
        preview_misses=missed, preview_mismatches=mismatches, revoked=revoked,
        after_revoke=source.usage(), peak_frames=peak_frames, peak_bytes=peak_bytes, samples=samples,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("resolution", choices=["1366x768", "1920x1080"])
    parser.add_argument("--seconds", type=int, default=605)
    parser.add_argument("--output", type=Path, default=Path("output/desktop/skydrive-waves/acceptance"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    data = run(tuple(map(int, args.resolution.split("x"))), args.seconds)
    path = args.output / f"frames-{args.resolution}.json"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print({k: v for k, v in data.items() if k != "samples"})
