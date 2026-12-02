"""
O2C SMOKE TEST WITH EVIDENCE PACK - SAP DE1, no GUI scripting needed

One run does:
  1. Log on to DE1 (sapshcut.exe, password prompted - never stored)
  2. VA01 - initial screen: order type + sales area
  3. VA01 - header + items from the JSON config
  4. VA01 - save the order (skipped with --dry-run)
  5. VA03 - re-open the new order and read its NUMBER from the window title
  6. SE38 - run report ZAE_ZVD8 (with a variant if one is configured)
  7. Write an HTML evidence report with timestamped screenshots, PASS/FAIL per step

Everything is driven by real keystrokes (Windows API via ctypes) - standard library only.
Keep hands off mouse/keyboard while it runs.

Usage:
  python C:\\SAPAuto\\o2c_smoketest.py                      full run (creates an order)
  python C:\\SAPAuto\\o2c_smoketest.py --dry-run            fill the order but do not save
  python C:\\SAPAuto\\o2c_smoketest.py --step               pause before every step (calibration)
  python C:\\SAPAuto\\o2c_smoketest.py --fresh-logon        always log on, even if SAP is already open
(If SAP is already logged on and showing SAP Easy Access, that window is reused - no password.)
"""

import argparse
import datetime as dt
import getpass
import html
import json
import os
import re
import struct
import subprocess
import sys
import time
import zlib

IS_WIN = os.name == "nt"
if IS_WIN:
    import ctypes
    import ctypes.wintypes as wt

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    try:
        user32.SetProcessDPIAware()          # real pixel coordinates for screenshots
    except Exception:
        pass

SAPSHCUT_CANDIDATES = [
    r"C:\Program Files (x86)\SAP\FrontEnd\SAPGUI\sapshcut.exe",
    r"C:\Program Files\SAP\FrontEnd\SAPGUI\sapshcut.exe",
]
SAP_CLASS = "SAP_FRONTEND_SESSION"
VK = {"ENTER": 0x0D, "ESC": 0x1B, "TAB": 0x09, "HOME": 0x24, "END": 0x23, "DELETE": 0x2E,
      "UP": 0x26, "DOWN": 0x28, "LEFT": 0x25, "RIGHT": 0x27,
      "SHIFT": 0x10, "CTRL": 0x11, "ALT": 0x12,
      "F1": 0x70, "F2": 0x71, "F3": 0x72, "F4": 0x73, "F5": 0x74, "F6": 0x75,
      "F7": 0x76, "F8": 0x77, "F11": 0x7A, "F12": 0x7B, "SLASH": 0xBF}


def log(msg):
    print(time.strftime("%H:%M:%S"), " ", msg, flush=True)


# =========================================================================== #
#  Keyboard + window helpers (Windows API)
# =========================================================================== #
if IS_WIN:
    ULONG_PTR = ctypes.c_size_t

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                    ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                    ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ULONG_PTR)]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                    ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                    ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                    ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                    ("biClrImportant", wt.DWORD)]

    # 64-bit safe signatures for GDI handles
    user32.GetDC.restype = wt.HDC
    user32.GetDC.argtypes = [wt.HWND]
    user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    user32.GetForegroundWindow.restype = wt.HWND
    gdi32.CreateCompatibleDC.restype = wt.HDC
    gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.SelectObject.restype = wt.HGDIOBJ
    gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    gdi32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                             wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
    gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                                ctypes.c_void_p, wt.UINT]
    gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    gdi32.DeleteDC.argtypes = [wt.HDC]

KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, INPUT_KEYBOARD = 0x2, 0x4, 1


def _send(events):
    arr = (INPUT * len(events))()
    for i, (vk, scan, flags) in enumerate(events):
        arr[i].type = INPUT_KEYBOARD
        arr[i].ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    user32.SendInput(len(events), arr, ctypes.sizeof(INPUT))
    time.sleep(0.05)


