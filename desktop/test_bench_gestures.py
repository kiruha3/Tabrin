import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from . import bench_gestures as bench, sky_controls as ui, win_ui
from .vision import TargetChanged


class FixtureTests(unittest.TestCase):
    def test_short_escape_stays_latched_after_key_release(self):
        with patch.object(win_ui, "stopped", Event()), patch.object(win_ui, "user") as user:
            user.GetAsyncKeyState.side_effect = [0x8000, 0]
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, "Esc"):
                    win_ui.guard()

    def test_failed_first_trial_persists_without_exception_text(self):
        row = dict(scene="single", seed=1, variant="release", ok=True, effect_ok=True)
        with TemporaryDirectory() as folder:
            out = Path(folder)
            with self.assertRaises(ValueError), bench.record_attempt(out, [], row):
                raise ValueError("private")
            journal = (out / "rows.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("private", journal)
            self.assertTrue(json.loads(journal)["interrupted"])
            group = json.loads((out / "summary.json").read_text(encoding="utf-8"))["single/release"]
            self.assertEqual((group["attempts"], group["success"], group["unconfirmed"]), (1, 0, 1))

    def test_orders_reverse_and_seeds_match(self):
        cases = list(bench.cases(["start"], 2, 1, ["stream", "hybrid"]))
        self.assertEqual([(i, variant) for _, i, variant in cases],
                         [(1, "stream"), (1, "hybrid"), (2, "hybrid"), (2, "stream")])

    def test_early_click_is_not_a_miss_or_proof_of_reaction(self):
        events = [dict(kind=k, hit=True, ms=20, button=0) for k in ("pointerdown", "pointerup", "click")]
        field = dict(id="test", seed=1, mode="start", moved=42, events=events, effect=None)
        row = bench.judge(field, "start", 1, "test")
        self.assertEqual((row["effect_ok"], row["early"], row["misses"]), (False, True, 0))
        field.update(moved=10, effect=21)
        self.assertTrue(bench.judge(field, "start", 1, "test")["effect_ok"])
        events.extend(events.copy())
        self.assertFalse(bench.judge(field, "start", 1, "test")["effect_ok"])

    def test_scroll_requires_effect_and_no_press(self):
        events = [dict(kind="wheel", hit=True, dy=60, ms=10)]
        field = dict(id="test", seed=1, mode="scroll", scroll=0, events=events, effect=None)
        def result():
            return bench.judge(field, "scroll", 1, "test")["effect_ok"]
        self.assertFalse(result())
        field.update(effect=12, scroll=50)
        self.assertTrue(result())
        events.append(dict(kind="pointerdown", hit=True, ms=15))
        self.assertFalse(result())
        with self.assertRaises(ValueError):
            bench.judge(field, "scroll", 2, "test")


class ReaimTests(unittest.TestCase):
    def setUp(self):
        self.item = ui.Item("button", "Start", (1,), (1, 2, 21, 22), "Start", "", False)
        self.fresh = replace(self.item, rect=(51, 52, 71, 72))
        self.action = SimpleNamespace(action="click")
        self.source = ui.Accessible()
        self.enterContext(patch.object(ui, "title", return_value="Demo"))
        self.observe = self.enterContext(patch.object(ui, "observe", return_value=[self.fresh]))
        self.aim = self.enterContext(patch.object(ui, "aim_with_access"))
        self.aim.side_effect = [TargetChanged(), ((60, 61), dict(source="dexter"), None)]
        self.enterContext(patch.object(ui, "controls", return_value=[(Mock(), self.fresh)]))
        self.enterContext(patch.object(ui.Control, "from_element", return_value=self.fresh))
        self.click = self.enterContext(patch.object(ui, "NativeInput")).return_value.__enter__.return_value.click

    def perform(self):
        return ui.execute(Mock(), lambda: True, self.source, self.action, self.item, Mock(), "Demo")

    def test_moved_button_only_gets_one_click(self):
        self.assertTrue(self.perform()["reaimed"])
        self.click.assert_called_once_with(self.fresh, 60, 61)

    def test_replacement_same_position_or_ambiguity_stop(self):
        for choices in ([self.item], [replace(self.fresh, runtime=(2,))], [replace(self.fresh, label="Stop")],
                        [self.fresh, self.fresh], [replace(self.fresh, review=True)]):
            self.observe.return_value = choices
            self.aim.side_effect = TargetChanged()
            with self.assertRaisesRegex(RuntimeError, "той же кнопки"):
                self.perform()
        self.click.assert_not_called()

    def test_second_move_and_private_controls_stop(self):
        self.aim.side_effect = TargetChanged()
        with self.assertRaises(TargetChanged):
            self.perform()
        self.assertEqual(self.aim.call_count, 2)
        self.source.private = True
        with self.assertRaises(TargetChanged):
            self.perform()
        self.assertEqual(self.aim.call_count, 3)
        self.click.assert_not_called()
