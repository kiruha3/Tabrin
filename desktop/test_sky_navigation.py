import unittest
from unittest.mock import AsyncMock, Mock, patch

from . import sky_direct, sky_navigation as nav, skydrive
from .sky_controls import Item
from .sky_navigation import Screen
from .window import COMError, UIA_E_ELEMENTNOTAVAILABLE, Window


class NavigationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.task = skydrive.Task(goal="Найди состав команды", scene="auto")
        self.report = dict(calls=[], steps=[])
        self.valid = True
        self.answer = self.enterContext(patch.object(skydrive, "complete", new_callable=AsyncMock))

    async def simulate(self, screens, answers, limit=13):
        self.answer.side_effect = answers

        async def click(label):
            self.report["steps"].append(dict(source="dexter"))

        async def observe():
            return screens[len(self.report["steps"])]

        await nav.navigate(self.task, self.report, observe, click, lambda: self.valid, limit=limit)

    async def test_unseen_route_with_detour(self):
        first = Screen(("Главная",), ("Профиль", "Проекты"))
        screens = [first, Screen(("Мои данные",), ("Назад",)), first,
                   Screen(("Все проекты",), ("Открыть архив", "Активные")),
                   Screen(("Активные",), ("Группа",)), Screen(("Группа",), ("Участники",)),
                   Screen(("Участники",), ("Состав",)), Screen(("Состав команды",), ())]
        await self.simulate(screens, ['{"id":1}'] * 3 + ['{"id":2}'] + ['{"id":1}'] * 3)
        self.assertEqual([s["choice"] for s in self.report["steps"]],
                         ["Профиль", "Назад", "Проекты", "Активные", "Группа", "Участники", "Состав"])
        self.assertEqual(self.answer.await_count, 7)
        first_request = self.answer.await_args_list[0].args[3]
        self.assertEqual(set(first_request), {"goal", "screen", "history", "controls"})
        self.assertNotIn("Группа", str(first_request))
        self.assertEqual(self.answer.await_args_list[2].args[3]["controls"], [[1,"button","Проекты",""]])
        self.assertNotIn("verified", self.report)

    async def test_only_one_correction_before_input(self):
        screens = [Screen(("Меню",), ("Команда",)), Screen(("Готово",), ())]
        await self.simulate(screens, ['{"id":0}', '{"id":"1"}'])
        self.assertEqual(len(self.report["steps"]), 1)
        self.assertEqual(self.report["navigation_retries"], [dict(step=1, reason="no_choice")])

    async def test_invalid_responses_are_bounded(self):
        with self.assertRaisesRegex(RuntimeError, "дважды"):
            await self.simulate([Screen((), ("Меню",))], ['{"id":true}', '{"id":3}'])
        self.assertFalse(self.report["steps"])
        self.assertEqual(self.answer.await_count, 2)
        for data in ('{"id":false}', '{"id":1.0}', '{"id":-1}', '{"id":1,"click":true}', "[]", "bad"):
            self.assertIsNone(nav.decision(data, 3))

    async def test_changes_during_planning_stop_before_input(self):
        self.answer.return_value = '{"id":1}'
        observe = AsyncMock(side_effect=[Screen((), ("Меню",)), Screen((), ("Другое",))])
        click = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, "изменился"):
            await nav.navigate(self.task, self.report, observe, click, lambda: True)
        click.assert_not_awaited()

    async def test_cancel_before_second_request(self):
        async def cancel(*args):
            self.valid = False
            return '{"id":0}'
        self.answer.side_effect = cancel
        with self.assertRaisesRegex(RuntimeError, "остановлена"):
            await nav.choose(self.task, self.report, "Открыть", [[1, "button", "Меню", ""]], [], lambda: self.valid)
        self.assertEqual(self.answer.await_count, 1)

    async def test_stable_new_menu_discards_old_choice_before_click(self):
        before = Screen(("Раздел",), ("Данные", "Склад"))
        changed = Screen(("Раздел",), ("Заказы", "Остатки"))
        done = Screen(("Готово",), ())
        observe = AsyncMock(side_effect=[before, changed, changed, changed, done, done])
        self.answer.side_effect = ['{"id":1}', '{"id":2}']
        async def click(label):
            self.report["steps"].append(dict(source="dexter"))
        await nav.navigate(self.task, self.report, observe, click, lambda: True)
        self.assertEqual([s["choice"] for s in self.report["steps"]], ["Остатки"])
        self.assertEqual(self.report["navigation_retries"], [dict(step=1, reason="menu_changed")])
        self.assertEqual(self.answer.await_count, 2)

    async def test_unstable_menu_never_clicks_or_replans_in_a_loop(self):
        old = Screen(("Раздел",), ("Склад",))
        new = Screen(("Раздел",), ("Заказы",))
        self.answer.return_value = '{"id":1}'
        click = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, "изменился"):
            await nav.navigate(self.task, self.report, AsyncMock(side_effect=[old, new, new, old]), click, lambda: True)
        click.assert_not_awaited()
        self.assertEqual(self.answer.await_count, 2)

    async def test_reveal_uses_moved_control_and_never_uses_changed_control(self):
        original = Item("button", "Раздел", (1,), (1, 1, 10, 10), "Раздел", "", False)
        moved = Item("button", "Раздел", (1,), (40, 20, 50, 30), "Раздел", "", False)
        ready = Item("textbox", "Поле", (2,), (), "Поле", "", False)
        self.answer.return_value = '{"id":1}'
        async def reveal(fresh, purpose="поиск"):
            return await sky_direct.reveal_control(
                self.task, self.report, AsyncMock(side_effect=[fresh, [ready], [ready], [ready]]),
                click, lambda: "Окно", lambda: True, [original], lambda entries: ready in entries,
                (purpose,), "Окно")
        async def execute(*args):
            self.report["steps"].append(dict(verified=False))
        click = AsyncMock(side_effect=execute)
        self.assertEqual(await reveal([ready]), [ready])
        self.assertEqual(await reveal([moved, ready], "раздел"), [moved, ready])
        for fresh in ([], [moved, moved], [Item("button", "Иное", (1,), moved.rect, "Иное", "", False)]):
            with self.assertRaisesRegex(RuntimeError, "изменился"):
                await reveal(fresh)
        click.assert_not_awaited()
        self.assertEqual(await reveal([moved]), [ready])
        self.assertEqual(click.await_args.args[1], moved)
        self.assertEqual(click.await_count, 1)
        self.assertEqual(await reveal([moved], "раздел"), [ready])
        self.assertEqual(click.await_args.args[1], moved)
        self.assertEqual(click.await_count, 2)

    async def test_empty_menu_while_rendering_is_read_again_without_replanning(self):
        before = Screen(("Раздел",), ("Данные",))
        done = Screen(("Готово",), ())
        observe = AsyncMock(side_effect=[before, Screen(before.text, ()), Screen((), ()), before, done, done])
        self.answer.return_value = '{"id":1}'
        async def click(label):
            self.report["steps"].append(dict(source="dexter"))
        await nav.navigate(self.task, self.report, observe, click, lambda: True)
        self.assertEqual(self.answer.await_count, 1)
        self.assertEqual(len(self.report["steps"]), 1)

    def test_expired_uia_cache_restarts_only_the_read_and_rechecks_focus(self):
        window = Mock()
        expired = COMError(UIA_E_ELEMENTNOTAVAILABLE, "expired", None)
        window._read_elements.side_effect = [expired, ["fresh"]]
        self.assertEqual(Window.elements(window, {}, 10), ["fresh"])
        self.assertEqual(window.verify.call_count, 2)
        window.verify.side_effect = [None, RuntimeError("lost focus")]
        window._read_elements.side_effect = [expired, ["unreachable"]]
        with self.assertRaisesRegex(RuntimeError, "lost focus"):
            Window.elements(window, {}, 10)
        self.assertEqual(window._read_elements.call_count, 3)

    def test_persistent_or_unrelated_uia_error_is_not_swallowed(self):
        window = Mock()
        window._read_elements.side_effect = COMError(UIA_E_ELEMENTNOTAVAILABLE, "expired", None)
        with self.assertRaisesRegex(RuntimeError, "недоступны"):
            Window.elements(window, {}, 10)
        self.assertEqual(window._read_elements.call_count, 3)
        window._read_elements.side_effect = COMError(-1, "other", None)
        with self.assertRaises(COMError):
            Window.elements(window, {}, 10)
        self.assertEqual(window._read_elements.call_count, 4)

    def test_window_menu_is_read_from_one_cache_without_footer(self):
        window = Mock()
        def control(role, name, top, bottom):
            rect = Mock(left=5, top=top, right=80, bottom=bottom)
            return Mock(CachedBoundingRectangle=rect), dict(role=role, name=name, enabled=True)
        window.elements.return_value = [control("group", "Поле задания", 0, 100),
                                        control("text", "Покупки", 10, 30),
                                        control("button", "Заказы", 40, 70),
                                        control("text", "Подвал", 120, 130)]
        self.assertEqual(nav.window_screen(window), Screen(("Покупки",), ("Заказы",)))
        window.elements.assert_called_once_with({}, 600)

    async def test_budget_and_missing_progress(self):
        screen = Screen((), ("Меню",))
        with self.assertRaisesRegex(RuntimeError, "бюджет"):
            await self.simulate([screen, Screen((), ("Ещё",))], ['{"id":1}'], limit=1)
        self.assertEqual(len(self.report["steps"]), 1)

    async def test_real_control_selector_can_reach_a_field_through_five_views(self):
        names = ["Работа", "Команда", "Сотрудники", "Список", "Фильтры", "Поиск"]
        views = [[Item("textbox" if i == 5 else "button", name, (i,), (), name, "", False)]
                 for i, name in enumerate(names)]
        self.answer.return_value = '{"id":1}'
        clicks = []

        async def execute(action, item, caption):
            clicks.append(item.public)
            self.report["steps"].append(dict(verified=False))

        async def observe():
            return views[len(clicks)]

        found = await sky_direct.reveal_control(
            self.task, self.report, observe, execute, lambda: "Окно", lambda: True, views[0],
            lambda entries: any(e.role == "textbox" for e in entries), ("поиск",), "Окно")
        self.assertEqual(found, views[5])
        self.assertEqual(clicks, names[:5])
        self.assertTrue(all(step["verified"] for step in self.report["steps"]))

    async def test_navigation_excludes_submit_and_existing_draft(self):
        entries = [Item("button", "Отправить", (1,), (), "Отправить", "", False),
                   Item("textbox", "Поле", (2,), (), "Поле", "draft", True)]
        execute = AsyncMock()
        await sky_direct.reveal_control(self.task, self.report, AsyncMock(), execute, lambda: "Окно",
                                        lambda: True, entries, lambda items: False, ("поиск",), "Окно")
        self.answer.assert_not_awaited()
        execute.assert_not_awaited()

    async def test_real_choice_after_wrong_button_was_hit_remains_available(self):
        first = Screen(("Главная",), ("Профиль", "Проекты"))
        screens = [first, Screen(("Мои данные",), ("Назад",), "Профиль"),
                   Screen(first.text, first.buttons, "Назад"), Screen(("Команда",), (), "Проекты")]
        await self.simulate(screens, ['{"id":2}', '{"id":1}', '{"id":1}'])
        self.assertEqual(self.answer.await_args_list[2].args[3]["controls"], [[1,"button","Проекты",""]])
        self.assertEqual(self.report["steps"][0]["choice"], "Проекты")

    def test_lucky_click_is_not_clean(self):
        field = dict(run_id="r", required=5, progress=5, ok=True, attempts=[
            dict(kind="advance", label="C", progress=i+1) for i in range(5)])
        steps = [dict(source="dexter", choice="A" if not i else "C", verified=True) for i in range(5)]
        nav.verify_journey(dict(steps=steps), field, "r")
        self.assertEqual(field["off_target"], 1)
        self.assertFalse(field["first_pass"])
        self.assertTrue(field["recovered"])

    def test_noun_does_not_trigger_submit(self):
        self.assertFalse(sky_direct.is_submit("B Мои отправления"))
        self.assertTrue(sky_direct.is_submit("Отправить сообщение"))

    def test_judge_requires_input_and_real_transitions(self):
        kinds = ["detour", "back", "miss"] + ["advance"] * 5
        field = dict(run_id="r", required=5, progress=5, ok=True, attempts=[
            dict(kind=k, label="" if k == "miss" else "A", progress=max(i-2, 0)) for i, k in enumerate(kinds)])
        steps = [dict(source="dexter", choice="A", verified=k != "miss") for k in kinds]
        report = dict(steps=steps)
        nav.verify_journey(report, field, "r")
        self.assertTrue(report["verified"])
        for bad in (dict(field, run_id="new"), dict(field, attempts=field["attempts"][1:]),
                    dict(field, attempts=list(reversed(field["attempts"]))), dict(field, ok=False)):
            with self.assertRaises(RuntimeError):
                nav.verify_journey(dict(steps=steps), bad, "r")
        steps[-1]["source"] = "uia"
        with self.assertRaises(RuntimeError):
            nav.verify_journey(dict(steps=steps), field, "r")
