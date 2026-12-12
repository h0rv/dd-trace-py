from libc.stdint cimport uint64_t


cdef class PoissonSampler:
    cdef uint64_t _state
    cdef int _remaining
    cpdef int sample(self, double lam)
    cdef bint should_sample(self, int interval) except -1
