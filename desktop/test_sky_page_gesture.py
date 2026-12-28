import asyncio
from io import BytesIO
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from . import sky_page_gesture as gestures, sky_metrics


class PageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, TABRIN_DEXTER="1"))
        self.enterContext(patch.object(gestures.stopped, "is_set", return_value=False))
        png = BytesIO()
        Image.new("RGB",(80,60)).save(png,format="PNG")
        self.mouse = SimpleNamespace(move=AsyncMock(), down=AsyncMock(), up=AsyncMock())
        self.page = SimpleNamespace(mouse=self.mouse, url="bench", is_closed=lambda:False,
                                    viewport_size=dict(width=80,height=60), screenshot=AsyncMock(return_value=png.getvalue()))
        self.valid = True
        self.canvas = SimpleNamespace(evaluate=AsyncMock(return_value=True))
        self.surface = gestures.BenchSurface(self.page,self.canvas,"moving","id")
        self.commands = [(1,2,True,False,0),(1,2,False,False,0)]

    def run_click(self, target="button", rate=0, driver=None):
        def play(image, instruction, *args, **kwargs):
            self.assertEqual(instruction, "Click button")
            self.assertEqual(kwargs["fps"],rate or 10)
            self.assertEqual(kwargs["single_click"],"left")
            self.assertEqual(kwargs["capture"]().size,image.size)
            for command in self.commands:
                kwargs["emit"](*command)
            return dict(prediction_ms=10)

        vision = SimpleNamespace(gestures=SimpleNamespace(gesture=driver or play),stream_fps=rate)
        return gestures.click(self.surface,0,asyncio.to_thread,vision,target,lambda:self.valid)

    async def test_unverified_until_independent_observation(self):
        step = await self.run_click("Click button",15)
        self.assertEqual(step["source"],"dexter_gesture")
        self.assertFalse(step["verified"])
        self.assertEqual(step["presses"],1)
        self.mouse.move.assert_awaited_once_with(1,2)
        self.mouse.down.assert_awaited_once()
        self.mouse.up.assert_awaited_once()
        self.assertEqual(self.page.screenshot.await_count,2)

    async def test_decision_frame_on_completed_click_only(self):
        timeline = sky_metrics.Timeline()
        self.addCleanup(sky_metrics.current.reset, sky_metrics.current.set(timeline))

        def driver(*args, emit, **kwargs):
            timeline.mark("frame", source_number=1)
            timeline.mark("frame", source_number=2)
            for command in self.commands:
                emit(*command)
            return dict(press_frame_number=1)

        timeline.mark("step")
        await self.run_click(driver=driver)
        timeline.mark("step")
        self.commands.pop()
        with self.assertRaises(RuntimeError):
            await self.run_click(driver=driver)
        frames = [e for e in timeline.events if e["event"]=="press_frame"]
        self.assertEqual([(e["step_id"], e["decision_frame_id"], e["frame_id"]) for e in frames], [(1, 1, 2)])

    async def test_revoked_after_release_does_not_publish_a_decision_or_repeat(self):
        from .sky_frame_access import current
        from .dexter_stream import GestureInvalidated

        timeline = sky_metrics.Timeline()
        self.addCleanup(sky_metrics.current.reset, sky_metrics.current.set(timeline))

        def driver(*args, emit, **kwargs):
            timeline.mark("frame", source_number=1)
            for command in self.commands:
                emit(*command)
            access, _ = current.get()
            self.valid = False
            self.assertFalse(access.available())
            self.valid = True
            return dict(press_frame_number=1)

        timeline.mark("step")
        with self.assertRaises(GestureInvalidated):
            await self.run_click(driver=driver)
        self.assertNotIn("press_frame", [e["event"] for e in timeline.events])
        self.mouse.down.assert_awaited_once()
        self.mouse.up.assert_awaited_once()

    async def test_bad_button_or_coordinates_never_pressed(self):
        for cmd in ((-1,2,True,False,0),(80,2,True,False,0),(4,60,True,False,0),
                    (1,2,False,True,0),(1,2,False,False,1)):
            self.commands = [cmd]
            with self.assertRaises(RuntimeError):
                await self.run_click()
        self.mouse.down.assert_not_awaited()
        self.mouse.move.assert_not_awaited()

    async def test_no_retry_after_repeat_or_drag(self):
        self.commands *= 2
        with self.assertRaises(RuntimeError):
            await self.run_click()
        self.mouse.down.assert_awaited_once()
        self.mouse.up.assert_awaited_once()

    async def test_unknown_press_is_released_and_not_repeated(self):
        self.mouse.down.side_effect = RuntimeError("no response")
        with self.assertRaisesRegex(RuntimeError,"no response"):
            await self.run_click()
        self.mouse.down.assert_awaited_once()
        self.mouse.up.assert_awaited_once()

    async def test_revocation_after_move_prevents_press(self):
        def revoke(*args):
            self.valid = False
        self.mouse.move.side_effect = revoke
        with self.assertRaises(RuntimeError):
            await self.run_click()
        self.mouse.down.assert_not_awaited()
        self.mouse.up.assert_not_awaited()

    async def test_interruption_when_held_forces_release_and_rejects_success(self):
        self.commands.pop()
        with self.assertRaises(RuntimeError):
            await self.run_click()
        self.mouse.up.assert_awaited_once()

    async def test_cancellation_while_press_is_in_flight(self):
        started = asyncio.Event()
        done = asyncio.Event()
        async def hold():
            started.set()
            await done.wait()
        self.mouse.down.side_effect = hold
        pending = asyncio.create_task(self.run_click())
        await asyncio.wait_for(started.wait(),2)
        pending.cancel()
        done.set()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.mouse.up.assert_awaited_once()
        self.mouse.down.assert_awaited_once()

    async def test_invalid_instruction_never_reaches_mouse(self):
        for target in ("double click here","drag the item","right-click","scroll"):
            with self.assertRaises(RuntimeError):
                await self.run_click(target)
        self.mouse.down.assert_not_awaited()

    async def test_changed_page_during_move(self):
        def navigate(*args):
            self.page.url = "other"
        self.mouse.move.side_effect = navigate
        with self.assertRaises(RuntimeError):
            await self.run_click()
        self.mouse.down.assert_not_awaited()

    async def test_navigation_between_steps_does_not_repin(self):
        await self.run_click()
        self.page.url = "other"
        with self.assertRaises(RuntimeError):
            await self.run_click()
        self.mouse.down.assert_awaited_once()

    async def test_stale_canvas_or_unrelated_control_cannot_receive_press(self):
        self.canvas.evaluate.return_value = False
        with self.assertRaises(RuntimeError):
            await self.run_click()
        self.mouse.down.assert_not_awaited()
        self.assertEqual(self.canvas.evaluate.await_args.args[1],dict(id="id",count=0,scene="moving",point=[1,2]))

    async def test_repeated_cancellation_cannot_interrupt_cleanup(self):
        started = asyncio.Event()
        done = asyncio.Event()
        released = asyncio.Event()
        async def hold():
            started.set()
            await done.wait()
            released.set()
        self.commands.pop()
        self.mouse.up.side_effect = hold
        pending = asyncio.create_task(self.run_click())
        await asyncio.wait_for(started.wait(),2)
        for _ in range(2):
            pending.cancel()
            await asyncio.sleep(0)
        done.set()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertTrue(released.is_set())
        self.mouse.up.assert_awaited_once()
