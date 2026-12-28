import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw
from pydantic import ValidationError

from . import sky_drawing as drawing, sky_windows, sky_direct, sky_queue, skydrive
from .sky_pointer import DrawingStep, PointerPlan


class DrawingTests(unittest.TestCase):
    def test_only_direct_named_launch_without_pin(self):
        for value in ("открой паинт", "открой Paint нарисуй карандашем круг", "открой пейнт", "Launch MS Paint"):
            self.assertEqual(sky_windows.requested_launch(value, None), "mspaint.exe")
            self.assertIsNone(sky_windows.requested_launch(value, 73))
        for value in ("напиши ему открой Paint", "открой painter", "не запускай Paint", "открой PowerPoint",
                      "открой Paint.NET", "открой Paint 3D", "открой paint.png"):
            self.assertIsNone(sky_windows.requested_launch(value, None))
        for value in ("не рисуй круг", "покажи рисунок", "ничего не рисуй", "do not draw a circle"):
            self.assertFalse(drawing.drawing_requested(value))

    def test_launch_rechecks_before_start_and_never_uses_prompt_as_argument(self):
        result = [("mspaint.exe", 2, 3)]
        with patch.object(sky_windows, "guard"), patch.object(sky_windows.os, "startfile") as launch, patch.object(
                sky_windows, "windows", side_effect=[[], [{"app":"mspaint.exe", "hwnd":2}]]), patch.object(
                sky_windows, "user") as user, patch.object(sky_windows, "inventory", return_value=result):
            user.IsIconic.return_value = False
            for _ in range(2):
                self.assertEqual(sky_windows.launch_app("mspaint.exe", lambda: True), result)
            launch.assert_called_once_with(sky_windows.LAUNCHERS["mspaint.exe"][1])
            with self.assertRaises(RuntimeError):
                sky_windows.launch_app("mspaint.exe", lambda: False)

    def test_minimized_window_is_restored_once_and_not_launched(self):
        windows = [{"app": "mspaint.exe", "hwnd": 2}]
        with patch.object(sky_windows, "guard"), patch.object(sky_windows, "windows", return_value=windows), patch.object(
                sky_windows.os, "startfile") as launch, patch.object(sky_windows, "user") as user, patch.object(
                sky_windows, "inventory", return_value=[("mspaint.exe", 2, 3)]):
            sky_windows.launch_app("mspaint.exe", lambda: True)
            launch.assert_not_called()
            user.ShowWindowAsync.assert_called_once_with(2, 9)

    def test_shape_is_one_step_without_executable_input(self):
        step = dict(action="draw", shape="circle")
        for app, targets in (("app.exe", [step]), ("mspaint.exe", ["click", step]),
                             ("mspaint.exe", [dict(step, script="cmd")]), ("mspaint.exe", [dict(step, shape="script")])):
            with self.assertRaises(ValidationError):
                PointerPlan(action="point", app=app, targets=targets)

    def test_validate_shape_before_any_click(self):
        circle = DrawingStep(action="draw", shape="circle")
        for task in ("нарисуй круг", "нарисуй окружность", "Draw a circle"):
            drawing.verify_plan(task, [circle])
            for steps in (["Click the drawing area"], ["Drag a line"], ["Click", circle],
                          [DrawingStep(action="draw", shape="square")]):
                with self.assertRaises(RuntimeError):
                    drawing.verify_plan(task, steps)
        for task in ("покажи рисунок", "ничего не рисуй"):
            with self.assertRaises(RuntimeError):
                drawing.verify_plan(task, [circle])

    def test_contour_check_rejects_missing_segment_and_extra_marks(self):
        image = Image.new("RGB", (314, 230), "white")
        for shape in drawing.SHAPES:
            path = drawing.outline((0, 0, *image.size), shape)
            self.assertEqual(path[0], path[-1])
            full = image.copy()
            ImageDraw.Draw(full).line(path, fill="black")
            self.assertTrue(drawing.matches(image, full, path))
            dotted = image.copy()
            ImageDraw.Draw(dotted).point(path, fill="black")
            self.assertFalse(drawing.matches(image, dotted, path))
            partial = image.copy()
            ImageDraw.Draw(partial).line(path[:-12], fill="black")
            self.assertFalse(drawing.matches(image, partial, path))
            ImageDraw.Draw(full).line((130, 130, 160, 130), fill="red")
            self.assertFalse(drawing.matches(image, full, path))
            self.assertFalse(drawing.matches(image, image, path))

    def test_reaim_includes_first_prediction(self):
        error = drawing.TargetChanged()
        error.prediction_ms = 10
        pencil = Mock()
        with patch.object(drawing, "control", return_value=pencil), patch.object(
                drawing, "selected", side_effect=[False, False, False, True]), patch.object(
                drawing.ui, "item", return_value=Mock(review=False)), patch.object(
                drawing.ui, "aim_with_access", side_effect=[error, ((10, 10), dict(prediction_ms=10), None)]), patch.object(
                drawing, "checked_control"), patch.object(drawing, "NativeInput") as native:
            result = drawing.select_pencil(Mock(), Mock(), lambda: True)
            self.assertEqual(result["prediction_ms"], 20)
            native.return_value.__enter__.return_value.click.assert_called_once()

    def test_large_and_small_windows(self):
        for size in (96, 512, 2048):
            path = drawing.outline((-30, 50, size - 30, 50 + size), "circle")
            self.assertLessEqual(len(path), 512)
            self.assertTrue(all(-18 < x < size - 42 and 62 < y < size + 38 for x, y in path))
        with self.assertRaises(RuntimeError):
            drawing.outline((0, 0, 50, 20), "circle")

    def test_nonempty_and_cancel_do_not_stroke(self):
        win = Mock(hwnd=3)
        win.client_box.return_value = (0, 0, 300, 240)
        win.capture.return_value = win.client_box(), Image.new("RGB", (300, 240), "white")
        ImageDraw.Draw(win.capture.return_value[1]).line((140, 120, 160, 120), fill=(250, 250, 250))
        canvas = SimpleNamespace(rect=win.client_box(), pid=7, runtime=(2,))
        with patch.object(drawing, "control", return_value=canvas), patch.object(
                drawing, "selected", return_value=True), patch.object(drawing, "NativeInput") as native, patch.object(
                drawing, "title", return_value="Paint"), patch.object(drawing, "guard"):
            for valid in (False, True):
                with self.assertRaisesRegex(RuntimeError, "уже есть|остановлена"):
                    drawing.draw(win, DrawingStep(action="draw", shape="circle"), lambda: valid, drawing.document(win))
                native.return_value.__enter__.return_value.stroke.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "Документ"):
                drawing.draw(win, DrawingStep(action="draw", shape="circle"), lambda: True,
                             ((1,), canvas.rect, "Paint", win.client_box()))
            native.return_value.__enter__.return_value.stroke.assert_not_called()


