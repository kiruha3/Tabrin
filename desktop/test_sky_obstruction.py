from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from . import sky_controls as ui, sky_direct
from .sky_agent import Action


FIELD = ui.Item("textbox", "Поиск", (7,), (300, 240, 450, 270), "Поиск", "search", False)
CLOSE = ui.Item("button", "Закрыть панель", (8,), (280, 100, 326, 132), "Закрыть панель",
                "dismiss_layer", False, b"layer")


class AimTests(unittest.TestCase):
    def setUp(self):
        self.window = Mock()
        self.box = (100, 90, 800, 590)
        self.window.capture.return_value = (self.box, Image.new("RGB", (700, 500)))
        self.predict = Mock(side_effect=[(1, 1), (48, 36)])
        self.vision = SimpleNamespace(predict=self.predict, dexter=SimpleNamespace(timing={"prediction_ms": 71}))
        self.verify = self.enterContext(patch("desktop.vision.verify_scene"))
        self.cursor = self.enterContext(patch.object(ui, "cursor", return_value=(2, 5)))
        self.action = Action(action="fill", id=1, text="Поля")

    def aim(self, field=FIELD, valid=lambda: True, direct=True):
        return ui.aim(self.window, valid, self.vision, self.action, field, direct)

    def test_second_prediction_uses_new_smaller_frame_and_real_offset(self):
        point, metrics = self.aim()
        self.assertEqual(point, (324, 250))
        self.assertEqual(self.window.capture.call_count, 2)
        self.assertEqual([call.args[0].size for call in self.predict.call_args_list], [(330, 300), (198, 82)])
        self.assertEqual(metrics, dict(source="dexter", prediction_ms=142, reaimed=True))
        self.verify.assert_called_once()
        self.assertEqual(self.verify.call_args.args[3], (224, 160))

    def test_two_misses_never_substitute_an_unverified_click(self):
        self.predict.side_effect = [(2, 3), (3, 5)]
        with self.assertRaisesRegex(RuntimeError, "не попал.*две попытки"):
            self.aim()
        self.assertEqual(self.predict.call_count, 2)
        self.verify.assert_not_called()

    def test_cancel_or_cursor_movement_stops_second_prediction(self):
        with self.assertRaisesRegex(RuntimeError, "остановлено"):
            self.aim(valid=lambda: not self.predict.called)
        self.assertEqual(self.predict.call_count, 1)
        self.predict.side_effect = [(1, 1)]
        self.cursor.side_effect = [(2, 5), (3, 5)]
        with self.assertRaisesRegex(RuntimeError, "Курсор"):
            self.aim()
        self.assertEqual(self.predict.call_count, 2)

    def test_changed_window_blocks_reaim(self):
        image = self.window.capture.return_value[1]
        self.window.capture.side_effect = [(self.box, image), ((2, 4, 702, 504), image)]
        with self.assertRaisesRegex(RuntimeError, "переместилось"):
            self.aim()
        self.assertEqual(self.predict.call_count, 1)

    def test_private_review_and_hybrid_behavior_unchanged(self):
        with self.assertRaisesRegex(RuntimeError, "не попал"):
            self.aim(replace(FIELD, review=True))
        self.assertEqual(self.predict.call_count, 1)
        point, metrics = self.aim(direct=False)
        self.assertEqual(point, ui.middle(FIELD.rect))
        self.assertEqual(metrics["source"], "uia_fallback")

    def test_layer_replacement_before_click_aborts_input(self):
        source = ui.Accessible()
        control = SimpleNamespace(runtime=CLOSE.runtime, rect=CLOSE.rect)
        with patch.object(ui, "NativeInput") as native, patch.object(ui, "Control") as controls, patch.object(
                ui, "controls", side_effect=[[(Mock(), CLOSE)], [(Mock(), replace(CLOSE, fingerprint=b"other"))]]):
            controls.from_element.return_value = control
            with self.assertRaisesRegex(RuntimeError, "Панель изменилась"):
                ui.execute(self.window, lambda: True, source, Action(action="click", id=1), CLOSE, direct=True)
            native.return_value.__enter__.return_value.click.assert_not_called()

    def test_search_replacement_or_text_change_during_aim_blocks_click(self):
        source = ui.PrivateWebView()
        source.search_identity = (FIELD.runtime, FIELD.fingerprint)
        result = replace(FIELD, role="option", runtime=(9,), label="Тест", state="")
        control = SimpleNamespace(runtime=result.runtime, rect=result.rect)
        for field in (replace(FIELD, runtime=(15,)), replace(FIELD, fingerprint=b"other"), None):
            entries = [(Mock(), result)] + ([(Mock(), field)] if field else [])
            with self.subTest(field=field), patch.object(ui, "NativeInput") as native, patch.object(
                    ui, "Control") as controls, patch.object(ui, "controls", return_value=entries):
                controls.from_element.return_value = control
                with self.assertRaisesRegex(RuntimeError, "Поиск изменился"):
                    ui.execute(self.window, lambda: True, source, Action(action="click", id=1), result, direct=True)
                native.return_value.__enter__.return_value.click.assert_not_called()

    def test_change_during_input_acquisition_blocks_selection(self):
        source = ui.PrivateWebView()
        source.search_identity = FIELD.runtime, FIELD.fingerprint
        result = replace(FIELD, role="option", runtime=(9,), label="Тест", state="")
        control = SimpleNamespace(runtime=result.runtime, rect=result.rect)
        for changed in ([FIELD, replace(result, runtime=(10,))], [replace(FIELD, fingerprint=b"other"), result]):
            entries = [FIELD, result]
            with self.subTest(changed=changed), patch.object(ui, "NativeInput") as native, patch.object(
                    ui, "Control") as controls, patch.object(ui, "controls", side_effect=lambda *args: [
                        (Mock(), entry) for entry in entries]):
                controls.from_element.return_value = control
                context = native.return_value.__enter__
                def acquire():
                    entries[:] = changed
                    return context.return_value
                context.side_effect = acquire
                with self.assertRaisesRegex(RuntimeError, "изменился"):
                    ui.execute(self.window, lambda: True, source, Action(action="click", id=1), result, direct=True)
                context.return_value.click.assert_not_called()

    def test_second_same_named_result_during_aiming_blocks_click(self):
        from . import sky_telegram

        source = sky_telegram.Telegram()
        result = replace(FIELD, role="option", label="Тест", state="")
        other = replace(result, runtime=(2,))
        control = SimpleNamespace(runtime=result.runtime, rect=result.rect)
        with patch.object(ui, "NativeInput") as native, patch.object(ui, "Control") as controls, patch.object(
                sky_telegram, "chat_title", return_value="Другой"), patch.object(
                ui, "controls", return_value=[(Mock(), result), (Mock(), other)]):
            controls.from_element.return_value = control
            with self.assertRaisesRegex(RuntimeError, "одноимённые"):
                ui.execute(self.window, lambda: True, source, Action(action="click", id=1), result, self.vision, direct=True)
            native.return_value.__enter__.return_value.click.assert_not_called()


class LayerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report = dict(calls=[], steps=[])
        self.plan = self.enterContext(patch("desktop.sky_navigation.choose", new_callable=AsyncMock))
        self.press = AsyncMock(side_effect=lambda *args: self.report["steps"].append({}))

    async def reveal(self, screens):
        async def observe():
            return screens.pop(0) if len(screens) > 1 else screens[0]
        return await sky_direct.reveal_control(None, self.report, observe, self.press, lambda: "chat", lambda: True,
                                               [CLOSE], lambda items: FIELD in items, ("поиск",), "chat")

    async def test_close_then_wait_for_actual_search_without_new_plan(self):
        self.assertEqual(await self.reveal([[CLOSE], [CLOSE], [FIELD]]), [FIELD])
        self.plan.assert_not_awaited()
        self.press.assert_awaited_once()
        self.assertEqual(self.press.await_args.args[1], CLOSE)
        self.assertEqual(self.report["steps"], [dict(verified=True, effect="appeared")])

    async def test_layer_changed_before_input(self):
        with self.assertRaisesRegex(RuntimeError, "изменил"):
            await self.reveal([[replace(CLOSE, fingerprint=b"other")]])
        self.press.assert_not_awaited()

    async def test_empty_animation_frames_are_not_a_success(self):
        self.assertEqual(await self.reveal([[CLOSE], [], [], [], [FIELD]]), [FIELD])
        self.press.assert_awaited_once()
        self.assertEqual(self.report["steps"][0]["effect"], "appeared")

    async def test_second_panel_is_not_closed(self):
        with self.assertRaisesRegex(RuntimeError, "Панель изменилась"):
            await self.reveal([[CLOSE], [replace(CLOSE, runtime=(9,))]])
        self.press.assert_awaited_once()

    async def test_free_text_cannot_replace_search_changed_while_waiting(self):
        source = ui.PrivateWebView()
        source.search_identity = FIELD.runtime, ui.fingerprint("Тест")
        step = sky_direct.sky_pointer.InputStep(action="select", target="search", text="Тест")
        previous = SimpleNamespace(answers=[{"answer": "Другой запрос"}], source=source,
                                   action=Action(action="ask", text="Уточните"), caption="Окно",
                                   continuation=sky_direct.Remaining([step], []))

        async def worker(fn, *args):
            return fn(*args)

        with patch.object(sky_direct, "title", return_value="Окно"), patch.object(
                ui, "observe", return_value=[replace(FIELD, fingerprint=b"changed")]), patch.object(
                ui, "execute", side_effect=AssertionError("Ввод в изменённое поле")) as execute:
            with self.assertRaisesRegex(RuntimeError, "Поиск изменился"):
                await sky_direct.run(None, Mock(), self.report, worker, None, lambda: True, [], previous)
            execute.assert_not_called()
