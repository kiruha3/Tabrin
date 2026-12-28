import argparse
import asyncio
import hashlib
import importlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from contextvars import copy_context
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError, Mouse, Page, async_playwright

from . import bench_forms, bench_skydrive, sky_provider, skydrive
from .bench_sky_frames import Memory


BASE = "3bf247eb03f8251c7b315094af3c1c161739d56e"
OLD_VARIANTS = ("baseline", "compat")
TRANSPORT_VARIANTS = ("cold", "warm")
FRAME_VARIANTS = ("stream", "stream-fresh")
VARIANTS = (*OLD_VARIANTS, "batch", *FRAME_VARIANTS, *TRANSPORT_VARIANTS)
OUTPUT_ROOT = Path("output/desktop")


@contextmanager
def baseline():
    archive = subprocess.check_output(["git", "archive", "--format=zip", BASE, "desktop"])
    scratch = Path(".tmp/skydrive-coordination").resolve()
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tabrin_base_", dir=scratch) as folder:
        root = Path(folder)
        with zipfile.ZipFile(io.BytesIO(archive)) as files:
            for name in files.namelist():
                path = Path(name)
                if path.parent == Path("desktop") and path.suffix == ".py":
                    (root / path.name).write_bytes(files.read(name))
        sys.path.insert(0, str(root.parent))
        try:
            yield importlib.import_module(root.name + ".skydrive")
        finally:
            sys.path.remove(str(root.parent))


def working_hash():
    digest = hashlib.sha256()
    for path in sorted(Path("desktop").iterdir()):
        if path.suffix in {".js", ".html", ".py"} and not path.name.startswith(("test_", "bench_")):
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()


def frame_clicks(row):
    steps = row.get("steps") or []
    return [step for step in steps if step.get("action") == "click" and step.get("source") == "dexter"]


def verified(row):
    return not any(row.get(key) for key in ("skip_reason", "configuration_error", "cleanup_error")) and task_verified(row)


def task_verified(row):
    field = row.get("field") or {}
    if row.get("experiment") == "frames":
        steps = row["steps"]
        return (row.get("ok") is True and not bench_skydrive.stopped(row)
                and not (row.get("error") or row.get("clarify") or row.get("review"))
                and field.get("mode") == "canvas" and field.get("ok") is True and field.get("misses") == 0
                and field.get("seed") == row["requested_seed"] and field.get("order") == [1, 2, 3, 4]
                and row.get("observed_clicks") == 4 and len(steps) == 5
                and steps[0].get("action") == "focus" and steps[0].get("verified") is True
                and len(frame_clicks(row)) == 4)
    return bool(bench_skydrive.verified_run(row) and field.get("order") == [1, 2, 3, 4]
                and field.get("seed") == row["requested_seed"] and len(row["steps"]) == 4
                and row.get("observed_clicks") == 4
                and all(step.get("source") == "dexter" for step in row["steps"]))


def geometry_status(first, second):
    left, right = first.get("geometry"), second.get("geometry")
    required = any(row.get("experiment") == "frames" for row in (first, second))
    if (required or left or right) and not (left and right):
        return "missing"
    return "matched" if left == right else "mismatch"


def recheck_frame_row(row):
    if row.get("experiment") != "frames" or row.get("skip_reason"):
        return row
    allowed = {"stream": (0,), "stream-fresh": bench_skydrive.STREAM_FPS}
    fps = row.get("stream_fps")
    if type(fps) is int and fps in allowed.get(row["scenario"], ()):
        error = frames_used(row, fps).get("error")
    else:
        error = "frame_mode_unverified"
    if error and not row.get("configuration_error"):
        return dict(row, configuration_error=error)
    return row