def vk_of(key):
    k = key.upper()
    if k in VK:
        return VK[k]
    if len(k) == 1 and k.isalnum():
        return ord(k)
    raise ValueError(f"Unknown key '{key}'")


def press(key, *mods):
    code = vk_of(key)
    ev = [(vk_of(m), 0, 0) for m in mods] + [(code, 0, 0), (code, 0, KEYEVENTF_KEYUP)]
    ev += [(vk_of(m), 0, KEYEVENTF_KEYUP) for m in reversed(mods)]
    _send(ev)


def type_text(text):
    for ch in text:
        _send([(0, ord(ch), KEYEVENTF_UNICODE), (0, ord(ch), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)])


def replace_field_text(text):
    press("HOME")
    press("END", "SHIFT")
    if text:
        type_text(text)
    else:
        press("DELETE")


def window_title(hwnd):
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def window_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def sap_windows():
    found = []
    proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def cb(hwnd, _):
        if user32.IsWindowVisible(hwnd) and window_class(hwnd) == SAP_CLASS:
            found.append(hwnd)
        return True

    user32.EnumWindows(proc(cb), 0)
    return found


def focus(hwnd):
    fg = user32.GetForegroundWindow()
    if fg == hwnd or (fg and window_class(fg) == SAP_CLASS):
        return
    user32.ShowWindow(hwnd, 9)
    _send([(VK["ALT"], 0, 0), (VK["ALT"], 0, KEYEVENTF_KEYUP)])
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.6)
    fg = user32.GetForegroundWindow()
    if not fg or window_class(fg) != SAP_CLASS:
        raise RuntimeError("Could not bring the SAP window to the front - click it once and rerun")


def wait_until(check, timeout, what):
    end = time.time() + timeout
    while time.time() < end:
        result = check()
        if result:
            return result
        time.sleep(0.4)
    raise TimeoutError(f"Timed out after {int(timeout)}s waiting for {what}")


def wait_title(hwnd, text, timeout, exclude=None):
    def ok():
        t = window_title(hwnd).lower()
        return text.lower() in t and not (exclude and exclude.lower() in t)
    wait_until(ok, timeout, f"screen '{text}'")
    time.sleep(0.8)
    return window_title(hwnd)


def close_popups(hwnd, max_tries=3):
    """Close any SAP pop-up still in front of the main window (Esc)."""
    for _ in range(max_tries):
        fg = user32.GetForegroundWindow()
        if not fg or fg == hwnd or window_class(fg) != SAP_CLASS:
            return
        log(f"         closing pop-up: '{window_title(fg)}'")
        press("ESC")
        time.sleep(1)


def goto_tcode(hwnd, tcode):
    focus(hwnd)
    close_popups(hwnd)
    focus(hwnd)
    press("SLASH", "CTRL")
    time.sleep(0.3)
    replace_field_text(f"/n{tcode}")
    press("ENTER")


# =========================================================================== #
#  Screenshot -> PNG (pure standard library)
# =========================================================================== #
def write_png(path, width, height, bgra):
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        row = bgra[y * stride:(y + 1) * stride]
        rgb = bytearray(width * 3)
        rgb[0::3] = row[2::4]
        rgb[1::3] = row[1::4]
        rgb[2::3] = row[0::4]
        raw += b"\x00" + rgb

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    with open(path, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
        f.write(chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)))
        f.write(chunk(b"IDAT", zlib.compress(bytes(raw), 6)))
        f.write(chunk(b"IEND", b""))


