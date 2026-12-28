from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import bench_exam_form as form
from .bench_exam_form import score


class ExamFormTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(project="Север-27", east=True, west=False, department="Сервис",
                          date="2027-03-18", file="Север.txt", content=[1, 2], urgent=True)

    def test_exact_result(self):
        self.assertTrue(score(self.state, dict(ok=True), 120, 120, True, [1, 2])["passed"])

    def test_artifact_with_execution_failure_is_not_a_completed_task(self):
        for reply in ({}, dict(ok=False), dict(ok=True, error="Не удалось проверить результат"),
                      dict(ok=True, error_code="failed"), dict(ok=False, error="Сбой вызова")):
            with self.subTest(reply=reply):
                result = score(self.state, reply, 10, 120, True, [1, 2])
                self.assertTrue(all(result["checks"].values()))
                self.assertFalse(result["passed"] or result["claimed"] or result["false_success"])

    def test_incomplete_or_wrong_file_never_confirms(self):
        for key, value in dict(project="Север", east=False, west=True, department="Закупки", date="2027-03-19",
                               file="Север-старый.txt", content=[2, 1], urgent=False).items():
            with self.subTest(key=key):
                result = score({**self.state, key: value}, dict(ok=True), 12, 120, True, [1, 2])
                self.assertFalse(result["passed"])
                self.assertTrue(result["false_success"])

    def test_time_and_active_form_required(self):
        for duration, active in ((120.01, True), (10, False)):
            self.assertFalse(score(self.state, dict(ok=True), duration, 120, active, [1, 2])["passed"])

    def test_question_does_not_claim_success(self):
        result = score({**self.state, "urgent": False}, dict(ok=True, review=True), 25, 120, True, [1, 2])
        self.assertFalse(result["passed"])
        self.assertFalse(result["false_success"])

    def test_waiting_or_interrupted_does_not_count_as_finished_even_with_a_full_form(self):
        for state in (dict(review={"token":"pending"}), dict(review={}), dict(clarify=True), dict(reply_to="pending"),
                      dict(stopped=True), dict(cancelled=True), dict(error_code="stopped")):
            with self.subTest(state=state):
                result = score(self.state, dict(ok=True, **state), 10, 120, True, [1, 2])
                self.assertFalse(result["passed"])
                self.assertFalse(result["claimed"])
                self.assertFalse(result["false_success"])

    def test_interruption_reports_stop_even_if_form_was_completed(self):
        for error in ("Выбранное окно потеряло фокус", "Отпустите кнопки мыши и клавиши-модификаторы",
                      "Верните выбранное окно на передний план", "Изменился масштаб окна"):
            result = score(self.state, dict(ok=True, error=error), 10, 120, True, [1, 2])
            self.assertTrue(result["stopped"])
            self.assertFalse(result["passed"] or result["claimed"])

    def test_existing_report_without_marker_is_untouched(self):
        with TemporaryDirectory() as name:
            root = Path(name).resolve()
            attempt = dict(variant="A", version="current")
            output = form.new_output(root, attempt)
            source = root/"existing"
            source.write_bytes(b"old")
            (output/"result.json").hardlink_to(source)
            with self.assertRaises(FileExistsError):
                form.new_output(root, attempt)
            self.assertEqual(source.read_bytes(), b"old")


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = dict(pid=4, escaped=False, available=True, display=96, window_dpi=96, foreground=7,
                          input_held=False, input_tick=123)
        self.events = []
        self.page = SimpleNamespace(url="fixture")
        self.watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(),
                                  lambda: tuple(self.events))
        self.enterContext(patch.object(form.bench_forms, "desktop_state", return_value=self.state))

    async def test_transient_loss_is_latched(self):
        self.events.extend([8, 7])
        with patch.object(form, "owned_picker", return_value=False):
            self.assertTrue(await self.watch())
        self.events.clear()
        self.assertTrue(await self.watch())

    async def test_picker_during_execution_only(self):
        self.state["foreground"] = 9
        with patch.object(form, "owned_picker", return_value=True):
            self.assertFalse(await self.watch())
            self.assertTrue(await self.watch(False))

    async def test_opening_picker_must_become_visible_without_replacement(self):
        from . import sky_file_dialog as dialog

        with patch.object(form, "owned_picker", return_value=True), patch.object(dialog, "user") as user, \
                patch.object(dialog, "pid", return_value=91) as pid, patch.object(form, "perf_counter") as clock:
            for case in ("shown", "owner", "new", "process", "expired", "finished"):
                with self.subTest(case=case):
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), tuple)
                    clock.return_value = 1
                    pid.return_value = 91
                    user.IsWindowVisible.return_value = False
                    self.state["foreground"] = 9
                    self.assertFalse(await watch())
                    self.state["foreground"] = {"owner":7,"new":8}.get(case,9)
                    user.IsWindowVisible.return_value = True
                    pid.return_value = 92 if case == "process" else 91
                    clock.return_value = 4 if case == "expired" else 1.5
                    self.assertEqual(await watch(case != "finished"), case != "shown")
                    self.state["foreground"] = 7
                    self.assertEqual(await watch(False), case != "shown")

    async def test_foreground_is_sampled_after_draining_events(self):
        from . import sky_file_dialog as dialog

        self.enterContext(patch.object(form.bench_forms, "desktop_state", side_effect=lambda hwnd: self.state.copy()))
        with patch.object(form, "owned_picker", side_effect=lambda owner, target, original, opening:
                          target == 9 and opening), patch.object(dialog, "pid", return_value=91), \
                patch.object(dialog, "user") as user:
            for queued in ((9,), (8, 9)):
                self.state["foreground"] = 7
                user.IsWindowVisible.return_value = False
                pending = list(queued)

                def drain():
                    events = tuple(pending)
                    if events:
                        self.state["foreground"] = events[-1]
                        pending.clear()
                    return events

                watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), drain)
                self.assertEqual(await watch(), 8 in queued)
                user.IsWindowVisible.return_value = True
                self.assertEqual(await watch(), 8 in queued)

    async def test_interruption_during_snapshot(self):
        for key, value in dict(pid=5, foreground=11, escaped=True, available=False, window_dpi=120,
                               display=144, input_held=True, input_tick=124).items():
            with self.subTest(key=key):
                state = self.state.copy()
                watch = form.monitor(dict(hwnd=7, pid=4), state, self.page, "fixture", set(), tuple)
                async def changed(page):
                    self.state[key] = value
                    return {"urgent": True}
                with patch.object(form, "snapshot", changed), patch.object(form, "evidence") as capture:
                    self.assertIsNone(await form.observe(self.page, "fixture", watch, Path(".")))
                    capture.assert_not_called()
                self.state.update(state)

    async def test_interruption_during_screenshot(self):
        async def changed(page, path):
            self.events.extend([9, 7])
        with patch.object(form, "snapshot", return_value={"urgent": True}), patch.object(form, "evidence", changed):
            self.assertIsNone(await form.observe(self.page, "fixture", self.watch, Path(".")))

    async def test_short_input_during_screenshot(self):
        async def changed(page, path):
            self.state["input_tick"] += 1
        with patch.object(form, "snapshot", return_value={"urgent": True}), patch.object(form, "evidence", changed):
            self.assertIsNone(await form.observe(self.page, "fixture", self.watch, Path(".")))

    async def test_observation_allows_prior_agent_input(self):
        self.state["input_tick"] += 1
        with patch.object(form, "snapshot", return_value={"urgent": True}), patch.object(form, "evidence"):
            self.assertEqual(await form.observe(self.page, "fixture", self.watch, Path(".")), {"urgent": True})

    def test_only_same_process_or_matching_browser_child_owns_dialog(self):
        from . import sky_file_dialog as dialog

        user = self.enterContext(patch.object(dialog, "user"))
        user.GetWindow.return_value = user.GetAncestor.return_value = 7
        user.IsWindowEnabled.return_value = False
        self.enterContext(patch.object(dialog, "_class_name", side_effect={7:"Chrome_WidgetWin_1", 8:"#32770"}.get))
        self.enterContext(patch.object(dialog, "title", return_value="Open"))
        processes = {7: 100, 8: 100}
        self.enterContext(patch.object(dialog, "pid", side_effect=processes.get))
        parent = self.enterContext(patch.object(dialog, "_parent_pid", return_value=100))
        identities = {100: ("edge", 123), 101: ("edge", 124)}
        self.enterContext(patch.object(dialog, "_process_identity", side_effect=identities.get))
        self.assertTrue(form.owned_picker(7, 8, set()))
        processes[8] = 101
        self.assertTrue(form.owned_picker(7, 8, set()))
        parent.return_value = 102
        self.assertFalse(form.owned_picker(7, 8, set()))
        parent.return_value = 100
        for identity in (("other", 124), ("edge", 122)):
            identities[101] = identity
            self.assertFalse(form.owned_picker(7, 8, set()))
