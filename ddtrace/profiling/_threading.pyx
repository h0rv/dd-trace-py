# cython: freethreading_compatible=True
from __future__ import absolute_import

from ddtrace.internal._unpatched import _threading as ddtrace_threading
from ddtrace.internal.native._threads import periodic_threads


cpdef get_thread_by_id(thread_id):
    # Take a strong reference in one lookup. Never cache by reusable thread ID.
    # _limbo is keyed by Thread, not by ID; a starting thread may be anonymous.
    try:
        return ddtrace_threading._active.get(thread_id)
    except AttributeError:
        return None


cpdef get_thread_name(thread_id):
    try:
        return periodic_threads[thread_id].name
    except KeyError:
        thread = get_thread_by_id(thread_id)
        return thread.name if thread is not None else None


cpdef get_thread_native_id(thread_id):
    thread = get_thread_by_id(thread_id)

    # _DummyThread lacks _native_id, so thread.native_id raises
    # AttributeError.  Fall back to thread_id.
    # Also handles thread being None (not found).
    try:
        return thread.native_id
    except AttributeError:
        return thread_id
