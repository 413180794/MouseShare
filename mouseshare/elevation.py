"""Windows privilege inspection and UAC relaunch helpers (safe to import on all OSes)."""
import ctypes as C
import os
import subprocess
import sys
import time
from ctypes import wintypes as W

TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SYNCHRONIZE = 0x00100000
ERROR_ACCESS_DENIED = 5
SW_SHOWNORMAL = 1


def is_elevated() -> bool:
    """Return True when the current process runs with Windows administrator elevation."""
    if sys.platform != "win32":
        return False
    try:
        advapi = C.WinDLL("advapi32", use_last_error=True)
        kernel = C.WinDLL("kernel32", use_last_error=True)
        kernel.GetCurrentProcess.restype = W.HANDLE
        advapi.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)]
        advapi.OpenProcessToken.restype = W.BOOL
        advapi.GetTokenInformation.argtypes = [
            W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.POINTER(W.DWORD),
        ]
        advapi.GetTokenInformation.restype = W.BOOL
        kernel.CloseHandle.argtypes = [W.HANDLE]
        token = W.HANDLE()
        if advapi.OpenProcessToken(kernel.GetCurrentProcess(), TOKEN_QUERY, C.byref(token)):
            try:
                elevation = W.DWORD()
                size = W.DWORD()
                if advapi.GetTokenInformation(
                    token, TOKEN_ELEVATION, C.byref(elevation), C.sizeof(elevation), C.byref(size),
                ):
                    return bool(elevation.value)
            finally:
                kernel.CloseHandle(token)
    except OSError:
        pass
    try:
        return bool(C.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def is_pid_elevated(pid: int, *, self_elevated: bool | None = None) -> bool:
    """Return True when the target PID appears to run elevated (Windows only)."""
    if sys.platform != "win32" or not pid:
        return False
    mine = is_elevated() if self_elevated is None else bool(self_elevated)
    if pid == os.getpid():
        return mine
    try:
        kernel = C.WinDLL("kernel32", use_last_error=True)
        advapi = C.WinDLL("advapi32", use_last_error=True)
        kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
        kernel.OpenProcess.restype = W.HANDLE
        kernel.CloseHandle.argtypes = [W.HANDLE]
        advapi.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, C.POINTER(W.HANDLE)]
        advapi.OpenProcessToken.restype = W.BOOL
        advapi.GetTokenInformation.argtypes = [
            W.HANDLE, W.DWORD, C.c_void_p, W.DWORD, C.POINTER(W.DWORD),
        ]
        advapi.GetTokenInformation.restype = W.BOOL

        handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return (not mine) and C.get_last_error() == ERROR_ACCESS_DENIED
        try:
            token = W.HANDLE()
            if not advapi.OpenProcessToken(handle, TOKEN_QUERY, C.byref(token)):
                return (not mine) and C.get_last_error() == ERROR_ACCESS_DENIED
            try:
                elevation = W.DWORD()
                size = W.DWORD()
                if advapi.GetTokenInformation(
                    token, TOKEN_ELEVATION, C.byref(elevation), C.sizeof(elevation), C.byref(size),
                ):
                    return bool(elevation.value)
            finally:
                kernel.CloseHandle(token)
        finally:
            kernel.CloseHandle(handle)
    except OSError:
        return False
    return False


def build_relaunch_args(
    argv: list[str] | None = None,
    *,
    frozen: bool | None = None,
    executable: str | None = None,
    wait_pid: int | None = None,
    elevated_attempt: bool = True,
) -> tuple[str, list[str]]:
    """Build (executable, arguments) for relaunching MouseShare cleanly."""
    is_frozen = getattr(sys, "frozen", False) if frozen is None else bool(frozen)
    exe = executable or sys.executable
    raw = list(sys.argv[1:] if argv is None else argv)
    cleaned: list[str] = []
    skip_next = False
    for token in raw:
        if skip_next:
            skip_next = False
            continue
        if token == "--wait-pid":
            skip_next = True
            continue
        if token.startswith("--wait-pid=") or token == "--elevated-attempt":
            continue
        cleaned.append(token)
    if wait_pid:
        cleaned.extend(["--wait-pid", str(int(wait_pid))])
    if elevated_attempt:
        cleaned.append("--elevated-attempt")
    if is_frozen:
        return exe, cleaned
    return exe, ["-m", "mouseshare", *cleaned]


def relaunch_as_admin(*, wait_pid: int | None = None, argv: list[str] | None = None,
                      executable: str | None = None) -> bool:
    """Request UAC elevation via ShellExecuteW('runas'). Returns True if accepted."""
    if sys.platform != "win32":
        return False
    exe, args = build_relaunch_args(argv, wait_pid=wait_pid, elevated_attempt=True, executable=executable)
    params = subprocess.list2cmdline(args)
    shell32 = C.WinDLL("shell32", use_last_error=True)
    shell32.ShellExecuteW.argtypes = [
        W.HWND, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, W.LPCWSTR, C.c_int,
    ]
    shell32.ShellExecuteW.restype = C.c_void_p
    result = shell32.ShellExecuteW(None, "runas", exe, params, None, SW_SHOWNORMAL)
    return bool(result and int(result) > 32)


def wait_for_pid_exit(pid: int, timeout: float = 5.0) -> bool:
    """Wait until `pid` exits (or timeout elapses). Returns True when exited."""
    if not pid or pid <= 0 or pid == os.getpid():
        return True
    if sys.platform == "win32":
        try:
            kernel = C.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
            kernel.OpenProcess.restype = W.HANDLE
            kernel.WaitForSingleObject.argtypes = [W.HANDLE, W.DWORD]
            kernel.WaitForSingleObject.restype = W.DWORD
            kernel.CloseHandle.argtypes = [W.HANDLE]
            handle = kernel.OpenProcess(SYNCHRONIZE, False, int(pid))
            if not handle:
                return True
            try:
                return kernel.WaitForSingleObject(handle, max(0, int(timeout * 1000))) == 0
            finally:
                kernel.CloseHandle(handle)
        except OSError:
            return True
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            time.sleep(0.05)
            continue
        time.sleep(0.05)
    return False
