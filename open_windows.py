"""Open the session's Chrome windows, each maximised on its own screen.

Run by ops/start_managed.bat once api.py is listening. Each [[browser.windows]]
entry in config.toml is one Chrome window: its tabs in order (the first is the
one showing), on the screen whose monitor ID contains `screen`. Monitor numbers
reshuffle between boots, so screens are matched by ID, never by number:

    python dashboard/open_windows.py --list     the screens and their IDs
    python dashboard/open_windows.py            open the configured windows

A window is skipped when that screen already has a Chrome window showing the
first tab's page, so running the session shortcut twice does not stack copies.
Exits 1 when no window is configured, so the caller can fall back to opening
the scoreboard.

Windows only; standard library only.
"""
import argparse
import ctypes
import ctypes.wintypes as w
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import ops_config as cfg  # noqa: E402

user32 = ctypes.windll.user32
# Per-monitor DPI aware, so every rectangle below is in physical pixels and a
# window lands where it should on screens with different scaling.
user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))

SW_RESTORE, SW_MAXIMIZE = 9, 3
SWP_NOZORDER = 0x0004
EDD_GET_DEVICE_INTERFACE_NAME = 1


class MONITORINFOEX(ctypes.Structure):
    _fields_ = [("cbSize", w.DWORD), ("rcMonitor", w.RECT), ("rcWork", w.RECT),
                ("dwFlags", w.DWORD), ("szDevice", w.WCHAR * 32)]


class DISPLAY_DEVICE(ctypes.Structure):
    _fields_ = [("cb", w.DWORD), ("DeviceName", w.WCHAR * 32), ("DeviceString", w.WCHAR * 128),
                ("StateFlags", w.DWORD), ("DeviceID", w.WCHAR * 128), ("DeviceKey", w.WCHAR * 128)]


def monitors():
    """[{device, id, rect, work, primary}] for every active monitor.

    `id` is the monitor's device path, e.g. DISPLAY#ABC1234#5&...&XYZ5677#...:
    the EDID maker and model (SEC = Seiko Epson, BNQ = BenQ) plus the port.
    """
    out = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_int, w.HMONITOR, w.HDC, ctypes.POINTER(w.RECT), w.LPARAM)

    def each(hmon, _dc, _rect, _lp):
        mi = MONITORINFOEX()
        mi.cbSize = ctypes.sizeof(mi)
        user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
        dd = DISPLAY_DEVICE()
        dd.cb = ctypes.sizeof(dd)
        user32.EnumDisplayDevicesW(mi.szDevice, 0, ctypes.byref(dd), EDD_GET_DEVICE_INTERFACE_NAME)
        r, k = mi.rcMonitor, mi.rcWork
        out.append({"device": mi.szDevice, "id": dd.DeviceID, "primary": bool(mi.dwFlags & 1),
                    "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top),
                    "work": (k.left, k.top, k.right - k.left, k.bottom - k.top)})
        return 1

    user32.EnumDisplayMonitors(0, 0, proc(each), 0)
    return out


def find_screen(key, mons):
    """The one monitor whose ID contains `key` ("primary" names the primary)."""
    if key.lower() == "primary":
        hits = [m for m in mons if m["primary"]]
    else:
        hits = [m for m in mons if key.lower() in m["id"].lower()]
    if len(hits) == 1:
        return hits[0]
    print("Screen %r matches %d monitors%s -- see --list." % (
        key, len(hits), " (is it switched on?)" if not hits else ""))
    return None


def chrome_windows():
    """{hwnd: title} of visible top-level Chrome browser windows."""
    found = {}
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, w.HWND, w.LPARAM)
    cls = ctypes.create_unicode_buffer(64)
    title = ctypes.create_unicode_buffer(512)

    def each(hwnd, _lp):
        if user32.IsWindowVisible(hwnd):
            user32.GetClassNameW(hwnd, cls, 64)
            user32.GetWindowTextW(hwnd, title, 512)
            # A browser window's title ends "- Google Chrome" (plus the profile
            # name when there are several); installed-app windows do not.
            if cls.value == "Chrome_WidgetWin_1" and " - Google Chrome" in title.value:
                found[hwnd] = title.value
        return True

    user32.EnumWindows(proc(each), 0)
    return found


def window_monitor(hwnd, mons):
    """The monitor holding most of the window (Windows' own choice)."""
    mi = MONITORINFOEX()
    mi.cbSize = ctypes.sizeof(mi)
    user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), ctypes.byref(mi))
    return next((m for m in mons if m["device"] == mi.szDevice), None)


def page_title(url):
    """The <title> of one of our pages, to recognise a window already open."""
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            m = re.search(rb"<title>(.*?)</title>", r.read(20000), re.S | re.I)
            return m.group(1).decode("utf-8", "replace").strip() if m else None
    except OSError:
        return None


def full_url(tab, base):
    return tab if re.match(r"^[a-z]+://", tab) else base + "/" + tab.lstrip("/")


def place(hwnd, mon):
    """Move the window onto the monitor and maximise it there."""
    x, y, cx, cy = mon["work"]
    user32.ShowWindow(hwnd, SW_RESTORE)
    user32.SetWindowPos(hwnd, 0, x, y, cx, cy, SWP_NOZORDER)
    user32.ShowWindow(hwnd, SW_MAXIMIZE)


def open_window(chrome, urls, timeout=15):
    """Start a new Chrome window with these tabs; return its handle or None."""
    before = set(chrome_windows())
    subprocess.Popen([chrome, "--new-window", *urls])
    deadline = time.time() + timeout
    while time.time() < deadline:
        new = set(chrome_windows()) - before
        if new:
            time.sleep(0.5)   # let it finish its first layout before moving it
            return new.pop()
        time.sleep(0.25)
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="show the screens and their IDs, then exit")
    args = ap.parse_args()

    mons = monitors()
    if args.list:
        for m in sorted(mons, key=lambda m: m["rect"][0]):
            print("%-14s %s  at x=%-6d %dx%d%s" % (m["device"], m["id"], m["rect"][0], m["rect"][2],
                                                  m["rect"][3], "  (primary)" if m["primary"] else ""))
        print("\nUse any part of an ID unique to that screen as `screen` in [[browser.windows]].")
        return 0

    windows = cfg.get("browser.windows", [])
    if not windows:
        return 1
    chrome = cfg.tool("paths.chrome")
    base = "http://localhost:%d" % cfg.get("ports.scoreboard")   # the dashboard pages

    for win in windows:
        mon = find_screen(win["screen"], mons)
        urls = [full_url(t, base) for t in win["tabs"]]
        if not mon or not urls:
            continue
        title = page_title(urls[0]) if urls[0].startswith(base) else None
        if title and any(t.startswith(title) and (window_monitor(h, mons) or {}).get("device") == mon["device"]
                         for h, t in chrome_windows().items()):
            print("%s: already open on %s" % (title, win["screen"]))
            continue
        hwnd = open_window(chrome, urls)
        if hwnd is None:
            print("Chrome did not open a window for %s" % win["screen"])
            continue
        place(hwnd, mon)
        print("Opened %s on %s" % (", ".join(win["tabs"]), win["screen"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