def capture_window(hwnd, path):
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    x, y = rect.left, rect.top
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        raise RuntimeError("SAP window has no size (minimised?)")
    screen = user32.GetDC(None)
    mem = gdi32.CreateCompatibleDC(screen)
    bmp = gdi32.CreateCompatibleBitmap(screen, w, h)
    old = gdi32.SelectObject(mem, bmp)
    gdi32.BitBlt(mem, 0, 0, w, h, screen, x, y, 0x00CC0020 | 0x40000000)  # SRCCOPY|CAPTUREBLT
    bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    buf = ctypes.create_string_buffer(w * h * 4)
    gdi32.GetDIBits(mem, bmp, 0, h, buf, ctypes.byref(bmi), 0)
    gdi32.SelectObject(mem, old)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem)
    user32.ReleaseDC(None, screen)
    write_png(path, w, h, buf.raw)


# =========================================================================== #
#  HTML evidence report
# =========================================================================== #
def write_report(path, meta, steps):
    passed = sum(1 for s in steps if s["status"] == "PASS")
    failed = sum(1 for s in steps if s["status"] == "FAIL")
    overall = "PASS" if failed == 0 and passed > 0 else "FAIL"
    color = {"PASS": "#1a7f37", "FAIL": "#cf222e", "SKIPPED": "#6e7781"}
    rows = []
    for s in steps:
        img = (f'<a href="{html.escape(s["screenshot"])}"><img src="{html.escape(s["screenshot"])}" '
               f'alt="screenshot"></a>' if s.get("screenshot") else "-")
        rows.append(
            f"<tr><td>{s['no']}</td><td><b>{html.escape(s['name'])}</b>"
            f"<div class='d'>{html.escape(s.get('detail', ''))}</div></td>"
            f"<td>{s['time']}</td><td>{s['duration']:.1f}s</td>"
            f"<td>{html.escape(s.get('title', ''))}</td>"
            f"<td><span class='b' style='background:{color[s['status']]}'>{s['status']}</span></td>"
            f"<td>{img}</td></tr>")
    meta_rows = "".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(str(v))}</td></tr>"
                        for k, v in meta.items())
    doc = f"""<!doctype html><html><head><meta charset="utf-8">
<title>O2C Smoke Test - {html.escape(meta.get('Run ID', ''))}</title>
<style>
body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#1f2328;background:#fff}}
h1{{margin:0 0 4px}} .sub{{color:#57606a;margin-bottom:16px}}
.ov{{display:inline-block;padding:6px 16px;border-radius:6px;color:#fff;font-weight:700;
background:{color[overall]};font-size:20px}}
table{{border-collapse:collapse;width:100%;margin-top:16px}}
th,td{{border:1px solid #d0d7de;padding:8px;text-align:left;vertical-align:top;font-size:14px}}
th{{background:#f6f8fa}} .meta th{{width:200px}}
.b{{color:#fff;padding:2px 10px;border-radius:10px;font-weight:600;font-size:12px}}
.d{{color:#57606a;font-size:12px;margin-top:4px}} img{{width:320px;border:1px solid #d0d7de}}
</style></head><body>
<h1>Order-to-Cash Smoke Test - Evidence Report</h1>
<div class="sub">Automated with keyboard automation (no SAP GUI scripting)</div>
<div class="ov">{overall}: {passed} passed, {failed} failed</div>
<table class="meta">{meta_rows}</table>
<table><tr><th>#</th><th>Step</th><th>Time</th><th>Duration</th><th>SAP screen reached</th>
<th>Result</th><th>Screenshot</th></tr>{''.join(rows)}</table>
</body></html>"""
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return overall


# =========================================================================== #
#  Test run with step recording
# =========================================================================== #
class Values(dict):
    def __missing__(self, key):
        raise KeyError(f"Value '{key}' is used in the recipe but missing in the config")


