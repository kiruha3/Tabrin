from collections import deque
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from . import server, sky_agent, sky_controls, sky_direct, sky_windows, skydrive, vision
from .sky_pointer import CheckedClick, InputStep, PointerPlan
from .win_ui import InputSent


DISPLAY_NAME = "Макет Альфа"
NEW_DRAFT = "Синтетическая заметка"
FIRST = 41
SECOND = 42
OTHER = 43


def item(role, name, runtime, *, state="", review=False, value=""):
    return sky_controls.Item(
        role, name, runtime, (0, 0, 40, 20), name, state, review,
        sky_controls.fingerprint(value) if value else b"",
    )


class DraftAdapter(sky_controls.Accessible):
    private = True

    def __init__(self):
        self.selected = OTHER
        self.query = ""
        self.drafts = {FIRST: "Черновик A", SECOND: "Черновик B", OTHER: "Черновик C"}
        self.draft = ""
        self.rows = [self.option(FIRST), self.option(SECOND)]
        self.incoming = deque([[self.rows[0]], []])
        self.samples = []
        self.inputs = []
        self.sent = []
        self.selection_takes_effect = True

    @staticmethod
    def option(identity):
        return item("option", DISPLAY_NAME, (identity,))

    def current_name(self, window):
        return "Макет Гамма" if self.selected == OTHER else DISPLAY_NAME

    def context_key(self, caption):
        return caption, self.selected

    def review_target(self, window, caption):
        return f"Макет {caption[1]}"

    def observe(self, window, valid, source):
        if not valid() or source is not self:
            raise RuntimeError("Наблюдение недоступно")
        entries = [item("textbox", "Поиск", (1,), state="search" if self.query else "empty", value=self.query)]
        if self.query:
            rows = self.incoming.popleft() if self.incoming else self.rows
            self.samples.append(tuple(row.runtime for row in rows))
            entries.extend(rows)
        draft = self.drafts[self.selected]
        entries.append(item("textbox", "Заметка", (self.selected, 1),
                            state="draft" if draft else "empty", review=True, value=draft))
        if self.draft and draft == self.draft:
            entries.append(item("button", "Отправить", (self.selected, 2), review=True))
        return entries

    def execute(self, window, valid, source, action, selected, vision, caption, direct):
        if caption != self.context_key("Стенд макетов") or selected not in self.observe(window, valid, source):
            raise RuntimeError("Цель синтетического ввода изменилась")
        kind = (action.action, selected.runtime, action.text)
        self.inputs.append(kind)
        if selected.runtime == (1,):
            self.query = action.text
        elif selected.role == "option" and self.selection_takes_effect:
            self.selected = selected.runtime[0]
            self.draft = ""
        elif selected.role == "textbox":
            self.drafts[self.selected] = action.text
        elif selected.role == "button":
            self.sent.append((self.selected, self.drafts[self.selected]))
        return dict(source="synthetic")

    def after(self, window, action, selected, valid):
        if selected.role == "option":
            return self.selected == selected.runtime[0]
        if selected.runtime == (1,):
            return self.query == action.text
        if selected.role == "textbox":
            self.draft = action.text
            return self.drafts[self.selected] == action.text
        return bool(self.sent and self.sent[-1][0] == self.selected)


class ContinuationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.source = DraftAdapter()
        self.window = SimpleNamespace(hwnd=7, pid=80, info={"app": "sample-drafts.exe"})
        self.task = skydrive.Task(scene="auto", engine="direct", goal="Выбери макет, внеси заметку и покажи отправку")
        self.request = SimpleNamespace(headers={
            "origin": server.tabrin.BASE_URL,
            "sec-fetch-site": "same-origin",
            "x-tabrin-panel": "desktop",
        })
        plan = PointerPlan(action="point", app=self.window.info["app"], targets=[
            InputStep(action="select", target="search", text=DISPLAY_NAME),
            InputStep(action="fill", target="draft editor", text=NEW_DRAFT),
            InputStep(action="submit", target="send button"),
        ])
        self.enterContext(patch.dict(sky_agent.pending, clear=True))
        self.enterContext(patch.object(server, "locks", set()))
        self.enterContext(patch.object(server, "grant", None))
        self.enterContext(patch.object(sky_windows, "inventory", return_value=[
            (self.window.info["app"], self.window.hwnd, self.window.pid),
        ]))
        self.enterContext(patch.object(sky_windows, "activate", return_value=self.window))
        self.enterContext(patch.object(vision, "Vision", return_value=SimpleNamespace(close=lambda: None)))
        self.enterContext(patch.object(sky_direct, "title", return_value="Стенд макетов"))
        self.enterContext(patch.object(sky_agent, "title", return_value="Стенд макетов"))
        self.enterContext(patch.object(sky_controls, "adapter", return_value=self.source))
        self.enterContext(patch.object(sky_controls, "observe", side_effect=self.source.observe))
        self.execute = self.enterContext(patch.object(sky_controls, "execute", side_effect=self.source.execute))
        self.plan = self.enterContext(patch.object(skydrive, "plan_pointer", new=AsyncMock(return_value=plan)))

    @staticmethod
    async def worker(func, *args):
        return func(*args)

    async def route(self, resume=None, report=None):
        if report is None:
            report = dict(steps=[], calls=[])
        await skydrive.route_window(self.task, report, self.worker, None, lambda: True, resume)
        return report

    async def ambiguity(self):
        report = dict(steps=[], calls=[])
        with self.assertRaisesRegex(RuntimeError, "Выберите"):
            await self.route(report=report)
        self.assertTrue(report["clarify"])
        return report

    async def replacement_review(self):
        ask = await self.ambiguity()
        return await self.route(sky_agent.take(ask["reply_to"], "#2"))

    async def test_transient_single_result_waits_for_two_distinct_same_named_choices(self):
        report = await self.ambiguity()

        self.assertEqual(self.source.samples[:2], [((FIRST,),), ()])
        self.assertGreaterEqual(self.source.samples.count(((FIRST,), (SECOND,))), 2)
        self.assertEqual(report["choices"], [dict(name=DISPLAY_NAME, current=False)] * 2)
        pending = sky_agent.pending[report["reply_to"]]
        self.assertEqual([choice.item.runtime for choice in pending.continuation.options], [(FIRST,), (SECOND,)])
        self.assertEqual(self.source.inputs, [("fill", (1,), DISPLAY_NAME)])
        self.plan.assert_awaited_once()

    async def test_answer_rejects_an_open_object_change_even_with_the_same_window_title(self):
        ask = await self.ambiguity()
        self.source.selected = FIRST

        with self.assertRaisesRegex(RuntimeError, "Окно изменилось"):
            await self.route(sky_agent.take(ask["reply_to"], "#2"))

        self.assertEqual(self.source.inputs, [("fill", (1,), DISPLAY_NAME)])
        self.plan.assert_awaited_once()

    async def test_answer_rejects_a_replaced_result_with_the_same_label(self):
        ask = await self.ambiguity()
        self.source.rows[1] = self.source.option(99)
        report = dict(steps=[], calls=[])

        with self.assertRaisesRegex(RuntimeError, "Выбранный результат изменился"):
            await self.route(sky_agent.take(ask["reply_to"], "#2"), report)

        self.assertEqual(self.source.inputs, [("fill", (1,), DISPLAY_NAME)])
        self.assertNotIn("review", report)
        self.plan.assert_awaited_once()

    async def test_answer_clicks_the_fresh_rect_of_the_same_result_after_it_moves(self):
        ask = await self.ambiguity()
        resume = sky_agent.take(ask["reply_to"], "#2")
        original = resume.continuation.options[1].item
        moved = replace(original, rect=(16, 40, 56, 60))
        self.source.rows[1] = moved

        report = await self.route(resume)

        action, clicked = self.execute.call_args.args[3:5]
        self.assertEqual(action.action, "click")
        self.assertEqual(clicked.runtime, original.runtime)
        self.assertEqual(clicked.label, original.label)
        self.assertEqual(clicked.rect, moved.rect)
        self.assertEqual(self.source.inputs, [("fill", (1,), DISPLAY_NAME), ("click", (SECOND,), "")])
        self.assertEqual(report["review"]["target"], f"Макет {SECOND}")
        self.plan.assert_awaited_once()

    async def test_answer_token_can_be_consumed_only_once(self):
        ask = await self.ambiguity()
        token = ask["reply_to"]
        resume = sky_agent.take(token, "#2")

        with self.assertRaisesRegex(RuntimeError, "уже использован"):
            sky_agent.take(token, "#1")

        review = (await self.route(resume))["review"]
        self.assertEqual(review["target"], f"Макет {SECOND}")
        self.assertEqual(self.source.inputs, [("fill", (1,), DISPLAY_NAME), ("click", (SECOND,), "")])
        self.plan.assert_awaited_once()

    async def test_discarding_replacement_preserves_the_existing_draft(self):
        review = (await self.replacement_review())["review"]
        self.assertTrue(review["replace"])
        self.assertEqual(review["text"], NEW_DRAFT)

        result = await server.sky_discard(self.request, server.Discard(token=review["token"]))

        self.assertEqual(result, {"ok": True})
        self.assertEqual(self.source.drafts, {FIRST: "Черновик A", SECOND: "Черновик B", OTHER: "Черновик C"})
        self.assertEqual(self.source.inputs, [("fill", (1,), DISPLAY_NAME), ("click", (SECOND,), "")])
        self.assertEqual(self.source.sent, [])
        with self.assertRaisesRegex(RuntimeError, "уже использован"):
            sky_agent.take(review["token"])
        self.plan.assert_awaited_once()

    async def test_approval_runs_only_the_saved_remainder_and_cancelling_send_keeps_the_new_draft(self):
        review = (await self.replacement_review())["review"]
        report = await self.route(sky_agent.take(review["token"]))
        preview = report["review"]
        self.assertEqual(preview["target"], f"Макет {SECOND}")
        self.assertEqual(preview["label"], "Отправить")
        self.assertEqual(preview["draft"], NEW_DRAFT)

        cancelled = await server.sky_run(self.request, sky_agent.Approval(token=preview["token"], approve=False))

        self.assertEqual(cancelled, {"cancelled": True})
        self.assertEqual(self.source.drafts, {FIRST: "Черновик A", SECOND: NEW_DRAFT, OTHER: "Черновик C"})
        self.assertEqual(self.source.inputs, [
            ("fill", (1,), DISPLAY_NAME), ("click", (SECOND,), ""), ("fill", (SECOND, 1), NEW_DRAFT),
        ])
        self.assertEqual(self.source.sent, [])
        with self.assertRaisesRegex(RuntimeError, "уже использован"):
            sky_agent.take(preview["token"])
        self.plan.assert_awaited_once()

    async def test_unconfirmed_selection_does_not_preview_a_draft_for_the_previously_open_object(self):
        ask = await self.ambiguity()
        self.source.selection_takes_effect = False
        report = dict(steps=[], calls=[])

        with self.assertRaisesRegex(RuntimeError, "Выбранный объект не подтверждён"):
            await self.route(sky_agent.take(ask["reply_to"], "#2"), report)

        self.assertEqual(report["input_status"], "unknown")
        self.assertIs(report["input_sent"], True)
        self.assertIs(report["verified"], False)
        self.assertEqual(self.source.selected, OTHER)
        self.assertEqual(self.source.inputs, [("fill", (1,), DISPLAY_NAME), ("click", (SECOND,), "")])
        self.assertFalse("review" in report, f"Предпросмотр открыт для {report.get('review', {}).get('target')}")
        self.plan.assert_awaited_once()


