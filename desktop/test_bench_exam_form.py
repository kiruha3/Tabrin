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


class PickerClosureTests(unittest.TestCase):
    def test_destroyed_children_allowed_but_replaced_dialog_is_not(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(dialog, "_class_name") as names, patch.object(
                dialog, "pid") as pid, patch.object(form, "picker_button") as button:
            for case in ("hidden", "destroyed", "child_gone", "visible", "owner", "pid", "class", "root",
                         "different_button", "button_survives"):
                with self.subTest(case=case):
                    user.IsWindowVisible.return_value = case == "visible"
                    user.IsWindow.side_effect = {9:case not in ("destroyed","button_survives"),
                                                 10:case not in ("child_gone","destroyed")}.get
                    user.GetWindow.return_value = 8 if case == "owner" else 7
                    user.GetAncestor.return_value = 8 if case == "root" else 7
                    names.return_value = "Other" if case == "class" else "#32770"
                    pid.return_value = 92 if case == "pid" else 91
                    button.return_value = (11,9,91) if case == "different_button" else (10,9,91)
                    self.assertEqual(form.picker_closed(7, (10,9,91)), case in ("hidden", "destroyed", "child_gone"))


class ObservationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enabled = self.enterContext(patch.object(form, "form_enabled", return_value=True))
        self.closed = self.enterContext(patch.object(form, "picker_closed", return_value=True))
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
        self.assertEqual(self.watch.details, dict(reason="foreground", current="form", events=["other","form"],
                                                  count=2, during_execution=True))

    async def test_return_without_button_event_pins_closed_picker_and_requires_enabled_owner(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(form, "form_renderer", return_value=None), patch.object(
                form, "owned_picker", return_value=True), patch.object(form, "picker_button", return_value=(10,9,91)):
            for case in ("normal", "rebound", "reuse", "disabled"):
                with self.subTest(case=case):
                    self.state["foreground"] = 9
                    self.enabled.return_value = True
                    self.closed.return_value = True
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
                    queue = (9,)
                    user.IsWindowVisible.return_value = True
                    self.assertFalse(await watch())
                    self.state["foreground"] = 7
                    queue = (7,)
                    user.IsWindowVisible.return_value = False
                    self.closed.return_value = case != "rebound"
                    self.assertEqual(await watch(), case == "rebound")
                    self.closed.assert_called_with(7, (10,9,91))
                    if case == "reuse":
                        user.IsWindowVisible.return_value = True
                        queue = (9,)
                        self.state["foreground"] = 9
                        self.assertTrue(await watch())
                    self.state["foreground"] = 7
                    queue = ()
                    self.enabled.return_value = case != "disabled"
                    self.assertEqual(await watch(False), case != "normal")

    async def test_disabled_form_invalidates_snapshot_without_any_dialog(self):
        self.enabled.return_value = False
        self.assertTrue(await self.watch(False))
        self.enabled.return_value = True
        self.assertTrue(await self.watch())

    async def test_only_pinned_transient_renderer_during_execution(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(dialog, "pid") as pid, patch.object(
                dialog, "_class_name") as names, patch.object(form, "owned_picker", return_value=False):
            for case in ("same", "unknown", "replaced", "wrong_pid", "hidden", "disabled", "foreign_parent",
                         "foreign_root", "foreign_owner", "wrong_class", "active", "snapshot", "extra"):
                with self.subTest(case=case):
                    self.state["foreground"] = 7
                    user.GetWindow.return_value = 8
                    user.GetAncestor.side_effect = lambda child, kind: 7
                    user.IsWindowVisible.return_value = True
                    user.IsWindowEnabled.return_value = True
                    pid.return_value = 4
                    names.side_effect = {7:"Chrome_WidgetWin_1", 8:"Chrome_RenderWidgetHostHWND"}.get
                    queue = {"extra": (8, 11, 7), "unknown": (9, 7)}.get(case, (8, 7))
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
                    user.GetWindow.return_value = 9 if case == "replaced" else 8
                    pid.return_value = 5 if case == "wrong_pid" else 4
                    user.IsWindowVisible.return_value = case != "hidden"
                    user.IsWindowEnabled.return_value = case != "disabled"
                    bad_kind = {"foreign_parent":1, "foreign_root":2, "foreign_owner":3}.get(case)
                    user.GetAncestor.side_effect = lambda child, kind: 11 if kind == bad_kind else 7
                    if case == "wrong_class":
                        names.side_effect = {7:"Chrome_WidgetWin_1", 8:"Other"}.get
                    self.state["foreground"] = 8 if case == "active" else 7
                    self.assertEqual(await watch(case != "snapshot"), case != "same")
                    queue = ()
                    self.state["foreground"] = 7
                    self.assertEqual(await watch(False), case != "same")

    async def test_disabled_renderer_must_lead_directly_to_bound_picker(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(form, "form_renderer") as renderer, patch.object(
                form, "owned_picker") as owned, patch.object(form, "picker_button") as button, patch.object(
                form, "perf_counter") as clock:
            for case in ("shown", "hidden_first", "expired", "reenabled", "foreign", "replaced", "extra",
                         "missing_button", "repeated", "snapshot", "cancel", "wrong_renderer", "different_picker"):
                with self.subTest(case=case):
                    self.state.update(foreground=7, escaped=False)
                    clock.return_value = 1
                    renderer.return_value = 8
                    owned.return_value = True
                    self.enabled.return_value = True
                    queue = (8, 7)
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
                    self.enabled.return_value = False
                    renderer.return_value = 12 if case == "wrong_renderer" else 8
                    self.assertEqual(await watch(), case == "wrong_renderer")
                    queue = (8, 7) if case == "repeated" else ()
                    clock.return_value = 1.5 if case == "expired" else 1.1
                    self.enabled.return_value = case == "reenabled"
                    renderer.return_value = 11 if case == "replaced" else 8
                    self.state["escaped"] = case == "cancel"
                    blocked = case in ("wrong_renderer", "repeated", "expired", "reenabled", "replaced", "cancel", "snapshot")
                    self.assertEqual(await watch(case != "snapshot"), blocked)
                    self.state.update(foreground=9, escaped=False)
                    queue = (11,9) if case == "extra" else (9,)
                    user.IsWindowVisible.return_value = case not in ("hidden_first", "different_picker")
                    owned.return_value = case != "foreign"
                    button.return_value = None if case == "missing_button" else (10,9,91)
                    with patch.object(dialog, "pid", return_value=91):
                        self.assertEqual(await watch(), case not in ("shown", "hidden_first", "different_picker"))
                        user.IsWindowVisible.return_value = True
                        queue = ()
                        self.state["foreground"] = 12 if case == "different_picker" else 9
                        self.assertEqual(await watch(), case not in ("shown", "hidden_first"))
                    self.state["foreground"] = 7
                    self.enabled.return_value = True
                    self.assertEqual(await watch(False), case not in ("shown", "hidden_first"))

    async def test_picker_during_execution_only(self):
        self.state["foreground"] = 9
        with patch.object(form, "owned_picker", return_value=True):
            self.assertFalse(await self.watch())
            self.assertTrue(await self.watch(False))

    async def test_only_exact_button_dialog_form_sequence_after_visible_picker(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(form, "form_renderer", return_value=None), patch.object(
                form, "owned_picker", side_effect=lambda owner, target, original, opening: target == 9 and opening), patch.object(
                form, "picker_button") as button:
            for case in ("closed", "changed", "different_button", "dialog_changed", "new_pid", "still_visible",
                         "missing_dialog", "extra", "unseen", "snapshot", "focus_elsewhere"):
                with self.subTest(case=case):
                    self.state["foreground"] = 7
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
                    user.IsWindowVisible.return_value = True
                    button.return_value = (10, 9, 91)
                    if case != "unseen":
                        self.state["foreground"] = 9
                        queue = (9,)
                        self.assertFalse(await watch())
                    self.state["foreground"] = 11 if case == "focus_elsewhere" else 7
                    queue = {"different_button":(12,9,7), "dialog_changed":(10,8,7), "extra":(10,11,9,7),
                             "missing_dialog":(10,7)}.get(case, (10,9,7))
                    user.IsWindowVisible.return_value = case == "still_visible"
                    button.return_value = {"changed":None, "new_pid":(10,9,92)}.get(case, (10,9,91))
                    self.assertEqual(await watch(case != "snapshot"), case != "closed")
                    self.state["foreground"] = 7
                    self.assertTrue(await watch())

    async def test_close_split_across_polls_is_bounded_and_latched(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(form, "form_renderer", return_value=None), patch.object(
                form, "owned_picker", return_value=True), patch.object(form, "picker_button") as button, patch.object(
                form, "perf_counter") as clock:
            for case in ("returned", "expired", "reopened", "changed", "extra", "snapshot", "cancel"):
                with self.subTest(case=case):
                    self.closed.return_value = True
                    self.state.update(foreground=9, escaped=False)
                    queue = (9,)
                    clock.return_value = 1
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
                    user.IsWindowVisible.return_value = True
                    button.return_value = (10,9,91)
                    self.assertFalse(await watch())
                    user.IsWindowVisible.return_value = False
                    queue = (10,9)
                    self.assertFalse(await watch())
                    queue = (11,) if case == "extra" else ()
                    clock.return_value = 1.5 if case == "expired" else 1.1
                    user.IsWindowVisible.return_value = case == "reopened"
                    if case == "changed":
                        button.return_value = (10,9,92)
                    self.closed.return_value = case != "changed"
                    self.state["escaped"] = case == "cancel"
                    self.assertEqual(await watch(case != "snapshot"), case != "returned")
                    queue = (7,)
                    self.state.update(foreground=7, escaped=False)
                    self.assertEqual(await watch(), case != "returned")

    async def test_open_button_event_while_dialog_still_visible(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(form, "form_renderer", return_value=None), patch.object(
                form, "owned_picker") as owned, patch.object(form, "picker_button") as button, patch.object(
                form, "perf_counter", return_value=2) as clock:
            for case in ("closed", "changed", "visible_again", "stuck", "not_owned", "repeated"):
                with self.subTest(case=case):
                    self.state["foreground"] = 9
                    clock.return_value = 2
                    queue = (9,)
                    owned.return_value = True
                    user.IsWindowVisible.return_value = True
                    button.return_value = (10,9,91)
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
                    self.assertFalse(await watch())
                    queue = (10,9)
                    self.assertFalse(await watch())
                    queue = (10,9) if case == "repeated" else ()
                    clock.return_value = 2.5 if case == "stuck" else 2.1
                    owned.return_value = case != "not_owned"
                    if case == "changed":
                        button.return_value = (10,9,92)
                    self.assertEqual(await watch(), case not in ("closed", "visible_again"))
                    user.IsWindowVisible.return_value = False
                    self.assertEqual(await watch(), case not in ("closed", "visible_again"))
                    if case == "visible_again":
                        user.IsWindowVisible.return_value = True
                        self.assertTrue(await watch())
                    self.state["foreground"] = 7
                    queue = (7,)
                    self.assertEqual(await watch(), case != "closed")

    async def test_hidden_picker_can_destroy_button_one_poll_before_return(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(form, "form_renderer", return_value=None), patch.object(
                form, "owned_picker", return_value=True), patch.object(form, "picker_button") as button:
            self.state["foreground"] = 9
            queue = (9,)
            watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
            user.IsWindowVisible.return_value = True
            button.return_value = (10,9,91)
            self.assertFalse(await watch())
            user.IsWindowVisible.return_value = False
            queue = (10,9)
            self.assertFalse(await watch())
            button.return_value = None
            queue = ()
            self.assertFalse(await watch())
            self.closed.assert_called_with(7, (10,9,91))
            self.state["foreground"] = 7
            queue = (7,)
            self.assertFalse(await watch())
            queue = ()
            self.assertFalse(await watch(False))

    async def test_return_cannot_rebind_or_reuse_picker(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(form, "form_renderer", return_value=None), patch.object(
                form, "owned_picker", return_value=True), patch.object(form, "picker_button") as button, patch.object(
                form, "perf_counter", return_value=1):
            for case in ("shown", "new_pid", "reuse", "owner_disabled", "destroyed"):
                with self.subTest(case=case):
                    self.closed.return_value = True
                    self.state["foreground"] = 9
                    queue = (9,)
                    watch = form.monitor(dict(hwnd=7, pid=4), self.state.copy(), self.page, "fixture", set(), lambda: queue)
                    user.IsWindowVisible.return_value = True
                    user.IsWindowEnabled.return_value = True
                    user.IsWindow.return_value = True
                    button.return_value = (10,9,91)
                    self.assertFalse(await watch())
                    user.IsWindowVisible.return_value = False
                    queue = (10,9)
                    self.assertFalse(await watch())
                    queue = (7,)
                    self.state["foreground"] = 7
                    user.IsWindowVisible.return_value = case == "shown"
                    self.closed.return_value = case not in ("shown", "new_pid")
                    user.IsWindow.return_value = case != "destroyed"
                    if case == "new_pid":
                        button.return_value = (10,9,92)
                    self.assertEqual(await watch(), case in ("shown", "new_pid"))
                    if case == "reuse":
                        self.state["foreground"] = 9
                        queue = (9,)
                        user.IsWindowVisible.return_value = True
                        self.assertTrue(await watch())
                    self.state["foreground"] = 7
                    queue = ()
                    user.IsWindowVisible.return_value = False
                    user.IsWindowEnabled.return_value = case != "owner_disabled"
                    self.enabled.return_value = case != "owner_disabled"
                    self.assertEqual(await watch(False), case != "destroyed")

    def test_native_button_matches_root_owner_and_process(self):
        from . import sky_file_dialog as dialog

        with patch.object(dialog, "user") as user, patch.object(dialog, "_class_name") as names, patch.object(
                dialog, "pid") as pid:
            for case in ("valid", "missing", "foreign", "root", "owner", "class", "pid"):
                with self.subTest(case=case):
                    user.GetDlgItem.return_value = 0 if case == "missing" else 10
                    user.GetWindow.return_value = 11 if case == "foreign" else 7
                    user.GetAncestor.side_effect = lambda handle, kind: 11 if case == "root" and kind == 2 or (
                        case == "owner" and kind == 3) else 9 if kind == 2 else 7
                    names.side_effect = {9:"#32770", 10:"Edit" if case == "class" else "Button"}.get
                    pid.side_effect = {9:91, 10:92 if case == "pid" else 91}.get
                    self.assertEqual(form.picker_button(7, 9), (10,9,91) if case == "valid" else None)
                    user.GetDlgItem.assert_called_with(9, 1)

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