class SmokeTest:
    def __init__(self, cfg, args):
        self.cfg, self.a = cfg, args
        self.hwnd = None
        self.steps = []
        self.order_number = ""
        self.run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        self.outdir = os.path.join(cfg.get("evidence_folder", r"C:\SAPAuto\evidence"),
                                   f"run_{self.run_id}")
        os.makedirs(self.outdir, exist_ok=True)
        self.started = dt.datetime.now()

    # ---- step wrapper -------------------------------------------------------
    def step(self, name, func):
        no = len(self.steps) + 1
        log(f"Step {no}  {name}")
        if self.a.step:
            input(f"         <Enter> to run step {no} ")
        rec = {"no": no, "name": name, "time": dt.datetime.now().strftime("%H:%M:%S"),
               "status": "PASS", "detail": "", "title": "", "screenshot": ""}
        t0 = time.time()
        try:
            rec["detail"] = func() or ""
        except KeyboardInterrupt:
            raise
        except Exception as e:
            rec["status"], rec["detail"] = "FAIL", str(e)
        rec["duration"] = time.time() - t0
        if self.hwnd:
            rec["title"] = window_title(self.hwnd)
            shot = f"step{no:02d}.png"
            try:
                capture_window(self.hwnd, os.path.join(self.outdir, shot))
                rec["screenshot"] = shot
            except Exception as e:
                rec["detail"] += f" (screenshot failed: {e})"
        log(f"         {rec['status']}  {rec['detail']}")
        self.steps.append(rec)
        return rec["status"] == "PASS"

    def skip(self, name, reason):
        no = len(self.steps) + 1
        log(f"Step {no}  {name} - SKIPPED ({reason})")
        self.steps.append({"no": no, "name": name, "time": dt.datetime.now().strftime("%H:%M:%S"),
                           "status": "SKIPPED", "detail": reason, "title": "", "duration": 0.0,
                           "screenshot": ""})

    # ---- recipe runner -------------------------------------------------------
    def run_recipe(self, steps, values):
        for st in steps:
            focus(self.hwnd)
            if "type" in st:
                replace_field_text(st["type"].format_map(values))
            elif "key" in st:
                for _ in range(int(st.get("times", 1))):
                    press(st["key"], *st.get("mods", []))
                    time.sleep(0.15)
            elif "wait_title" in st:
                wait_title(self.hwnd, st["wait_title"], float(st.get("timeout", self.a.timeout)))
            elif "sleep" in st:
                time.sleep(float(st["sleep"]))
            elif "pause" in st:
                input(f"         ACTION: {st['pause']}  - then press <Enter> here ")
                focus(self.hwnd)
            time.sleep(self.a.key_delay)

    # ---- individual steps ---------------------------------------------------
    def logon(self):
        s = self.cfg["system"]
        if self.a.use_open_session:
            for h in sap_windows():
                if window_title(h).startswith("SAP Easy Access"):
                    self.hwnd = h
                    return "Reused open SAP session"
            raise RuntimeError("No SAP window on 'SAP Easy Access' found")
        exe = next((p for p in ([self.a.sapshcut] if self.a.sapshcut else []) + SAPSHCUT_CANDIDATES
                    if p and os.path.exists(p)), None)
        if not exe:
            raise RuntimeError("sapshcut.exe not found - use --sapshcut")
        cmd = (f'"{exe}" -system={s["sid"]} -sysname="{s["sysname"]}" -client={s["client"]} '
               f'-user={s["user"]} -language={s.get("language", "EN")} -maxgui')
        cmd += f' -pw="{self.password}"' if '"' not in self.password else f" -pw={self.password}"
        before = set(sap_windows())
        subprocess.Popen(cmd)
        self.password = None
        self.hwnd = wait_until(lambda: next((h for h in sap_windows() if h not in before), None),
                               self.a.timeout, "a new SAP window")
        title = wait_title(self.hwnd, "SAP Easy Access", self.a.timeout + 60)
        return f"Logged on: {title}"

    def va01_initial(self):
        v = self.cfg["va01"]
        goto_tcode(self.hwnd, "VA01")
        wait_title(self.hwnd, v["initial_screen_title"], self.a.timeout)
        self.run_recipe(v["recipe"]["initial"], self.values)
        o = self.values
        return f"Type {o['order_type']}, sales area {o['sales_org']}/{o['distr_channel']}/{o['division']}"

    def va01_fill(self):
        v = self.cfg["va01"]
        r = v["recipe"]
        self.run_recipe(r["header"], self.values)
        self.run_recipe(r["to_first_material"], self.values)
        items = v["order"].get("items", [])
        if not items:
            raise RuntimeError("No items in config")
        for item in items:
            iv = Values({**self.values, **{k: str(x) for k, x in item.items()}})
            self.run_recipe(r["item"], iv)
        self.run_recipe(r["after_items"], self.values)
        mats = ", ".join(f"{i['material']} x {i['quantity']}" for i in items)
        return f"Sold-to {self.values['sold_to']}, PO {self.values['po_number']}, items: {mats}"

    def va01_save(self):
        v = self.cfg["va01"]
        focus(self.hwnd)
        press("S", "CTRL")
        popup = v.get("save_popup_title", "Incomplete").lower()
        keys = v.get("save_popup_keys", [{"key": "TAB", "mods": ["SHIFT"]}, {"key": "ENTER"}])
        attempts, seen = 0, ""
        t0 = last = time.time()
        while time.time() - t0 < 45:
            if v["initial_screen_title"].lower() in window_title(self.hwnd).lower():
                time.sleep(0.8)
                extra = " (pressed Save on the 'Save Incomplete Document' pop-up)" if attempts else ""
                return "Order saved - SAP returned to the VA01 initial screen" + extra
            fg = user32.GetForegroundWindow()
            fg_title = window_title(fg) if fg else ""
            if fg_title:
                seen = fg_title
            popup_open = popup in fg_title.lower()
            # first attempt when the pop-up shows (or after 4 s), one retry if it is still open
            if attempts < 2 and time.time() - last > 3 and (popup_open or (attempts == 0 and time.time() - t0 > 4)):
                time.sleep(0.5)
                for st in keys:
                    press(st["key"], *st.get("mods", []))
                    time.sleep(0.4)
                attempts += 1
                last = time.time()
            time.sleep(0.4)
        raise TimeoutError("Order not saved within 45s - last window in front: '%s'" % seen)

    def va03_verify(self):
        v = self.cfg["va03"]
        goto_tcode(self.hwnd, "VA03")
        wait_title(self.hwnd, v["initial_title"], self.a.timeout, exclude="Overview")
        focus(self.hwnd)
        press("ENTER")                      # VA03 proposes the last order number processed
        title = wait_title(self.hwnd, v["overview_title"], self.a.timeout)
        m = re.search(r"\b(\d{6,10})\b", title)
        if not m:
            raise RuntimeError(f"Could not read an order number from '{title}'")
        self.order_number = m.group(1)
        return f"Order {self.order_number} found and displayed in VA03"

    def run_report(self):
        rp = self.cfg["report"]
        goto_tcode(self.hwnd, "SE38")
        wait_title(self.hwnd, "ABAP Editor", self.a.timeout)
        focus(self.hwnd)
        replace_field_text(rp["program"])
        press("F8")
        sel_title = wait_until(
            lambda: (lambda t: t if t and "ABAP Editor" not in t else None)(window_title(self.hwnd)),
            self.a.timeout, f"selection screen of {rp['program']}")
        time.sleep(1)
        if not rp.get("variant"):
            return f"Selection screen reached: '{sel_title}' (no variant configured, not executed)"
        focus(self.hwnd)
        press("F5", "SHIFT")
        time.sleep(2)
        replace_field_text(rp["variant"])
        press("F8")
        time.sleep(2)
        focus(self.hwnd)
        press("F8")
        out = wait_until(lambda: (lambda t: t if t != sel_title else None)(window_title(self.hwnd)),
                         float(rp.get("timeout", 120)), "report output")
        return f"Report executed with variant {rp['variant']}: '{out}'"

    # ---- orchestration ------------------------------------------------------
    def run(self):
        s = self.cfg["system"]
        self.values = Values({k: str(x) for k, x in self.cfg["va01"]["order"].items()
                              if not isinstance(x, list)})
        if not self.a.use_open_session and not self.a.fresh_logon:
            if any(window_title(h).startswith("SAP Easy Access") for h in sap_windows()):
                log("SAP is already logged on - reusing that window (no password needed)")
                self.a.use_open_session = True
        if not self.a.use_open_session:
            self.password = (os.environ.get(f"SAP_PASSWORD_{s['sid'].upper()}")
                             or os.environ.get("SAP_PASSWORD")
                             or getpass.getpass(f"SAP password for {s['user']}@{s['sid']}: "))
        try:
            if not self.step("Log on to SAP " + s["sid"], self.logon):
                return
            ok = self.step("VA01 - order type and sales area", self.va01_initial)
            ok = ok and self.step("VA01 - header and items", self.va01_fill)
            if self.a.dry_run:
                self.skip("VA01 - save order", "--dry-run")
                self.skip("VA03 - verify order", "--dry-run")
            elif ok:
                if self.step("VA01 - save order", self.va01_save):
                    self.step("VA03 - verify order and read number", self.va03_verify)
                else:
                    self.skip("VA03 - verify order", "order was not saved")
            else:
                self.skip("VA01 - save order", "previous step failed")
                self.skip("VA03 - verify order", "previous step failed")
            if self.cfg.get("report", {}).get("program"):
                self.step(f"SE38 - run report {self.cfg['report']['program']}", self.run_report)
            if self.a.logoff:
                goto_tcode(self.hwnd, "EX")
        except KeyboardInterrupt:
            log("Interrupted by user - writing report with the steps done so far")
        finally:
            self.finish()

    def finish(self):
        ended = dt.datetime.now()
        s = self.cfg["system"]
        meta = {
            "Run ID": self.run_id,
            "System / client / user": f"{s['sid']} / {s['client']} / {s['user']}",
            "Started": self.started.strftime("%d.%m.%Y %H:%M:%S"),
            "Finished": ended.strftime("%d.%m.%Y %H:%M:%S"),
            "Total duration": f"{(ended - self.started).total_seconds():.0f} seconds",
            "Order created": self.order_number or "-",
            "Mode": "dry run (not saved)" if self.a.dry_run else "full run",
        }
        report = os.path.join(self.outdir, "report.html")
        overall = write_report(report, meta, self.steps)
        log(f"RESULT: {overall}   Evidence: {report}")
        if IS_WIN and not self.a.no_open:
            try:
                os.startfile(report)
            except Exception:
                pass