def summarize(rows, variants):
    rows = [recheck_frame_row(row) for row in rows]
    groups = {}
    paired = {}
    for row in rows:
        key = row["requested_seed"]
        group = paired.setdefault(key, {})
        if row["scenario"] in group:
            raise ValueError("Повтор варианта на одной раскладке")
        group[row["scenario"]] = row
    if len({(row["surface"], row["model"], row.get("requested_scene", row["scene"])) for row in rows}) > 1:
        raise ValueError("Разные условия в одной серии")
    for name in variants:
        planned = [row for row in rows if row["scenario"] == name]
        sample = [row for row in planned if not row.get("skip_reason")]
        success = [row for row in sample if verified(row)]
        misses = [r["field"]["misses"] for r in sample if type((r.get("field") or {}).get("misses")) is int]
        tokens = [r.get("tokens") for r in sample]
        known = [n for n in tokens if type(n) is int]
        metrics = {}
        for metric in ("observed_first_ms", "total_ms", "runner_cpu_ms", "runner_rss_max"):
            metrics[metric] = bench_skydrive.timing_summary([row[metric] for row in sample if row.get(metric) is not None])
        groups[name] = dict(attempts=len(sample), successes=len(success), misses=sum(misses) if misses else None,
                            miss_samples=len(misses), token_samples=len(known),
                            tokens_per_success=sum(known) / len(success) if success and len(known) == len(tokens) else None,
                            reported_calls=sum(len(r["calls"]) for r in sample),
                            failed_without_call_record=sum(not r["calls"] and not r["ok"] for r in sample),
                            metrics=metrics)
        if any(row.get("experiment") for row in planned):
            groups[name].update(
                task_successes=sum(task_verified(row) for row in sample),
                skipped=len(planned) - len(sample),
                skip_reasons=dict(Counter(row["skip_reason"] for row in planned if row.get("skip_reason"))),
                configuration_errors=dict(Counter(row["configuration_error"] for row in sample
                                                  if row.get("configuration_error"))),
            )
    deltas = {}
    for name in variants[1:]:
        complete = [(pair[variants[0]], pair[name]) for pair in paired.values() if variants[0] in pair and name in pair
                    and not (pair[variants[0]].get("skip_reason") or pair[name].get("skip_reason"))]
        good = [(a, b) for a, b in complete if verified(a) and verified(b) and geometry_status(a, b) == "matched"]
        change = {}
        for metric in ("observed_first_ms", "total_ms"):
            change[metric] = bench_skydrive.timing_summary([b[metric]-a[metric] for a, b in good
                                                          if a.get(metric) is not None and b.get(metric) is not None])
        deltas[name] = dict(reference=variants[0], complete=len(complete), both_verified=len(good), difference=change)
        if any(row.get("experiment") for row in rows):
            geometry = Counter(geometry_status(a, b) for a, b in complete)
            deltas[name].update(
                both_configured=sum(not (a.get("configuration_error") or b.get("configuration_error")) for a, b in complete),
                geometry_mismatches=geometry["mismatch"],
                geometry_missing=geometry["missing"],
            )
    return dict(groups=groups, comparisons=deltas)


