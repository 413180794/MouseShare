"""Run a validated target through the interactive desktop's shell.

Follow Microsoft's ExecInExplorer sample. Creating Shell.Application directly
in the elevated process would not select the desktop user's Explorer instance.
"""
import ctypes as C
from contextlib import ExitStack
from uuid import UUID

_P = C.c_void_p
_I = C.c_int32


class ShellError(OSError):
    def __init__(self, stage, hr):
        super().__init__(stage)
        self.stage = stage
        self.hresult = hr


class _Variant(C.Structure):
    # Only VT_EMPTY and VT_I4 are needed. Keep the native VARIANT alignment
    # and space for the two-pointer BRECORD even when passing an empty value.
    _fields_ = [("vt", C.c_uint16), ("reserved", C.c_uint16 * 3),
                ("value", _I), ("padding", _P)]


def _guid(value):
    return (C.c_byte * 16).from_buffer_copy(UUID(value).bytes_le)


def _method(obj, slot, *types):
    table = C.cast(obj, C.POINTER(C.POINTER(_P))).contents
    return C.WINFUNCTYPE(_I, _P, *types)(table[slot])


def _desktop_dispatch(ole, stack):
    """Obtain IShellDispatch2 from the desktop view. Release in reverse order."""
    def acquire(call, *args):
        result = _P()
        hr = call(*args, C.byref(result))
        if result:
            stack.callback(_method(result, 2), result)  # IUnknown::Release
        if hr != 0 or not result:  # FindWindowSW can return S_FALSE.
            raise ShellError("desktop_dispatch", hr)
        return result

    def query(obj, iid):
        return acquire(_method(obj, 0, _P, _P), obj, _guid(iid))

    ole.CoCreateInstance.argtypes = [_P, _P, _I, _P, _P]
    ole.CoCreateInstance.restype = _I
    windows = acquire(ole.CoCreateInstance, _guid("9ba05972-f6a8-11cf-a442-00a0c90a8f39"),
                      None, 4, _guid("85cb6900-4d95-11cf-960c-0080c7f4ee85"))
    # IShellWindows::FindWindowSW(CSIDL_DESKTOP, ..., SWC_DESKTOP, ..., SWFO_NEEDDISPATCH)
    desktop = acquire(_method(windows, 15, _P, _P, _I, _P, _I, _P), windows,
                      C.byref(_Variant(vt=3)), C.byref(_Variant()), 8, C.byref(_I()), 1)
    provider = query(desktop, "6d5140c1-7436-11ce-8034-00aa006009fa")
    # IServiceProvider::QueryService(SID_STopLevelBrowser, IID_IShellBrowser)
    browser = acquire(_method(provider, 3, _P, _P, _P), provider,
                      _guid("4c96be40-915c-11cf-99d3-00aa004ae837"),
                      _guid("000214e2-0000-0000-c000-000000000046"))
    view = acquire(_method(browser, 15, _P), browser)  # QueryActiveShellView
    # IShellView::GetItemObject(SVGIO_BACKGROUND, IID_IDispatch)
    background = acquire(_method(view, 15, _I, _P, _P), view, 0,
                         _guid("00020400-0000-0000-c000-000000000046"))
    folder = query(background, "e7a1af80-4d96-11cf-960c-0080c7f4ee85")
    app = acquire(_method(folder, 7, _P), folder)  # IShellFolderViewDual::get_Application
    return query(app, "a4c6892c-3ba9-11d2-9dea-00c04fb16162")


def initialize_com(stack):
    ole = C.WinDLL("ole32", use_last_error=True)
    ole.CoInitializeEx.argtypes = [_P, C.c_uint32]
    ole.CoInitializeEx.restype = _I
    ole.CoUninitialize.argtypes = []
    ole.CoUninitialize.restype = None
    # COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE. Balance S_FALSE too.
    hr = ole.CoInitializeEx(None, 0x2 | 0x4)
    if hr not in (0, 1):
        raise ShellError("CoInitializeEx", hr)
    stack.callback(ole.CoUninitialize)
    return ole


def open_on_desktop(target, current):
    with ExitStack() as stack:
        shell = _desktop_dispatch(initialize_com(stack), stack)
        auto = C.WinDLL("oleaut32", use_last_error=True)
        auto.SysAllocString.argtypes = [C.c_wchar_p]
        auto.SysAllocString.restype = _P
        auto.SysFreeString.argtypes = [_P]
        auto.SysFreeString.restype = None
        filename = auto.SysAllocString(target)
        if not filename:
            raise MemoryError
        stack.callback(auto.SysFreeString, filename)
        # IShellDispatch2::ShellExecute. No command line, no requested elevation.
        execute = _method(shell, 31, _P, _Variant, _Variant, _Variant, _Variant)
        if not current():  # Desktop acquisition may have outlived the input session.
            return False
        hr = execute(shell, filename, _Variant(), _Variant(), _Variant(), _Variant(vt=3, value=1))
        if hr != 0:
            raise ShellError("ShellExecute", hr)
        return True