def parse_args():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="O2C smoke test with evidence pack (no GUI scripting)")
    ap.add_argument("--config", default=os.path.join(here, "o2c_config.json"))
    ap.add_argument("--user", help="Override the user from the config")
    ap.add_argument("--client", help="Override the client from the config")
    ap.add_argument("--dry-run", action="store_true", help="Fill the order but do not save it")
    ap.add_argument("--step", action="store_true", help="Pause before every step")
    ap.add_argument("--use-open-session", action="store_true")
    ap.add_argument("--fresh-logon", action="store_true",
                    help="Always log on with sapshcut, even if SAP is already open")
    ap.add_argument("--logoff", action="store_true", help="Log off at the end")
    ap.add_argument("--no-open", action="store_true", help="Do not open the report automatically")
    ap.add_argument("--key-delay", type=float, default=0.3)
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--sapshcut")
    return ap.parse_args()


def main():
    if not IS_WIN:
        sys.exit("This script runs on Windows only (it drives the SAP GUI window).")
    a = parse_args()
    with open(a.config, encoding="utf-8") as f:
        cfg = json.load(f)
    if a.user:
        cfg["system"]["user"] = a.user
    if a.client:
        cfg["system"]["client"] = a.client
    SmokeTest(cfg, a).run()


if __name__ == "__main__":
    main()
