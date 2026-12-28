import asyncio
import io
import json
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from . import bench_drag as drag


def sample(scene="slider", seed=701, variant="A"):
    field = dict(mode=scene, seed=seed, ok=True, misses=0, pressed_ms=250, released_ms=600)
    if scene == "slider":
        field.update(initial=14, goal=75, value=74, error=1)
    else:
        field.update(amplitude=-.15, inside_pct=95, coverage_pct=95)
    step = dict(action="gesture", source="dexter_gesture", verified=True, presses=1, right_presses=0, scroll_ticks=0)
    return dict(ok=True, scene=scene, requested_seed=seed, variant=variant, requested_pointer="gesture",
                pointer="gesture", engine="direct", surface="windows", field=field, steps=[step], calls=[],
                releases=[])


class DragPlanTests(unittest.TestCase):
    def test_order_and_seeds(self):
        args = drag.parse_args([])
        self.assertEqual(args.seeds, list(range(701, 721)))
        cases = drag.schedule(args.seeds, args.scenes)
        self.assertEqual(len(set(cases)), 80)
        self.assertEqual(cases[:8], [(scene, seed, variant) for seed, order in [(701, "AB"), (702, "BA")]
                                     for scene in ["slider", "path"] for variant in order])
        for scene in args.scenes:
            prompts = drag.INSTRUCTIONS[scene]
            self.assertEqual(prompts["A"], drag.bench.GOALS[scene])
            self.assertNotEqual(prompts["A"], prompts["B"])
            self.assertNotRegex(prompts["B"], r"\d")

    def test_dry_run_uses_requested_order_and_never_runs(self):
        with patch("sys.argv", ["bench_drag", "--dry-run", "--scenes", "path", "--seeds", "720", "701"]), \
                patch.object(drag, "run") as run, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(drag.main(), 0)
        run.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["schedule"], [
            ["path", 720, "A"], ["path", 720, "B"], ["path", 701, "B"], ["path", 701, "A"]])

    def test_invalid_args(self):
        for args in ["--seeds 701 701", "--scenes path path", "--scenes canvas", "--seeds -1",
                     "--seeds 2147483648", "--port 65536"]:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                drag.parse_args(args.split())


