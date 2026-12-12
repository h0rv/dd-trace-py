#pragma once

#include <algorithm>
#include <climits>
#include <cstdint>
#include <fcntl.h>
#include <sys/uio.h>
#include <unistd.h>

// Linux kernels without CONFIG_CROSS_MEMORY_ATTACH lack process_vm_readv. A pipe
// lets the kernel validate each source page without dereferencing it in C++.
// Unlike /proc/self/mem, write respects PROT_NONE. Only support the single,
// same-process range used by the sampler and asyncio layout discovery.
inline ssize_t
pipe_copy(pid_t process,
          const struct iovec* local,
          unsigned long local_count,
          const struct iovec* remote,
          unsigned long remote_count,
          unsigned long flags)
{
    if (process != getpid() || local_count != 1 || remote_count != 1 || flags != 0 ||
        local->iov_len != remote->iov_len) {
        return -1;
    }
    const size_t size = local->iov_len;
    const auto source = reinterpret_cast<uintptr_t>(remote->iov_base);
    if (size > SSIZE_MAX || size > UINTPTR_MAX - source) {
        return -1;
    }

    // Keep each transfer private. A concurrent reader, a short copy or an
    // interrupted syscall must never leave bytes for the next snapshot.
    int fds[2];
    if (pipe2(fds, O_NONBLOCK | O_CLOEXEC) != 0) {
        return -1;
    }
    size_t offset = 0;
    while (offset < size) {
        // The pipe is empty before each write. Never depend on its capacity
        // beyond the atomic write limit, even for large interpreter stacks.
        const size_t chunk = std::min<size_t>(size - offset, PIPE_BUF);
        const auto* address = reinterpret_cast<const void*>(source + offset); // NOLINT(performance-no-int-to-ptr)
        if (write(fds[1], address, chunk) != static_cast<ssize_t>(chunk) ||
            read(fds[0], static_cast<char*>(local->iov_base) + offset, chunk) != static_cast<ssize_t>(chunk)) {
            break;
        }
        offset += chunk;
    }
    close(fds[0]);
    close(fds[1]);
    return offset == size ? static_cast<ssize_t>(size) : -1;
}
