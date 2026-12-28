from contextlib import ExitStack
from ctypes import cast, POINTER
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import sky_file_dialog as dialog


FILE = Path("E:/synthetic/Данные.txt")


class Element:
    def __init__(self, scene, hwnd, kind, class_name, automation_id, runtime, *, name=""):
        self.scene = scene
        self.CurrentNativeWindowHandle = hwnd
        self.CurrentControlType = kind
        self.CurrentClassName = class_name
        self.CurrentAutomationId = automation_id
        self.CurrentFrameworkId = "Win32"
        self.CurrentProcessId = scene.dialog_pid
        self.CurrentName = name
        self.CurrentIsEnabled = True
        self.CurrentIsOffscreen = False
        self.CurrentIsPassword = False
        self.runtime = runtime
        self.patterns = {}

    @property
    def CurrentHasKeyboardFocus(self):
        return self.scene.focus is self

    def GetRuntimeId(self):
        return self.runtime

    def GetCurrentPattern(self, pattern):
        return self.patterns.get(pattern)

    def FindAll(self, scope, filters):
        uia = dialog.uia
        if scope != uia.TreeScope_Descendants:
            raise AssertionError("Unexpected UIA scope")
        (id_property, automation_id), (type_property, control_type) = filters
        if id_property != uia.UIA_AutomationIdPropertyId or type_property != uia.UIA_ControlTypePropertyId:
            raise AssertionError("Expected structural UIA filter")
        if (automation_id, control_type) not in (("1148", uia.UIA_EditControlTypeId),
                                                  ("1", uia.UIA_ButtonControlTypeId)):
            raise AssertionError("Unexpected UIA target")
        self.scene.queries.append((automation_id, control_type))
        self.scene.on_find(automation_id)
        matches = [element for element in self.scene.elements
                   if (element.CurrentAutomationId, element.CurrentControlType) == (automation_id, control_type)]
        return SimpleNamespace(Length=len(matches), GetElement=matches.__getitem__)


class Pattern:
    def __init__(self, scene):
        self.scene = scene
        self.CurrentIsReadOnly = False
        self._value = ""

    @property
    def CurrentValue(self):
        value = self._value
        self.scene.on_read_value()
        return value

    @CurrentValue.setter
    def CurrentValue(self, value):
        self._value = value

    def QueryInterface(self, interface):
        return self

    def SetValue(self, value):
        self.scene.record("set")
        self.scene.writes.append(value)
        self.CurrentValue = value
        self.scene.on_set()

    def Invoke(self):
        self.scene.record("invoke")
        self.scene.on_invoke()