class DragScoringTests(unittest.TestCase):
    def test_inconsistent_runner_scene(self):
        row = dict(sample(), reported_scene="path")
        self.assertIsNone(drag.page_effect(row))
        self.assertFalse(drag.verified(row))

    def test_slider_and_path_limits(self):
        for scene in drag.SCENES:
            self.assertTrue(drag.verified(sample(scene)))
        for scene, changes in [
            ("slider", dict(value=77, error=2)), ("slider", dict(error=0)), ("slider", dict(misses=1)),
            ("slider", dict(released_ms=None)), ("slider", dict(pressed_ms=601)),
            ("path", dict(inside_pct=94.99)), ("path", dict(coverage_pct=94.99)), ("path", dict(ok=False)),
        ]:
            with self.subTest(changes=changes):
                row = sample(scene)
                row["field"].update(changes)
                self.assertIs(drag.page_effect(row), False)
                self.assertFalse(drag.verified(row))

    def test_unrelated_or_unfinished_page(self):
        for changes in [dict(mode="path"), dict(seed=702), dict(ok=None), dict(ok=1)]:
            row = sample()
            row["field"].update(changes)
            self.assertIsNone(drag.page_effect(row))
            self.assertFalse(drag.verified(row))

    def test_page_success_does_not_override_runner(self):
        for extra in [dict(ok=False), dict(error="SDK failed"), dict(surface="browser"), dict(stopped=True),
                      dict(pointer="locate"), dict(calls=[{}]), dict(tokens=1), dict(planner_calls=1)]:
            row = dict(sample(), **extra)
            self.assertTrue(drag.page_effect(row))
            self.assertFalse(drag.verified(row), extra)
        for extra in [dict(presses=2), dict(right_presses=1), dict(scroll_ticks=1),
                      dict(source="uia_fallback"), dict(action="click"), dict(verified=False)]:
            row = sample()
            row["steps"][0].update(extra)
            self.assertFalse(drag.verified(row), extra)

    def test_interruption_signals_exclude_model_failures(self):
        for error in ["Остановлено по Esc", "Состояние клавиш или кнопок мыши изменилось",
                      "Курсор был перемещён между действиями", "Окно потеряло фокус во время потока"]:
            self.assertTrue(drag.interrupted(dict(error=error)), error)
        for error in ["Dexter переместил курсор без нажатия или прокрутки", "Dexter предложил лишнее нажатие"]:
            self.assertFalse(drag.interrupted(dict(error=error)), error)

    def test_loss_of_conditions_excludes_recorded_pair_in_either_order(self):
        for scene in drag.SCENES:
            for variant in "AB":
                for error in ["Верните выбранное окно на передний план", "Изменился масштаб окна", "Окно перекрыто"]:
                    with self.subTest(scene=scene, variant=variant, error=error):
                        rows = [sample(scene, 701, v) for v in "AB"]
                        lost = rows["AB".index(variant)]
                        lost.update(ok=False, interrupted=False, error=error)
                        lost["field"]["ok"] = False
                        summary = drag.summarize(rows, [701], [scene])[scene]
                        self.assertEqual(summary["complete_pairs"], 0)
                        self.assertEqual(summary["outcomes"], {})
                        self.assertEqual(summary["incomplete_pairs"],
                                         [dict(seed=701, missing_or_interrupted=[variant])])

    def test_related_window_access_and_control_failures(self):
        for error in (
            "Нет доступа к рабочему столу", "Окно сменилось или закрыто", "Окно больше недоступно",
            "Нет фокуса стенда", "Не найдено единственное новое окно стенда", "Выбранное окно потеряло фокус",
            "Изменились границы окна", "Границы окна изменились", "Недоступны границы окна",
            "Не удалось проверить видимость окна", "Во время захвата появился слой поверх окна",
            "Точку ввода перекрывает другое окно", "Порядок окон изменился", "Не удалось проверить масштаб кадра",
            "Размер кадра Dexter изменился", "Изменились границы кадра", "Окно изменилось до передачи кадра",
            "Изменились условия захвата окна", "Доступ к кадрам отозван", "Доступ к потоку отозван",
            "Доступ отозван или изменилась геометрия кадра", "Управление уже занято",
            "Не удалось завершить действие. Проверьте окно и фокус", "Windows не подтвердила событие мыши",
        ):
            self.assertTrue(drag.interrupted(dict(error=error)), error)
        for code in ("user_takeover", "desktop_unavailable", "display_changed", "foreground_changed",
                     "pinned_window_changed", "stopped", "cancelled", "canceled"):
            self.assertTrue(drag.interrupted(dict(error_code=code)), code)

    def test_model_and_page_failures_stay_comparable(self):
        for error in ["Стенд не подтвердил результат", "Жест Dexter остановлен или истекло время",
                      "Dexter предложил лишнее нажатие", "Dexter указал точку вне снимка"]:
            a = dict(sample(), ok=False, error=error)
            a["field"]["ok"] = False
            b = sample(variant="B")
            self.assertEqual(drag.summarize([a, b], [701], ["slider"])["slider"]["outcomes"], {"B_only": 1})

    def test_comparable_pairs_only(self):
        rows = [sample("path", seed, v) for seed in range(701, 705) for v in "AB"]
        rows[0]["field"]["ok"] = False
        rows[3]["field"]["amplitude"] *= -1
        rows[4]["field"]["ok"] = None
        rows.append(sample("path", 705, "B"))
        result = drag.summarize(rows, list(range(701, 707)), ["path"])["path"]
        self.assertEqual(result["complete_pairs"], 2)
        self.assertEqual(result["outcomes"], {"B_only": 1, "both": 1})
        self.assertEqual(result["incomplete_pairs"], [
            dict(seed=702, layout_mismatch=True), dict(seed=703, missing_or_interrupted=["A"]),
            dict(seed=705, missing_or_interrupted=["A"])])
        self.assertEqual(result["unstarted_seeds"], [706])
        with self.assertRaises(ValueError):
            drag.summarize([sample(), sample()], [701], ["slider"])


