"""Best-effort progress display. Only the child process owns a window."""
from functools import lru_cache
import logging
import multiprocessing
import os
import time
from contextlib import contextmanager
from queue import Empty, Full

_current = None
CLASS = "TPLinkDownloaderProgress"


class Feed:
    def __init__(self, channel, version):
        self.channel = channel
        self.data = dict(version=version, started=time.monotonic(), sent=0)
        self.send("读取摄像头列表")

    def send(self, stage=None, **fields):
        if stage and stage != self.data.get("stage"):
            self.data.update(stage=stage, since=time.monotonic())
        self.data["sent"] += fields.pop("added", 0)
        self.data.update(fields)
        try:
            self.channel.put_nowait(self.data.copy())
        except Full:
            pass  # Every message is a full snapshot.


def enabled():
    return _current is not None


def update(stage=None, **fields):
    global _current
    if _current:
        try:
            _current.send(stage, **fields)
        except Exception:
            _current = None
            logging.warning("Progress display disconnected", exc_info=True)


@contextmanager
def session(handle, config, version):
    global _current
    if os.name != "nt" or not config.get("overlay_enabled", True):
        yield
        return
    proc = None
    try:
        if config.get("overlay_position", "top_left") != "top_left":
            raise ValueError("Only top_left is supported")
        alpha = round(255 * min(1, max(.2, float(config.get("overlay_opacity", .85)))))
        interval = min(2, max(.1, int(config.get("overlay_refresh_ms", 500))/1000))
        ctx = multiprocessing.get_context("spawn")
        channel = ctx.Queue(128)
        channel.cancel_join_thread()
        child = ctx.Process(target=display, args=(handle, channel, alpha, interval), daemon=True)
        child.start()
        proc = child
        _current = Feed(channel, version)
    except Exception:
        logging.warning("Cannot start progress display", exc_info=True)
    try:
        yield
        update("运行结束 · 请查看报告", done=True)
    except BaseException as exc:
        update("运行中断 · " + type(exc).__name__, error=True)
        raise
    finally:
        _current = None
        if proc:
            try:
                channel.put(None, timeout=.2)
                proc.join(2)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(.3)
                channel.close()
            except Exception:
                logging.warning("Progress display shutdown failed", exc_info=True)


def placement(bounds, scale, grid=None):
    x, y, right, bottom = bounds
    w, h = right-x, bottom-y
    top = round(80*scale)
    width, height = round(338*scale), round(210*scale)
    edge = round(20*scale)
    safe_bottom = min(h-round(478*scale), grid if grid is not None else h)
    if edge+width >= w/2-90*scale or top+height > safe_bottom-120*scale:
        return None
    return x+edge, y+top, width, height


def color(seconds, error):
    return ("#ff6868" if error else "#ff984b" if seconds >= 60 else
            "#ffda65" if seconds >= 30 else "#54edb3")


def render(data, scale, now):
    from PIL import Image, ImageDraw, ImageWin
    age = int(now-data["since"])
    elapsed = int(now-data["started"])
    accent = color(age, data.get("error"))
    image = Image.new("RGB", (round(338*scale), round(210*scale)), "#101c2c")
    draw = ImageDraw.Draw(image)

    def line(y, text, size=15, ink="#f3f8ff"):
        draw.text((round(14*scale), round(y*scale)), text, font=font(round(size*scale)), fill=ink)

    d = data
    line(8, f"TP-LINK   v{d['version']}      {elapsed//3600:02}:{elapsed//60%60:02}:{elapsed%60:02}", 14, "#b4c9df")
    line(33, f"{d.get('day','')}   {d.get('index','')}   {d.get('camera','')[:16]}")
    line(58, f"{age}s   {d['stage']}", 18, accent)
    line(87, f"勾选 {d.get('selected',0)}/{d.get('target','–')}     队列 {d.get('active','–')}/50     失败 {d.get('failed','–')}")
    count, total = d.get("seen", 0), d.get("total")
    line(110, f"已扫描 {count} / {total if total is not None else '–'}    本机位已提交 {d.get('submitted',0)}")
    draw.rectangle((14*scale,134*scale,322*scale,139*scale), fill="#394c60")
    if total and count:
        draw.rectangle((14*scale,134*scale,(14+308*min(1,count/total))*scale,139*scale), fill=accent)
    line(148, f"本次提交 {d['sent']} 条     平均 {60*d['sent']/max(1,elapsed):.1f} 条/分")
    line(175, d.get("note","正在初始化"), 14, "#b4c9df")
    return ImageWin.Dib(image)


@lru_cache(16)
def font(size):
    from PIL import ImageFont
    return ImageFont.truetype(os.path.join(os.environ["WINDIR"], "Fonts", "msyh.ttc"), size)


def display(host, channel, alpha, interval):
    import ctypes
    import win32api
    import win32con as c
    import win32gui as g
    user = ctypes.windll.user32
    user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    dib = None

    def callback(hwnd, msg, wp, lp):
        if msg == c.WM_NCHITTEST:
            return -1
        if msg == c.WM_MOUSEACTIVATE:
            return 3
        if msg == c.WM_PAINT:
            dc, paint = g.BeginPaint(hwnd)
            try:
                if dib:
                    dib.draw(dc, g.GetClientRect(hwnd))
            finally:
                g.EndPaint(hwnd, paint)
            return 0
        return g.DefWindowProc(hwnd, msg, wp, lp)

    wc = g.WNDCLASS()
    wc.hInstance = win32api.GetModuleHandle(None)
    wc.lpszClassName, wc.lpfnWndProc = CLASS, callback
    g.RegisterClass(wc)
    style = c.WS_EX_LAYERED | c.WS_EX_TRANSPARENT | c.WS_EX_TOOLWINDOW | 0x08000000
    hwnd = g.CreateWindowEx(style, CLASS, "", c.WS_POPUP, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
    g.SetLayeredWindowAttributes(hwnd, 0, alpha, 2)
    data = None
    deadline = refresh = 0
    while g.IsWindow(host) and not g.PumpWaitingMessages():
        now = time.monotonic()
        if deadline and now >= deadline:
            break
        try:
            while True:
                item = channel.get_nowait()
                if item is None:
                    deadline = now + (1.4 if data and data.get("error") else .6)
                    refresh = 0
                    break
                data = item
        except Empty:
            pass
        if not data or g.GetForegroundWindow() != host or g.IsIconic(host):
            if g.IsWindowVisible(hwnd):
                g.ShowWindow(hwnd, c.SW_HIDE)
            refresh = 0
        else:
            scale = (user.GetDpiForWindow(host) or 96)/96
            rect = placement(g.GetWindowRect(host), scale, data.get("grid"))
            if not rect:
                g.ShowWindow(hwnd, c.SW_HIDE)
                refresh = 0
            elif now >= refresh:
                dib = render(data, scale, now)
                g.SetWindowPos(hwnd, c.HWND_TOPMOST, *rect, c.SWP_NOACTIVATE | c.SWP_SHOWWINDOW)
                g.InvalidateRect(hwnd, None, False)
                g.UpdateWindow(hwnd)
                refresh = now + interval
        time.sleep(.05)
    g.DestroyWindow(hwnd)
