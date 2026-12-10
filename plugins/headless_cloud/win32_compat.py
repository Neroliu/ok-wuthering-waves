"""Lightweight Win32 compatibility shim for running ok-script & okww on Linux/macOS.

Activated ONLY when ``sys.platform != 'win32'``. Installed before importing ``ok``
or ``src.*`` so upstream Windows-centric modules import cleanly without modifying
any upstream source files.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import tempfile
import types
from pathlib import Path
from typing import Any

logger = logging.getLogger("headless_cloud.win32_compat")

_INSTALLED = False
_LOCK_FD: int | None = None
_COMPAT_ROOT: Path | None = None


def configure_compat_root(base_dir: str | Path | None) -> Path:
    """Configure writable runtime directory for POSIX mutex & win_compat (avoiding repo_dir writes)."""
    global _COMPAT_ROOT
    if base_dir is not None and str(base_dir).strip():
        _COMPAT_ROOT = Path(base_dir).expanduser().resolve()
    return _get_compat_root()


def _get_compat_root() -> Path:
    if _COMPAT_ROOT is not None:
        return _COMPAT_ROOT
    env_dir = (os.environ.get("OKWW_CACHE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path(tempfile.gettempdir()) / "okww_headless").resolve()


class _NoOpCallable:
    """Safe callable stub returning neutral values for unused Win32 API calls."""

    def __init__(self, name: str, return_value: Any = 0):
        self._name = name
        self._return_value = return_value
        self.argtypes = None
        self.restype = None

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self._return_value

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        return _NoOpCallable(f"{self._name}.{item}")


class _FakeWinDLL:
    """Stub for ctypes.windll / ctypes.WinDLL on non-Windows platforms."""

    def __init__(self, name: str = "windll", *args: Any, **kwargs: Any):
        self._name = name

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        if self._name == "windll":
            return _FakeWinDLL(item)
        return _NoOpCallable(f"{self._name}.{item}", return_value=0)


class _StubModule(types.ModuleType):
    """Module stub returning safe defaults for Win32 constants and functions."""

    def __init__(self, name: str, attrs: dict[str, Any] | None = None):
        super().__init__(name)
        self.__path__ = []  # allow submodule imports if accessed as package
        if attrs:
            for k, v in attrs.items():
                setattr(self, k, v)

    def __getattr__(self, item: str) -> Any:
        if item.startswith("__") and item.endswith("__"):
            raise AttributeError(item)
        if item.isupper():
            return 0
        return _NoOpCallable(f"{self.__name__}.{item}", return_value=0)


def _ensure_wintypes() -> None:
    if hasattr(ctypes, "wintypes"):
        return

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

    class SIZE(ctypes.Structure):
        _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hWnd", ctypes.c_void_p),
            ("message", ctypes.c_uint),
            ("wParam", ctypes.c_size_t),
            ("lParam", ctypes.c_ssize_t),
            ("time", ctypes.c_uint32),
            ("pt", POINT),
        ]

    wintypes = types.ModuleType("ctypes.wintypes")
    wintypes.RECT = RECT  # type: ignore[attr-defined]
    wintypes.POINT = POINT  # type: ignore[attr-defined]
    wintypes.SIZE = SIZE  # type: ignore[attr-defined]
    wintypes.MSG = MSG  # type: ignore[attr-defined]
    wintypes.BYTE = ctypes.c_byte  # type: ignore[attr-defined]
    wintypes.WORD = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.DWORD = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.CHAR = ctypes.c_char  # type: ignore[attr-defined]
    wintypes.WCHAR = ctypes.c_wchar  # type: ignore[attr-defined]
    wintypes.UINT = ctypes.c_uint  # type: ignore[attr-defined]
    wintypes.INT = ctypes.c_int  # type: ignore[attr-defined]
    wintypes.DOUBLE = ctypes.c_double  # type: ignore[attr-defined]
    wintypes.FLOAT = ctypes.c_float  # type: ignore[attr-defined]
    wintypes.BOOLEAN = ctypes.c_byte  # type: ignore[attr-defined]
    wintypes.BOOL = ctypes.c_int  # type: ignore[attr-defined]
    wintypes.ULONG = ctypes.c_ulong  # type: ignore[attr-defined]
    wintypes.LONG = ctypes.c_long  # type: ignore[attr-defined]
    wintypes.USHORT = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.SHORT = ctypes.c_short  # type: ignore[attr-defined]
    wintypes.LARGE_INTEGER = ctypes.c_longlong  # type: ignore[attr-defined]
    wintypes.ULARGE_INTEGER = ctypes.c_ulonglong  # type: ignore[attr-defined]
    wintypes.LPCOLESTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPOLESTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.OLESTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPCWSTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPWSTR = ctypes.c_wchar_p  # type: ignore[attr-defined]
    wintypes.LPCSTR = ctypes.c_char_p  # type: ignore[attr-defined]
    wintypes.LPSTR = ctypes.c_char_p  # type: ignore[attr-defined]
    wintypes.LPCVOID = ctypes.c_void_p  # type: ignore[attr-defined]
    wintypes.LPVOID = ctypes.c_void_p  # type: ignore[attr-defined]
    wintypes.WPARAM = ctypes.c_size_t  # type: ignore[attr-defined]
    wintypes.LPARAM = ctypes.c_ssize_t  # type: ignore[attr-defined]
    wintypes.ATOM = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.LANGID = ctypes.c_ushort  # type: ignore[attr-defined]
    wintypes.COLORREF = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.LGRPID = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.LCTYPE = ctypes.c_uint32  # type: ignore[attr-defined]
    wintypes.LCID = ctypes.c_uint32  # type: ignore[attr-defined]
    for hname in (
        "HANDLE", "HACCEL", "HBITMAP", "HBRUSH", "HCOLORSPACE", "HDC", "HDESK",
        "HDWP", "HENHMETAFILE", "HFONT", "HGDIOBJ", "HGLOBAL", "HHOOK", "HICON",
        "HINSTANCE", "HKEY", "HKL", "HLOCAL", "HMENU", "HMETAFILE", "HMODULE",
        "HMONITOR", "HPALETTE", "HPEN", "HRGN", "HRSRC", "HSTR", "HTASK",
        "HWINSTA", "HWND", "SC_HANDLE", "SERVICE_STATUS_HANDLE",
    ):
        setattr(wintypes, hname, ctypes.c_void_p)
    ctypes.wintypes = wintypes  # type: ignore[attr-defined]
    sys.modules["ctypes.wintypes"] = wintypes


def posix_check_mutex(gui: bool = False, lock_path: str | Path | None = None) -> bool:
    """POSIX flock replacement for ok.util.process.check_mutex on non-Windows."""
    global _LOCK_FD
    if _LOCK_FD is not None:
        return True
    try:
        import fcntl
    except ImportError:
        return True

    target = Path(lock_path) if lock_path else _get_compat_root() / "okww_headless.lock"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return False
    os.ftruncate(fd, 0)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    _LOCK_FD = fd
    return True


def release_posix_mutex() -> None:
    """Release POSIX process lock if currently held."""
    global _LOCK_FD
    if _LOCK_FD is None:
        return
    try:
        import fcntl

        fcntl.flock(_LOCK_FD, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(_LOCK_FD)
    except OSError:
        pass
    _LOCK_FD = None


def _find_system_font() -> Path | None:
    """Locate a real system CJK/Latin font on Linux/macOS for Pillow & ok.core.screenshot."""
    preferred = (
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
    )
    for cand in preferred:
        if cand.is_file():
            return cand
    fonts_root = Path("/usr/share/fonts")
    if fonts_root.is_dir():
        for ext in ("*.ttc", "*.ttf", "*.otf"):
            for found in fonts_root.rglob(ext):
                if found.is_file():
                    return found
    return None


def _ensure_win_env_vars() -> None:
    """Provide safe Windows-style environment variables & a Fonts directory on non-Windows.

    Prevents ``KeyError: 'WINDIR'`` and ``os.path.exists(None)`` crashes in
    ``ok.core.screenshot.Screenshot`` and other Windows-oriented helpers.
    """
    compat_root = (_get_compat_root() / "win_compat").resolve()
    win_dir = Path(os.environ.get("WINDIR") or (compat_root / "Windows"))
    fonts_dir = win_dir / "Fonts"
    try:
        fonts_dir.mkdir(parents=True, exist_ok=True)
        local_app = compat_root / "AppData" / "Local"
        roam_app = compat_root / "AppData" / "Roaming"
        local_app.mkdir(parents=True, exist_ok=True)
        roam_app.mkdir(parents=True, exist_ok=True)
        # Provide msyh.ttc symlink pointing to an installed Linux font (e.g. NotoSansCJK)
        target_font = fonts_dir / "msyh.ttc"
        if not target_font.exists():
            sys_font = _find_system_font()
            if sys_font is not None:
                try:
                    target_font.symlink_to(sys_font)
                except OSError:
                    pass
    except OSError as e:
        logger.debug("Could not prepare win_compat directory: %s", e)

    os.environ.setdefault("WINDIR", str(win_dir))
    os.environ.setdefault("SYSTEMROOT", str(win_dir))
    os.environ.setdefault("USERPROFILE", os.path.expanduser("~"))
    os.environ.setdefault("LOCALAPPDATA", str(compat_root / "AppData" / "Local"))
    os.environ.setdefault("APPDATA", str(compat_root / "AppData" / "Roaming"))
    os.environ.setdefault("TEMP", "/tmp")
    os.environ.setdefault("TMP", "/tmp")


def install_win32_compat(force: bool = False, compat_dir: str | Path | None = None) -> bool:
    """Install lightweight Win32 compatibility stubs on non-Windows platforms.

    Returns True if stubs were installed, False if skipped (e.g. running on Windows).
    """
    global _INSTALLED
    if compat_dir is not None:
        configure_compat_root(compat_dir)
    if _INSTALLED:
        return True
    if sys.platform == "win32" and not force:
        return False

    _ensure_win_env_vars()
    _ensure_wintypes()

    if not hasattr(ctypes, "windll"):
        ctypes.windll = _FakeWinDLL("windll")  # type: ignore[attr-defined]
    if not hasattr(ctypes, "oledll"):
        ctypes.oledll = _FakeWinDLL("oledll")  # type: ignore[attr-defined]
    if not hasattr(ctypes, "WinDLL"):
        ctypes.WinDLL = _FakeWinDLL  # type: ignore[attr-defined]
    if not hasattr(ctypes, "WINFUNCTYPE"):
        ctypes.WINFUNCTYPE = ctypes.CFUNCTYPE  # type: ignore[attr-defined]
    if not hasattr(ctypes, "HRESULT"):
        ctypes.HRESULT = ctypes.c_long  # type: ignore[attr-defined]
    if not hasattr(ctypes, "WinError"):
        ctypes.WinError = lambda code=0, descr=None: OSError(code, descr or "WinError stub")  # type: ignore[attr-defined]
    if not hasattr(ctypes, "get_last_error"):
        ctypes.get_last_error = lambda: 0  # type: ignore[attr-defined]

    stub_specs: dict[str, dict[str, Any]] = {
        "pywintypes": {"error": OSError},
        "win32api": {
            "GetCursorPos": lambda: (0, 0),
            "SetCursorPos": lambda pos: None,
            "GetSystemMetrics": lambda idx: 1920 if idx == 0 else 1080,
            "SetConsoleCtrlHandler": lambda *a, **kw: True,
            "MAKELONG": lambda low, high: ((high & 0xFFFF) << 16) | (low & 0xFFFF),
        },
        "win32con": {
            "WM_COMMAND": 0x0111,
            "SWP_NOMOVE": 0x0002,
            "SWP_NOZORDER": 0x0004,
            "SWP_NOACTIVATE": 0x0010,
            "CTRL_C_EVENT": 0,
            "CTRL_CLOSE_EVENT": 2,
            "CTRL_LOGOFF_EVENT": 5,
            "CTRL_SHUTDOWN_EVENT": 6,
            "SRCCOPY": 0x00CC0020,
        },
        "win32gui": {
            "IsWindow": lambda hwnd: False,
            "IsWindowVisible": lambda hwnd: False,
            "GetForegroundWindow": lambda: 0,
            "GetClassName": lambda hwnd: "",
            "GetWindowText": lambda hwnd: "",
            "GetClientRect": lambda hwnd: (0, 0, 0, 0),
            "GetWindowRect": lambda hwnd: (0, 0, 0, 0),
            "ClientToScreen": lambda hwnd, pt: pt,
            "EnumWindows": lambda cb, extra: None,
            "EnumChildWindows": lambda hwnd, cb, extra: None,
            "GetParent": lambda hwnd: 0,
            "GetDlgCtrlID": lambda hwnd: 0,
            "SetWindowPos": lambda *a, **kw: True,
        },
        "win32process": {
            "GetWindowThreadProcessId": lambda hwnd: (0, 0),
        },
        "win32clipboard": {
            "CF_UNICODETEXT": 13,
            "CF_DIB": 8,
            "OpenClipboard": lambda *a, **kw: None,
            "CloseClipboard": lambda *a, **kw: None,
            "EmptyClipboard": lambda *a, **kw: None,
            "SetClipboardData": lambda *a, **kw: None,
            "GetClipboardData": lambda *a, **kw: "",
        },
        "win32ui": {},
        "win32file": {},
        "win32pipe": {},
        "win32service": {},
        "win32ts": {},
        "win32crypt": {},
        "win32com": {},
        "win32com.client": {"Dispatch": _NoOpCallable("win32com.client.Dispatch", None)},
        "win32com.shell": {},
        "win32com.shell.shell": {},
        "win32com.shell.shellcon": {},
        "win32event": {},
        "win32security": {},
        "pythoncom": {
            "CoInitialize": lambda *a, **kw: None,
            "CoUninitialize": lambda *a, **kw: None,
        },
        "winsound": {},
        "wmi": {},
        "pycaw": {},
        "pycaw.pycaw": {
            "AudioUtilities": _NoOpCallable("AudioUtilities", None),
            "IAudioEndpointVolume": object,
            "ISimpleAudioVolume": object,
        },
        "comtypes": {"CLSCTX_ALL": 0, "CoInitialize": lambda: None, "CoUninitialize": lambda: None},
        "pydirectinput": {},
        "mouse": {},
    }

    # On headless Linux without X11 DISPLAY, pynput raises ImportError/Xlib errors on import.
    if not os.environ.get("DISPLAY") and "pynput" not in sys.modules:
        stub_specs["pynput"] = {}
        stub_specs["pynput.keyboard"] = {
            "Controller": _NoOpCallable("pynput.keyboard.Controller"),
            "Key": _NoOpCallable("pynput.keyboard.Key"),
            "KeyCode": _NoOpCallable("pynput.keyboard.KeyCode"),
            "Listener": _NoOpCallable("pynput.keyboard.Listener"),
        }
        stub_specs["pynput.mouse"] = {
            "Controller": _NoOpCallable("pynput.mouse.Controller"),
            "Button": _NoOpCallable("pynput.mouse.Button"),
            "Listener": _NoOpCallable("pynput.mouse.Listener"),
        }

    for mod_name, attrs in stub_specs.items():
        if mod_name not in sys.modules:
            sys.modules[mod_name] = _StubModule(mod_name, attrs)

    _INSTALLED = True
    logger.debug("Installed non-Windows Win32 compatibility stubs.")
    return True


def is_win32_compat_installed() -> bool:
    return _INSTALLED