def save_summary(folder):
    config = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in (folder / "rows.jsonl").read_text(encoding="utf-8").splitlines()]
    result = summarize(rows, config["variants"])
    (folder / "summary.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


async def connected():
    return False


async def attempt(engine, chromium, worker, origin, surface, seed, scenario, *, hwnd=None, fps=0, disconnected=connected):
    old = scenario in OLD_VARIANTS
    planning = "stream" if scenario in FRAME_VARIANTS else "batch"
    settings = {} if old else dict(seed=seed, planning=planning)
    if hwnd is not None:
        settings = dict(hwnd=hwnd, stream_fps=fps, planning=planning, pointer="locate")
    task = engine.Task(goal=bench_skydrive.GOALS["canvas"], engine="direct",
                       scene="canvas" if hwnd is None else "window", surface=surface, **settings)
    navigate = Page.goto
    click = Mouse.click
    marks = []
    memory = []

    async def open_scene(page, url, **kwargs):
        if old and url == origin + "/desktop/bench?mode=canvas":
            url += f"&seed={seed}"
        return await navigate(page, url, **kwargs)

    async def measure_click(mouse, *args, **kwargs):
        result = await click(mouse, *args, **kwargs)
        marks.append(time.perf_counter())
        return result

    native = importlib.import_module(engine.__package__ + ".win_ui").NativeInput
    original_click = native.click
    connection = engine.connection

    def native_click(*args, **kwargs):
        result = original_click(*args, **kwargs)
        marks.append(time.perf_counter())
        return result

    def with_conversation(provider):
        url, headers = connection(provider)
        return url, dict(headers, **{"X-Conversation-Id": str(uuid4())})

    async def sample():
        while True:
            memory.append(Memory.read()["rss"])
            await asyncio.sleep(.2)

    watcher = asyncio.create_task(sample())
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(Page, "goto", open_scene))
            if surface == "browser":
                stack.enter_context(patch.object(Mouse, "click", measure_click))
            else:
                stack.enter_context(patch.object(native, "click", native_click))
            if scenario == "compat":
                stack.enter_context(patch.object(engine, "connection", with_conversation))
            cpu = time.process_time()
            start = time.perf_counter()
            row = await engine.run(task, worker, chromium, origin, disconnected)
            row["runner_cpu_ms"] = round((time.process_time() - cpu) * 1000, 1)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
    row["runner_rss_max"] = max(filter(None, memory), default=None)
    row.update(scenario=scenario, requested_seed=seed, surface=surface)
    row["observed_first_ms"] = round((marks[0]-start)*1000, 1) if marks else None
    row["observed_clicks"] = len(marks)
    return row


@asynccontextmanager
async def private_pool():
    if asyncio.get_running_loop() in sky_provider._pools:
        raise RuntimeError("В цикле уже есть пул провайдера")
    await sky_provider.startup()
    try:
        yield
    finally:
        await sky_provider.shutdown()


class TransportObservation:
    def __init__(self):
        self.requests = {}

    async def request(self, request):
        method = request.method
        kind = "warmup" if method == "GET" and request.url.path.endswith("/models") else "other"
        if method == "POST" and request.url.path.endswith("/chat/completions"):
            body = json.loads(request.content)
            kind = "batch" if isinstance(body, dict) and body.get("stream") is False else "other"
        record = dict(kind=kind, tcp_started=0, tcp_completed=0, tls_started=0)
        self.requests[request] = record

        async def trace(event, _):
            field = {"connection.connect_tcp.started": "tcp_started",
                     "connection.connect_tcp.complete": "tcp_completed",
                     "connection.start_tls.started": "tls_started"}.get(event)
            if field:
                record[field] += 1

        request.extensions["trace"] = trace

    async def response(self, response):
        self.requests[response.request].update(status=response.status_code, stream=response.extensions.get("network_stream"))

    def result(self, scenario):
        records = list(self.requests.values())
        warm = scenario == "warm"
        result = dict(requests=len(records), batch_requests=sum(r["kind"] == "batch" for r in records))
        expected = ["warmup", "batch"] if warm else ["batch"]
        if [r["kind"] for r in records] != expected:
            return dict(result, error="transport_requests_unverified")
        measured = records[-1]
        previous = records[0] if warm else {}
        stream = measured.get("stream")
        reused = stream is previous.get("stream") if warm and stream is not None and previous.get("stream") is not None else None
        result.update(status=measured.get("status"), warmup_status=previous.get("status"), reused_warmup=reused,
                      tcp_started=measured["tcp_started"], tcp_completed=measured["tcp_completed"],
                      tls_started=measured["tls_started"])
        if stream is None:
            result["error"] = "transport_unobserved"
        elif not warm and (measured["tcp_started"], measured["tcp_completed"]) != (1, 1):
            result["error"] = "fresh_connection_unverified"
        elif warm and (previous.get("status") != 200 or previous["tcp_completed"] != 1
                       or reused is not True or measured["tcp_started"] or measured["tls_started"]):
            result["error"] = "warm_connection_unverified"
        return result


