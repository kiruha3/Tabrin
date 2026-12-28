from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from . import sky_select


CAPTION = "Синтетическая форма"
BEFORE = "Первое"
DESIRED = "Второе"


@dataclass(frozen=True)
class Item:
    runtime: tuple = (10, 1)
    role: str = "combobox"
    label: str = "Категория"
    public: str = "Категория"
    state: str = "collapsed"
    rect: tuple = (10, 20, 70, 46)
    review: bool = False
    fingerprint: bytes = b""


class InputSent(RuntimeError):
    input_sent = True


class Accessible:
    field_documents = None

    def __init__(self, world):
        self.world = world

    def documents(self, window):
        return self.world.documents

    def context_key(self, caption):
        return caption


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def fingerprint(value):
    return sha256(value.encode("utf-8")).digest()


class Element:
    def __init__(self, name, control_type, runtime, *, parent=None):
        self.CurrentName = name
        self.CurrentControlType = control_type
        self.CurrentProcessId = 50
        self.CurrentIsEnabled = True
        self.CurrentIsOffscreen = False
        self.CurrentIsPassword = False
        self.runtime = runtime
        self.parent = parent
        self.patterns = {}
        self.rect = (10, 20, 70, 46)

    def GetRuntimeId(self):
        return self.runtime

    def GetCurrentPattern(self, pattern_id):
        return self.patterns.get(pattern_id)


class Expansion:
    def __init__(self, world):
        self.world = world
        self.CurrentExpandCollapseState = 0

    def QueryInterface(self, interface):
        return self

    def Expand(self):
        self.world.record("expand")
        self.CurrentExpandCollapseState = 1
        self.world.after_expand()

    def Collapse(self):
        self.world.record("collapse")
        self.CurrentExpandCollapseState = 0
        self.world.after_collapse()


class Selection:
    def __init__(self, world, option):
        self.world = world
        self.option = option
        self.selected = None

    @property
    def CurrentIsSelected(self):
        return self.world.value == self.option.CurrentName if self.selected is None else self.selected

    def QueryInterface(self, interface):
        return self

    def Select(self):
        self.world.record("select")
        self.world.selected_runtime = self.option.runtime
        if self.world.apply_value:
            self.world.value = self.option.CurrentName
        if self.world.auto_close:
            self.world.expansion.CurrentExpandCollapseState = 0
        self.world.after_select()


