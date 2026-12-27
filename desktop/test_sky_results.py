import asyncio
import unittest
from unittest.mock import AsyncMock

from .sky_results import ContextChanged, ResultsTimeout, wait_for_results


class WaitForResultsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.caption = "initial"
        self.active = True

    async def wait(self, observe, **options):
        settings = dict(
            valid=lambda: self.active,
            context=lambda: self.caption,
            expected_context="initial",
            ready=bool,
            timeout=1,
            interval=0.01,
        )
        settings.update(options)
        return await wait_for_results(observe, **settings)

    async def test_unready_and_changed_samples_reset_stability(self):
        observe = AsyncMock(side_effect=[["a"], [], ["a"], ["b"], ["b"]])
        self.assertEqual(await self.wait(observe), ["b"])
        self.assertEqual(observe.await_count, 5)

    async def test_wait_for_a_stable_change_from_baseline(self):
        before = ["initial"]
        observe = AsyncMock(side_effect=[before, ["transient"], before, [], []])
        self.assertEqual(await self.wait(observe, ready=lambda sample: sample != before), [])
        self.assertEqual(observe.await_count, 5)

    async def test_stability_key_returns_latest_observation(self):
        first = {"name": "a", "revision": 1}
        latest = {"name": "a", "revision": 2}
        observe = AsyncMock(side_effect=[first, latest])
        result = await self.wait(observe, key=lambda sample: sample["name"])
        self.assertIs(result, latest)

    async def test_requires_full_stability_duration(self):
        loop = asyncio.get_running_loop()
        observed_at = []

        async def observe():
            observed_at.append(loop.time())
            return "ready"

        self.assertEqual(await self.wait(observe, min_samples=1, stable_for=0.04), "ready")
        self.assertGreaterEqual(len(observed_at), 2)
        self.assertGreaterEqual(loop.time() - observed_at[0], 0.04)

    async def test_single_sample_can_be_requested(self):
        observe = AsyncMock(return_value=[])
        self.assertEqual(await self.wait(observe, ready=lambda sample: True, min_samples=1), [])
        observe.assert_awaited_once()

    async def test_context_mismatch_skips_observation(self):
        self.caption = "new"
        observe = AsyncMock()
        with self.assertRaises(ContextChanged):
            await self.wait(observe)
        observe.assert_not_awaited()

    async def test_context_change_during_observation_rejects_ready_result(self):
        async def observe():
            self.caption = "new"
            return "ready"

        with self.assertRaises(ContextChanged):
            await self.wait(observe, min_samples=1)

    async def test_invalid_operation_cannot_accept_ready_result(self):
        async def observe():
            self.active = False
            return "ready"

        with self.assertRaisesRegex(RuntimeError, "Задача остановлена"):
            await self.wait(observe, min_samples=1)

    async def test_task_cancellation_propagates_during_observation(self):
        observing = asyncio.Event()
        stopped = asyncio.Event()

        async def observe():
            observing.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        task = asyncio.create_task(self.wait(observe))
        await observing.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(stopped.is_set())

    async def test_zero_timeout_skips_observation(self):
        observe = AsyncMock()
        with self.assertRaises(ResultsTimeout):
            await self.wait(observe, timeout=0)
        observe.assert_not_awaited()

    async def test_timeout_does_not_return_unstable_result(self):
        observe = AsyncMock(return_value=["a"])
        with self.assertRaises(ResultsTimeout):
            await self.wait(observe, timeout=0.05, stable_for=0.5)
        observe.assert_awaited()

    async def test_deadline_interrupts_pending_observation(self):
        stopped = asyncio.Event()

        async def observe():
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        with self.assertRaises(ResultsTimeout):
            await asyncio.wait_for(self.wait(observe, timeout=0.05), timeout=1)
        self.assertTrue(stopped.is_set())

    async def test_ready_result_returned_after_deadline_is_rejected(self):
        async def observe():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                return "ready"

        with self.assertRaises(ResultsTimeout):
            await asyncio.wait_for(self.wait(observe, timeout=0.05, min_samples=1), timeout=1)

    async def test_observation_timeout_propagates_as_given(self):
        error = TimeoutError("observation failed")
        observe = AsyncMock(side_effect=error)
        with self.assertRaises(TimeoutError) as raised:
            await self.wait(observe)
        self.assertIs(raised.exception, error)


if __name__ == "__main__":
    unittest.main()
