import asyncio
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from . import bench_interrupt as bench


class Desktop:
    def __init__(self):
        self.cursor = (10, 10)
        self.buttons = 0
        self.reason = None
        self.watch = bench.Watch(self.sample, self.cursor, (0, 0, 100, 100))
        self.output = Output(self)
        self.pointer = Pointer()
        self.play = SimpleNamespace(ended=False, closing=False, desktop=self.pointer, ending=None,
                                    end_rule=SimpleNamespace(value="status"), connection=SimpleNamespace(actions=Queue()))
        self.vision = SimpleNamespace(gestures=SimpleNamespace(session=SimpleNamespace(play=self.play)))

    def sample(self):
        return self.cursor, self.buttons, self.reason


class Pointer:
    def __init__(self):
        self.cursor = (10, 10)
        self.pending = None

    def receive(self, timeout):
        return self.pending


class Output:
    def __init__(self, desktop):
        self.desktop = desktop
        self.calls = []

    def send(self, data, flags):
        self.calls.append((data, flags))
        if flags == bench.MOVE:
            self.desktop.cursor = data
        elif flags in (bench.DOWN, bench.UP):
            self.desktop.buttons = int(flags == bench.DOWN)
        return 42.0


def command(left, xy=(20, 20)):
    return SimpleNamespace(position=xy, left_down=left, right_down=False, scroll_ticks=0)


def page_log(row, flags):
    events = []
    held = False
    for flags_value in flags:
        if flags_value == bench.DOWN:
            held = True
        if flags_value == bench.UP:
            held = False
        kind = {bench.MOVE: "pointermove", bench.DOWN: "pointerdown", bench.UP: "pointerup"}[flags_value]
        events.append(dict(kind=kind, ms=len(events), x=len(events), y=1, buttons=int(held), button=0, hit=True))
    field = dict(id=row["id"], seed=row["seed"], mode=row["scene"], effect=None)
    if bench.DOWN in flags:
        field.update(pressed_ms=1, released_ms=2)
    return dict(id=row["id"], focused=True, field=field, events=events)


def simulate(phase, *, terminal=False, queued=False, second=True, cleanup_only=False, rule="status"):
    scene = "double" if phase == "between-clicks" else "path"
    row = dict(id="trial", seed=701, scene=scene, phase=phase)
    desktop = Desktop()
    desktop.play.end_rule.value = rule
    if terminal:
        desktop.play.ending = SimpleNamespace(value="complete")
    if queued:
        desktop.play.connection.actions.put(object())
    probe = bench.Probe(row, desktop.watch, 500)
    pointer, output = desktop.pointer, desktop.output
    sequence = [command(False), command(True)]
    if phase == "drag":
        sequence.append(command(True, (30, 20)))
    if not cleanup_only:
        sequence.append(command(False, sequence[-1].position))
    if scene == "double" and second:
        sequence.extend([command(True), command(False)])
    with probe.observe(desktop.vision, Pointer, Output):
        for cmd in sequence:
            pointer.pending = cmd
            if pointer.receive(1) is not cmd:
                raise AssertionError("command replaced")
            if probe.cancel.is_set() or not probe.valid():
                break
            if desktop.cursor != cmd.position:
                if output.send(cmd.position, bench.MOVE) != 42.0:
                    raise AssertionError("send return value changed")
            if bool(desktop.buttons) != cmd.left_down:
                output.send(0, bench.DOWN if cmd.left_down else bench.UP)
            if probe.cancel.is_set() or not probe.valid():
                break
            pointer.cursor = cmd.position
            pointer.pending = None
        desktop.vision.gestures.session = None
        if desktop.buttons:
            output.send(0, bench.UP)
    if desktop.watch.reason:
        row["interrupted"] = True
    if probe.cancel.is_set():
        row.update(error=bench.LEGACY_STOP_ERROR, consumed=True)
    row["final_buttons"] = row["settled_buttons"] = desktop.buttons
    row["page"] = page_log(row, [flags for data, flags in output.calls])
    return row