class CheckedForm:
    label = "Карточка готова"
    hwnd = 13
    pid = 81
    identity = (55,)
    info = {"app": "sample-form.exe"}

    def __init__(self, outcomes):
        self.outcomes = deque(outcomes)
        self.observed = []
        self.clicks = []

    def elements(self, selector, limit):
        if selector == {"role": "document"}:
            return [(SimpleNamespace(GetRuntimeId=lambda: (55, 1)), {})]
        candidates = {"Индикатор": (55, 2)}
        if self.clicks:
            visible = self.outcomes.popleft() if self.outcomes else ()
            candidates.update({label: (55, identity) for label, identity in visible})
            self.observed.append(tuple(candidates))
        runtime = candidates.get(selector["name"])
        return [(SimpleNamespace(GetRuntimeId=lambda: runtime), {})] if runtime else []

    def point(self, window, vision, target, valid):
        self.clicks.append(target)
        return dict(action="click", label=target, verified=False)


class CheckedFormTests(unittest.IsolatedAsyncioTestCase):
    async def route(self, form, report):
        task = skydrive.Task(scene="auto", engine="direct", goal=f"Нажми кнопку и дождись «{form.label}»")
        plan = PointerPlan(action="point", app=form.info["app"], targets=[
            CheckedClick(action="click", target="open card", appears=form.label),
        ])
        self.planner = AsyncMock(return_value=plan)
        async def worker(func, *args):
            return func(*args)

        with (
            patch.object(sky_windows, "inventory", return_value=[(form.info["app"], form.hwnd, form.pid)]),
            patch.object(sky_windows, "activate", return_value=form),
            patch.object(sky_direct.ui, "adapter", return_value=sky_controls.Accessible()),
            patch.object(sky_direct, "title", return_value="Стенд карточек"),
            patch.object(vision, "Vision", return_value=SimpleNamespace(close=lambda: None)),
            patch.object(skydrive, "plan_pointer", self.planner),
            patch.object(sky_direct.sky_pointer, "point", side_effect=form.point),
        ):
            await skydrive.route_window(task, report, worker, None, lambda: True)

    async def test_checked_click_waits_past_transient_and_unrelated_elements(self):
        title = CheckedForm.label
        form = CheckedForm([
            (("Загрузка", 3),), ((title, 4),), (), ((title, 5),), ((title, 5),),
        ])
        report = dict(steps=[], calls=[])

        await self.route(form, report)

        self.assertEqual(len(form.observed), 5)
        self.assertEqual(form.clicks, ["open card"])
        self.assertTrue(report["steps"][-1]["verified"])
        self.assertEqual(report["steps"][-1]["effect"], "appeared")
        self.planner.assert_awaited_once()

    async def test_checked_click_times_out_on_unchanged_form_without_retry_or_replan(self):
        form = CheckedForm(())
        report = dict(steps=[], calls=[])

        with self.assertRaisesRegex(InputSent, "Ожидаемый элемент не появился"):
            await self.route(form, report)

        self.assertGreater(len(form.observed), 1)
        self.assertEqual(set(form.observed), {("Индикатор",)})
        self.assertEqual(form.clicks, ["open card"])
        self.assertFalse(report["steps"][-1]["verified"])
        self.assertNotIn("effect", report["steps"][-1])
        self.planner.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