async def transport_attempt(engine, chromium, worker, origin, surface, seed, scenario):
    observation = TransportObservation()
    warmup_ms = None
    async with private_pool(), sky_provider.client_for("dream") as client:
        client.event_hooks["request"].append(observation.request)
        client.event_hooks["response"].append(observation.response)
        if scenario == "warm":
            started = time.perf_counter()
            try:
                await engine.request(client, "dream", "/models")
            except RuntimeError:
                warmup_ms = round((time.perf_counter() - started) * 1000, 1)
                return dict(experiment="transport", ok=False, calls=[], steps=[], configuration_error="warmup_failed",
                            transport=dict(observation.result(scenario), warmup_ms=warmup_ms))
            warmup_ms = round((time.perf_counter() - started) * 1000, 1)
        row = await attempt(engine, chromium, worker, origin, surface, seed, scenario)
    transport = dict(observation.result(scenario), warmup_ms=warmup_ms)
    config_error = transport.get("error")
    if row.get("planning") != "batch" or row.get("pointer") != "locate":
        config_error = config_error or "batch_configuration_unverified"
    row.update(experiment="transport", transport=transport, configuration_error=config_error)
    return row


async def canvas_state(page):
    raw = await page.locator("#field[data-result]").get_attribute("data-result", timeout=2500)
    state = json.loads(raw) if raw is not None else None
    if not isinstance(state, dict):
        raise ValueError("Некорректный результат Canvas")
    return state


@asynccontextmanager
async def canvas_window(engine, chromium, origin, seed, row):
    initial = bench_forms.desktop_state()
    monitor = bench_forms.DisplayGuard(initial["display"])
    previous = {window["hwnd"] for window in bench_forms.chrome_windows()}
    nonce = uuid4().hex[:24]
    title = "Skydrive Revision Bench " + nonce
    url = f"{origin}/desktop/bench?mode=canvas&seed={seed}"
    browser = None
    try:
        with monitor.preparation(row) as prepare:
            browser = await engine.launch(chromium, True)
            page = await browser.new_page(no_viewport=True)
            await page.goto(url, wait_until="load", timeout=10000)
            await page.evaluate("(title) => { document.title = title; }", title)
            fixture = bench_forms.Fixture(page, url, title, nonce, None, previous, bench_forms.chrome_windows)
            ready = prepare(fixture, chromium)
            state = await canvas_state(page)
            if (state.get("mode"), state.get("seed"), state.get("order"), state.get("misses"), state.get("attempts")) != (
                "canvas", seed, [], 0, [],
            ):
                raise ValueError("Исходное состояние Canvas не подтверждено")
            geometry = await page.evaluate("() => [innerWidth, innerHeight, devicePixelRatio]")
            row["geometry"] = dict(viewport=geometry, display=monitor.check(fixture))
            ready()()

        async def disconnected():
            try:
                fixture.check()
                monitor.check(fixture)
            except bench_forms.BenchFault:
                return True
            return False

        yield page, fixture, disconnected
    finally:
        if browser is not None:
            await browser.close()


def frames_used(row, fps):
    calls = row["calls"]
    clicks = frame_clicks(row)
    streamed = [step for step in clicks if type(step.get("fps_limit")) is int and step["fps_limit"] > 0]
    confirmed = [step for step in streamed if step["fps_limit"] == fps and type(step.get("stream_frames")) is int
                 and type(step.get("stream_frame_number")) is int
                 and 1 <= step["stream_frames"] <= step["stream_frame_number"]
                 and type(step.get("press_frame_number")) is int
                 and 1 <= step["press_frame_number"] <= step["stream_frame_number"]
                 and type(step.get("press_frame_id")) is int
                 and step["press_frame_id"] >= 0 and bench_skydrive.number(step.get("decision_age_ms"))]
    fresh = sum(step["press_frame_number"] > 1 for step in confirmed)
    result = dict(requested_fps=fps, streamed_clicks=len(streamed), confirmed_streamed_clicks=len(confirmed),
                  fresh_decision_clicks=fresh)
    if (row.get("planning") != "stream" or row.get("pointer") != "locate" or row.get("stream_fallback") is not False
            or len(calls) != 1 or type(calls[0].get("content_chunks")) is not int or calls[0]["content_chunks"] < 1
            or calls[0].get("stream_error")):
        result["error"] = "stream_plan_unverified"
    elif len(clicks) != 4 or (len(confirmed) != len(clicks) if fps else
                             any("stream_frames" in step or "fps_limit" in step for step in clicks)):
        result["error"] = "frame_mode_unverified"
    elif fps and not fresh:
        result["error"] = "fresh_frame_not_used"
    return result


