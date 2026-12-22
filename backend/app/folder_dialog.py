"""The Windows folder picker, called through COM so that the program needs no extra GUI library."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import UUID

_FILE_OPEN_DIALOG = "DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7"
_IFILE_OPEN_DIALOG = "D57C7288-D4AD-4768-BE02-9D969532D960"
_ISHELL_ITEM = "43826D1E-E718-42EE-BC55-A1E261C37BFE"

# Places of the methods in the interfaces, from ShObjIdl_core.h.
_RELEASE, _SHOW, _DISPLAY_NAME, _SET_OPTIONS, _SET_FOLDER, _SET_TITLE, _GET_RESULT = 2, 3, 5, 9, 12, 17, 20

# FOS_NOCHANGEDIR | FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST
_OPTIONS = 0x8 | 0x20 | 0x40 | 0x800
_FILE_SYSTEM_PATH = 0x80058000
_CANCELLED = -2147023673


def open_path(path: Path) -> None:
    """Open a file in the program Windows uses for its type, or a folder in Explorer."""
    import ctypes

    user32 = ctypes.WinDLL("user32")
    # Windows puts the new window behind the app unless the process that asks had the last input.
    # A mouse event without movement counts as input, and the right to be in front is then passed on.
    user32.mouse_event(1, 0, 0, 0, 0)
    user32.AllowSetForegroundWindow(-1)
    os.startfile(path)


def choose_folder(start: Path) -> Path | None:
    """Ask for a folder, beginning in *start*. Return None when the user closes the window without a choice."""
    import ctypes
    from ctypes import c_uint, c_void_p, c_wchar_p, pointer

    def guid(text: str) -> ctypes.Array[ctypes.c_char]:
        return ctypes.create_string_buffer(UUID(text).bytes_le, 16)

    def call(target: c_void_p, method: int, *args: object) -> None:
        methods = ctypes.cast(target, ctypes.POINTER(ctypes.POINTER(c_void_p)))[0]
        prototype = ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *(type(arg) for arg in args))
        prototype(methods[method])(target, *args)

    ole32, shell32, user32 = ctypes.OleDLL("ole32"), ctypes.OleDLL("shell32"), ctypes.WinDLL("user32")
    # Without this the window is blurry on a scaled display.
    user32.SetThreadDpiAwarenessContext(c_void_p(-4))
    user32.GetForegroundWindow.restype = c_void_p
    # The app window owns the picker, so the picker cannot open behind it.
    owner = c_void_p(user32.GetForegroundWindow())

    dialog, folder, chosen, name = c_void_p(), c_void_p(), c_void_p(), c_void_p()
    ole32.CoInitializeEx(None, 2)
    try:
        ole32.CoCreateInstance(guid(_FILE_OPEN_DIALOG), None, 1, guid(_IFILE_OPEN_DIALOG), pointer(dialog))
        call(dialog, _SET_OPTIONS, c_uint(_OPTIONS))
        call(dialog, _SET_TITLE, c_wchar_p("Folder pobierania"))
        existing = next((p for p in (start, *start.parents) if p.is_dir()), None)
        if existing is not None:
            shell32.SHCreateItemFromParsingName(
                c_wchar_p(str(existing)), None, guid(_ISHELL_ITEM), pointer(folder)
            )
            call(dialog, _SET_FOLDER, folder)
        try:
            call(dialog, _SHOW, owner)
        except OSError as exc:
            if exc.winerror == _CANCELLED:
                return None
            raise
        call(dialog, _GET_RESULT, pointer(chosen))
        call(chosen, _DISPLAY_NAME, c_uint(_FILE_SYSTEM_PATH), pointer(name))
        path = Path(ctypes.wstring_at(name.value))
        ctypes.windll.ole32.CoTaskMemFree(name)
        return path
    finally:
        for item in (chosen, folder, dialog):
            if item:
                call(item, _RELEASE)
        ole32.CoUninitialize()
