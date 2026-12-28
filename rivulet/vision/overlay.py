"""agent 光标高亮圈 — Windows 透明置顶窗口显示点击目标（纯 ctypes，零依赖）。

参考 trycua/cua 的 agent cursor：动作执行前在目标坐标短暂显示一个半透明
圆环（后台线程显示 ~600ms 后自动销毁），用户在真实桌面可见 agent 意图。

实现：WS_EX_LAYERED 窗口 + UpdateLayeredWindow 带 32bpp BGRA 位图
（per-pixel alpha，圆环外全透明、不拦截鼠标事件 WS_EX_TRANSPARENT）。
非 Windows 平台 / 失败时静默降级为 no-op——视觉增强不应破坏动作本身。
"""
import ctypes
import threading
import time
from contextlib import contextmanager
from ctypes import wintypes

try:
    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32  # GetModuleHandleW 在 kernel32（user32 无此函数）
except AttributeError:
    _user32 = _gdi32 = _kernel32 = None

_enabled = True  # register_vision_tools 按 config vision.cursor_ring 设置
_RING_DEFAULT_MS = 650

if _user32 is not None:
    # 显式声明函数签名：ctypes 默认把参数/返回值当 32 位 c_int，
    # 64 位句柄会被截断（HBITMAP/HDC/HWND）或大整数直接 OverflowError
    _HWND, _HDC = wintypes.HWND, wintypes.HDC
    _user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                                        wintypes.DWORD, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, _HWND, wintypes.HMENU,
                                        wintypes.HINSTANCE, wintypes.LPVOID]
    _user32.CreateWindowExW.restype = _HWND
    _user32.RegisterClassW.argtypes = [ctypes.c_void_p]
    _user32.RegisterClassW.restype = wintypes.ATOM
    _user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    _user32.LoadCursorW.restype = wintypes.HANDLE
    _user32.SetWindowLongW.argtypes = [_HWND, ctypes.c_int, ctypes.c_long]
    _user32.SetWindowLongW.restype = ctypes.c_long
    _user32.GetDC.argtypes = [_HWND]
    _user32.GetDC.restype = _HDC
    _user32.ReleaseDC.argtypes = [_HWND, _HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.UpdateLayeredWindow.argtypes = [_HWND, _HDC, ctypes.c_void_p, ctypes.c_void_p,
                                            _HDC, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.c_void_p, wintypes.DWORD]
    _user32.UpdateLayeredWindow.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [_HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [_HWND, _HWND, ctypes.c_int, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, wintypes.UINT]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.DestroyWindow.argtypes = [_HWND]
    _user32.DefWindowProcW.argtypes = [_HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT,
                                    wintypes.UINT, ctypes.c_void_p]
    _gdi32.CreateBitmap.restype = wintypes.HANDLE
    _gdi32.CreateCompatibleDC.argtypes = [_HDC]
    _gdi32.CreateCompatibleDC.restype = _HDC
    _gdi32.SelectObject.argtypes = [_HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.DeleteDC.argtypes = [_HDC]
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.CreateDIBSection.argtypes = [_HDC, ctypes.c_void_p, wintypes.UINT,
                                        ctypes.POINTER(ctypes.c_void_p),
                                        wintypes.HANDLE, wintypes.DWORD]
    _gdi32.CreateDIBSection.restype = wintypes.HANDLE


class _BMIH(ctypes.Structure):
    """BITMAPINFOHEADER（CreateDIBSection 用，自顶向下 32bpp）。"""
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long),
                ("biHeight", ctypes.c_long), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]


def _dib_section(hdc, w: int, h: int, bgra: bytes):
    """32bpp DIB section + 拷入 BGRA premultiplied 像素（返回 HBITMAP）。

    CreateBitmap 的 DDB 不保证 alpha 通道，AC_SRC_ALPHA 合成时整窗透明；
    UpdateLayeredWindow 标准做法是内存 32bpp DIB（CreateDIBSection）。
    """
    bmi = _BMIH()
    bmi.biSize = ctypes.sizeof(_BMIH)
    bmi.biWidth = int(w)
    bmi.biHeight = -int(h)  # 负值 = 自顶向下（与 PIL 行序一致）
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bits = ctypes.c_void_p()
    hbmp = _gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if hbmp and bits.value:
        ctypes.memmove(bits.value, bgra, len(bgra))
    return hbmp


def set_enabled(enabled: bool) -> None:
    """config vision.cursor_ring 控制开关。"""
    global _enabled
    _enabled = bool(enabled)


def _ring_png(size: int = 56, color=(42, 245, 212), width: int = 5):
    """生成圆环 RGBA 图（中心透明、外缘柔边）。"""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    dr = ImageDraw.Draw(img)
    r = size // 2 - width // 2 - 2
    cx = cy = size // 2
    # 外圈（半透明粗环）+ 内圈（实心细环），两点钟方向开口指示方位
    dr.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color + (125,), width=width + 3)
    dr.ellipse([cx - r + 2, cy - r + 2, cx + r - 2, cy + r - 2],
               outline=(245, 255, 252, 255), width=2)
    dr.ellipse([cx - r, cy - r, cx + r, cy + r], outline=color + (255,), width=2)
    # 顶部小箭头提示"即将点击此处"
    dr.polygon([(cx - 4, cy - r - 6), (cx + 4, cy - r - 6), (cx, cy - r + 2)], fill=color + (255,))
    return img


