# cython: freethreading_compatible=True

import logging
import sys
import time
from typing import Optional

import cython
from libc.stdint cimport uint64_t

from ddtrace.profiling.collector._fast_sampling cimport GeometricSampler

from ddtrace.internal import forksafe
from ddtrace.internal import uwsgi as _uwsgi
from ddtrace.internal.datadog.profiling import ddup
from ddtrace.internal.settings.profiling import config
from ddtrace.internal.threads import current_thread as _current_thread
from ddtrace.profiling import collector


LOG = logging.getLogger(__name__)
HAS_MONITORING = hasattr(sys, "monitoring")
if HAS_MONITORING:
    from ddtrace.internal import monitoring as _monitoring
else:
    _monitoring = None

_registration_lock = forksafe.RLock()

MAX_EXCEPTION_MESSAGE_LEN = 128

# sys.monitoring tool ID for the exception profiler.
# CPython provides IDs 0-5:
#   0 = DEBUGGER_ID
#   1 = COVERAGE_ID (used by dd-trace-py coverage)
#   2 = PROFILER_ID (used by the native stack profiler)
#   3 = used by the shared multiplexer (this module now registers through it)
#   4 = used by the shared multiplexer as a fallback slot
#   5 = OPTIMIZER_ID
# The exception profiler no longer claims a slot directly; it registers its
# RAISE callback through ddtrace.internal.monitoring.register_global().


cdef class _SamplerState:
    """One immutable configuration and one shared sampler per start."""
    cdef int sampling_interval
    cdef bint collect_message
    cdef uint64_t counter
    cdef uint64_t next_sample
    cdef GeometricSampler sampler

    def __cinit__(self, int sampling_interval, bint collect_message) -> None:
        self.sampling_interval = sampling_interval
        self.collect_message = collect_message
        self.counter = 0
        self.sampler = GeometricSampler()
        # Draw the first gap like every later one so a fresh collector does not always skip its first
        # sampling_interval - 1 exceptions.
        self.next_sample = self.draw_gap()

    cdef uint64_t draw_gap(self) noexcept:
        # At least 1: the collector never stops sampling. The shared draw returns 0 only for an invalid
        # mean, which config validation rules out, and returns 1 when every exception is sampled.
        return max(self.sampler.draw(self.sampling_interval), 1)


# Formatting an exception can reenter the callback. Never suppress a raise
# on a different thread, even if the formatter releases the GIL.
cdef extern from *:
    """
    #if defined(_MSC_VER)
    __declspec(thread) static int dd_collecting_exception;
    #else
    static __thread int dd_collecting_exception;
    #endif
    """
    bint _collecting "dd_collecting_exception"

# Telemetry counters for exception profiler overhead, reset on each read.
cdef object _telemetry_guard = object()
cdef long long _telemetry_events_seen = 0
cdef long long _telemetry_events_sampled = 0


@forksafe.register
def _reset_telemetry_after_fork():
    global _telemetry_events_seen, _telemetry_events_sampled
    _telemetry_events_seen = 0
    _telemetry_events_sampled = 0


def _get_and_reset_exception_telemetry():
    """Return accumulated exception telemetry counters and reset them.

    Called once per flush cycle from the scheduler.
    Returns (events_seen, events_sampled).
    """
    global _telemetry_events_seen, _telemetry_events_sampled
    cdef long long seen, sampled
    with cython.critical_section(_telemetry_guard):
        seen = _telemetry_events_seen
        sampled = _telemetry_events_sampled
        _telemetry_events_seen = 0
        _telemetry_events_sampled = 0
    return seen, sampled


cdef void _collect_exception(_SamplerState state, object exc_type, object exc_value, object frame, int count) except *:
    if not ddup.is_available:
        return

    cdef object handle = ddup.SampleHandle()
    handle.push_exceptioninfo(exc_type, count)

    # Custom exception __str__ can raise, so guard with fallbacks.
    if state.collect_message:
        try:
            msg = str(exc_value)
            if len(msg) > MAX_EXCEPTION_MESSAGE_LEN:
                exception_message = msg[:MAX_EXCEPTION_MESSAGE_LEN] + "... (truncated)"
            else:
                exception_message = msg
        # We don't know the internal implementation of a potential custom exception
        # raise, so we have to catch all exception types
        except Exception:
            exception_message = "<unprintable exception>"

        handle.push_exception_message(exception_message)

    thread = _current_thread()
    handle.push_threadinfo(thread.ident or 0, getattr(thread, "native_id", 0) or 0, thread.name)

    handle.push_pyframes(frame)
    handle.push_monotonic_ns(time.monotonic_ns())

    # User code (notably __str__) can span a stop and restart. Do not
    # submit the old collector's message to the new collector.
    if state is _exception_handler.state:
        handle.flush_sample()


