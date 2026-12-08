"""Short frame waits with a Windows high-resolution timer when available.

macOS adds timer slack to every sleep (measured ~+0.7 ms on 3 ms and ~+4-7 ms
on 36 ms waits, for nanosleep and mach_wait_until alike, at any thread QoS),
which turns a 30 FPS loop into ~25 FPS. There the wait is split into shrinking
sleeps that each cover half the remaining time, then a sub-millisecond yield
loop, so it lands on the deadline for about 1 ms of CPU per wait.
"""

from __future__ import annotations

import math
import sys
import time

# Below this much remaining time a sleep overshoots by more than it waits.
_DARWIN_SPIN_S = 0.001


class _WindowsHighResolutionTimer:
    """Own one waitable timer; callers must close it on the owning worker."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateWaitableTimerExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        kernel.CreateWaitableTimerExW.restype = wintypes.HANDLE
        kernel.SetWaitableTimer.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong), wintypes.LONG,
                                           ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL]
        kernel.SetWaitableTimer.restype = wintypes.BOOL
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateWaitableTimerExW(None, None, 0x2, 0x100002)
        if not handle:
            raise OSError(ctypes.get_last_error(), "High-resolution timer unavailable")
        self._kernel = kernel
        self._handle = handle

    def wait(self, seconds: float) -> bool:
        import ctypes

        due = ctypes.c_longlong(-max(1, int(seconds * 10_000_000)))
        if not self._kernel.SetWaitableTimer(self._handle, ctypes.byref(due), 0, None, None, False):
            return False
        timeout_ms = min(0xFFFFFFFE, math.ceil(seconds * 1000) + 1000)
        return self._kernel.WaitForSingleObject(self._handle, timeout_ms) == 0

    def close(self) -> None:
        if self._handle:
            handle, self._handle = self._handle, None
            self._kernel.CloseHandle(handle)


def _darwin_precise_sleep(seconds: float) -> None:
    deadline = time.perf_counter() + seconds
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return
        # Slack grows with the request, so half the remainder rarely overshoots
        # the deadline; sleep(0) still releases the GIL while spinning.
        time.sleep(remaining * 0.5 if remaining > _DARWIN_SPIN_S else 0)


def _make_timer():
    if sys.platform != "win32":
        return None
    try:
        return _WindowsHighResolutionTimer()
    except (OSError, AttributeError):
        return None


class FramePacer:
    """Wait for the remaining frame budget without changing global timer settings."""

    def __init__(self) -> None:
        self._timer = _make_timer()

    def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self._timer is None:
            if sys.platform == "darwin":
                _darwin_precise_sleep(seconds)
            else:
                time.sleep(seconds)
            return
        start = time.perf_counter()
        try:
            if self._timer.wait(seconds):
                return
        except (OSError, ValueError):
            pass
        self.close()
        remaining = seconds - (time.perf_counter() - start)
        if remaining > 0:
            time.sleep(remaining)

    def close(self) -> None:
        if self._timer is not None:
            timer, self._timer = self._timer, None
            timer.close()
