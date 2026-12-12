from __future__ import annotations

import asyncio
from types import ModuleType

from . import _lock


class _AsyncLockBase(_lock._ProfiledAsyncLock):
    def _owner_id(self) -> int:
        try:
            return id(asyncio.current_task())
        except RuntimeError:
            # release() is also permitted outside a running loop.
            return 0


class _ProfiledAsyncioLock(_AsyncLockBase):
    pass


class _ProfiledAsyncioSemaphore(_AsyncLockBase):
    pass


class _ProfiledAsyncioBoundedSemaphore(_AsyncLockBase):
    pass


class _ProfiledAsyncioCondition(_AsyncLockBase):
    pass


class AsyncioLockCollector(_lock.LockCollector):
    """Record asyncio.Lock usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledAsyncioLock] = _ProfiledAsyncioLock
    MODULE: ModuleType = asyncio
    PATCHED_LOCK_NAME: str = "Lock"


class AsyncioSemaphoreCollector(_lock.LockCollector):
    """Record asyncio.Semaphore usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledAsyncioSemaphore] = _ProfiledAsyncioSemaphore
    MODULE: ModuleType = asyncio
    PATCHED_LOCK_NAME: str = "Semaphore"


class AsyncioBoundedSemaphoreCollector(_lock.LockCollector):
    """Record asyncio.BoundedSemaphore usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledAsyncioBoundedSemaphore] = _ProfiledAsyncioBoundedSemaphore
    MODULE: ModuleType = asyncio
    PATCHED_LOCK_NAME: str = "BoundedSemaphore"


class AsyncioConditionCollector(_lock.LockCollector):
    """Record asyncio.Condition usage."""

    PROFILED_LOCK_CLASS: type[_ProfiledAsyncioCondition] = _ProfiledAsyncioCondition
    MODULE: ModuleType = asyncio
    PATCHED_LOCK_NAME: str = "Condition"