async def frame_attempt(engine, chromium, worker, origin, surface, seed, scenario, fps):
    harness = dict(experiment="frames", requested_scene="window")
    row = None
    async with private_pool():
        try:
            async with canvas_window(engine, chromium, origin, seed, harness) as (page, fixture, disconnected):
                row = await attempt(engine, chromium, worker, origin, surface, seed, scenario,
                                    hwnd=fixture.hwnd, fps=fps, disconnected=disconnected)
                if not await disconnected():
                    try:
                        row["field"] = await canvas_state(page)
                    except (PlaywrightError, ValueError):
                        row.update(configuration_error="fixture_unobserved")
                elif not bench_skydrive.stopped(row):
                    row.update(ok=False, stopped=True, error="fixture_access_lost")
        except PlaywrightError:
            if row is None:
                raise
            row["cleanup_error"] = "browser_close_failed"
    row.update(harness)
    evidence = frames_used(row, fps)
    row.update(frames=evidence, configuration_error=row.get("configuration_error") or evidence.get("error"))
    return row


def comparison(variants):
    choices = set(variants)
    if choices & set(TRANSPORT_VARIANTS):
        if choices != set(TRANSPORT_VARIANTS):
            raise ValueError("Для транспорта выберите ровно cold warm")
        return "transport"
    if "stream-fresh" in choices:
        if choices != set(FRAME_VARIANTS):
            raise ValueError("Для кадров выберите ровно stream stream-fresh")
        return "frames"
    return "revision"


def frame_support(surface, fps):
    if surface != "windows":
        return "fresh_frames_require_windows"
    if sys.platform != "win32":
        return "windows_unavailable"
    try:
        skydrive.Task(goal=bench_skydrive.GOALS["canvas"], scene="window", hwnd=1, engine="direct", pointer="locate",
                      surface=surface, planning="stream", stream_fps=fps)
    except ValueError:
        return "window_stream_fps_unsupported"
    return None


def schedule(args, *, live=False):
    experiment = comparison(args.variants)
    unsupported = frame_support(args.surface, args.frame_fps) if experiment == "frames" else None
    if live and experiment != "revision" and unsupported is None:
        if os.getenv("TABRIN_DEXTER") != "1":
            unsupported = "dexter_disabled"
        elif not (os.getenv("DREAM_API_KEY") or os.getenv("DREAMAGENT_API_KEY")):
            unsupported = "dream_credentials_unavailable"
    for i in range(args.repeat):
        for scenario in args.variants[::1 if i % 2 == 0 else -1]:
            row = dict(scenario=scenario, requested_seed=args.seed + i, surface=args.surface, model=skydrive.DEFAULT)
            if experiment != "revision":
                row["experiment"] = experiment
            if experiment == "frames":
                row.update(scene="window", requested_scene="window", planning="stream", pointer="locate",
                           stream_fps=args.frame_fps if scenario == "stream-fresh" else 0)
            else:
                row.update(scene="canvas", planning="stream" if scenario == "stream" else "batch")
            if unsupported:
                row["skip_reason"] = unsupported
            yield row