class Scenario:
    def __init__(self):
        self.caption = CAPTION
        self.documents = ((10,),)
        self.active = True
        self.covered = False
        self.locked = False
        self.value = BEFORE
        self.combo = Element("Категория", 50003, (10, 1))
        self.expansion = Expansion(self)
        self.combo.patterns[1] = self.expansion
        self.combo.FindAll = self.find_options
        self.focus = self.combo
        self.actions = []
        self.hits = []
        self.marks = []
        self.queries = []
        self.native_points = []
        self.popup_hit = 70
        self.popup_root = 71
        self.popup_owner = 7
        self.popup_root_owner = 7
        self.popup_rect = (7, 45, 80, 90)
        self.popup_visible = True
        self.popup_pids = {70: 50, 71: 50}
        self.popup_open = False
        self.on_popup_hit = lambda: self.popup_hit
        self.apply_value = True
        self.auto_close = False
        self.selected_runtime = None
        self.entries = lambda: [(self.combo, self.item())]
        self.after_expand = lambda: None
        self.after_select = lambda: None
        self.after_collapse = lambda: None
        self.verify_option = lambda: None
        self.verify_combo = lambda: None
        self.options = [self.option(DESIRED), self.option("Второе с уточнением", (10, 8))]
        self.source = Accessible(self)
        self.window = SimpleNamespace(verify=self.verify_window, hwnd=7, pid=50)
        self.uia = SimpleNamespace(
            ExpandCollapseState_Collapsed=0, ExpandCollapseState_Expanded=1,
            UIA_ComboBoxControlTypeId=50003, UIA_EditControlTypeId=50004,
            UIA_ListItemControlTypeId=50007, UIA_ListControlTypeId=50008,
            UIA_ControlTypePropertyId=30003, TreeScope_Descendants=4,
            UIA_ExpandCollapsePatternId=1, IUIAutomationExpandCollapsePattern=101,
            UIA_SelectionItemPatternId=2, IUIAutomationSelectionItemPattern=102,
        )

    def item(self):
        return Item(rect=self.combo.rect, state={0: "collapsed", 1: "expanded"}.get(
            self.expansion.CurrentExpandCollapseState, ""), fingerprint=fingerprint(self.value))

    def option(self, name, runtime=(10, 7), *, parent=None):
        option = Element(name, 50007, runtime, parent=parent or self.combo)
        option.rect = (10, 50, 70, 74)
        option.patterns[2] = Selection(self, option)
        return option

    def find_options(self, scope, condition):
        self.queries.append((scope, condition))
        matches = self.options.copy()
        return SimpleNamespace(Length=len(matches), GetElement=matches.__getitem__)

    def verify_window(self):
        require(self.locked, "Проверка вне блокировки")

    @contextmanager
    def native_input(self):
        require(not self.locked, "Повторная блокировка")
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def control(self, hwnd, element, role):
        def verify(x, y):
            require(self.locked and hwnd == self.window.hwnd, "Ошибка привязки окна")
            self.hits.append((element.runtime, x, y))
            require(not self.covered, "Окно перекрыто")
            if role == "option":
                self.verify_option()
            else:
                self.verify_combo()

        return SimpleNamespace(runtime=element.runtime, pid=element.CurrentProcessId,
                               rect=element.rect, verify=verify)

    def hit_window(self, point):
        self.native_points.append((point.x, point.y))
        return self.on_popup_hit() if self.popup_open else self.window.hwnd

    def ancestor(self, hwnd, kind):
        if kind == 2:
            return self.popup_root if hwnd == self.popup_hit else hwnd
        return self.popup_root_owner if hwnd == self.popup_root else None

    def record(self, action):
        require(self.locked, "Действие вне блокировки")
        self.actions.append(action)

    def modules(self):
        return {
            "desktop.sky_controls": SimpleNamespace(
                Accessible=Accessible, controls=lambda *args: self.entries(),
                fingerprint=fingerprint, middle=lambda box: ((box[0]+box[2])//2, (box[1]+box[3])//2),
                value_of=lambda element: SimpleNamespace(CurrentValue=self.value),
            ),
            "desktop.window": SimpleNamespace(pid=lambda hwnd: self.popup_pids.get(hwnd, 0)),
            "desktop.win_ui": SimpleNamespace(
                Control=SimpleNamespace(from_element=self.control), InputSent=InputSent,
                NativeInput=self.native_input, require=require, title=lambda hwnd: self.caption,
                bounds=lambda element: element.rect, frame_rect=lambda hwnd: self.popup_rect,
                user=SimpleNamespace(
                    WindowFromPoint=self.hit_window, GetAncestor=self.ancestor,
                    GetWindow=lambda hwnd, kind: self.popup_owner if hwnd == self.popup_root and kind == 4 else None,
                    IsWindowVisible=lambda hwnd: self.popup_visible and hwnd == self.popup_root,
                ),
                uia=self.uia, wait_for=self.wait_for, automation=SimpleNamespace(
                    GetFocusedElement=lambda: self.focus,
                    CreatePropertyCondition=lambda prop, val: (prop, val),
                    RawViewWalker=SimpleNamespace(GetParentElement=lambda element: element.parent),
                ),
            ),
        }

    @staticmethod
    def wait_for(check, reason, seconds):
        for _ in range(3):
            value = check()
            if value:
                return value
        raise RuntimeError(reason)


class SelectOptionTests(unittest.TestCase):
    def setUp(self):
        self.scenario = Scenario()

    def select(self, text=DESIRED, *, selected=None, source=None):
        scenario = self.scenario
        with (
            patch.dict(sys.modules, scenario.modules()),
            patch.object(sky_select, "mark", side_effect=scenario.marks.append),
        ):
            return sky_select.select_option(scenario.window, lambda: scenario.active,
                                            scenario.source if source is None else source,
                                            scenario.item() if selected is None else selected,
                                            text, CAPTION)

    def test_expands_selects_exact_option_and_restores_collapsed_state(self):
        scenario = self.scenario
        self.assertEqual(self.select(), {"source": "uia_select", "changed": True})
        self.assertEqual(scenario.value, DESIRED)
        self.assertEqual(scenario.selected_runtime, (10, 7))
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])
        self.assertEqual(scenario.marks, ["input_started", "input"] * 3)
        self.assertEqual(scenario.hits, [((10, 1), 40, 33), ((10, 7), 40, 62), ((10, 1), 40, 33)])
        self.assertTrue(all(query == (4, (30003, 50007)) for query in scenario.queries))
        self.assertFalse(scenario.locked)

    def test_edge_focus_path_from_address_to_old_item_requested_item_and_combo(self):
        scenario = self.scenario
        scenario.focus = Element("Адресная строка", 50004, (30,))
        popup = Element("Список", 50008, (10, 4), parent=scenario.combo)
        old = scenario.option(BEFORE, (10, 6), parent=popup)
        wanted = scenario.option(DESIRED, parent=popup)
        scenario.options = [old, wanted]
        scenario.after_expand = lambda: setattr(scenario, "focus", old)
        scenario.after_select = lambda: setattr(scenario, "focus", wanted)
        scenario.after_collapse = lambda: setattr(scenario, "focus", scenario.combo)

        self.assertEqual(self.select(), {"source": "uia_select", "changed": True})
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])
        self.assertEqual(scenario.selected_runtime, wanted.runtime)

    def test_expand_focus_can_arrive_before_the_expanded_state(self):
        scenario = self.scenario
        old = scenario.option(BEFORE, (10, 6))
        scenario.options.append(old)
        find = scenario.combo.FindAll

        def expand_focus():
            scenario.expansion.CurrentExpandCollapseState = 0
            scenario.focus = old

        def read_options(scope, condition):
            scenario.expansion.CurrentExpandCollapseState = 1
            return find(scope, condition)

        scenario.after_expand = expand_focus
        scenario.combo.FindAll = read_options
        self.assertTrue(self.select()["changed"])
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])

    def test_expand_can_focus_the_combo_or_the_unique_requested_item(self):
        for target in ("combo", "wanted"):
            with self.subTest(target=target):
                scenario = self.scenario = Scenario()
                scenario.focus = Element("Адресная строка", 50004, (30,))
                focused = scenario.combo if target == "combo" else scenario.options[0]
                scenario.after_expand = lambda: setattr(scenario, "focus", focused)
                self.assertTrue(self.select()["changed"])
                self.assertEqual(scenario.actions, ["expand", "select", "collapse"])

    def test_collapse_can_focus_the_previously_confirmed_child(self):
        scenario = self.scenario
        old = scenario.option(BEFORE, (10, 6))
        wanted = scenario.options[0]
        scenario.options.append(old)
        scenario.after_select = lambda: setattr(scenario, "focus", wanted)

        def collapse_focus():
            old.CurrentIsOffscreen = True
            scenario.focus = old

        scenario.after_collapse = collapse_focus
        self.assertTrue(self.select()["changed"])
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])

    def test_expand_rejects_another_list_and_an_unconfirmed_previous_item(self):
        for reason in ("foreign", "unselected", "ambiguous", "unrelated"):
            with self.subTest(reason=reason):
                scenario = self.scenario = Scenario()
                other_combo = Element("Другой список", 50003, (90,), parent=scenario.combo)
                old = scenario.option(BEFORE if reason != "unrelated" else "Третье", (10, 6),
                                      parent=other_combo if reason == "foreign" else None)
                scenario.options.append(old)
                if reason == "unselected":
                    old.patterns[2].selected = False
                if reason == "ambiguous":
                    scenario.options.append(scenario.option(BEFORE, (10, 11)))
                scenario.after_expand = lambda: setattr(scenario, "focus", old)

                with self.assertRaises(InputSent):
                    self.select()

                self.assertEqual(scenario.actions, ["expand"])

    def test_focus_must_stay_on_the_adopted_item_until_the_next_mutation(self):
        scenario = self.scenario
        old = scenario.option(BEFORE, (10, 6))
        scenario.options.append(old)
        scenario.after_expand = lambda: setattr(scenario, "focus", old)
        scenario.verify_option = lambda: setattr(scenario, "focus", scenario.options[0])

        with self.assertRaises(InputSent):
            self.select()

        self.assertEqual(scenario.actions, ["expand"])

    def test_cannot_return_to_original_unrelated_focus_after_adopting_an_item(self):
        scenario = self.scenario
        address = Element("Адресная строка", 50004, (30,))
        old = scenario.option(BEFORE, (10, 6))
        scenario.options.append(old)
        scenario.focus = address
        scenario.after_expand = lambda: setattr(scenario, "focus", old)
        scenario.after_select = lambda: setattr(scenario, "focus", address)

        with self.assertRaises(InputSent):
            self.select()

        self.assertEqual(scenario.actions, ["expand", "select"])

    def test_select_and_collapse_reject_unrelated_focus_without_replaying(self):
        for phase in ("select", "collapse"):
            with self.subTest(phase=phase):
                scenario = self.scenario = Scenario()
                foreign = Element("Адресная строка", 50004, (30,))
                setattr(scenario, f"after_{phase}", lambda: setattr(scenario, "focus", foreign))

                with self.assertRaises(InputSent):
                    self.select()

                expected = ["expand", "select"]
                if phase == "collapse":
                    expected.append("collapse")
                self.assertEqual(scenario.actions, expected)

    def test_select_accepts_the_same_process_popup_owned_by_the_bound_window(self):
        scenario = self.scenario
        scenario.popup_open = True
        scenario.verify_option = lambda: self.fail("Generic UIA hit testing was used for the native popup")

        self.assertEqual(self.select(), {"source": "uia_select", "changed": True})
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])
        self.assertEqual(scenario.hits, [((10, 1), 40, 33), ((10, 1), 40, 33)])
        self.assertEqual(scenario.native_points, [(40, 62)] * 4)

    def test_select_rejects_foreign_popup_and_a_point_outside_approved_bounds(self):
        cases = (
            ("popup_owner", 702),
            ("popup_root_owner", 702),
            ("popup_pids", {70: 50, 71: 80}),
            ("popup_pids", {70: 80, 71: 50}),
            ("popup_visible", False),
            ("popup_rect", (45, 45, 80, 90)),
            ("popup_rect", (30, 45, 80, 90)),
        )
        for attr, value in cases:
            with self.subTest(attr=attr, value=value):
                scenario = self.scenario = Scenario()
                scenario.popup_open = True
                setattr(scenario, attr, value)
                with self.assertRaises(InputSent):
                    self.select()
                self.assertEqual(scenario.actions, ["expand"])

    def test_select_stops_if_popup_hit_changes_during_verification(self):
        for unchanged_reads in (1, 2, 3):
            with self.subTest(unchanged_reads=unchanged_reads):
                scenario = self.scenario = Scenario()
                scenario.popup_open = True
                hits = iter([scenario.popup_hit] * unchanged_reads + [999])
                scenario.on_popup_hit = lambda: next(hits)

                with self.assertRaises(InputSent):
                    self.select()

                self.assertEqual(scenario.actions, ["expand"])

    def test_final_popup_hit_cannot_hide_a_document_change_or_cancellation(self):
        for hit_number in (3, 4):
            for attr, replacement in (("documents", ((11,),)), ("active", False)):
                with self.subTest(hit_number=hit_number, attr=attr):
                    scenario = self.scenario = Scenario()
                    scenario.popup_open = True

                    def popup_hit():
                        if len(scenario.native_points) == hit_number:
                            setattr(scenario, attr, replacement)
                        return scenario.popup_hit

                    scenario.on_popup_hit = popup_hit
                    with self.assertRaises(InputSent):
                        self.select()

                    self.assertEqual(len(scenario.native_points), hit_number)
                    self.assertEqual(scenario.actions, ["expand"])

    def test_final_popup_hit_cannot_hide_or_replace_the_selection_candidate(self):
        for hit_number in (3, 4):
            with self.subTest(hit_number=hit_number):
                scenario = self.scenario = Scenario()
                scenario.popup_open = True
                old = scenario.options[0]
                replacement = scenario.option(DESIRED, (10, 99))

                def popup_hit():
                    if len(scenario.native_points) == hit_number:
                        old.CurrentIsOffscreen = True
                        scenario.options.append(replacement)
                    return scenario.popup_hit

                scenario.on_popup_hit = popup_hit
                with self.assertRaises(InputSent):
                    self.select()

                self.assertEqual(len(scenario.native_points), hit_number)
                self.assertEqual(scenario.actions, ["expand"])

    def test_select_uses_the_fresh_provider_for_the_same_runtime_after_popup_hit(self):
        scenario = self.scenario
        scenario.popup_open = True
        old = scenario.options[0]
        fresh = scenario.option(DESIRED, old.runtime)
        selected_providers = []
        select = fresh.patterns[2].Select

        def fresh_select():
            selected_providers.append(fresh)
            select()

        fresh.patterns[2].Select = fresh_select

        def popup_hit():
            if len(scenario.native_points) == 3:
                scenario.options[0] = fresh
            return scenario.popup_hit

        scenario.on_popup_hit = popup_hit
        self.assertTrue(self.select()["changed"])
        self.assertEqual(selected_providers, [fresh])

    def test_original_focused_foreign_list_or_item_allows_expand_but_blocks_select(self):
        for role in ("combo", "list", "item"):
            with self.subTest(role=role):
                scenario = self.scenario = Scenario()
                foreign_combo = Element("Другой список", 50003, (90,))
                foreign_list = Element("Чужое меню", 50008, (91,), parent=foreign_combo)
                foreign_item = scenario.option(BEFORE, (92,), parent=foreign_list)
                scenario.focus = {"combo": foreign_combo, "list": foreign_list, "item": foreign_item}[role]

                with self.assertRaises(InputSent):
                    self.select()

                self.assertEqual(scenario.actions, ["expand"])

    def test_popup_owner_and_frame_are_rechecked_after_fresh_option_read(self):
        for attr, replacement in (("popup_owner", 999), ("popup_root_owner", 999),
                                  ("popup_rect", (8, 45, 80, 90))):
            with self.subTest(attr=attr):
                scenario = self.scenario = Scenario()
                scenario.popup_open = True
                find_options = scenario.combo.FindAll

                def popup_changes(scope, condition):
                    if len(scenario.queries) == 1:
                        setattr(scenario, attr, replacement)
                    return find_options(scope, condition)

                scenario.combo.FindAll = popup_changes
                with self.assertRaises(InputSent):
                    self.select()

                self.assertEqual(len(scenario.native_points), 4)
                self.assertEqual(scenario.actions, ["expand"])

    def test_select_detects_a_foreign_hit_after_reading_current_options(self):
        scenario = self.scenario
        scenario.popup_open = True
        owner = scenario.popup_owner
        rect = scenario.popup_rect
        find_options = scenario.combo.FindAll

        def popup_is_covered(scope, condition):
            result = find_options(scope, condition)
            if len(scenario.queries) == 2:
                scenario.on_popup_hit = lambda: 999
            return result

        scenario.combo.FindAll = popup_is_covered
        with self.assertRaises(InputSent):
            self.select()

        self.assertEqual(scenario.popup_owner, owner)
        self.assertEqual(scenario.popup_rect, rect)
        self.assertEqual(scenario.native_points, [(40, 62)] * 4)
        self.assertEqual(scenario.actions, ["expand"])

    def test_focus_in_foreign_combobox_editor_blocks_select(self):
        scenario = self.scenario
        foreign_combo = Element("Другой список", 50003, (90,))
        wrapper = Element("Контейнер", 50026, (91,), parent=foreign_combo)
        scenario.focus = Element("Редактор", 50004, (92,), parent=wrapper)

        with self.assertRaises(InputSent):
            self.select()

        self.assertEqual(scenario.actions, ["expand"])

    def test_editor_focus_in_bound_combobox_allows_select(self):
        scenario = self.scenario
        scenario.focus = Element("Редактор", 50004, (92,), parent=scenario.combo)

        self.assertTrue(self.select()["changed"])
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])

    def test_document_change_during_control_verify_blocks_expand_or_collapse(self):
        for phase in ("expand", "collapse"):
            with self.subTest(phase=phase):
                scenario = self.scenario = Scenario()

                def change_document():
                    if phase == "expand" or scenario.value == DESIRED:
                        scenario.documents = ((11,),)

                scenario.verify_combo = change_document
                with self.assertRaises(RuntimeError) as error:
                    self.select()

                if phase == "expand":
                    self.assertNotIsInstance(error.exception, InputSent)
                    self.assertEqual(scenario.actions, [])
                else:
                    self.assertIsInstance(error.exception, InputSent)
                    self.assertEqual(scenario.actions, ["expand", "select"])

    def test_unknown_observed_state_uses_the_current_uia_pattern(self):
        scenario = self.scenario
        scenario.entries = lambda: [(scenario.combo, replace(scenario.item(), state=""))]
        self.assertTrue(self.select(selected=replace(scenario.item(), state=""))["changed"])
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])

    def test_equal_current_value_is_a_no_op(self):
        scenario = self.scenario
        scenario.value = DESIRED
        scenario.options = []
        self.assertEqual(self.select(), {"source": "uia_select", "changed": False})
        self.assertEqual(scenario.actions, [])
        self.assertEqual(scenario.marks, [])
        self.assertEqual(scenario.queries, [])

    def test_respects_already_open_list_and_provider_auto_close(self):
        for before, auto_close, expected in ((1, False, ["select"]), (0, True, ["expand", "select"])):
            with self.subTest(state=before):
                self.scenario = Scenario()
                self.scenario.expansion.CurrentExpandCollapseState = before
                self.scenario.auto_close = auto_close
                self.assertTrue(self.select()["changed"])
                self.assertEqual(self.scenario.actions, expected)

    def test_rejects_review_hidden_labels_other_roles_and_private_adapter(self):
        scenario = self.scenario
        for changes in (dict(review=True), dict(public="Другая подпись"), dict(role="textbox")):
            with self.subTest(changes=changes), self.assertRaises(RuntimeError):
                self.select(selected=replace(scenario.item(), **changes))

        class Derived(Accessible):
            pass

        with self.assertRaises(RuntimeError):
            self.select(source=Derived(scenario))
        self.assertEqual(scenario.actions, [])

    def test_initial_state_value_documents_and_occlusion_are_checked(self):
        scenario = self.scenario
        for selected in (replace(scenario.item(), state="expanded"), replace(scenario.item(), fingerprint=b"")):
            with self.subTest(selected=selected), self.assertRaises(RuntimeError) as error:
                self.select(selected=selected)
            self.assertNotIsInstance(error.exception, InputSent)
        scenario.source.field_documents = ((99,),)
        with self.assertRaisesRegex(RuntimeError, "документ"):
            self.select()
        scenario.source.field_documents = None
        scenario.covered = True
        with self.assertRaisesRegex(RuntimeError, "перекрыто"):
            self.select()
        self.assertEqual(scenario.actions, [])
        self.assertEqual(scenario.marks, [])

    def test_uses_the_fresh_combobox_geometry(self):
        scenario = self.scenario
        selected = scenario.item()
        scenario.combo.rect = (100, 100, 140, 120)
        self.assertTrue(self.select(selected=selected)["changed"])
        self.assertEqual(scenario.hits[0], ((10, 1), 120, 110))

    def test_duplicate_runtime_in_controls_is_rejected(self):
        scenario = self.scenario
        scenario.entries = lambda: [(scenario.combo, scenario.item())] * 2
        with self.assertRaisesRegex(RuntimeError, "списка изменился"):
            self.select()
        self.assertEqual(scenario.actions, [])

    def test_choice_is_exact_and_ignores_offscreen_and_nested_foreign_options(self):
        scenario = self.scenario
        hidden = scenario.option(DESIRED, (10, 8))
        hidden.CurrentIsOffscreen = True
        other_combo = Element("Другой список", 50003, (10, 9), parent=scenario.combo)
        foreign = scenario.option(DESIRED, (10, 10), parent=other_combo)
        scenario.options = [hidden, foreign, scenario.option(DESIRED)]
        self.assertTrue(self.select()["changed"])
        self.assertEqual(scenario.selected_runtime, (10, 7))

        self.scenario = Scenario()
        self.scenario.expansion.CurrentExpandCollapseState = 1
        with self.assertRaisesRegex(RuntimeError, "не найден"):
            self.select(text=DESIRED.lower())
        self.assertEqual(self.scenario.actions, [])

    def test_zero_or_two_visible_exact_matches_abort_without_selecting(self):
        for count in (0, 2):
            with self.subTest(count=count):
                scenario = self.scenario = Scenario()
                scenario.options = [scenario.option(DESIRED, (10, 7 + index)) for index in range(count)]
                if scenario.options:
                    scenario.options[-1].CurrentIsEnabled = False
                with self.assertRaises(InputSent):
                    self.select()
                self.assertEqual(scenario.actions, ["expand"])

    def test_replaced_option_with_the_same_name_is_rejected(self):
        scenario = self.scenario
        find = scenario.combo.FindAll

        def replaced(scope, condition):
            result = find(scope, condition)
            scenario.options = [scenario.option(DESIRED, (10, 99))]
            return result

        scenario.combo.FindAll = replaced
        with self.assertRaises(InputSent):
            self.select()
        self.assertEqual(scenario.actions, ["expand"])

    def test_cancel_focus_document_caption_and_value_changes_after_expand_stop_selection(self):
        cases = (
            ("active", False),
            ("focus", Element("Другое поле", 50004, (10, 99))),
            ("documents", ((11,),)),
            ("caption", "Другое окно"),
            ("value", "Постороннее значение"),
        )
        for field, update in cases:
            with self.subTest(field=field):
                scenario = self.scenario = Scenario()
                scenario.after_expand = lambda: setattr(scenario, field, update)
                with self.assertRaises(InputSent):
                    self.select()
                self.assertEqual(scenario.actions, ["expand"])

    def test_checks_previous_value_again_after_option_hit_verification(self):
        scenario = self.scenario
        scenario.verify_option = lambda: setattr(scenario, "value", "Ручное изменение")
        with self.assertRaises(InputSent):
            self.select()
        self.assertEqual(scenario.actions, ["expand"])

    def test_new_visible_duplicate_during_option_verification_stops_selection(self):
        scenario = self.scenario
        scenario.verify_option = lambda: scenario.options.append(scenario.option(DESIRED, (10, 99)))
        with self.assertRaises(InputSent):
            self.select()
        self.assertEqual(scenario.actions, ["expand"])

    def test_provider_error_after_select_does_not_repeat_or_collapse(self):
        scenario = self.scenario

        def fail():
            raise OSError("SYNTHETIC_VALUE")

        scenario.after_select = fail
        with self.assertRaises(InputSent) as error:
            self.select()
        self.assertNotIn("SYNTHETIC_VALUE", str(error.exception))
        self.assertEqual(scenario.value, DESIRED)
        self.assertEqual(scenario.actions, ["expand", "select"])
        self.assertEqual(scenario.marks, ["input_started", "input", "input_started"])
        self.assertFalse(scenario.locked)

    def test_unconfirmed_selection_and_unconfirmed_collapse_are_not_retried(self):
        scenario = self.scenario
        scenario.apply_value = False
        with self.assertRaises(InputSent):
            self.select()
        self.assertEqual(scenario.actions, ["expand", "select"])

        scenario = self.scenario = Scenario()
        scenario.after_collapse = lambda: setattr(scenario.expansion, "CurrentExpandCollapseState", 1)
        with self.assertRaises(InputSent):
            self.select()
        self.assertEqual(scenario.actions, ["expand", "select", "collapse"])

    def test_missing_patterns_fail_without_fallback(self):
        scenario = self.scenario
        scenario.combo.patterns.clear()
        with self.assertRaisesRegex(RuntimeError, "не поддерживает"):
            self.select()
        self.assertEqual(scenario.actions, [])

        scenario = self.scenario = Scenario()
        scenario.options[0].patterns.clear()
        with self.assertRaises(InputSent):
            self.select()
        self.assertEqual(scenario.actions, ["expand"])


if __name__ == "__main__":
    unittest.main()
