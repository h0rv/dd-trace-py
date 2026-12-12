from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
import sys
import sysconfig
import threading

import pytest

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.datadog.profiling import stack
from ddtrace.profiling import Profiler
from ddtrace.profiling.collector.stack import StackCollector


pytestmark = pytest.mark.skipif(
    not sysconfig.get_config_var("Py_GIL_DISABLED") or not (3, 14) <= sys.version_info < (3, 16),
    reason="requires free-threaded CPython 3.14 or 3.15",
)


@pytest.fixture
def stack_profiler() -> Iterator[Profiler]:
    profiler = Profiler(
        _stack_collector_enabled=True,
        _memory_collector_enabled=False,
        _lock_collector_enabled=False,
        _exception_profiling_enabled=False,
        _pytorch_collector_enabled=False,
        enable_code_provenance=False,
    )
    profiler.start()
    try:
        assert any(isinstance(c, StackCollector) for c in profiler._collectors)
        yield profiler
    finally:
        profiler.stop()


def test_parallel_span_links_and_uploads(stack_profiler: Profiler) -> None:
    # pytest-run-parallel callers share one running profiler and overlap on the
    # same span IDs. Each call also creates contention without the plugin.
    ready = threading.Barrier(8, timeout=30)

    def run(index: int) -> None:
        ready.wait()
        for i in range(250):
            span_id = 1 + i % 8
            if index == 0 and i % 100 == 0:
                ddup.upload(enable_code_provenance=False)
            elif index % 3 == 0:
                stack.unlink_finished_span(span_id)
            else:
                stack.link_span(span_id, 1, "web")
                stack.unlink_span(span_id)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(run, range(8)))
    assert stack.take_sampling_thread_error() is None


@pytest.mark.subprocess(err=None)
def test_restart_while_sampling_asyncio_threads() -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.internal.datadog.profiling import stack
    from ddtrace.profiling import Profiler
    from ddtrace.profiling.collector.stack import StackCollector

    ready = threading.Barrier(7, timeout=30)
    done = threading.Event()

    async def run() -> int:
        ready.wait()
        count = 0
        while not done.is_set() or not count:
            stack.link_span(1, 1, "web")
            await asyncio.sleep(0.001)
            stack.unlink_finished_span(1)
            count += 1
        return count

    profiler = Profiler(enable_code_provenance=False)
    profiler.start()
    with ThreadPoolExecutor(max_workers=6) as pool:
        workers = [pool.submit(asyncio.run, run()) for _ in range(6)]
        try:
            ready.wait()
            for _ in range(4):
                time.sleep(0.04)
                ddup.upload(enable_code_provenance=False)
                profiler.stop()
                profiler.start()
                assert any(isinstance(c, StackCollector) for c in profiler._collectors)
                assert stack.take_sampling_thread_error() is None
        finally:
            done.set()
            profiler.stop()
        assert all(worker.result() for worker in workers)


@pytest.mark.subprocess(env={"DD_PROFILING_OUTPUT_PPROF": "/tmp/stack-parallel-loops"}, err=None)
def test_parallel_asyncio_loops_keep_task_links() -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import os
    import threading

    from ddtrace.profiling import Profiler
    from tests.profiling.collector import pprof_utils

    # Each thread sees only its own tasks. Sampling the other two loops must
    # not count as two missed snapshots of a live child.
    ready = threading.Barrier(3, timeout=30)

    async def stable_leaf() -> None:
        await asyncio.sleep(0.4)

    async def child() -> None:
        # Look for the parent after several samples, not just at creation.
        await asyncio.sleep(0.3)
        await stable_leaf()

    async def parent(index: int) -> None:
        ready.wait()
        weak = asyncio.create_task(child(), name=f"weak-{index}")
        async with asyncio.TaskGroup() as group:
            group.create_task(child(), name=f"strong-{index}")
        await weak

    profiler = Profiler(enable_code_provenance=False)
    profiler.start()
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            workers = [pool.submit(asyncio.run, parent(i)) for i in range(3)]
            for worker in workers:
                worker.result()
    finally:
        profiler.stop()

    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    samples = pprof_utils.get_samples_with_value_type(profile, "wall-time")
    stable = pprof_utils.get_samples_with_function(profile, samples, "stable_leaf")
    linked = pprof_utils.get_label_str_values_for_function(profile, stable, "task name", "parent")
    assert set(linked) == {f"{kind}-{i}" for kind in ("weak", "strong") for i in range(3)}


@pytest.mark.subprocess(env={"DD_PROFILING_OUTPUT_PPROF": "/tmp/stack-migration"}, err=None)
def test_migrated_coroutine_uses_frame_bytecode() -> None:
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import os
    import threading

    from ddtrace.profiling import Profiler
    from tests.profiling.collector import pprof_utils

    async def nested_wait() -> None:
        await asyncio.sleep(0.4)

    async def suspended() -> None:
        await asyncio.sleep(0)
        await nested_wait()

    async def resume() -> None:
        await asyncio.create_task(coro, name="migrated")

    def worker() -> tuple[int, str]:
        asyncio.run(resume())
        return threading.get_ident(), threading.current_thread().name

    profiler = Profiler()
    profiler.start()
    try:
        coro = suspended()
        assert coro.send(None) is None
        with ThreadPoolExecutor(max_workers=1) as pool:
            tid, name = pool.submit(worker).result()
    finally:
        profiler.stop()
    profile = pprof_utils.parse_newest_profile(os.environ["DD_PROFILING_OUTPUT_PPROF"] + "." + str(os.getpid()))
    pprof_utils.assert_profile_has_sample(
        profile,
        samples=pprof_utils.get_samples_with_value_type(profile, "wall-time"),
        expected_sample=pprof_utils.StackEvent(
            thread_id=tid,
            thread_name=name,
            task_name="migrated",
            locations=[
                pprof_utils.StackLocation(
                    "nested_wait", "test_stack_free_threading.py", nested_wait.__code__.co_firstlineno + 1
                ),
                pprof_utils.StackLocation(
                    "suspended", "test_stack_free_threading.py", suspended.__code__.co_firstlineno + 2
                ),
            ],
        ),
        print_samples_on_failure=True,
    )
