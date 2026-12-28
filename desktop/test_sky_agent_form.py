import json
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from . import sky_agent as agent, sky_controls as ui


class FormPlanTests(unittest.TestCase):
    def setUp(self):
        self.click = json.dumps({"steps": [{"action": "click", "id": 1}]})
        self.wait = json.dumps({"steps": [{"action": "wait"}]})
        self.fields = [ui.Item("radio", "Первая область", (1,), (1, 2, 3, 4), "Первая область", "", False)]

    def test_exact_duplicate_or_wait_suffix_means_one_plan(self):
        expected = agent.parse(self.click, self.fields, 8)
        for suffix in (self.click, self.wait):
            result = agent.parse("  " + self.click + "  " + suffix, self.fields, 8)
            self.assertEqual(expected, result)
            self.assertEqual(len(result), 1)

    def test_conflicting_invalid_or_third_document_rejected(self):
        for suffix in ("{", self.wait + self.wait, "junk", '{"steps":[{"action":"done"}]}',
                       '{"steps":[{"action":"click","id":2}]}', '{"steps":[{"action":"wait","id":1}]}'):
            with self.subTest(suffix=suffix), self.assertRaises(RuntimeError):
                agent.parse(self.click + suffix, self.fields, 8)

    def test_missing_field_still_rejected(self):
        with self.assertRaises(RuntimeError):
            agent.parse(self.click + self.wait, [], 8)

    def test_wait_only_suffix_requires_one_public_form_action(self):
        expected = agent.parse(self.click, self.fields, 8)
        for n in (2, 3, 8):
            self.assertEqual(agent.parse(self.click + (" " + self.wait) * n, self.fields, 8, form=True), expected)
        for suffix in (self.wait * 9, self.wait + self.click, self.wait * 2 + self.click,
                       self.wait + '{"steps":[{"action":"wait","action":"wait"}]}', self.wait + "{"):
            with self.assertRaises(RuntimeError):
                agent.parse(self.click + suffix, self.fields, 8, form=True)
        for entry in (replace(self.fields[0], role="button"), replace(self.fields[0], review=True),
                      replace(self.fields[0], public="Скрыто")):
            with self.assertRaises(RuntimeError):
                agent.parse(self.click + self.wait * 2, [entry], 8, form=True)

    def test_only_json_whitespace_separates_documents(self):
        for separator in ("\x1e", "\xa0", "\v", "\f"):
            for form in (False, True):
                for content in (self.click + separator + self.wait,
                                self.click + self.wait + separator + self.wait):
                    with self.assertRaises(RuntimeError):
                        agent.parse(content, self.fields, 8, form=form)
        expected = agent.parse(self.click, self.fields, 8)
        self.assertEqual(agent.parse(self.click + " \t\r\n" + self.wait, self.fields, 8), expected)

    def test_conflicting_keys_cannot_hide_a_second_command(self):
        for content in ('{"steps":[{"action":"click","id":2,"id":1}]}',
                        '{"steps":[{"action":"click","id":1}],"steps":[{"action":"wait"}]}',
                        '{"steps":[{"action":"done","action":"wait"}]}'):
            for prefix in ("", self.click):
                with self.assertRaises(RuntimeError):
                    agent.parse(prefix + content, self.fields, 8)

    def test_neighboring_unnamed_control_does_not_inherit_caption(self):
        self.enterContext(patch.object(ui, "bounds", side_effect=lambda e: e.box))
        def part(role, left, right, name=""):
            return (SimpleNamespace(box=(left,20,right,40), CurrentIsPassword=False, CurrentIsOffscreen=False),
                    dict(name=name, role=role))
        for role in ("radio", "checkbox"):
            items = [part(role, 5, 23), part(role, 24, 36), part("text", 37, 92, "Текст")]
            self.assertEqual(ui.adjacent_label(items, 0, [(0,0,200,200)]), "")
            self.assertEqual(ui.adjacent_label(items, 1, [(0,0,200,200)]), "Текст")

    def test_adjacent_label_requires_same_line_document_and_proximity(self):
        def element(box, role, name="", private=False):
            return SimpleNamespace(box=box, CurrentIsPassword=private, CurrentIsOffscreen=False), dict(name=name, role=role)
        self.enterContext(patch.object(ui, "bounds", side_effect=lambda e: e.box))
        radio = element((10,20,24,34), "radio")
        doc = [(0,0,200,200)]
        label = element((30,18,80,40), "text", "Название")
        self.assertEqual(ui.adjacent_label([radio,label],0,doc), "Название")
        self.assertEqual(ui.adjacent_label([radio,label],0,[]), "")
        for bad in (element((30,18,80,40), "text", "Название", True), element((30,18,80,40), "button", "Иное"),
                    element((26,41,80,62), "text", "Внизу"), element((63,18,80,40), "text", "Далеко"),
                    element((30,18,220,40), "text", "За рамкой")):
            self.assertEqual(ui.adjacent_label([radio,bad],0,doc), "")


class FormExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.document = Mock()
        self.document.GetRuntimeId.return_value = (1, 5)
        self.window = SimpleNamespace(hwnd=55, info={"app": "sample.exe"},
                                      elements=Mock(return_value=[(self.document, {})]))
        self.task = SimpleNamespace(goal="Выбери доставку", provider="dream", mode="batch")
        self.report = dict(calls=[], steps=[])
        self.combo = ui.Item("combobox", "Способ", (3,), (10, 10, 20, 20), "Способ",
                             "collapsed", False, ui.fingerprint("Исходный вариант"))
        self.radio = ui.Item("radio", "Курьер", (4,), (40, 20, 50, 30), "Курьер", "unchecked", False)
        self.select = dict(action="select", id=1, text="Пешком", finish_if="selected")
        self.enterContext(patch.object(agent, "title", return_value="Доставка"))
        self.observe = self.enterContext(patch.object(ui, "observe", return_value=[self.combo]))
        self.executor = self.enterContext(patch("desktop.sky_select.select_option",
                                               return_value=dict(source="uia_select", changed=True)))

    async def work(self, plan):
        async def worker(func, *args):
            return func(*args)
        await agent.work(self.task, self.window, self.report, worker, lambda: True, plan)

    def plan(self, *steps):
        return json.dumps(dict(steps=list(steps)))

    def date_field(self):
        return ui.Item("textbox", "Срок", (7,), (50, 20, 130, 45), "Срок", "empty", False, date=True)

    async def test_invalid_initial_schema_can_be_replanned_once_before_input(self):
        chosen = replace(self.combo, fingerprint=ui.fingerprint("Пешком"))
        self.observe.side_effect = [[self.combo], [self.combo], [chosen]]
        plan = AsyncMock(side_effect=["{", self.plan(self.select)])
        await self.work(plan)
        self.executor.assert_called_once()
        self.assertTrue(self.report["verified"])
        self.assertEqual(plan.await_args.args[3]["limit"], 1)

    async def test_repair_does_not_repeat_untracked_text_after_checkbox(self):
        text = ui.Item("textbox", "Описание", (5,), (10, 10, 20, 20), "Описание", "empty", False)
        box = replace(self.radio, role="checkbox")
        active = replace(box, state="checked")
        filled = text.filled("Заявка")
        self.observe.side_effect = [[text, box], [filled, box], [filled, active], [filled, active],
                                    [text, active], [text, active]]
        first = self.plan(dict(action="fill", id=1, text="Заявка"), dict(action="click", id=2))
        plan = AsyncMock(side_effect=[first, "{", self.plan(dict(action="done"))])
        with patch.object(ui, "execute", return_value={}) as execute, self.assertRaisesRegex(RuntimeError, "некорректный набор"):
            await self.work(plan)
        self.assertEqual(plan.await_count, 2)
        self.assertEqual(execute.call_count, 2)
        self.assertFalse(self.report.get("verified"))

    async def test_date_pins_document_and_preserves_plan_for_another_field(self):
        field = self.date_field()
        other = replace(field, date=False, label="Описание", public="Описание", runtime=(8,))
        self.task.goal = "Укажи срок 29 февраля 2028 и описание «Отчёт»"
        filled = replace(field, state="occupied", fingerprint=ui.fingerprint("2028-02-29"))
        self.observe.side_effect = [[field, other], [filled, other], [filled, other], [filled, other.filled("Отчёт")]]
        plan = AsyncMock(return_value=self.plan(dict(action="fill", id=1, text="29.02.2028"),
                                               dict(action="fill", id=2, text="Отчёт", finish_if="filled")))
        original = ui.execute
        def execute(w, valid, source, action, selected, *args):
            if selected.date:
                return original(w, valid, source, action, selected, *args)
            return dict(source="uia")
        with patch.object(ui, "execute", side_effect=execute), patch.object(ui, "set_date", return_value=dict(source="uia_date")) as setter:
            await self.work(plan)
        plan.assert_awaited_once()
        self.assertIn("ГГГГ-ММ-ДД", plan.await_args.args[2])
        self.assertNotIn(agent.FIELD_CHOICE, plan.await_args.args[2])
        self.assertEqual(plan.await_args.args[3]["controls"][0], [1, "date", "Срок", "empty"])
        setter.assert_called_once()
        self.assertEqual(setter.call_args.args[2].field_documents, ((1, 5),))
        self.assertEqual(self.report["effect"], "filled")
        self.assertNotIn("2028", str(self.report))

    async def test_final_date_reset_never_reports_success_or_retries(self):
        field = self.date_field()
        self.observe.return_value = [field]
        plan = AsyncMock(return_value=self.plan(dict(action="fill", id=1, text="2028-02-29", finish_if="filled")))
        with patch.object(ui, "set_date", return_value=dict(source="uia_date")) as setter:
            with self.assertRaises(agent.InputSent):
                await self.work(plan)
        plan.assert_awaited_once()
        setter.assert_called_once()
        self.assertFalse(self.report.get("verified"))

    def test_date_excluded_from_free_text_choices_and_changes_detected(self):
        field = self.date_field()
        with self.assertRaises(RuntimeError):
            agent.FieldChoice.from_ids([field, replace(field, date=False, runtime=(8,))], [1, 2])
        source = ui.Accessible()
        source.remember_field(agent.Action(action="fill", id=1, text="2028-02-29"), field)
        source.verify_fields([field.filled("29.02.2028")])
        for value in (field, field.filled("28.02.2028"), replace(field, state="occupied")):
            with self.assertRaises(RuntimeError):
                source.verify_fields([value])

    def test_select_cannot_target_another_role_or_precede_a_step_with_finish(self):
        for item in (self.radio, replace(self.combo, state=""), replace(self.combo, review=True)):
            with self.assertRaises(RuntimeError):
                agent.parse(self.plan(self.select), [item], 8)
        with self.assertRaises(RuntimeError):
            agent.parse(self.plan(self.select, dict(action="click", id=2)), [self.combo, self.radio], 8)

    async def test_noop_reports_verified_selection_without_value_or_replan(self):
        self.executor.return_value["changed"] = False
        plan = AsyncMock(return_value=self.plan(self.select))
        await self.work(plan)
        plan.assert_awaited_once()
        self.executor.assert_called_once()
        self.assertIn(agent.FORM_ACTIONS, plan.await_args.args[2])
        self.assertEqual(plan.await_args.args[3]["controls"], [[1, "combobox", "Способ", "collapsed"]])
        self.assertEqual(self.report["effect"], "selected")
        self.assertTrue(self.report["verified"])
        self.assertIs(self.report["steps"][0]["changed"], False)
        self.assertNotIn("Пешком", str(self.report))

    async def test_document_replaced_during_planning(self):
        async def changed(*args):
            self.document.GetRuntimeId.return_value = (1, 7)
            return self.plan(self.select)
        with self.assertRaisesRegex(RuntimeError, "Документ изменился"):
            await self.work(changed)
        self.executor.assert_not_called()

    async def test_radio_changes_fields_before_second_action(self):
        active = replace(self.radio, state="checked")
        new_combo = replace(self.combo, runtime=(29,))
        chosen = replace(new_combo, fingerprint=ui.fingerprint("Пешком"))
        self.observe.side_effect = [[self.radio, self.combo], [active, new_combo], [new_combo, active], [chosen, active]]
        first = self.plan(dict(action="click", id=1), dict(action="select", id=2, text="Лишнее"))
        plans = AsyncMock(side_effect=[first, self.plan(self.select)])
        original = ui.execute
        def execute(w, valid, source, action, selected, *args):
            if action.action == "click":
                return dict(source="dexter")
            return original(w, valid, source, action, selected, *args)
        with patch.object(ui, "execute", side_effect=execute):
            await self.work(plans)
        self.assertEqual(plans.await_count, 2)
        self.assertEqual(self.executor.call_args.args[3:5], (new_combo, "Пешком"))
        self.assertEqual([s["source"] for s in self.report["steps"]], ["dexter", "uia_select"])

    async def test_wait_suffix_does_not_repeat_input_or_skip_observation(self):
        first = self.plan(dict(action="click", id=1)) + self.plan(dict(action="wait")) * 3
        active = replace(self.radio, state="checked")
        self.observe.side_effect = [[self.radio], [active], [active], [active]]
        plans = AsyncMock(side_effect=[first, self.plan(dict(action="done"))])
        with patch.object(ui, "execute", return_value={}) as execute:
            await self.work(plans)
        execute.assert_called_once()
        self.assertEqual(plans.await_args.args[3]["controls"], [active.summary(1)])
        self.assertEqual(len(self.report["steps"]), 1)

    async def test_ambiguous_effect_does_not_repeat_or_claim_completion(self):
        self.executor.side_effect = ui.InputSent("Нет подтверждения")
        plans = AsyncMock(return_value=self.plan(self.select))
        with self.assertRaises(ui.InputSent):
            await self.work(plans)
        self.executor.assert_called_once()
        plans.assert_awaited_once()
        self.assertFalse(self.report.get("verified"))

    async def test_intermediate_selection_requires_new_observation(self):
        intermediate = self.plan(dict(action="select", id=1, text="Пешком"), dict(action="click", id=2))
        chosen = replace(self.combo, fingerprint=ui.fingerprint("Пешком"))
        self.observe.side_effect = [[self.combo, self.radio], [chosen]]
        plans = AsyncMock(side_effect=[intermediate, RuntimeError("Остановлено")])
        with self.assertRaisesRegex(RuntimeError, "Остановлено"):
            await self.work(plans)
        self.assertFalse(self.report.get("verified"))
        self.assertEqual(len(self.report["steps"]), 1)
        self.assertEqual(plans.await_args.args[3]["controls"], [chosen.summary(1)])

    async def test_no_second_toggle_after_state_change(self):
        box = replace(self.radio, role="checkbox")
        active = replace(box, state="checked")
        self.observe.side_effect = [[box], [active], [active]]
        plan = AsyncMock(return_value=self.plan(dict(action="click", id=1)))
        with patch.object(ui, "execute", return_value={}) as execute, self.assertRaisesRegex(RuntimeError, "Повтор"):
            await self.work(plan)
        execute.assert_called_once()
        self.assertFalse(self.report.get("verified"))

    async def test_reset_checkbox_cannot_be_confirmed_by_done(self):
        box = replace(self.radio, role="checkbox")
        self.observe.side_effect = [[box], [replace(box, state="checked")], [box]]
        plan = AsyncMock(side_effect=[self.plan(dict(action="click", id=1)), self.plan(dict(action="done"))])
        with patch.object(ui, "execute", return_value={}) as execute, self.assertRaisesRegex(RuntimeError, "Значение поля"):
            await self.work(plan)
        execute.assert_called_once()
        plan.assert_awaited_once()
        self.assertFalse(self.report.get("verified"))

    async def test_reset_combo_cannot_be_confirmed_by_done(self):
        first = self.plan(dict(action="select", id=1, text="Пешком"))
        plan = AsyncMock(side_effect=[first, self.plan(dict(action="done"))])
        with self.assertRaisesRegex(RuntimeError, "Значение поля"):
            await self.work(plan)
        plan.assert_awaited_once()
        self.executor.assert_called_once()
        self.assertFalse(self.report.get("verified"))

    async def test_field_choice_cannot_rebind_after_selection(self):
        self.task.goal = "Выбери доставку и впиши «Омск» в поле города"
        def replaced(*args):
            self.document.GetRuntimeId.return_value = (1, 23)
            return dict(source="uia_select", changed=True)
        self.executor.side_effect = replaced
        fields = [ui.Item("textbox", name, (i,), (10, 10, 20, 20), name, "empty", False)
                  for i, name in enumerate(("Город 1", "Город 2"))]
        self.observe.side_effect = [[self.combo], fields]
        plan = AsyncMock(side_effect=[self.plan(dict(action="select", id=1, text="Пешком")),
                                      self.plan(dict(action="choose_fill", ids=[1, 2], text="Омск"))])
        with self.assertRaisesRegex(RuntimeError, "Документ формы изменился"):
            await self.work(plan)
        plan.assert_awaited_once()
        self.assertNotIn("reply_to", self.report)