_CURSOR_HOTSPOT = (10, 8)


def _cursor_png():
    """Draw a thick Jade Glass pointer halo at the physical pointer hotspot."""
    from PIL import Image, ImageDraw
    scale = 3
    image = Image.new("RGBA", (48 * scale, 52 * scale))
    draw = ImageDraw.Draw(image)
    points = [(10, 8), (10, 38), (18, 31), (24, 45), (30, 42),
              (24, 29), (35, 28)]
    points = [(x * scale, y * scale) for x, y in points]
    draw.polygon(points, fill="#9FD5BC")
    draw.line(points + [points[0]], fill="#206448", width=4 * scale, joint="curve")
    return image.resize((48, 52), Image.Resampling.LANCZOS)


def _show_ring_at(x: int, y: int, ms: int = _RING_DEFAULT_MS, *, follow_stop=None) -> None:
    """在 (x,y) 显示圆环 ms 毫秒后自动销毁（无阻塞：内部后台线程）。"""
    if not _enabled or _user32 is None:
        return

    def _run():
        hwnd = None
        try:
            from PIL import Image
            img = _cursor_png() if follow_stop is not None else _ring_png()
            w, h = img.size
            offset_x, offset_y = (_CURSOR_HOTSPOT if follow_stop is not None else (w // 2, h // 2))
            # 位图数据 → 预乘 alpha 的 BGRA（AC_SRC_ALPHA 合成要求 premultiplied
            # 像素；RGBA 直出不预乘，半透明边缘按预乘公式合成会明显偏亮发白）
            rgba = img.tobytes("raw", "RGBA")
            n_px = len(rgba)
            bgra = bytearray(n_px)
            for i in range(0, n_px, 4):
                a = rgba[i + 3]
                if a and a != 255:
                    bgra[i] = rgba[i + 2] * a // 255
                    bgra[i + 1] = rgba[i + 1] * a // 255
                    bgra[i + 2] = rgba[i] * a // 255
                else:
                    bgra[i] = rgba[i + 2]
                    bgra[i + 1] = rgba[i + 1]
                    bgra[i + 2] = rgba[i]
                bgra[i + 3] = a

            hinst = _kernel32.GetModuleHandleW(None)
            cls = "GpaAgentRing"
            WNDCLASS = wintypes.WNDCLASSW if hasattr(wintypes, "WNDCLASSW") else None
            # WNDCLASSW 可能缺失（ctypes 版本差异），手动构造等价结构
            if WNDCLASS is None:
                class WndClassW(ctypes.Structure):
                    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", ctypes.c_void_p),
                                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                                ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]
                WNDCLASS = WndClassW
            wc = WNDCLASS()
            wc.style = 0
            wc.lpfnWndProc = ctypes.cast(_wnd_proc_addr, ctypes.c_void_p)  # WINFUNCTYPE 实例须 cast
            wc.cbClsExtra = 0
            wc.cbWndExtra = 0
            wc.hInstance = hinst
            wc.hCursor = _user32.LoadCursorW(None, 32512)  # IDC_ARROW
            wc.lpszClassName = cls
            # 类可能已注册（ERROR_CLASS_ALREADY_EXISTS=1410），失败不致命
            _user32.RegisterClassW(ctypes.byref(wc))

            hwnd = _user32.CreateWindowExW(
                0, cls, None, 0x80000000,  # WS_POPUP
                x - offset_x, y - offset_y, w, h,
                None, None, hinst, None)
            if not hwnd:
                return
            # WS_EX_LAYERED|TOOLWINDOW|TRANSPARENT（不抢焦点、不拦鼠标）
            _user32.SetWindowLongW(hwnd, -20, 0x00080000 | 0x00000080 | 0x00000020 | 0x08000000)
            try:
                affinity = _user32.SetWindowDisplayAffinity
                affinity.argtypes = [_HWND, wintypes.DWORD]
                affinity(hwnd, 0x11)
            except (AttributeError, OSError):
                pass
            # 置顶必须 SetWindowPos(HWND_TOPMOST)：SetWindowLongW 设置的
            # WS_EX_TOPMOST 位不会真正改变 Z 序（官方文档亦要求走 SetWindowPos）
            _user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0,
                                 0x0001 | 0x0002 | 0x0010)  # SWP_NOSIZE|NOMOVE|NOACTIVATE
            _user32.ShowWindow(hwnd, 8)  # SW_SHOWNA（不激活）

            # 分层窗口更新：GDI 资源成对释放（GetDC/ReleaseDC、CreateCompatibleDC/
            # DeleteDC、CreateDIBSection/DeleteObject），任一步失败都不泄漏
            hdc_screen = hdc_mem = hbmp = None
            try:
                hdc_screen = _user32.GetDC(None)
                if not hdc_screen:
                    return
                hbmp = _dib_section(hdc_screen, w, h, bgra)
                if not hbmp:
                    return
                hdc_mem = _gdi32.CreateCompatibleDC(hdc_screen)
                if not hdc_mem:
                    return
                old = _gdi32.SelectObject(hdc_mem, hbmp)
                # BLENDFUNCTION 四字节：BlendOp=AC_SRC_OVER(0) | BlendFlags=0 |
                # SourceConstantAlpha=255 保留每像素透明度 | AlphaFormat=AC_SRC_ALPHA(1)。
                # AlphaFormat 只接受 0/1，填 255 会使 UpdateLayeredWindow 恒失败（无任何报错）
                b = (ctypes.c_ubyte * 4)(0, 0, 255, 1)
                pt_dst = (ctypes.c_long * 2)(x - offset_x, y - offset_y)
                pt_src = (ctypes.c_long * 2)(0, 0)
                sz = (ctypes.c_long * 2)(w, h)
                ok = _user32.UpdateLayeredWindow(hwnd, hdc_screen, pt_dst, sz,
                                                 hdc_mem, pt_src, 0, ctypes.byref(b), 2)  # ULW_ALPHA
                if not ok:
                    return  # 高亮为纯视觉增强：失败静默降级（不破坏动作本身）
                if follow_stop is None:
                    time.sleep(ms / 1000.0)
                else:
                    point = wintypes.POINT()
                    while not follow_stop.wait(0.025):
                        if _user32.GetCursorPos(ctypes.byref(point)):
                            _user32.SetWindowPos(hwnd, wintypes.HWND(-1),
                                                 point.x - offset_x, point.y - offset_y,
                                                 0, 0, 0x0001 | 0x0010)
            finally:
                if hdc_mem:
                    _gdi32.DeleteDC(hdc_mem)
                if hdc_screen:
                    _user32.ReleaseDC(None, hdc_screen)
                if hbmp:
                    _gdi32.DeleteObject(hbmp)
        except Exception:
            pass
        finally:
            if hwnd:
                try:
                    _user32.DestroyWindow(hwnd)
                except Exception:
                    pass

    threading.Thread(target=_run, daemon=True, name="agent-ring").start()


