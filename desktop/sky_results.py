import asyncio
from collections.abc import Awaitable, Callable
from math import isfinite
from typing import TypeVar


T = TypeVar("T")


class ResultsTimeout(TimeoutError):
    def __init__(self):
        super().__init__("Истекло время ожидания результата")


class ContextChanged(RuntimeError):
    def __init__(self):
        super().__init__("Контекст изменился во время ожидания результата")


async def wait_for_results(
    observe: Callable[[], Awaitable[T]],
    *,
    valid: Callable[[], bool],
    context: Callable[[], object],
    expected_context: object,
    ready: Callable[[T], bool],
    timeout: float,
    interval: float = 0.1,
    min_samples: int = 2,
    stable_for: float = 0.0,
    key: Callable[[T], object] | None = None,
) -> T:
    if not isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and non-negative")
    if not isfinite(interval) or interval <= 0:
        raise ValueError("interval must be finite and positive")
    if not isfinite(stable_for) or stable_for < 0:
        raise ValueError("stable_for must be finite and non-negative")
    if min_samples < 1:
        raise ValueError("min_samples must be positive")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    limit = asyncio.timeout_at(deadline)

    def check():
        if not valid():
            raise RuntimeError("Задача остановлена")
        if context() != expected_context:
            raise ContextChanged()
        if limit.expired() or loop.time() >= deadline:
            raise ResultsTimeout()

    try:
        async with limit:
            samples = 0
            stable_since = 0.0
            previous_key = None
            while True:
                check()
                result = await observe()
                check()
                if ready(result):
                    result_key = result if key is None else key(result)
                    now = loop.time()
                    if samples == 0 or result_key != previous_key:
                        samples = 0
                        stable_since = now
                    previous_key = result_key
                    samples += 1
                    if samples >= min_samples and now - stable_since >= stable_for:
                        check()
                        return result
                else:
                    samples = 0
                await asyncio.sleep(interval)
    except TimeoutError:
        if limit.expired():
            raise ResultsTimeout() from None
        raise