class Scene:
    def __init__(self, *, child=False):
        self.owner = 7
        self.handle = 8
        self.owner_pid = 40
        self.dialog_pid = 41 if child else 40
        self.active = self.owner
        self.owner_on = True
        self.dialog_on = True
        self.visible = set()
        self.owners = {}
        self.root_owners = {self.handle: self.owner}
        self.pids = {self.handle: self.dialog_pid, self.owner: self.owner_pid}
        self.classes = {self.owner: "Chrome_WidgetWin_1" if child else "Example", self.handle: "#32770"}
        self.captions = {self.owner: "Синтетическое приложение", self.handle: "Открытие"}
        self.exe = {self.owner_pid: ("same executable", 1), self.dialog_pid: ("same executable", 2)}
        self.process_parent = self.owner_pid
        self.pointer = (80, 90)
        self.running = True
        self.escaped = False
        self.locked = False
        self.events = []
        self.writes = []
        self.queries = []
        self.verifications = []
        self.cursor_checks = []
        self.polls = []
        self.on_poll = lambda *_: None
        self.on_find = lambda _: None
        self.on_set = lambda: None
        self.on_invoke = self.close
        self.on_trusted = lambda: None
        self.on_open = lambda: None
        self.on_compare = lambda: None
        self.on_read_value = lambda: None
        self.on_mark = lambda _: None
        self.window = SimpleNamespace(hwnd=self.owner, pid=self.owner_pid, verify=self.verify)
        uia = dialog.uia
        self.root = Element(self, self.handle, uia.UIA_WindowControlTypeId, "#32770", "", (8,))
        self.edit = Element(self, 81, uia.UIA_EditControlTypeId, "Edit", "1148", (8, 1))
        self.combo = Element(self, 82, uia.UIA_ComboBoxControlTypeId, "ComboBox", "1148", (8, 2))
        self.button = Element(self, 83, uia.UIA_ButtonControlTypeId, "Button", "1", (8, 3), name="&Открыть")
        self.cancel = Element(self, 84, uia.UIA_ButtonControlTypeId, "Button", "2", (8, 4), name="Отмена")
        self.value = self.edit.patterns[uia.UIA_ValuePatternId] = Pattern(self)
        self.invoke = self.button.patterns[uia.UIA_InvokePatternId] = Pattern(self)
        self.elements = [self.edit, self.combo, self.button, self.cancel]
        self.focus = self.edit

    def record(self, action):
        if not self.locked:
            raise AssertionError("Action outside NativeInput")
        self.events.append(action)

    def open(self):
        self.record("opener")
        self.owner_on = False
        self.visible.add(self.handle)
        self.owners.setdefault(self.handle, self.owner)
        self.active = self.handle
        self.on_open()

    def close(self):
        self.visible.discard(self.handle)
        self.owner_on = True
        self.active = self.owner

    def check_file(self):
        self.record("check_file")
        self.on_trusted()

    def verify(self, *, active=True):
        self.verifications.append((self.active, active))
        if active and self.active != self.owner:
            raise RuntimeError("owner lost foreground")

    def guard(self):
        if self.escaped:
            raise RuntimeError("synthetic Esc")

    def compare(self, left, right):
        self.on_compare()
        return left is right

    def ancestor(self, hwnd, mode):
        if mode == 3:
            return self.root_owners.get(hwnd)
        return self.handle if 81 <= hwnd <= 89 else hwnd

    def bindings(self, stack):
        scene = self

        class Native:
            def __enter__(self):
                scene.locked = True

            def __exit__(self, *_):
                scene.locked = False

        def wait_for(check, reason, seconds):
            for attempt in range(3):
                scene.polls.append((seconds, attempt))
                scene.on_poll(seconds, attempt)
                scene.guard()
                result = check()
                if result:
                    return result
            raise RuntimeError(reason)

        native = SimpleNamespace(
            IsWindow=lambda hwnd: hwnd in self.pids,
            IsWindowVisible=lambda hwnd: hwnd == self.owner or hwnd in self.visible,
            IsWindowEnabled=lambda hwnd: self.owner_on if hwnd == self.owner else self.dialog_on,
            IsIconic=lambda hwnd: False,
            GetAncestor=self.ancestor,
            GetWindow=lambda hwnd, kind: self.owners.get(hwnd),
        )
        automation = SimpleNamespace(
            ElementFromHandle=lambda hwnd: self.root if hwnd == self.handle else None,
            GetFocusedElement=lambda: self.focus, CompareElements=self.compare,
            CreatePropertyCondition=lambda prop, val: (prop, val),
            CreateAndCondition=lambda left, right: (left, right),
        )
        stack.enter_context(patch.multiple(
            dialog, NativeInput=Native, user=native, automation=automation, foreground=lambda: self.active,
            title=self.captions.__getitem__, pid=self.pids.__getitem__, _class_name=self.classes.get,
            _owned_dialogs=lambda owner: {hwnd for hwnd, current in self.owners.items() if current == owner},
            _parent_pid=lambda child: self.process_parent, _process_identity=self.exe.__getitem__,
            cursor=lambda: self.pointer, check_cursor=self.cursor_checks.append, guard=self.guard,
            wait_for=wait_for, mark=lambda event: self.on_mark(event),
        ))

    def run(self, file=FILE):
        return dialog.choose_file(self.window, lambda: self.running, self.open, file, self.check_file)


