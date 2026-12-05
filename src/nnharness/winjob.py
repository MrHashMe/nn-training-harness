"""Win32 Job Object process-tree containment for native Windows (Python 3.8+, stdlib only).

On Windows, `taskkill /PID <p> /T /F` misses orphaned grandchildren whose immediate parent
already exited. Assigning a launched run to a Win32 Job Object with
`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` guarantees every descendant process is terminated
when the job is explicitly terminated or when the supervisor handle closes.

On POSIX platforms this module provides a clean no-op interface.
"""
from __future__ import annotations

import os
from typing import Any, Literal, Optional

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
PROCESS_SET_QUOTA = 0x0100
PROCESS_TERMINATE = 0x0001
ERROR_ALREADY_EXISTS = 183


class JobObject:
    """Cross-platform process-tree job handle (Win32 Job Object on nt, no-op on POSIX)."""

    def __init__(self, name: Optional[str] = None, kill_on_close: bool = True):
        self.handle = None
        self.error: Optional[str] = None
        self.active = False
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            win_dll = getattr(ctypes, "WinDLL", None)
            set_last_error = getattr(ctypes, "set_last_error", None)
            get_last_error = getattr(ctypes, "get_last_error", None)
            if win_dll is None or set_last_error is None or get_last_error is None:
                self.error = "Win32 ctypes APIs unavailable"
                return
            k32 = win_dll("kernel32", use_last_error=True)
            k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [
                wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
            ]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
            k32.AssignProcessToJobObject.restype = wintypes.BOOL
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL

            self._k32 = k32
            set_last_error(0)
            h = k32.CreateJobObjectW(None, name)
            last_err = get_last_error()
            if not h:
                self.error = f"CreateJobObjectW failed (err={last_err})"
                return
            if name is not None and last_err == ERROR_ALREADY_EXISTS:
                k32.CloseHandle(h)
                self.error = (
                    f"CreateJobObjectW collision: named job {name!r} already exists "
                    f"(err={ERROR_ALREADY_EXISTS})"
                )
                return
            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            if kill_on_close:
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = k32.SetInformationJobObject(
                h, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(info), ctypes.sizeof(info),
            )
            if not ok:
                err = get_last_error()
                k32.CloseHandle(h)
                self.error = f"SetInformationJobObject failed (err={err})"
                return
            self.handle = h
            self.active = True
        except Exception as e:  # noqa: BLE001
            self.error = f"{type(e).__name__}: {e}"

    def assign_pid(self, pid: int) -> bool:
        """Assign an existing process (and all future descendants) to this Job Object."""
        if not self.active or not self.handle or os.name != "nt":
            return False
        import ctypes
        get_last_error = getattr(ctypes, "get_last_error", None)
        proc = self._k32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if not proc:
            err = get_last_error() if get_last_error is not None else 0
            self.error = f"OpenProcess({pid}) failed (err={err})"
            return False
        try:
            ok = bool(self._k32.AssignProcessToJobObject(self.handle, proc))
            if not ok:
                err = get_last_error() if get_last_error is not None else 0
                self.error = f"AssignProcessToJobObject({pid}) failed (err={err})"
            return ok
        finally:
            self._k32.CloseHandle(proc)

    def terminate(self, exit_code: int = 1) -> bool:
        """Force-terminate every process (including orphaned grandchildren) in this job."""
        if not self.active or not self.handle or os.name != "nt":
            return False
        return bool(self._k32.TerminateJobObject(self.handle, int(exit_code)))

    def close(self) -> None:
        handle = getattr(self, "handle", None)
        k32 = getattr(self, "_k32", None)
        if handle and k32 is not None and os.name == "nt":
            try:
                k32.CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass
            self.handle = None
            self.active = False

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "JobObject":
        return self

    def __exit__(self, *exc: Any) -> Literal[False]:
        self.close()
        return False
