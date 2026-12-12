from concurrent.futures import ThreadPoolExecutor
import sys
import threading

import pytest

from ddtrace.internal.datadog.profiling import ddup
from ddtrace.profiling import _threading


pytestmark = pytest.mark.skipif(not ddup.is_available, reason="requires native exporter")


def test_handle_exclusive_until_conversion_returns() -> None:
    converting = threading.Event()
    resume = threading.Event()
    sample = ddup.SampleHandle()

    class Meta(type):
        def __getattribute__(self, name: str) -> object:
            if name == "__module__":
                converting.set()
                assert resume.wait(10)
            return super().__getattribute__(name)

    class Error(Exception, metaclass=Meta):
        pass

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(sample.push_exceptioninfo, Error, 1)
        try:
            assert converting.wait(10)
            with pytest.raises(RuntimeError, match="Concurrent use"):
                sample.flush_sample()
        finally:
            resume.set()
        pending.result()
    sample.flush_sample()
    sample.flush_sample()


def test_thread_identity_during_churn() -> None:
    def check() -> threading.Thread:
        tid = threading.get_ident()
        assert _threading.get_thread_by_id(tid) is threading.current_thread()
        assert _threading.get_thread_native_id(tid) == threading.get_native_id()
        assert _threading.get_thread_name(tid) == threading.current_thread().name
        return threading.current_thread()

    for _ in range(12):
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(check).result()
        # This ID may already have been recycled by another parallel test.
        tid = worker.ident
        assert tid is not None
        assert _threading.get_thread_by_id(tid) is not worker


@pytest.mark.subprocess(env={"PYTHONWARNINGS": "ignore::DeprecationWarning"})
def test_inherited_handle_cannot_export_parent_dictionary_ids() -> None:
    import os
    from tempfile import TemporaryDirectory

    from ddtrace.internal.datadog.profiling import ddup
    from tests.profiling.collector.pprof_utils import parse_newest_profile

    with TemporaryDirectory() as directory:
        prefix = os.path.join(directory, "samples")
        ddup.config(output_filename=prefix)
        parent = ddup.SampleHandle()
        parent.push_frame("parent_only", "example.py", 0, 1)
        parent.push_walltime(1, 1)
        pid = os.fork()
        if pid == 0:
            parent.flush_sample()
            child = ddup.SampleHandle()
            child.push_frame("child_only", "example.py", 0, 2)
            child.push_walltime(1, 1)
            child.flush_sample()
            ddup.upload(enable_code_provenance=False)
            os._exit(0)

        assert os.waitpid(pid, 0) == (pid, 0)
        parent.flush_sample()
        ddup.upload(enable_code_provenance=False)
        for process, expected, absent in (
            (pid, "child_only", "parent_only"),
            (os.getpid(), "parent_only", "child_only"),
        ):
            profile = parse_newest_profile(f"{prefix}.{process}")
            assert expected in profile.string_table
            assert absent not in profile.string_table


def test_parallel_export_windows() -> None:
    barrier = threading.Barrier(8, timeout=30)
    ddup.start()

    def run(index: int) -> None:
        barrier.wait()
        for n in range(100):
            if index == 0 and n % 25 == 0:
                ddup.upload(enable_code_provenance=False)
            elif index == 1 and n % 20 == 0:
                ddup.reset()
            elif index == 2 and n % 10 == 0:
                ddup.config(service="concurrent-export", tags={"iteration": str(n)}, max_nframes=64)
                ddup.set_profiler_settings_json('{"profiler":{"settings":{}}}')
            else:
                sample = ddup.SampleHandle()
                sample.push_walltime(100, 1)
                sample.push_pyframes(sys._getframe())
                sample.flush_sample()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(run, range(8)))


@pytest.mark.subprocess()
def test_task_hook_registration() -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from unittest.mock import patch

    from ddtrace.profiling.collector import _task

    barrier = threading.Barrier(8, timeout=30)

    def register(_: int) -> None:
        barrier.wait()
        _task.initialize_gevent_support()

    with patch.object(_task, "when_imported") as register_hook:
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(register, range(8)))
        register_hook.assert_called_once_with("gevent")


@pytest.mark.subprocess()
def test_restart_during_sampling() -> None:
    from concurrent.futures import ThreadPoolExecutor
    import threading

    from ddtrace.internal.datadog.profiling import ddup
    from ddtrace.profiling.profiler import Profiler

    profiler = Profiler(
        _stack_collector_enabled=False,
        _lock_collector_enabled=False,
        _memory_collector_enabled=False,
        _exception_profiling_enabled=False,
        _pytorch_collector_enabled=False,
        enable_code_provenance=False,
    )
    done = threading.Event()
    ready = threading.Barrier(7, timeout=30)

    def record() -> int:
        count = 0
        ready.wait()
        while not done.is_set() or not count:
            sample = ddup.SampleHandle()
            sample.push_walltime(1, 1)
            sample.flush_sample()
            count += 1
        return count

    with ThreadPoolExecutor(max_workers=6) as pool:
        workers = [pool.submit(record) for _ in range(6)]
        try:
            ready.wait()
            for _ in range(4):
                profiler.start()
                profiler.stop()
        finally:
            done.set()
        assert all(worker.result() for worker in workers)