async def run_trial(entry, old, chromium, worker, origin):
    surface, seed, scenario = (entry[key] for key in ("surface", "requested_seed", "scenario"))
    if entry.get("experiment") == "transport":
        return await transport_attempt(skydrive, chromium, worker, origin, surface, seed, scenario)
    if entry.get("experiment") == "frames":
        try:
            return await frame_attempt(skydrive, chromium, worker, origin, surface, seed, scenario, entry["stream_fps"])
        except bench_forms.BenchInterrupted as error:
            return dict(ok=False, stopped=True, calls=[], steps=[], error=str(error),
                        configuration_error="preparation_interrupted")
        except (bench_forms.BenchFault, PlaywrightError, ValueError):
            return dict(ok=False, calls=[], steps=[], configuration_error="fixture_unavailable")
    engine = old if scenario in OLD_VARIANTS else skydrive
    return await attempt(engine, chromium, worker, origin, surface, seed, scenario)


def record(folder, row):
    row["accepted"] = verified(row)
    with (folder / "rows.jsonl").open("a", encoding="utf-8") as file:
        print(json.dumps(row, ensure_ascii=False), file=file)
    save_summary(folder)
    print(row["requested_seed"], row["scenario"], row["accepted"], row.get("observed_first_ms"),
          row.get("total_ms"),
          row.get("skip_reason") or row.get("cleanup_error") or row.get("configuration_error") or row.get("error", ""),
          flush=True)


@asynccontextmanager
async def series_pool(experiment):
    if experiment == "revision":
        async with private_pool():
            yield
    else:
        yield


async def compare(args):
    folder = OUTPUT_ROOT / datetime.now().strftime("revision-%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    experiment = comparison(args.variants)
    manifest = dict(baseline=BASE, candidate=working_hash(), surface=args.surface, port=args.port,
                    repeat=args.repeat, seed=args.seed, variants=args.variants, python=sys.version)
    if experiment != "revision":
        manifest.update(experiment=experiment, frame_fps=args.frame_fps if experiment == "frames" else None,
                        model=skydrive.DEFAULT, provider="dream",
                        runner=hashlib.sha256(Path(__file__).read_bytes()).hexdigest())
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    entries = list(schedule(args, live=True))
    if all(entry.get("skip_reason") for entry in entries):
        for entry in entries:
            record(folder, dict(entry, ok=False, steps=[], calls=[]))
        return 0
    origin = f"http://127.0.0.1:{args.port}"
    old_engine = baseline() if set(args.variants).intersection(OLD_VARIANTS) else nullcontext()
    with old_engine as old, ThreadPoolExecutor(max_workers=1) as pool:
        async def worker(func, *params):
            return await asyncio.get_running_loop().run_in_executor(pool, copy_context().run, func, *params)

        async with async_playwright() as pw, series_pool(experiment):
            for entry in entries:
                result = await run_trial(entry, old, pw.chromium, worker, origin)
                row = result if experiment == "revision" else dict(entry, **result)
                record(folder, row)
                if bench_skydrive.stopped(row):
                    return 130
                if row.get("cleanup_error"):
                    return 1
    return 0


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8094)
    parser.add_argument("--seed", type=bench_skydrive.seed_int, default=101)
    parser.add_argument("--repeat", type=bench_skydrive.positive_int, default=20)
    parser.add_argument("--surface", choices=["browser", "windows"], default="browser")
    parser.add_argument("--variants", nargs="+", choices=VARIANTS, default=["baseline", "batch"])
    parser.add_argument("--frame-fps", type=int, choices=bench_skydrive.STREAM_FPS, default=10)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if len(set(args.variants)) != len(args.variants):
        parser.error("Варианты не должны повторяться")
    if args.seed + args.repeat - 1 > bench_skydrive.MAX_SEED:
        parser.error("Seed вне диапазона")
    try:
        comparison(args.variants)
    except ValueError as error:
        parser.error(str(error))
    return args


def main(argv=None):
    args = parse_args(argv)
    if args.dry_run:
        for entry in schedule(args):
            print(json.dumps(entry, ensure_ascii=False))
        return 0
    return asyncio.run(compare(args))


if __name__ == "__main__":
    raise SystemExit(main())
