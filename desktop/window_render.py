import ctypes as c
from ctypes import wintypes as w

from PIL import Image

from .win_ui import gdi, require, user


class BitmapHeader(c.Structure):
    _fields_ = [
        ("size", w.DWORD), ("width", w.LONG), ("height", w.LONG),
        ("planes", w.WORD), ("bits", w.WORD), ("compression", w.DWORD),
        ("bytes", w.DWORD), ("x", w.LONG), ("y", w.LONG),
        ("colors", w.DWORD), ("important", w.DWORD),
    ]


gdi.CreateCompatibleDC.argtypes = [w.HDC]
gdi.CreateCompatibleDC.restype = w.HDC
gdi.CreateDIBSection.argtypes = [w.HDC, c.POINTER(BitmapHeader), w.UINT, c.POINTER(c.c_void_p), w.HANDLE, w.DWORD]
gdi.CreateDIBSection.restype = w.HBITMAP
gdi.SelectObject.argtypes = [w.HDC, w.HANDLE]
gdi.SelectObject.restype = w.HANDLE
gdi.DeleteDC.argtypes = [w.HDC]
user.PrintWindow.argtypes = [w.HWND, w.HDC, w.UINT]
user.IsHungAppWindow.argtypes = [w.HWND]
PW_CLIENTONLY = 1
PW_RENDERFULLCONTENT = 2


def render_client(hwnd, width, height):
    require(not user.IsHungAppWindow(hwnd), "Выбранное окно не отвечает")
    header = BitmapHeader(c.sizeof(BitmapHeader), width, -height, 1, 32)
    pixels = c.c_void_p()
    dc = gdi.CreateCompatibleDC(None)
    require(dc, "Не удалось создать контекст окна")
    bitmap = original = None
    try:
        bitmap = gdi.CreateDIBSection(dc, c.byref(header), 0, c.byref(pixels), None, 0)
        require(bitmap and pixels.value, "Не удалось выделить кадр окна")
        original = gdi.SelectObject(dc, bitmap)
        require(original, "Не удалось подготовить кадр окна")
        require(user.PrintWindow(hwnd, dc, PW_CLIENTONLY | PW_RENDERFULLCONTENT), "Окно не поддерживает отдельный захват")
        gdi.GdiFlush()
        buffer = (c.c_char * (width * height * 4)).from_address(pixels.value)
        image = Image.frombytes("RGB", (width, height), buffer, "raw", "BGRX")
        require(any(lo != hi for lo, hi in image.getextrema()), "Окно вернуло пустой кадр")
        return image
    finally:
        if original:
            gdi.SelectObject(dc, original)
        if bitmap:
            gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)
