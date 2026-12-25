# -*- coding: utf-8 -*-
"""Windows taskbar progress button via ITaskbarList3 (ctypes only).

Calibre's bundled Qt6 has no QtWinExtras / QWinTaskbarButton, so the shell COM
interface is called directly.  Everything here is a safe no-op on non-Windows
or when the shell refuses the interface: progress display must never be able
to break a sync run.
"""
import ctypes
import sys

_IS_WINDOWS = sys.platform == 'win32'

if _IS_WINDOWS:
    import uuid
    from ctypes import wintypes

    class _GUID(ctypes.Structure):
        _fields_ = [
            ('Data1', wintypes.DWORD),
            ('Data2', wintypes.WORD),
            ('Data3', wintypes.WORD),
            ('Data4', ctypes.c_ubyte * 8),
        ]

    def _guid(text):
        u = uuid.UUID(text)
        return _GUID(u.time_low, u.time_mid, u.time_hi_version,
                     (ctypes.c_ubyte * 8)(*u.bytes[8:]))

    _CLSID_TASKBAR_LIST = _guid('{56FDF344-FD6D-11D0-958A-006097C9A090}')
    _IID_ITASKBAR_LIST3 = _guid('{EA1AFB91-9E28-4B86-90E9-9E9F8A5EEFAF}')

    _ole32 = ctypes.WinDLL('ole32', use_last_error=True)
    _ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _ole32.CoInitializeEx.restype = ctypes.c_long
    _ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    _ole32.CoCreateInstance.restype = ctypes.c_long
    _ole32.CoUninitialize.argtypes = []
    _ole32.CoUninitialize.restype = None


class TaskbarProgress:
    """Thin wrapper around ITaskbarList3::SetProgressState/SetProgressValue."""

    TBPF_NOPROGRESS = 0x0
    TBPF_INDETERMINATE = 0x1
    TBPF_NORMAL = 0x2
    TBPF_ERROR = 0x4
    TBPF_PAUSED = 0x8

    def __init__(self, window=None):
        self._ptr = None
        self._vtbl = None
        self._hwnd = None
        self._com_initialized = False
        self._methods = {}
        if _IS_WINDOWS:
            self._create()
        if window is not None:
            self.attach(window)

    def _method(self, index, *argtypes, restype=ctypes.c_long):
        key = (index, argtypes, restype)
        fn = self._methods.get(key)
        if fn is None:
            proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
            fn = proto(self._vtbl[index])
            self._methods[key] = fn
        return fn

    def _create(self):
        try:
            hr = _ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
            # S_OK / S_FALSE: we own a reference. RPC_E_CHANGED_MODE: COM is
            # already initialized as MTA; try anyway but do not uninitialize.
            self._com_initialized = hr in (0, 1)
            ptr = ctypes.c_void_p()
            hr = _ole32.CoCreateInstance(
                ctypes.byref(_CLSID_TASKBAR_LIST), None, 1,  # CLSCTX_INPROC_SERVER
                ctypes.byref(_IID_ITASKBAR_LIST3), ctypes.byref(ptr))
            if hr != 0 or not ptr.value:
                return
            self._ptr = ptr
            self._vtbl = ctypes.cast(
                ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            hr = self._method(3)(self._ptr)      # ITaskbarList::HrInit
            if hr != 0:
                self.close()
        except Exception:
            self._ptr = None
            self._vtbl = None

    def attach(self, window):
        """Attach to a QWidget/QMainWindow (or a raw HWND int)."""
        if not _IS_WINDOWS or self._ptr is None:
            return
        try:
            if isinstance(window, int):
                hwnd = int(window)
            elif hasattr(window, 'winId'):
                hwnd = int(window.winId())
            else:
                hwnd = int(window)
            self._hwnd = hwnd or None
        except Exception:
            self._hwnd = None

    def _ready(self):
        return bool(_IS_WINDOWS and self._ptr is not None and self._hwnd)

    def _set_state(self, flags):
        if not self._ready():
            return
        try:
            self._method(10, wintypes.HWND, ctypes.c_int)(
                self._ptr, self._hwnd, int(flags))
        except Exception:
            pass

    def set_indeterminate(self):
        self._set_state(self.TBPF_INDETERMINATE)

    def set_progress(self, current, total):
        try:
            current = int(current)
            total = int(total)
        except (TypeError, ValueError):
            return
        if total <= 0:
            self.set_indeterminate()
            return
        if not self._ready():
            return
        try:
            self._method(10, wintypes.HWND, ctypes.c_int)(
                self._ptr, self._hwnd, self.TBPF_NORMAL)
            self._method(9, wintypes.HWND, ctypes.c_ulonglong, ctypes.c_ulonglong)(
                self._ptr, self._hwnd, max(0, min(current, total)), total)
        except Exception:
            pass

    def set_error(self):
        self._set_state(self.TBPF_ERROR)

    def set_paused(self):
        self._set_state(self.TBPF_PAUSED)

    def clear(self):
        self._set_state(self.TBPF_NOPROGRESS)

    def close(self):
        if self._ptr is not None:
            try:
                self._method(2, restype=ctypes.c_ulong)(self._ptr)  # Release
            except Exception:
                pass
        self._ptr = None
        self._vtbl = None
        self._methods.clear()
        if self._com_initialized:
            try:
                _ole32.CoUninitialize()
            except Exception:
                pass
            self._com_initialized = False