cpdef void _on_exception(object code, int instruction_offset, object exception):
    """sys.monitoring.RAISE callback — HOT PATH."""
    global _collecting

    if _collecting:
        return

    # Set the reentrancy guard before any attribute access on the exception
    # object. A custom __getattribute__ that raises during the
    # __class__ or __traceback__ lookup would fire another RAISE callback; without
    # the guard that secondary exception could recurse and leak back into user
    # code, replacing the original exception being raised.
    global _telemetry_events_seen, _telemetry_events_sampled
    cdef _SamplerState state
    _collecting = True
    try:
        # Take a strong reference before a concurrent stop clears the handler.
        state = _exception_handler.state
        if state is None:
            return
        with cython.critical_section(_telemetry_guard):
            _telemetry_events_seen += 1

        # Skip control-flow exceptions (iterator/generator termination).
        if isinstance(exception, (StopIteration, GeneratorExit, StopAsyncIteration)):
            return

        # RAISE fires in every frame the exception unwinds through, not just
        # at the raise site. Before invoking this callback CPython appends
        # the current frame to exception.__traceback__, so the traceback
        # length tells us how far the exception has already propagated.
        # A single entry (tb_next is None) is the raise site; more than one
        # is a propagation re-raise in an ancestor frame.
        tb = (<object> exception).__traceback__
        if tb is None or tb.tb_next is not None:
            return

        if state.sampling_interval != 1:
            # Advance the countdown and its private RNG as one operation.
            with cython.critical_section(state):
                state.counter += 1
                if state.counter < state.next_sample:
                    return
                state.next_sample = state.draw_gap()
                state.counter = 0

        # Each sampled exception is weighted by sampling_interval (R) so the
        # reported count is an unbiased estimator of the true exception volume
        # E[k * R] = (N/R) * R = N.
        _collect_exception(state, type(exception), exception, tb.tb_frame, state.sampling_interval)
        with cython.critical_section(_telemetry_guard):
            _telemetry_events_sampled += 1
    except Exception:
        LOG.debug("[profiling] Failed to collect exception", exc_info=True)
    finally:
        _collecting = False


if HAS_MONITORING:
    class _ExceptionMonitoringHandler(_monitoring.MonitoringEventHandler):
        # Expose the guarded Cython callback without a Python forwarding method.
        on_raise = staticmethod(_on_exception)
        state = None

    _exception_handler = _ExceptionMonitoringHandler()
else:
    _exception_handler = None


class ExceptionCollector(collector.Collector):
    """Collects exception samples using sys.monitoring (Python 3.12+)."""

    def __init__(self, sampling_interval: Optional[int] = None, collect_message: Optional[bool] = None) -> None:
        super().__init__()
        raw_interval = sampling_interval if sampling_interval is not None else config.exception.sampling_interval
        assert raw_interval >= 1, "sampling_interval must be >= 1"
        self._sampling_interval = raw_interval

        self._collect_message = collect_message if collect_message is not None else config.exception.collect_message
        self._monitoring_registered = False

    def _start_service(self) -> None:
        if not HAS_MONITORING:
            LOG.debug("[profiling] Exception profiling only supports Python 3.12+, skipping")
            return

        # Enabling the RAISE event walks the frames of every thread state, which can crash in such a worker.
        if _uwsgi.forked_without_fork_hooks():
            LOG.warning(
                "Exception profiling is disabled in this uWSGI worker because the master forked it without "
                "running the Python fork hooks. Enable the lazy-apps or py-call-uwsgi-fork-hooks uWSGI option "
                "to restore this feature."
            )
            return

        state = _SamplerState(self._sampling_interval, self._collect_message)
        try:
            # The service lock only covers one collector. The multiplexer
            # treats repeated registrations of the same handler as a no-op.
            with _registration_lock:
                if _exception_handler.state is not None:
                    raise collector.CollectorUnavailable("an exception profiler is already running")
                _monitoring.register_global(_exception_handler, direct=True)
                self._monitoring_registered = True
                _exception_handler.state = state
        except _monitoring.MonitoringToolUnavailable as e:
            LOG.exception("Failed to set up exception monitoring")
            # Raise instead of returning so Service.start() does not mark this
            # collector RUNNING when monitoring was never actually installed.
            raise collector.CollectorUnavailable from e
        except ValueError as e:
            LOG.exception("Failed to register exception monitoring handler")
            raise collector.CollectorUnavailable from e

        LOG.debug("[profiling] ExceptionCollector started: interval=%d", state.sampling_interval)

    def _stop_service(self) -> None:
        try:
            with _registration_lock:
                if not self._monitoring_registered:
                    return
                # Even if unregister fails, the callback must become inert.
                _exception_handler.state = None
                self._monitoring_registered = False
                _monitoring.unregister_global(_exception_handler)
        except Exception:
            LOG.debug("[profiling] Failed to unregister exception monitoring handler", exc_info=True)
