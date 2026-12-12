#pragma once

#include "profiler_state.hpp"

namespace Datadog {

// A handle may move between threads. Never wait for a competing operation:
// converting a Python argument can also reenter the very same handle.
class SampleAccess
{
    friend class SampleGuard;
    std::atomic_flag busy = ATOMIC_FLAG_INIT;
    const uint64_t generation = ProfilerState::get().fork_generation;
};

class SampleGuard
{
    SampleAccess* owner = nullptr;

  public:
    SampleGuard() = default;
    SampleGuard(const SampleGuard&) = delete;
    SampleGuard& operator=(const SampleGuard&) = delete;

    bool enter(SampleAccess& access)
    {
        // An inherited sample contains IDs from the parent's dictionary.
        if (access.generation != ProfilerState::get().fork_generation) {
            return false;
        }
        if (access.busy.test_and_set(std::memory_order_acquire)) {
            PyErr_SetString(PyExc_RuntimeError, "Concurrent use of a profiling sample");
            return false;
        }
        owner = &access;
        return true;
    }

    ~SampleGuard()
    {
        if (owner != nullptr) {
            owner->busy.clear(std::memory_order_release);
        }
    }
};

} // namespace Datadog