@unittest.skipUnless(find_spec("vla_client"), "Нужен локальный SDK Dexter")
class DragProbeTests(unittest.TestCase):
    def play(self, row, held=.21, up=.8, *, deadzone=0, reject=False, record=True):
        from PIL import Image
        from vla_client.screen import MousePolicy, ScreenPoint
        from vla_client.session import EndRule
        from vla_protocol import (
            ActionsMessage, CombineRule, CombineRuleName, ImageSchedule, PlayNumbers, Rect,
            ServerConfigMessage, StepStatus,
        )
        from .dexter_stream import GesturePointer, LiveFrames, StreamPlayer

        rect = Rect(0, 0, 1000, 600)
        pointer = GesturePointer(rect)
        config = ServerConfigMessage(20, ImageSchedule(1, 1, 1, True), PlayNumbers(.5, deadzone, .1, 1),
                                     CombineRule(CombineRuleName.PLAY_STEPS, {}))
        stream = LiveFrames(rect, 10, None, lambda: True)
        stream.publish(Image.new("RGB", (rect.w, rect.h)), b"jpeg")
        player = StreamPlayer(SimpleNamespace(capture_rect=rect, config=config, desktop=pointer,
                                              end_rule=EndRule.STATUS), stream)
        player.observe(0, ScreenPoint(10, 10))
        stream.newest(rect, send=lambda _: True)
        rows = ((.2, .5, 1, 0, 0), (held, .5, 1, 0, 0), (up, .5, 0, 0, 0))
        player.take_step(ActionsMessage("play", rows, 1, 0, 1, StepStatus.COMPLETE), 1)
        commands = []

        def output(_, command):
            commands.append(command)
            if reject and not command.left_down:
                raise RuntimeError("rejected")

        original = StreamPlayer.execute, MousePolicy.decide, GesturePointer.apply
        try:
            with patch.object(GesturePointer, "apply", output):
                with drag.observe_releases(row) if record else nullcontext():
                    player.tick(3)
                self.assertIs(GesturePointer.apply, output)
        finally:
            self.assertEqual((StreamPlayer.execute, MousePolicy.decide, GesturePointer.apply), original)
        return commands

    def test_release_records_sdk_shift_without_changing_commands(self):
        row = sample()
        actual = self.play(row)
        self.assertEqual(self.play(sample(), record=False), actual)
        self.assertEqual([cmd.left_down for cmd in actual], [True, True, False])
        release, = row["releases"]
        self.assertEqual((release["frame_id"], release["read_frame_id"], release["row_index"]), (3, 0, 2))
        self.assertEqual(release["model_row"], [.8, .5, 0, 0, 0])
        self.assertEqual(release["policy"]["xy"], [800, 300])
        self.assertEqual(release["sdk"]["xy"], [210, 300])
        self.assertEqual(release["sdk"], drag.command_data(actual[-1]))
        self.assertTrue(release["acknowledged"])
        self.assertEqual(release["shift_px"], 590)
        stats = drag.group([row])
        self.assertEqual(stats["sdk_reused_previous"], 1)
        self.assertEqual(stats["acknowledged_ups"], 1)

    def test_hold_at_target_and_deadzone(self):
        row = sample()
        self.play(row, held=.8)
        self.assertEqual(drag.group([row])["sdk_changed_xy"], 0)
        row = sample()
        self.play(row, held=.79, deadzone=.02)
        release, = row["releases"]
        self.assertEqual(release["model_xy"], [800, 300])
        self.assertEqual(release["intent_xy_norm"], [.79, .5])
        self.assertEqual(release["policy"]["xy"], [790, 300])
        self.assertEqual(release["shift_px"], 0)

    def test_sdk_error_propagates_and_probe_error_does_not(self):
        row = sample()
        with self.assertRaisesRegex(RuntimeError, "rejected"):
            self.play(row, reject=True)
        self.assertFalse(row["releases"][0]["acknowledged"])
        row = sample()
        with patch.object(drag, "command_data", side_effect=ValueError):
            self.assertEqual(self.play(row), self.play(sample(), record=False))
        self.assertEqual(row["probe_error"], "ValueError")


class DragSeriesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = Path(__file__).resolve().parents[1] / ".tmp" / "skydrive-coordination" / "vision-drag"
        scratch.mkdir(parents=True, exist_ok=True)
        self.folder = Path(self.enterContext(TemporaryDirectory(dir=scratch)))
        self.enterContext(redirect_stdout(io.StringIO()))

    def summary(self):
        return json.loads((self.folder / "summary.json").read_text(encoding="utf-8"))

    def rows(self):
        return [json.loads(line) for line in (self.folder / "rows.jsonl").read_text(encoding="utf-8").splitlines()]

    async def test_disabled_dexter_fails_before_loading_runtime(self):
        with patch.dict(drag.os.environ, TABRIN_DEXTER="0"), self.assertRaisesRegex(RuntimeError, "TABRIN_DEXTER"):
            await drag.run(drag.parse_args([]))

    async def test_complete_run_including_failed_effect(self):
        async def attempt(row):
            pending = self.summary()["current"]
            self.assertEqual(row, pending)
            result = sample(row["scene"], row["requested_seed"], row["variant"])
            result["screenshot"] = b"omitted"
            if row["variant"] == "A":
                result["field"]["ok"] = False
            return result

        status = await drag.series(self.folder, [701, 702], drag.SCENES, attempt, lambda: False)
        self.assertEqual(status, 0)
        rows = self.rows()
        self.assertEqual(len(rows), 8)
        self.assertEqual([row["variant"] for row in rows], list("ABABBABA"))
        self.assertFalse(any("screenshot" in row for row in rows))
        summary = self.summary()
        self.assertEqual(summary["status"], "finished")
        self.assertIsNone(summary["current"])
        for scene in drag.SCENES:
            self.assertEqual(summary["scenes"][scene]["outcomes"], {"B_only": 2})

    async def test_takeover_stops_both_scenes_and_retains_effect(self):
        async def attempt(row):
            return dict(sample(), error="Пользователь перехватил управление", ok=False)

        status = await drag.series(self.folder, [701, 702], drag.SCENES, attempt, lambda: False)
        self.assertEqual(status, 130)
        row, = self.rows()
        self.assertTrue(row["effect_ok"])
        self.assertFalse(row["accepted"])
        summary = self.summary()
        self.assertEqual(summary["status"], "interrupted")
        self.assertEqual(summary["scenes"]["slider"]["incomplete_pairs"],
                         [dict(seed=701, missing_or_interrupted=["A", "B"])])
        self.assertEqual(summary["scenes"]["path"]["unstarted_seeds"], [701, 702])

    async def test_loss_of_conditions_stops_before_next_attempt(self):
        for i, failure in enumerate((
            dict(error="Верните выбранное окно на передний план"), dict(error="Изменился масштаб окна"),
            dict(error="Окно перекрыто"), dict(error_code="foreground_changed"), dict(interrupted=True),
        )):
            for position in (1, 2):
                with self.subTest(failure=failure, position=position):
                    folder = self.folder / f"{i}-{position}"
                    folder.mkdir()
                    attempted = []

                    async def attempt(row):
                        attempted.append(row["variant"])
                        result = sample(row["scene"], row["requested_seed"], row["variant"])
                        if len(attempted) == position:
                            result.update(ok=False, **failure)
                        return result

                    status = await drag.series(folder, [701, 702], drag.SCENES, attempt, lambda: False)
                    self.assertEqual(status, 130)
                    self.assertEqual(attempted, list("AB"[:position]))
                    journal = (folder / "rows.jsonl").read_text(encoding="utf-8").splitlines()
                    self.assertEqual(len(journal), position)
                    last = json.loads(journal[-1])
                    self.assertTrue(last["interrupted"])
                    self.assertTrue(last["effect_ok"])
                    self.assertFalse(last["accepted"])
                    summary = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
                    self.assertEqual(summary["status"], "interrupted")
                    self.assertEqual(summary["scenes"]["slider"]["outcomes"], {})
                    self.assertEqual(summary["scenes"]["slider"]["incomplete_count"], 1)
                    self.assertEqual(summary["scenes"]["path"]["unstarted_seeds"], [701, 702])

    async def test_stop_before_attempt(self):
        async def attempt(row):
            self.fail("unexpected attempt")

        self.assertEqual(await drag.series(self.folder, [701], drag.SCENES, attempt, lambda: True), 130)
        self.assertEqual(self.summary()["attempts"], 0)

    async def test_stop_just_after_attempt(self):
        flags = iter([False, True])

        async def attempt(row):
            return sample()

        self.assertEqual(await drag.series(self.folder, [701], drag.SCENES, attempt, lambda: next(flags)), 130)
        row, = self.rows()
        self.assertTrue(row["interrupted"])
        self.assertFalse(row["accepted"])

    async def test_cancelled_attempt_recorded(self):
        async def attempt(row):
            if row["variant"] == "B":
                raise asyncio.CancelledError
            return sample()

        with self.assertRaises(asyncio.CancelledError):
            await drag.series(self.folder, [701], drag.SCENES, attempt, lambda: False)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.summary()["scenes"]["slider"]["incomplete_pairs"],
                         [dict(seed=701, missing_or_interrupted=["B"])])
        self.assertEqual(self.summary()["status"], "interrupted")

    async def test_exception_preserves_partial_record(self):
        async def attempt(row):
            raise RuntimeError("offline")

        with self.assertRaisesRegex(RuntimeError, "offline"):
            await drag.series(self.folder, [701], drag.SCENES, attempt, lambda: False)
        row, = self.rows()
        self.assertEqual(row["fatal"], "RuntimeError")
        self.assertIsNone(row["effect_ok"])
        self.assertEqual(self.summary()["status"], "failed")


if __name__ == "__main__":
    unittest.main()