class DialogTests(unittest.TestCase):
    def setUp(self):
        self.scene = Scene()
        self.scene.bindings(self.enterContext(ExitStack()))

    def test_modal_file_choice_sets_exact_path_and_returns_to_owner(self):
        self.scene.value.CurrentValue = "prefilled.txt"
        self.assertIsNone(self.scene.run())
        self.assertEqual(self.scene.events, ["check_file", "opener", "set", "check_file", "invoke"])
        self.assertEqual(self.scene.writes, [str(FILE)])
        self.assertEqual(self.scene.active, self.scene.owner)
        self.assertIn((self.scene.handle, False), self.scene.verifications)
        self.assertNotIn((self.scene.handle, True), self.scene.verifications)
        self.assertEqual(set(self.scene.queries), {("1148", dialog.uia.UIA_EditControlTypeId),
                                                   ("1", dialog.uia.UIA_ButtonControlTypeId)})

    def test_chromium_child_requires_full_image_path_and_direct_parent(self):
        cases = ((True, True, True, True), (False, True, True, False), (True, False, True, False),
                 (True, True, False, False))
        for same_image, direct_child, chromium, succeeds in cases:
            with self.subTest(same_image=same_image, direct_child=direct_child, chromium=chromium), ExitStack() as stack:
                scene = Scene(child=True)
                scene.bindings(stack)
                if not same_image:
                    scene.exe[scene.dialog_pid] = ("different directory, same name", 2)
                if not direct_child:
                    scene.process_parent = scene.owner_pid + 10
                if not chromium:
                    scene.classes[scene.owner] = "Example"
                if succeeds:
                    scene.run()
                    self.assertEqual(scene.writes, [str(FILE)])
                else:
                    with self.assertRaises(dialog.InputSent):
                        scene.run()
                    self.assertEqual(scene.writes, [])
                    self.assertEqual(scene.events, ["check_file", "opener"])

    def test_dialog_process_instance_cannot_change(self):
        with ExitStack() as stack:
            scene = Scene(child=True)
            scene.bindings(stack)

            def replace_process():
                if scene.writes:
                    scene.exe[scene.dialog_pid] = ("same executable", 3)

            scene.on_trusted = replace_process
            with self.assertRaises(dialog.InputSent):
                scene.run()
            self.assertNotIn("invoke", scene.events)

    def test_validator_failure_before_open_never_uses_dialog_or_leaks_path(self):
        def changed():
            raise OSError(str(FILE))

        self.scene.on_trusted = changed
        with self.assertRaises(RuntimeError) as raised:
            self.scene.run()
        self.assertNotIsInstance(raised.exception, dialog.InputSent)
        self.assertNotIn(str(FILE), str(raised.exception))
        self.assertEqual(self.scene.events, ["check_file"])

    def test_second_validator_failure_stops_before_confirmation(self):
        def changed():
            if self.scene.writes:
                raise RuntimeError(str(FILE))

        self.scene.on_trusted = changed
        with self.assertRaises(dialog.InputSent) as raised:
            self.scene.run()
        self.assertNotIn(str(FILE), str(raised.exception))
        self.assertEqual(self.scene.events, ["check_file", "opener", "set", "check_file"])

    def test_relative_path_never_opens_dialog(self):
        with self.assertRaises(RuntimeError) as raised:
            self.scene.run(Path("synthetic.txt"))
        self.assertNotIsInstance(raised.exception, dialog.InputSent)
        self.assertEqual(self.scene.events, [])

    def test_waits_until_pinned_child_dialog_is_visible_and_onscreen(self):
        with ExitStack() as stack:
            scene = Scene(child=True)
            scene.bindings(stack)

            def open_hidden():
                scene.visible.clear()
                scene.root.CurrentIsOffscreen = True

            def show_in_stages(seconds, attempt):
                if seconds != 3.0:
                    return
                self.assertEqual(scene.queries, [])
                self.assertEqual(scene.writes, [])
                if attempt == 1:
                    scene.visible.add(scene.handle)
                if attempt == 2:
                    scene.root.CurrentIsOffscreen = False

            scene.on_open = open_hidden
            scene.on_poll = show_in_stages
            self.assertIsNone(scene.run())
            self.assertEqual(scene.polls[:3], [(3.0, 0), (3.0, 1), (3.0, 2)])
            self.assertEqual(scene.events, ["check_file", "opener", "set", "check_file", "invoke"])

    def test_rejects_replacement_during_visibility_wait(self):
        for changed in ("hwnd", "hwnd_before_uia", "root", "process", "owner", "foreground", "cancel"):
            with self.subTest(changed=changed), ExitStack() as stack:
                scene = Scene(child=True)
                scene.bindings(stack)
                scene.on_open = scene.visible.clear
                if changed == "hwnd_before_uia":
                    scene.root.runtime = ()

                def replace_before_show(seconds, attempt):
                    if (seconds, attempt) != (3.0, 1):
                        return
                    if changed in ("hwnd", "hwnd_before_uia"):
                        successor = 9
                        scene.active = successor
                        scene.owners[successor] = scene.owner
                        scene.root_owners[successor] = scene.owner
                        scene.pids[successor] = scene.dialog_pid
                        scene.classes[successor] = "#32770"
                        scene.captions[successor] = scene.captions[scene.handle]
                        scene.handle = successor
                        scene.root.CurrentNativeWindowHandle = successor
                        scene.root.runtime = (9,)
                    elif changed == "root":
                        scene.root.runtime = (8, 99)
                    elif changed == "process":
                        scene.exe[scene.dialog_pid] = ("same executable", 3)
                    elif changed == "owner":
                        scene.owners[scene.handle] = 94
                    elif changed == "foreground":
                        scene.active = 94
                    else:
                        scene.running = False
                    scene.visible.add(scene.handle)

                scene.on_poll = replace_before_show
                with self.assertRaises(dialog.InputSent):
                    scene.run()
                self.assertEqual(scene.polls, [(3.0, 0), (3.0, 1)])
                self.assertEqual(scene.events, ["check_file", "opener"])
                self.assertEqual(scene.queries, [])

    def test_foreign_hidden_window_is_rejected_on_first_poll(self):
        def open_unrelated():
            self.scene.visible.clear()
            self.scene.owners[self.scene.handle] = 94

        self.scene.on_open = open_unrelated
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.polls, [(3.0, 0)])
        self.assertEqual(self.scene.events, ["check_file", "opener"])
        self.assertEqual(self.scene.queries, [])

    def test_hidden_dialog_uses_existing_open_timeout_without_writing(self):
        self.scene.on_open = self.scene.visible.clear
        with self.assertRaisesRegex(dialog.InputSent, "Не удалось подтвердить открытие системного диалога"):
            self.scene.run()
        self.assertEqual(self.scene.polls, [(3.0, 0), (3.0, 1), (3.0, 2)])
        self.assertEqual(self.scene.events, ["check_file", "opener"])
        self.assertEqual(self.scene.queries, [])

    def test_existing_hidden_dialog_cannot_be_reused(self):
        self.scene.owners[8] = self.scene.owner
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.events, ["check_file", "opener"])

    def test_existing_visible_dialog_prevents_open(self):
        self.scene.owners[8] = self.scene.owner
        self.scene.visible.add(8)
        with self.assertRaises(RuntimeError) as raised:
            self.scene.run()
        self.assertNotIsInstance(raised.exception, dialog.InputSent)
        self.assertEqual(self.scene.events, [])

    def test_wrong_owner_and_root_owner_are_rejected(self):
        for attr in ("owners", "root_owners"):
            with self.subTest(attr=attr), ExitStack() as stack:
                scene = Scene()
                scene.bindings(stack)
                scene.on_open = lambda: getattr(scene, attr).__setitem__(scene.handle, 94)
                with self.assertRaises(dialog.InputSent):
                    scene.run()
                self.assertEqual(scene.queries, [])
                self.assertEqual(scene.writes, [])

    def test_nested_error_window_is_not_interacted_with(self):
        def error_window():
            self.scene.active = 9
            self.scene.visible.add(9)
            self.scene.owners[9] = self.scene.handle
            self.scene.root_owners[9] = self.scene.owner
            self.scene.pids[9] = self.scene.dialog_pid
            self.scene.classes[9] = "#32770"
            self.scene.captions[9] = "Расположение недоступно"

        self.scene.on_open = error_window
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.queries, [])
        self.assertEqual(self.scene.writes, [])

    def test_other_direct_system_dialog_prevents_identifying_picker(self):
        def other_dialog():
            self.scene.visible.add(9)
            self.scene.owners[9] = self.scene.owner

        self.scene.on_open = other_dialog
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.queries, [])

    def test_wrong_caption_does_not_read_controls(self):
        self.scene.captions[self.scene.handle] = "Расположение недоступно"
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.queries, [])

    def test_ambiguous_disabled_or_read_only_file_name_field_is_rejected(self):
        for variant in ("duplicate", "disabled", "readonly"):
            with self.subTest(variant=variant), ExitStack() as stack:
                scene = Scene()
                scene.bindings(stack)
                if variant == "duplicate":
                    scene.elements.append(scene.edit)
                elif variant == "disabled":
                    scene.edit.CurrentIsEnabled = False
                else:
                    scene.value.CurrentIsReadOnly = True
                with self.assertRaises(dialog.InputSent):
                    scene.run()
                self.assertEqual(scene.writes, [])

    def test_editor_replaced_while_checking_file_cannot_confirm(self):
        def replace_editor():
            if self.scene.writes:
                self.scene.edit.runtime = (8, 99)

        self.scene.on_trusted = replace_editor
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.writes, [str(FILE)])
        self.assertNotIn("invoke", self.scene.events)

    def test_readback_requires_exact_path(self):
        self.scene.on_set = lambda: setattr(self.scene.value, "CurrentValue", str(FILE) + " ")
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.writes, [str(FILE)])
        self.assertNotIn("invoke", self.scene.events)

    def test_focus_or_cursor_change_after_open_stops_without_writing(self):
        for attribute in ("focus", "pointer", "escaped", "running"):
            with self.subTest(attribute=attribute), ExitStack() as stack:
                scene = Scene()
                scene.bindings(stack)
                value = {"focus": scene.cancel, "pointer": (70, 90), "escaped": True, "running": False}[attribute]
                scene.on_open = lambda: setattr(scene, attribute, value)
                with self.assertRaises(dialog.InputSent):
                    scene.run()
                self.assertEqual(scene.writes, [])

    def test_focus_swap_during_final_comparison_does_not_confirm(self):
        def swap():
            if self.scene.writes:
                self.scene.focus = self.scene.cancel

        self.scene.on_compare = swap
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.writes, [str(FILE)])
        self.assertNotIn("invoke", self.scene.events)

    def test_no_retry_if_opener_value_or_invoke_raises(self):
        def fails():
            raise OSError(str(FILE))

        for action in ("opener", "set", "invoke"):
            with self.subTest(action=action), ExitStack() as stack:
                scene = Scene()
                scene.bindings(stack)
                setattr(scene, "on_open" if action == "opener" else f"on_{action}", fails)
                with self.assertRaises(dialog.InputSent) as raised:
                    scene.run()
                self.assertNotIn(str(FILE), str(raised.exception))
                self.assertEqual(scene.events.count(action), 1)

    def test_late_cancellation_or_cursor_move_blocks_each_action(self):
        for before_invoke in (False, True):
            for attribute, change in (("running", False), ("pointer", (81, 90))):
                with self.subTest(before_invoke=before_invoke, attribute=attribute), ExitStack() as stack:
                    scene = Scene()
                    scene.bindings(stack)

                    def interrupt_value_read():
                        scene.on_read_value = lambda: None
                        setattr(scene, attribute, change)

                    def arm_last_read():
                        if bool(scene.writes) == before_invoke:
                            scene.on_read_value = interrupt_value_read

                    scene.on_compare = arm_last_read
                    with self.assertRaises(dialog.InputSent):
                        scene.run()
                    self.assertEqual(getattr(scene, attribute), change)
                    self.assertEqual(scene.writes, [str(FILE)] if before_invoke else [])
                    self.assertNotIn("invoke", scene.events)

    def test_root_or_child_process_replaced_during_find_blocks_each_action(self):
        for before_invoke in (False, True):
            for changed in ("root", "process"):
                with self.subTest(before_invoke=before_invoke, changed=changed), ExitStack() as stack:
                    scene = Scene(child=True)
                    scene.bindings(stack)

                    def replace_on_button_search(automation_id):
                        if automation_id != "1":
                            return
                        scene.on_find = lambda _: None
                        if changed == "root":
                            scene.root.runtime = (8, 99)
                        else:
                            scene.exe[scene.dialog_pid] = ("same executable", 3)

                    def arm_at_action(event):
                        if event == "input_started" and bool(scene.writes) == before_invoke:
                            scene.on_find = replace_on_button_search

                    scene.on_mark = arm_at_action
                    with self.assertRaises(dialog.InputSent):
                        scene.run()
                    if changed == "root":
                        self.assertEqual(scene.root.runtime, (8, 99))
                    else:
                        self.assertEqual(scene.exe[scene.dialog_pid], ("same executable", 3))
                    self.assertEqual(scene.writes, [str(FILE)] if before_invoke else [])
                    self.assertNotIn("invoke", scene.events)

    def test_dialog_identity_changed_during_focus_comparison_blocks_each_action(self):
        for before_invoke in (False, True):
            for changed in ("root", "process"):
                with self.subTest(before_invoke=before_invoke, changed=changed), ExitStack() as stack:
                    scene = Scene(child=True)
                    scene.bindings(stack)

                    def replace_during_compare():
                        if bool(scene.writes) != before_invoke:
                            return
                        scene.on_compare = lambda: None
                        if changed == "root":
                            scene.root.runtime = (8, 99)
                        else:
                            scene.exe[scene.dialog_pid] = ("same executable", 3)

                    scene.on_compare = replace_during_compare
                    with self.assertRaises(dialog.InputSent):
                        scene.run()
                    if changed == "root":
                        self.assertEqual(scene.root.runtime, (8, 99))
                    else:
                        self.assertEqual(scene.exe[scene.dialog_pid], ("same executable", 3))
                    self.assertEqual(scene.writes, [str(FILE)] if before_invoke else [])
                    self.assertNotIn("invoke", scene.events)

    def test_last_value_read_checks_that_window_owner_and_focus_still_match(self):
        for before_invoke in (False, True):
            for changed in ("owners", "root_owners", "active", "focus"):
                with self.subTest(before_invoke=before_invoke, changed=changed), ExitStack() as stack:
                    scene = Scene()
                    scene.bindings(stack)

                    def interrupt_value_read():
                        scene.on_read_value = lambda: None
                        if changed == "active":
                            scene.active = 94
                        elif changed == "focus":
                            scene.focus = scene.cancel
                        else:
                            getattr(scene, changed)[scene.handle] = 94

                    def arm_last_read():
                        if bool(scene.writes) == before_invoke:
                            scene.on_read_value = interrupt_value_read

                    scene.on_compare = arm_last_read
                    with self.assertRaises(dialog.InputSent):
                        scene.run()
                    self.assertEqual(scene.writes, [str(FILE)] if before_invoke else [])
                    self.assertNotIn("invoke", scene.events)

    def test_editor_value_changed_on_last_pid_check_blocks_confirmation(self):
        def read_pid(hwnd):
            if self.scene.writes and hwnd == self.scene.handle:
                self.scene.value.CurrentValue = "different.txt"
            return self.scene.pids[hwnd]

        with patch.object(dialog, "pid", read_pid), self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.writes, [str(FILE)])
        self.assertNotIn("invoke", self.scene.events)

    def test_closed_picker_waits_for_owner_to_be_reenabled(self):
        for destroyed in (False, True):
            with self.subTest(destroyed=destroyed), ExitStack() as stack:
                scene = Scene(child=True)
                scene.bindings(stack)

                def close_before_unblocking():
                    scene.close()
                    scene.owner_on = False
                    if destroyed:
                        scene.pids.pop(scene.handle)

                def enable_owner(seconds, attempt):
                    if (seconds, attempt) == (2.5, 1):
                        scene.owner_on = True

                scene.on_invoke = close_before_unblocking
                scene.on_poll = enable_owner
                self.assertIsNone(scene.run())
                self.assertEqual(scene.polls[-2:], [(2.5, 0), (2.5, 1)])
                self.assertEqual(scene.events, ["check_file", "opener", "set", "check_file", "invoke"])

    def test_picker_destruction_during_return_identity_check_is_normal(self):
        with ExitStack() as stack:
            scene = Scene(child=True)
            scene.bindings(stack)

            def process_identity(process_id):
                if process_id == scene.dialog_pid and "invoke" in scene.events:
                    scene.pids.pop(scene.handle)
                    raise dialog._PickerError("Процесс завершился")
                return scene.exe[process_id]

            stack.enter_context(patch.object(dialog, "_process_identity", process_identity))
            self.assertIsNone(scene.run())
            self.assertEqual(scene.events, ["check_file", "opener", "set", "check_file", "invoke"])
            self.assertNotIn(scene.handle, scene.pids)

    def test_focus_return_during_enumeration_checks_owner_afterward(self):
        for changed in ("none", "stop", "cursor", "title"):
            with self.subTest(changed=changed), ExitStack() as stack:
                scene = Scene()
                scene.bindings(stack)
                owned_dialogs = dialog._owned_dialogs

                def close_before_returning_focus():
                    scene.close()
                    scene.active = scene.handle

                def enumerate_with_focus_change(owner):
                    handles = owned_dialogs(owner)
                    if "invoke" in scene.events:
                        scene.active = scene.owner
                        if changed == "stop":
                            scene.running = False
                        elif changed == "cursor":
                            scene.pointer = (81, 90)
                        elif changed == "title":
                            scene.captions[scene.owner] = "Другое окно"
                    return handles

                scene.on_invoke = close_before_returning_focus
                stack.enter_context(patch.object(dialog, "_owned_dialogs", enumerate_with_focus_change))
                if changed == "none":
                    self.assertIsNone(scene.run())
                else:
                    with self.assertRaises(dialog.InputSent):
                        scene.run()
                self.assertEqual(scene.verifications[-1], (scene.owner, True))
                self.assertEqual(scene.events, ["check_file", "opener", "set", "check_file", "invoke"])

    def test_return_checks_focus_and_enabled_state_after_owner_verification(self):
        for changed in ("focus", "enabled"):
            with self.subTest(changed=changed), ExitStack() as stack:
                scene = Scene()
                scene.bindings(stack)
                verify = scene.window.verify

                def verify_then_change(*, active=True):
                    verify(active=active)
                    if active and "invoke" in scene.events:
                        if changed == "focus":
                            scene.active = 94
                        else:
                            scene.owner_on = False

                scene.window.verify = verify_then_change
                with self.assertRaises(dialog.InputSent):
                    scene.run()
                self.assertEqual(scene.events, ["check_file", "opener", "set", "check_file", "invoke"])
                self.assertEqual(scene.polls[-1], (2.5, 0 if changed == "focus" else 2))

    def test_owner_remains_disabled_until_return_timeout_without_retry(self):
        def close_without_unblocking():
            self.scene.close()
            self.scene.owner_on = False

        self.scene.on_invoke = close_without_unblocking
        with self.assertRaisesRegex(dialog.InputSent, "Возврат к исходному окну не подтверждён"):
            self.scene.run()
        self.assertEqual(self.scene.polls[-3:], [(2.5, 0), (2.5, 1), (2.5, 2)])
        self.assertEqual(self.scene.events, ["check_file", "opener", "set", "check_file", "invoke"])

    def test_owner_wait_rejects_replacement_foreign_dialog_focus_and_stop(self):
        for changed in ("root", "process", "owner", "new_dialog", "foreground", "stop", "escape", "cursor"):
            with self.subTest(changed=changed), ExitStack() as stack:
                scene = Scene(child=True)
                scene.bindings(stack)

                def close_before_unblocking():
                    scene.close()
                    scene.owner_on = False

                def interfere_after_close(seconds, attempt):
                    if (seconds, attempt) != (2.5, 1):
                        return
                    scene.owner_on = True
                    if changed == "root":
                        scene.root.runtime = (8, 99)
                    elif changed == "process":
                        scene.exe[scene.dialog_pid] = ("same executable", 3)
                    elif changed == "owner":
                        scene.owners[scene.handle] = 94
                    elif changed == "new_dialog":
                        scene.owners[9] = scene.owner
                        scene.visible.add(9)
                    elif changed == "foreground":
                        scene.active = 94
                    elif changed == "stop":
                        scene.running = False
                    elif changed == "escape":
                        scene.escaped = True
                    else:
                        scene.pointer = (81, 90)

                scene.on_invoke = close_before_unblocking
                scene.on_poll = interfere_after_close
                with self.assertRaises(dialog.InputSent):
                    scene.run()
                self.assertEqual(scene.polls[-2:], [(2.5, 0), (2.5, 1)])
                self.assertEqual(scene.events, ["check_file", "opener", "set", "check_file", "invoke"])
                self.assertEqual(scene.writes, [str(FILE)])

    def test_open_button_invoked_once_if_dialog_does_not_close(self):
        self.scene.on_invoke = lambda: None
        with self.assertRaises(dialog.InputSent):
            self.scene.run()
        self.assertEqual(self.scene.events.count("invoke"), 1)
        self.assertEqual(self.scene.writes, [str(FILE)])


class ProcessSnapshotTests(unittest.TestCase):
    def test_win32_snapshot_reads_direct_parent_and_releases_handle(self):
        calls = []

        def snapshot(flags, process_id):
            self.assertEqual((flags, process_id), (2, 0))
            return 91

        def entry(handle, pointer, process_id, parent):
            self.assertEqual(handle, 91)
            row = cast(pointer, POINTER(dialog._ProcessEntry)).contents
            self.assertGreater(row.size, 0)
            row.pid = process_id
            row.parent = parent
            return True

        kernel = SimpleNamespace(CreateToolhelp32Snapshot=snapshot, CloseHandle=calls.append,
                                 Process32FirstW=lambda handle, row: entry(handle, row, 40, 30),
                                 Process32NextW=lambda handle, row: entry(handle, row, 41, 40))
        with patch.object(dialog, "kernel", kernel):
            self.assertEqual(dialog._parent_pid(41), 40)
        self.assertEqual(calls, [91])
