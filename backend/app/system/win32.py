"""Thin ctypes layer over the Win32 calls M8-12 and the terminal watchdog need (no new
dependency).

Only the functions below touch Win32; everything else in ``app.system`` takes a ``Win32``
object so tests can pass a fake. On non-Windows platforms ``native()`` returns None.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

SW_HIDE = 0
SW_SHOW = 5


@dataclass(frozen=True)
class ProcessId:
    """A process, identified by PID plus creation time (a PID alone can be reused)."""

    pid: int
    created: int


class Win32(Protocol):
    def processes_of(self, exe: Path) -> set[ProcessId]: ...

    def alive(self, proc: ProcessId) -> bool: ...

    def windows_of(self, pid: int) -> list[int]: ...

    def is_visible(self, hwnd: int) -> bool: ...

    def show(self, hwnd: int, command: int) -> None: ...


class ProcessControl(Protocol):
    """Terminal watchdog (2026-12-08): list and stop terminal processes at one path.

    ``terminate`` stops exactly ``proc`` (PID + creation time, so a reused PID is never hit);
    the watchdog only calls it for terminals the app started itself (mt5_terminals.json).
    """

    def processes_of(self, exe: Path) -> set[ProcessId]: ...

    def alive(self, proc: ProcessId) -> bool: ...

    def terminate(self, proc: ProcessId) -> bool: ...


def _same_path(a: str, b: Path) -> bool:
    try:
        return Path(a).resolve() == b.resolve()
    except OSError:
        return a.lower() == str(b).lower()


if sys.platform == "win32":
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _TH32CS_SNAPPROCESS = 0x00000002
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _PROCESS_TERMINATE = 0x0001
    _TERMINATED_EXIT_CODE = 1
    _STILL_ACTIVE = 259
    _ERROR_INVALID_PARAMETER = 87  # OpenProcess: no process with this PID
    _GW_OWNER = 4

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _ENTRY_PTR = ctypes.POINTER(_ProcessEntry)
    _FILETIME_PTR = ctypes.POINTER(wintypes.FILETIME)
    _DWORD_PTR = ctypes.POINTER(wintypes.DWORD)

    def _proto(fn: Any, restype: Any, *argtypes: Any) -> None:
        """Full prototypes: 64-bit HANDLE/HWND values are never truncated to a C int."""
        fn.restype = restype
        fn.argtypes = argtypes

    _proto(_k32.CreateToolhelp32Snapshot, wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD)
    _proto(_k32.Process32FirstW, wintypes.BOOL, wintypes.HANDLE, _ENTRY_PTR)
    _proto(_k32.Process32NextW, wintypes.BOOL, wintypes.HANDLE, _ENTRY_PTR)
    _proto(_k32.OpenProcess, wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _proto(_k32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
    _proto(_k32.GetExitCodeProcess, wintypes.BOOL, wintypes.HANDLE, _DWORD_PTR)
    _proto(_k32.TerminateProcess, wintypes.BOOL, wintypes.HANDLE, wintypes.UINT)
    _proto(
        _k32.GetProcessTimes,
        wintypes.BOOL,
        wintypes.HANDLE,
        _FILETIME_PTR,
        _FILETIME_PTR,
        _FILETIME_PTR,
        _FILETIME_PTR,
    )
    _proto(
        _k32.QueryFullProcessImageNameW,
        wintypes.BOOL,
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        _DWORD_PTR,
    )
    _proto(_u32.EnumWindows, wintypes.BOOL, _EnumProc, wintypes.LPARAM)
    _proto(_u32.GetWindowThreadProcessId, wintypes.DWORD, wintypes.HWND, _DWORD_PTR)
    _proto(_u32.GetWindow, wintypes.HWND, wintypes.HWND, wintypes.UINT)
    _proto(_u32.IsWindowVisible, wintypes.BOOL, wintypes.HWND)
    _proto(_u32.ShowWindow, wintypes.BOOL, wintypes.HWND, ctypes.c_int)
    _INVALID_HANDLE = wintypes.HANDLE(-1).value

    class NativeWin32:
        """The real Win32 implementation (read process list, hide/show top-level windows)."""

        def _pids_named(self, name: str) -> list[int]:
            snap = _k32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
            if snap in (None, _INVALID_HANDLE):
                # Unknown is not "nothing runs": callers must not act on an empty list.
                raise OSError(f"process list unavailable (error {ctypes.get_last_error()})")
            pids: list[int] = []
            try:
                entry = _ProcessEntry()
                entry.dwSize = ctypes.sizeof(_ProcessEntry)
                ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
                while ok:
                    if entry.szExeFile.lower() == name.lower():
                        pids.append(int(entry.th32ProcessID))
                    ok = _k32.Process32NextW(snap, ctypes.byref(entry))
            finally:
                _k32.CloseHandle(snap)
            return pids

        def _query(self, pid: int) -> tuple[str, int] | None:
            """(full image path, creation time) of a live process, or None."""
            handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                return None
            try:
                code = wintypes.DWORD(0)
                if _k32.GetExitCodeProcess(handle, ctypes.byref(code)) and (
                    code.value != _STILL_ACTIVE
                ):
                    return None
                created = self._created(handle)
                if created is None:
                    return None
                size = wintypes.DWORD(32768)
                buf = ctypes.create_unicode_buffer(size.value)
                if not _k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    return None
                return buf.value, created
            finally:
                _k32.CloseHandle(handle)

        @staticmethod
        def _created(handle: Any) -> int | None:
            times = [wintypes.FILETIME() for _ in range(4)]
            if not _k32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
                return None
            return (int(times[0].dwHighDateTime) << 32) | int(times[0].dwLowDateTime)

        def terminate(self, proc: ProcessId) -> bool:
            """Stop exactly ``proc``; False when it is gone, reused or cannot be stopped."""
            access = _PROCESS_TERMINATE | _PROCESS_QUERY_LIMITED_INFORMATION
            handle = _k32.OpenProcess(access, False, proc.pid)
            if not handle:
                error = ctypes.get_last_error()
                logger.warning("Process %s not opened to stop it (error %s)", proc.pid, error)
                return False
            try:
                if self._created(handle) != proc.created:
                    return False  # the PID now belongs to another process
                return bool(_k32.TerminateProcess(handle, _TERMINATED_EXIT_CODE))
            finally:
                _k32.CloseHandle(handle)

        def processes_of(self, exe: Path) -> set[ProcessId]:
            found: set[ProcessId] = set()
            for pid in self._pids_named(exe.name):
                info = self._query(pid)
                if info is not None and _same_path(info[0], exe):
                    found.add(ProcessId(pid, info[1]))
            return found

        def alive(self, proc: ProcessId) -> bool:
            """False only when the process is positively gone (or the PID was reused); a
            process that cannot be opened for another reason counts as alive (unknown)."""
            handle = _k32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, proc.pid)
            if not handle:
                return ctypes.get_last_error() != _ERROR_INVALID_PARAMETER
            try:
                code = wintypes.DWORD(0)
                if not _k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                if code.value != _STILL_ACTIVE:
                    return False
                created = self._created(handle)
                return created is None or created == proc.created
            finally:
                _k32.CloseHandle(handle)

        def windows_of(self, pid: int) -> list[int]:
            """Top-level, unowned windows of ``pid`` (the terminal's main window)."""
            found: list[int] = []

            def collect(hwnd: int | None, _: int) -> bool:
                try:  # an exception inside a ctypes callback would be lost silently
                    if not hwnd:
                        return True
                    owner = wintypes.DWORD(0)
                    _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                    if owner.value == pid and not _u32.GetWindow(hwnd, _GW_OWNER):
                        found.append(int(hwnd))
                except Exception:
                    logger.exception("Window enumeration failed")
                    return False
                return True

            _u32.EnumWindows(_EnumProc(collect), 0)
            return found

        def is_visible(self, hwnd: int) -> bool:
            return bool(_u32.IsWindowVisible(hwnd))

        def show(self, hwnd: int, command: int) -> None:
            _u32.ShowWindow(hwnd, command)


def native() -> Win32 | None:
    """The real Win32 layer on Windows, None elsewhere (the features are then no-ops)."""
    if sys.platform != "win32":
        return None
    return NativeWin32()


def native_processes() -> ProcessControl | None:
    """Process list + stop on Windows (terminal watchdog), None elsewhere."""
    if sys.platform != "win32":
        return None
    return NativeWin32()