class DrawingPlanTests(unittest.IsolatedAsyncioTestCase):
    async def test_unstructured_gesture_cannot_bypass_negative_or_ambiguous_request(self):
        window = SimpleNamespace(info={"app": "mspaint.exe"})
        step = "Drag on the center of the canvas"
        async def targets():
            yield step
        for goal in ("Открой Paint, но не рисуй круг", "не рисуй ничего", "Don't draw a circle",
                     "Нарисуй круг или квадрат", "Круг карандашом", "Открой Paint, рисовать не надо",
                     "Открой Paint, круг рисовать не надо", "Открой Paint, нарисуй не круг"):
            task = skydrive.Task(goal=goal, engine="direct", pointer="gesture")
            for streaming in (False, True):
                worker = Mock()
                with self.assertRaisesRegex(RuntimeError, "План рисования"):
                    if streaming:
                        await sky_direct.stream(task, window, dict(steps=[]), worker, None, lambda: True, targets())
                    else:
                        await sky_direct.run(task, window, dict(steps=[]), worker, None, lambda: True, [step], None)
                worker.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "План рисования"):
                drawing.verify_plan(goal, [DrawingStep(action="draw", shape="circle")])

    async def test_pencil_selection_then_one_verified_stroke(self):
        async def worker(fn, *args):
            return fn(*args)
        task = skydrive.Task(goal="открой Paint нарисуй карандашем круг", engine="direct", pointer="gesture")
        self.assertIn("drawing", sky_queue.pointer_context(task, ["mspaint.exe"]))
        self.assertNotIn("drawing", sky_queue.pointer_context(task, ["other.exe"]))
        window = SimpleNamespace(info={"app": "mspaint.exe"})
        step = DrawingStep(action="draw", shape="circle")
        async def targets():
            yield step
        for streaming in (False, True):
            report = dict(steps=[dict(action="focus", verified=True)])
            with patch.object(drawing, "document"), patch.object(drawing, "select_pencil", return_value=dict(verified=True)) as tool, patch.object(
                    drawing, "draw", return_value=dict(verified=True, effect="drawing")) as stroke:
                if streaming:
                    await sky_direct.stream(task, window, report, worker, None, lambda: True, targets())
                else:
                    await sky_direct.run(task, window, report, worker, None, lambda: True, [step], None)
                tool.assert_called_once()
                stroke.assert_called_once()
                self.assertTrue(report["verified"])
                self.assertEqual(report["effect"], "drawing")