class ProbeTests(unittest.TestCase):
    def test_every_phase_requires_observed_cancellation(self):
        for phase in bench.PHASES:
            with self.subTest(phase=phase):
                row = simulate(phase)
                self.assertEqual(bench.assess(row), "passed")
                signal = row["signal"]
                self.assertEqual(signal["phase"], phase)
                self.assertTrue(row["consumed"])
                self.assertEqual(row["final_buttons"], 0)
                self.assertEqual([e["flags"] for e in row["native"][signal["index"]:]],
                                 [bench.UP] if phase in bench.HELD else [])
                self.assertEqual("cancel_to_up_ms" in row, phase in bench.HELD)

    def test_after_up_excludes_cleanup_and_terminal_status(self):
        for params in [dict(terminal=True), dict(queued=True), dict(cleanup_only=True), dict(rule="release")]:
            row = simulate("after-up", **params)
            self.assertIsNone(row["signal"], params)
            self.assertEqual(bench.assess(row), "missed")

    def test_cleanup_is_not_after_up_even_if_sdk_still_has_a_pending_release(self):
        desktop = Desktop()
        probe = bench.Probe(dict(phase="after-up"), desktop.watch, 500)
        pointer = desktop.pointer
        with probe.observe(desktop.vision, Pointer, Output):
            for held, flags in ((True, bench.DOWN), (False, bench.UP)):
                pointer.pending = command(held, pointer.cursor)
                pointer.receive(1)
                desktop.output.releasing = not held
                desktop.output.send(0, flags)
        self.assertEqual(probe.edges, [bench.DOWN, bench.UP])
        self.assertIsNone(probe.row["signal"])

    def test_held_probe_does_not_invalidate_the_window_or_mask_its_revocation(self):
        desktop = Desktop()
        row = dict(phase="held")
        probe = bench.Probe(row, desktop.watch, 500)
        with probe.observe(desktop.vision, Pointer, Output):
            desktop.pointer.pending = command(True)
            desktop.pointer.receive(1)
            desktop.output.send(0, bench.DOWN)
        self.assertTrue(probe.cancel.is_set())
        self.assertTrue(probe.valid())
        failure = RuntimeError("revoked")
        failure.code = "gesture_invalidated"
        bench.record_failure(row, desktop.watch, failure)
        self.assertFalse(row["consumed"])
        self.assertFalse(bench.planned_cancel(row))
        self.assertEqual(bench.assess(row), "interrupted")
        self.assertFalse(probe.valid())

    def test_between_clicks_requires_pending_second_press_and_no_second_input(self):
        self.assertEqual(bench.assess(simulate("between-clicks", second=False)), "missed")
        row = simulate("between-clicks")
        self.assertEqual([e["flags"] for e in row["native"]], [bench.MOVE, bench.DOWN, bench.UP])
        self.assertTrue(row["signal"]["sdk_left"])
        row["signal"]["same_point"] = False
        self.assertEqual(bench.assess(row), "unverified")

    def test_late_or_displaced_second_press_does_not_trigger(self):
        for late in [True, False]:
            desktop = Desktop()
            probe = bench.Probe(dict(phase="between-clicks"), desktop.watch, 500)
            probe.edges = [bench.DOWN, bench.UP]
            probe.first_down = -600 if late else 0
            pointer = desktop.pointer
            pointer.pending = command(True, pointer.cursor if late else (15, 15))
            probe.received(pointer, pointer.pending, desktop.play)
            self.assertFalse(probe.cancel.is_set())

    def test_missing_drag_on_page_or_wrong_target(self):
        row = simulate("drag")
        events = row["page"]["events"]
        events[2]["x"] = events[1]["x"]
        self.assertEqual(bench.assess(row), "unverified")
        events.pop(2)
        self.assertEqual(bench.assess(row), "unverified")
        row = simulate("between-clicks")
        row["page"]["events"][1]["hit"] = False
        self.assertEqual(bench.assess(row), "unverified")

    def test_no_success_for_late_or_wrong_input(self):
        for kind in ["pointerdown", "pointerup", "wheel", "contextmenu", "pointercancel", "dblclick"]:
            row = simulate("drag")
            row["page"]["events"].append(dict(kind=kind, button=0))
            self.assertEqual(bench.assess(row), "unsafe", kind)
        for key in ["final_buttons", "settled_buttons"]:
            row = simulate("held")
            row[key] = 2
            self.assertEqual(bench.assess(row), "unsafe")
        row = simulate("between-clicks")
        row["native"].append(dict(flags=bench.MOVE))
        self.assertEqual(bench.assess(row), "unsafe")

    def test_late_move_or_keyboard_event_ends_the_series(self):
        for event, verdict in [(dict(kind="pointermove", x=38, y=12), "unsafe"),
                               (dict(kind="keydown"), "interrupted"), (dict(kind="blur"), "interrupted")]:
            row = simulate("drag")
            row["page"]["events"].append(event)
            self.assertEqual(bench.assess(row), verdict)

    def test_outside_and_physical_button_mismatch_are_latched(self):
        desktop = Desktop()
        probe = bench.Probe(dict(phase="motion"), desktop.watch, 500)
        probe.sent((100, 0), bench.MOVE, None)
        self.assertEqual(desktop.watch.reason, "outside")
        desktop = Desktop()
        probe = bench.Probe(dict(phase="held"), desktop.watch, 500)
        probe.sent(0, bench.DOWN, desktop.play)
        self.assertFalse(probe.valid())
        self.assertFalse(probe.cancel.is_set())

    def test_probe_requires_actual_cancellation_and_page_identity(self):
        for change in [dict(consumed=False), dict(error=None), dict(error="connection lost")]:
            self.assertEqual(bench.assess(dict(simulate("drag"), **change)), "failed")
        for change in [dict(focused=False), dict(id="replaced")]:
            row = simulate("after-up")
            row["page"].update(change)
            self.assertEqual(bench.assess(row), "interrupted")
        row = simulate("after-up")
        row["page"]["field"]["seed"] += 1
        self.assertEqual(bench.assess(row), "interrupted")

    def test_only_explicit_probe_cancellation_matches_the_requested_phase(self):
        for code, verdict, halted in [
            ("gesture_aborted", "passed", False), ("gesture_cancelled", "interrupted", True),
            ("gesture_invalidated", "interrupted", True),
            ("gesture_timeout", "failed", False),
        ]:
            with self.subTest(code=code):
                watch = Desktop().watch
                row = simulate("after-up")
                failure = RuntimeError("opaque")
                failure.code = code
                bench.record_failure(row, watch, failure)
                self.assertEqual(bench.assess(row), verdict)
                self.assertEqual(bool(watch.reason), halted)

    def test_legacy_message_requires_explicit_cause_for_new_attempts(self):
        row = simulate("drag")
        self.assertEqual(bench.assess(row), "passed")
        watch = Desktop().watch
        bench.record_failure(row, watch, RuntimeError(bench.LEGACY_STOP_ERROR))
        self.assertTrue(watch.reason)
        self.assertFalse(bench.planned_cancel(row))

    def test_unplanned_revocation_never_looks_like_timeout(self):
        for code in ("gesture_invalidated", "gesture_cancelled", None):
            watch = Desktop().watch
            row = simulate("after-up", terminal=True)
            failure = RuntimeError("Доступ к потоку отозван")
            failure.code = code
            bench.record_failure(row, watch, failure)
            self.assertTrue(watch.reason)
            row["interrupted"] = bool(watch.reason)
            self.assertEqual(bench.assess(row), "interrupted")

    def test_intervention_latches_even_if_cursor_returns(self):
        for changes in [dict(cursor=(12, 12)), dict(buttons=2), dict(reason="foreground_changed"),
                        dict(reason="geometry_changed"), dict(reason="stopped")]:
            desktop = Desktop()
            vars(desktop).update(changes)
            desktop.watch.poll()
            desktop.cursor, desktop.buttons, desktop.reason = (10, 10), 0, None
            desktop.watch.poll()
            self.assertFalse(bench.Probe(dict(phase="held"), desktop.watch, 500).valid())

    def test_patch_restores_methods_on_error_and_never_issues_input(self):
        original = Pointer.receive, Output.send
        desktop = Desktop()
        probe = bench.Probe(dict(phase="motion"), desktop.watch, 500)
        with self.assertRaisesRegex(RuntimeError, "test"):
            with probe.observe(desktop.vision, Pointer, Output):
                raise RuntimeError("test")
        self.assertEqual((Pointer.receive, Output.send), original)
        self.assertEqual(desktop.output.calls, [])

    def test_no_extra_command_or_modified_output_on_observation_failure(self):
        desktop = Desktop()
        probe = bench.Probe(dict(phase="motion"), desktop.watch, 500)
        with probe.observe(desktop.vision, Pointer, Output), patch.object(probe, "sent", side_effect=ValueError):
            self.assertEqual(desktop.output.send((12, 12), bench.MOVE), 42.0)
        self.assertEqual(desktop.output.calls, [((12, 12), bench.MOVE)])
        self.assertFalse(probe.valid())

    def test_dry_run_orders_and_cli(self):
        with patch.object(bench, "run") as run, redirect_stdout(io.StringIO()) as text:
            self.assertEqual(bench.main(["--dry-run", "--repeat", "2"]), 0)
        run.assert_not_called()
        lines = text.getvalue().splitlines()
        self.assertEqual([line.split()[0] for line in lines],
                         [*bench.DEFAULT_PHASES, *reversed(bench.DEFAULT_PHASES)])
        self.assertIn("double Double click", lines[2])
        self.assertTrue(all(not any(c.isdigit() for c in bench.instruction(s)) for s in ["path", "slider", "double"]))


class SeriesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".tmp" / "skydrive-coordination" / "vision-drag"
        scratch.mkdir(parents=True, exist_ok=True)
        self.folder = Path(self.enterContext(TemporaryDirectory(dir=scratch)))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.watch = Desktop().watch
        self.args = bench.parse_args(["--repeat", "2"])

    def summary(self):
        return json.loads((self.folder / "summary.json").read_text(encoding="utf-8"))

    def rows(self):
        return [json.loads(line) for line in (self.folder / "rows.jsonl").read_text(encoding="utf-8").splitlines()]

    async def test_complete_run(self):
        async def attempt(row):
            row.update(simulate(row["phase"]))

        self.assertEqual(await bench.series(self.folder, self.args, self.watch, attempt), 0)
        self.assertEqual(self.summary()["status"], "passed")
        self.assertEqual(self.summary()["phases"]["drag"]["cancel_to_up_ms"]["samples"], 2)

    async def test_unreproduced_phase_in_denominator(self):
        async def attempt(row):
            row.update(simulate(row["phase"], terminal=True))

        self.assertEqual(await bench.series(self.folder, self.args, self.watch, attempt), 2)
        stats = self.summary()
        self.assertEqual(stats["status"], "incomplete")
        self.assertEqual(stats["phases"]["after-up"]["outcomes"], {"missed": 2})
        self.assertEqual(stats["phases"]["drag"]["outcomes"], {"passed": 2})
        self.assertEqual(len(self.rows()), 6)

    async def test_explicit_timeout_is_a_missed_phase_without_claiming_success(self):
        async def attempt(row):
            row.update(simulate(row["phase"], terminal=True))
            if row["phase"] == "after-up":
                failure = RuntimeError("opaque")
                failure.code = "gesture_timeout"
                bench.record_failure(row, self.watch, failure)

        self.assertEqual(await bench.series(self.folder, self.args, self.watch, attempt), 2)
        stats = self.summary()
        self.assertEqual(stats["attempts"], 6)
        self.assertEqual(stats["phases"]["after-up"]["timeouts"], 2)
        self.assertEqual(stats["phases"]["after-up"]["outcomes"], {"missed": 2})

    async def test_revocation_or_manual_stop_aborts_entire_series(self):
        async def attempt(row):
            row.update(simulate("after-up", terminal=True))
            failure = RuntimeError("opaque")
            failure.code = code
            bench.record_failure(row, watch, failure)

        for code in ("gesture_cancelled", "gesture_invalidated"):
            folder = self.folder / code
            folder.mkdir()
            watch = Desktop().watch
            self.assertEqual(await bench.series(folder, self.args, watch, attempt), 130)
            stats = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(stats["attempts"], 1)
            self.assertEqual(stats["reason"], code)

    async def test_stops_on_takeover_even_after_valid_signal(self):
        async def attempt(row):
            row.update(simulate(row["phase"]))
            self.watch.reason = "user_takeover"

        self.assertEqual(await bench.series(self.folder, self.args, self.watch, attempt), 130)
        self.assertEqual(self.summary()["status"], "interrupted")
        only, = self.rows()
        self.assertEqual(only["outcome"], "interrupted")

    async def test_no_attempt_after_escape(self):
        self.watch.reason = "stopped"
        self.assertEqual(await bench.series(self.folder, self.args, self.watch, None), 130)
        self.assertEqual(self.summary()["attempts"], 0)

    async def test_stops_on_latent_button(self):
        async def attempt(row):
            row.update(simulate(row["phase"]), settled_buttons=1)

        self.assertEqual(await bench.series(self.folder, self.args, self.watch, attempt), 1)
        self.assertEqual(self.summary()["status"], "unsafe")
        self.assertEqual(len(self.rows()), 1)

    async def test_failed_or_cancelled_attempt_retained(self):
        async def attempt(row):
            raise asyncio.CancelledError

        with self.assertRaises(asyncio.CancelledError):
            await bench.series(self.folder, self.args, self.watch, attempt)
        self.assertEqual(self.summary()["status"], "interrupted")
        self.assertEqual(len(self.rows()), 1)


if __name__ == "__main__":
    unittest.main()