_WNDPROC = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


def _wnd_proc(hwnd, msg, wparam, lparam):
    if msg == 0x0010:  # WM_CLOSE
        _user32.DestroyWindow(hwnd)
        return 0
    if msg == 0x0002:  # WM_DESTROY
        _user32.PostQuitMessage(0)
        return 0
    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)


_wnd_proc_addr = _WNDPROC(_wnd_proc)


def show_ring(x, y, ms: int = _RING_DEFAULT_MS) -> None:
    """动作执行前在物理坐标 (x,y) 显示高亮圆环（无阻塞）。"""
    try:
        _show_ring_at(int(x), int(y), int(ms))
    except Exception:
        pass


def show_cursor_ring() -> None:
    """Highlight the current pointer before keyboard input on Windows."""
    if _user32 is None or not _enabled:
        return
    try:
        point = wintypes.POINT()
        if _user32.GetCursorPos(ctypes.byref(point)):
            show_ring(point.x, point.y)
    except (AttributeError, OSError):
        pass


@contextmanager
def agent_cursor(enabled=True):
    """Show a click-through green pointer while an agent dispatches input."""
    if not enabled or not _enabled or _user32 is None:
        yield
        return
    point = wintypes.POINT()
    try:
        available = _user32.GetCursorPos(ctypes.byref(point))
    except (AttributeError, OSError):
        available = False
    if not available:
        yield
        return
    stop = threading.Event()
    _show_ring_at(point.x, point.y, follow_stop=stop)
    try:
        yield
    finally:
        # Keep the pointer visible briefly even for an immediate click.
        timer = threading.Timer(0.5, stop.set)
        timer.daemon = True
        timer.start()
