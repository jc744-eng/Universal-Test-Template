"""Move one validated workspace to the desktop user's trash. Never purge on error."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def available() -> bool:
    if sys.platform == "win32":
        return True
    if sys.platform == "darwin":
        return os.access("/usr/bin/osascript", os.X_OK)
    return sys.platform.startswith("linux") and os.access("/usr/bin/gio", os.X_OK)


def move(folder: Path) -> None:
    if not available() or not folder.is_absolute() or folder.resolve(strict=True) != folder:
        raise OSError("system trash unavailable")
    if not folder.is_dir() or folder.is_symlink() or getattr(folder.lstat(), "st_file_attributes", 0) & 0x400:
        raise OSError("not a regular directory")
    if sys.platform == "win32":
        _windows_recycle(folder)
    else:
        # Pass the path as data. Neither command has a permanent-delete fallback.
        command = (["/usr/bin/osascript", "-l", "JavaScript", "-e", _MAC_TRASH, "--", str(folder)]
                   if sys.platform == "darwin" else ["/usr/bin/gio", "trash", "--", str(folder)])
        if subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, check=False).returncode:
            raise OSError("system trash refused the folder")
    if os.path.lexists(folder):
        raise OSError("folder still present")


_MAC_TRASH = """
ObjC.import('Foundation')
function run(argv) {
  const url = $.NSURL.fileURLWithPath(argv[0])
  if (!$.NSFileManager.defaultManager.trashItemAtURLResultingItemURLError(url, Ref(), Ref()))
    throw new Error('trash unavailable')
}
"""


def _windows_recycle(folder: Path) -> None:
    """ITransferSource.RecycleItem only. Require the new shell item as a receipt."""
    import ctypes as c
    from uuid import UUID

    def guid(value):
        return (c.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le)

    # Windows SDK ShObjIdl_core.h, ShlGuid.h and KnownFolders.h.
    shell_item = guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")
    transfer_handler = guid("d5e346a1-f753-4932-b403-4574800e2498")
    transfer_source = guid("00adb003-bde9-45c6-8e29-d09f9353e108")
    recycle_bin = guid("b7534046-3ecb-4c18-be4e-64cd4cb7d6ac")
    ptr = c.c_void_p

    def method(obj, slot, *args):
        table = c.cast(obj, c.POINTER(c.POINTER(ptr))).contents
        return c.WINFUNCTYPE(c.c_long, ptr, *args)(table[slot])

    def checked(hr, result):
        if hr < 0 or not result:
            raise OSError(hr, "Windows shell could not recycle the folder")

    kernel = c.WinDLL("kernel32")
    if len(folder.drive) != 2 or kernel.GetDriveTypeW(c.c_wchar_p(folder.anchor)) != 3:  # DRIVE_FIXED
        raise OSError("not a fixed local drive")
    shell = c.WinDLL("shell32")
    ole = c.WinDLL("ole32")
    source, target, transfer, receipt = ptr(), ptr(), ptr(), ptr()
    hr = ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED on the request thread
    if hr < 0:
        raise OSError(hr, "could not initialize Windows shell")
    try:
        checked(shell.SHCreateItemFromParsingName(c.c_wchar_p(str(folder)), None, shell_item,
                                                  c.byref(source)), source)
        checked(shell.SHGetKnownFolderItem(recycle_bin, 0, None, shell_item, c.byref(target)), target)
        bind = method(source, 3, ptr, ptr, ptr, ptr)  # IShellItem.BindToHandler
        checked(bind(source, None, transfer_handler, transfer_source, c.byref(transfer)), transfer)
        recycle = method(transfer, 8, ptr, ptr, c.c_uint, ptr)  # ITransferSource.RecycleItem
        checked(recycle(transfer, source, target, 0, c.byref(receipt)), receipt)
    finally:
        for obj in (receipt, transfer, target, source):
            if obj:
                method(obj, 2)(obj)  # IUnknown.Release
        ole.CoUninitialize()
