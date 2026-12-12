from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from ddtrace.profiling.collector import CaptureSampler
from ddtrace.profiling.collector._lock import _ProfiledLock
from ddtrace.profiling.collector.asyncio import _ProfiledAsyncioLock
from ddtrace.profiling.collector.asyncio import _ProfiledAsyncioSemaphore
from ddtrace.profiling.collector.threading import _ProfiledThreadingRLock
from ddtrace.profiling.collector.threading import _ProfiledThreadingSemaphore


def test_shared_capture_sampler() -> None:
    sampler = CaptureSampler(12.5)
    ready = threading.Barrier(8, timeout=30)

    def count(_: int) -> int:
        ready.wait()
        return sum(sampler.capture() for _ in range(10001))

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(count, range(8))) == 10001


def test_restart_during_release_handoff() -> None:
    samples: list[tuple[bool, int, int]] = []

    class Lock(_ProfiledLock):
        _profiling_generation = object()

        def _flush_sample(self, start: int, end: int, is_acquire: bool) -> None:
            samples.append((is_acquire, start, end))

    raw = threading.Lock()
    lock = Lock(raw, None, CaptureSampler())
    acquired = threading.Event()
    resume = threading.Event()

    def take_over() -> None:
        with lock:
            acquired.set()
            assert resume.wait(10)

    def release_and_wait() -> None:
        raw.release()
        assert acquired.wait(10)

    lock.acquire()
    Lock._profiling_generation = object()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(take_over)
        try:
            lock._release(release_and_wait)
        finally:
            resume.set()
        pending.result()
    assert [s[0] for s in samples] == [True, True, False]
    assert samples[2][1] == samples[1][2]


def test_recursive_hold_pairing() -> None:
    samples: list[tuple[bool, int, int]] = []

    class Lock(_ProfiledThreadingRLock):
        _profiling_generation = object()

        def _flush_sample(self, start: int, end: int, is_acquire: bool) -> None:
            samples.append((is_acquire, start, end))

    lock = Lock(threading.RLock(), None, CaptureSampler(75))
    with lock:  # unsampled
        with lock, lock, lock:  # all sampled
            with lock:  # unsampled
                pass
            assert len(samples) == 3
    assert [s[0] for s in samples] == [True] * 3 + [False] * 3
    assert [s[1] for s in samples[3:]] == [s[2] for s in reversed(samples[:3])]


def test_parallel_semaphore_holders() -> None:
    samples: dict[int, list[tuple[bool, int, int]]] = {}
    ready = threading.Barrier(6, timeout=30)

    class Semaphore(_ProfiledThreadingSemaphore):
        _profiling_generation = object()

        def _flush_sample(self, start: int, end: int, is_acquire: bool) -> None:
            samples.setdefault(threading.get_ident(), []).append((is_acquire, start, end))

    sem = Semaphore(threading.Semaphore(6), None, CaptureSampler())

    def run(_: int) -> None:
        for _ in range(20):
            with sem:
                ready.wait()

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(run, range(6)))
    assert len(samples) == 6
    for events in samples.values():
        assert [s[0] for s in events] == [True, False] * 20
        assert [s[2] for s in events[::2]] == [s[1] for s in events[1::2]]


def test_batch_release_and_failed_release() -> None:
    samples: list[bool] = []

    class Semaphore(_ProfiledThreadingSemaphore):
        _profiling_generation = object()

        def _flush_sample(self, start: int, end: int, is_acquire: bool) -> None:
            samples.append(is_acquire)

    sem = Semaphore(threading.BoundedSemaphore(2), None, CaptureSampler())
    assert sem.acquire() and sem.acquire()
    with pytest.raises(ValueError):
        sem.release(3)
    sem.release(n=2)
    assert samples == [True, True, False, False]


def test_asyncio_wait_cancel_and_restart() -> None:
    samples: list[bool] = []

    class Lock(_ProfiledAsyncioLock):
        _profiling_generation = object()

        def _flush_sample(self, start: int, end: int, is_acquire: bool) -> None:
            samples.append(is_acquire)

    async def run() -> None:
        lock = Lock(asyncio.Lock(), None, CaptureSampler())
        async with lock:
            cancelled = asyncio.create_task(lock.acquire())
            await asyncio.sleep(0)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
            pending = asyncio.create_task(lock.acquire())
            await asyncio.sleep(0)
            assert not pending.done()
            Lock._profiling_generation = object()
        assert await pending
        lock.release()
        assert samples == [True]
        async with lock:
            pass
        assert samples == [True, True, False]

    asyncio.run(run())


def test_asyncio_semaphore_holders() -> None:
    samples: list[tuple[bool, int, int]] = []

    class Semaphore(_ProfiledAsyncioSemaphore):
        _profiling_generation = object()

        def _flush_sample(self, start: int, end: int, is_acquire: bool) -> None:
            samples.append((is_acquire, start, end))

    async def run() -> None:
        sem = Semaphore(asyncio.Semaphore(2), None, CaptureSampler())
        resume = asyncio.Event()

        async def second() -> None:
            async with sem:
                await resume.wait()

        async with sem:
            task = asyncio.create_task(second())
            await asyncio.sleep(0)
        resume.set()
        await task
        assert [s[0] for s in samples] == [True, True, False, False]
        assert [s[1] for s in samples[2:]] == [s[2] for s in samples[:2]]

    asyncio.run(run())


@pytest.mark.subprocess(env={"DD_PROFILING_CAPTURE_PCT": "100", "PYTHON_GIL": None})
def test_concurrent_lock_upload_and_restart() -> None:
    from concurrent.futures import ThreadPoolExecutor
    import sys
    import sysconfig
    import threading

    def check_gil() -> None:
        if sys.version_info >= (3, 13) and sysconfig.get_config_var("Py_GIL_DISABLED"):
            assert not sys._is_gil_enabled()

    check_gil()
    import ddtrace.auto  # noqa: F401
    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.collector._lock import _ProfiledLock
    from ddtrace.profiling.profiler import Profiler

    profiler = Profiler(
        _stack_collector_enabled=False,
        _lock_collector_enabled=True,
        _memory_collector_enabled=False,
        _exception_profiling_enabled=False,
        _pytorch_collector_enabled=False,
        enable_code_provenance=False,
    )
    ready = threading.Barrier(7, timeout=30)
    done = threading.Event()
    check_gil()
    profiler.start()
    try:
        check_gil()
        lock: object = threading.Lock()
        assert isinstance(lock, _ProfiledLock)
        assert lock.capture_sampler.capture_pct == 100

        def run() -> int:
            count = 0
            with lock:
                count += 1
            ready.wait()
            while not done.is_set() or count == 1:
                with lock:
                    count += 1
            return count

        with ThreadPoolExecutor(max_workers=6) as pool:
            workers = [pool.submit(run) for _ in range(6)]
            try:
                ready.wait()
                for _ in range(3):
                    ddup.upload(enable_code_provenance=False)
                    profiler.stop()
                    profiler.start()
            finally:
                done.set()
            assert all(worker.result() > 1 for worker in workers)
    finally:
        profiler.stop()
