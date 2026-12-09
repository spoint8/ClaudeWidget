# -*- coding: utf-8 -*-
"""
ClaudeWidget：常駐桌面的小工具（永遠在最上層，可拖曳到任何位置，包括工作列上）
顯示：CPU%、GPU%、Claude 5 小時用量%、Claude 每週用量%
- CPU / GPU 每 2 秒更新，Claude 用量每 60 秒更新
- 左鍵拖曳移動（位置會記住），右鍵開選單

用法：
  pythonw claude_widget.py                  啟動
  python  claude_widget.py --install-startup    加入開機自動啟動
  python  claude_widget.py --remove-startup     移除開機自動啟動
"""
import os
import re
import sys
import json
import atexit
import time
import ctypes
import threading
import urllib.request
import urllib.error
from datetime import datetime
from collections import defaultdict

APP_NAME = "ClaudeWidget"
FROZEN = getattr(sys, "frozen", False)  # 打包成 exe 時為 True
APP_DIR = os.path.dirname(sys.executable if FROZEN else os.path.abspath(__file__))
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
LOG_PATH = os.path.join(APP_DIR, "error.log")
USAGE_PATH = os.path.join(APP_DIR, "usage.json")  # 給 Claude 讀取的用量快照


def message_box(text, title="ClaudeWidget", icon=0x10):
    try:
        ctypes.windll.user32.MessageBoxW(0, text, title, icon)
    except Exception:
        print(text)


try:
    import tkinter as tk
    import psutil
except ImportError as _e:
    message_box(f"缺少套件：{_e.name}\n\n請在這個資料夾開命令提示字元執行：\n"
                f"python -m pip install -r requirements.txt", "ClaudeWidget 無法啟動")
    sys.exit(1)


def log_error(where, popup=False):
    import traceback
    msg = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {where}\n{traceback.format_exc()}\n"
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(msg)
    except Exception:
        pass
    if popup:
        message_box(msg[-1500:] + f"\n（完整內容在 {LOG_PATH}）", "ClaudeWidget 發生錯誤")


# ---------------------------------------------------------------- 設定
DEFAULT_CONFIG = {
    "cpu_gpu_interval_sec": 2,
    "claude_interval_sec": 300,  # 每 5 分鐘查一次 Claude 用量
    "claude_credentials_path": "~/.claude/.credentials.json",
    "claude_session_key": "",
    "warn_pct": 75,
    "alert_pct": 90,
    "topmost": True,
    "opacity": 0.9,
    "font_size": 10,
    "x": None,
    "y": None,
    "widget_visible": True,
    "show": {"cpu": True, "gpu": True, "ram": True, "five_hour": True, "seven_day": True},
}


def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                for k, v in json.load(f).items():
                    if k == "show" and isinstance(v, dict):
                        cfg["show"] = {**DEFAULT_CONFIG["show"], **v}
                    elif k in DEFAULT_CONFIG:
                        cfg[k] = v
        except Exception:
            pass
    if cfg.get("claude_interval_sec", 0) < 300:  # 舊版設定是 60 秒，一律改成 5 分鐘
        cfg["claude_interval_sec"] = 300
    return cfg


def save_config(cfg):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        log_error("save_config")


# ---------------------------------------------------------------- GPU
class GpuReader:
    """優先用 NVIDIA NVML；不是 NVIDIA 就用 Windows 的 GPU 效能計數器（WMI）"""

    def __init__(self):
        self.mode = None
        try:
            import pynvml
            pynvml.nvmlInit()
            n = pynvml.nvmlDeviceGetCount()
            self.handles = [pynvml.nvmlDeviceGetHandleByIndex(i) for i in range(n)]
            if self.handles:
                self.nv = pynvml
                self.mode = "nvml"
                return
        except Exception:
            pass
        try:
            import pythoncom  # noqa: F401
            import win32com.client  # noqa: F401
            self.mode = "wmi"
            self._wmi = None
        except Exception:
            pass

    def read(self):
        if self.mode == "nvml":
            return float(max(self.nv.nvmlDeviceGetUtilizationRates(h).gpu
                             for h in self.handles))
        if self.mode == "wmi":
            if self._wmi is None:
                import pythoncom
                import win32com.client
                pythoncom.CoInitialize()
                self._wmi = win32com.client.GetObject("winmgmts:root\\cimv2")
            rows = self._wmi.ExecQuery(
                "SELECT Name, UtilizationPercentage FROM "
                "Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine")
            sums = defaultdict(float)
            for r in rows:
                m = re.search(r"luid_\w+?_phys_\d+_eng_\d+", r.Name or "")
                sums[m.group(0) if m else r.Name] += float(r.UtilizationPercentage or 0)
            return min(100.0, max(sums.values(), default=0.0))
        return None


# ---------------------------------------------------------------- Claude 用量
class UsageError(Exception):
    def __init__(self, msg, kind="", retry_after=0):
        super().__init__(msg)
        self.kind = kind  # "install"：沒裝 Claude Code；"login"：沒登入或登入過期；"rate"：查詢太頻繁
        self.retry_after = retry_after  # 伺服器建議的等待秒數（429 時）


INSTALL_CMD = "irm https://claude.ai/install.ps1 | iex"
DOCS_URL = "https://docs.claude.com/en/docs/claude-code/setup"


def find_claude_code():
    """回傳 Claude Code 執行檔路徑；沒安裝則回傳 None"""
    import shutil
    found = shutil.which("claude")
    if found:
        return found
    home = os.path.expanduser("~")
    for p in (os.path.join(home, ".local", "bin", "claude.exe"),
              os.path.join(os.environ.get("APPDATA", ""), "npm", "claude.cmd"),
              os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs", "claude", "claude.exe")):
        if p and os.path.exists(p):
            return p
    return None


def _http_json(url, headers):
    h = {"User-Agent": "claude-widget/1.0", "Accept": "application/json"}
    h.update(headers)
    req = urllib.request.Request(url, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise UsageError("Claude Code 登入過期（右鍵看說明）", "login")
        if e.code == 403:
            raise UsageError("伺服器拒絕連線 (403)")
        if e.code == 429:
            try:
                ra = int(float(e.headers.get("Retry-After") or 0))
            except Exception:
                ra = 0
            raise UsageError("查詢太頻繁 (429)", "rate", ra)
        raise UsageError(f"伺服器回應 {e.code}")
    except urllib.error.URLError as e:
        raise UsageError(f"連線失敗：{e.reason}")


_org_cache = {}


def fetch_claude_usage(cfg):
    path = os.path.expanduser(cfg.get("claude_credentials_path") or "")
    if os.environ.get("CLAUDE_CONFIG_DIR") and not os.path.exists(path):
        path = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], ".credentials.json")
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                token = (json.load(f).get("claudeAiOauth") or {}).get("accessToken")
        except Exception:
            token = None
        if token:
            return _http_json(
                "https://api.anthropic.com/api/oauth/usage",
                {"Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20"})
    sk = (cfg.get("claude_session_key") or "").strip()
    if sk:
        h = {"Cookie": f"sessionKey={sk}"}
        if sk not in _org_cache:
            orgs = _http_json("https://claude.ai/api/organizations", h)
            if not orgs:
                raise UsageError("找不到組織")
            _org_cache[sk] = orgs[0]["uuid"]
        return _http_json(f"https://claude.ai/api/organizations/{_org_cache[sk]}/usage", h)
    if not find_claude_code():
        raise UsageError("尚未安裝 Claude Code（點這裡看安裝方式）", "install")
    raise UsageError("Claude Code 尚未登入（點這裡看說明）", "login")


def _now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


_usage_lock = threading.Lock()
_usage_closed = False  # 程式結束中：不再寫入 usage.json


def write_usage_file(snapshot):
    """把最新用量寫進 usage.json（先寫暫存檔再取代，避免讀到寫一半的檔案）。
    成功回傳空字串，失敗回傳錯誤說明。"""
    with _usage_lock:
        if _usage_closed:
            return ""
        return _write_usage_locked(snapshot)


def remove_usage_file():
    """程式結束前刪除 usage.json，保持免安裝、不留檔的特性"""
    global _usage_closed
    with _usage_lock:
        _usage_closed = True
        for path in (USAGE_PATH, USAGE_PATH + ".tmp"):
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception:
                log_error("remove_usage_file")


def _write_usage_locked(snapshot):
    try:
        tmp = USAGE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
        os.replace(tmp, USAGE_PATH)
        return ""
    except Exception as e:
        log_error("write_usage_file")
        return f"{type(e).__name__}: {e}"


def _fmt_reset(s, with_date):
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%m/%d %H:%M" if with_date else "%H:%M")
    except Exception:
        return ""


# ---------------------------------------------------------------- 畫面
FONT_MIN, FONT_MAX = 5, 48

# 選單與設定視窗的深色主題
UI_BG = "#262626"        # 面板底色
UI_CARD = "#2f2f2f"      # 區塊底色
UI_HOVER = "#3a3a3a"     # 滑過
UI_LINE = "#3d3d3d"      # 分隔線
UI_TXT = "#ececec"       # 主要文字
UI_MUTED = "#9aa0a6"     # 次要文字
UI_ACCENT = "#4c8dff"    # 強調色
UI_FONT = "Microsoft JhengHei UI"
ICON_FONT = "Segoe MDL2 Assets"  # Windows 內建圖示字型


def _hwnd(win):
    win.update_idletasks()
    h = ctypes.windll.user32.GetParent(win.winfo_id())
    return h or win.winfo_id()


def hide_from_taskbar(win):
    """不要在工作列上顯示這個視窗的按鈕（改成工具視窗樣式）"""
    try:
        u = ctypes.windll.user32
        h = _hwnd(win)
        GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = -20, 0x80, 0x40000
        style = u.GetWindowLongW(h, GWL_EXSTYLE)
        u.SetWindowLongW(h, GWL_EXSTYLE, (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW)
        # 重新顯示一次讓工作列更新
        win.withdraw()
        win.after(10, win.deiconify)
    except Exception:
        pass


def round_corners(win):
    """Windows 11：讓視窗有圓角（Windows 10 會自動略過）"""
    try:
        v = ctypes.c_int(2)  # DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(_hwnd(win), 33, ctypes.byref(v), 4)
    except Exception:
        pass


def dark_titlebar(win):
    try:
        v = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(_hwnd(win), 20, ctypes.byref(v), 4)
    except Exception:
        pass


def _tray_image():
    from PIL import Image, ImageDraw
    S = 64
    im = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([0, 0, S - 1, S - 1], radius=13, fill=(31, 31, 31, 255))
    w, g, base = 10, 4, 54
    for i, (h, c) in enumerate([(0.35, (96, 165, 250)), (0.55, (74, 222, 128)),
                                (0.75, (251, 146, 60)), (0.5, (192, 132, 252))]):
        x = 8 + i * (w + g)
        d.rectangle([x, base - int(h * 48), x + w, base], fill=c)
    return im


class Tray:
    """系統列（右下角時鐘旁）的常駐圖示"""

    def __init__(self, app):
        self.app = app
        self.icon = None
        try:
            import pystray
        except Exception:
            log_error("tray import")
            return
        M = pystray.MenuItem
        self.icon = pystray.Icon(
            APP_NAME, _tray_image(), APP_NAME,
            menu=pystray.Menu(
                M(lambda i: "隱藏小工具" if app.cfg.get("widget_visible", True) else "顯示小工具",
                  lambda: app.post(app.toggle_widget), default=True),
                M("立即更新 Claude 用量", lambda: app.post(lambda: app._btn_click(None))),
                M("設定…", lambda: app.post(app.open_settings)),
                M("Claude Code 安裝／登入說明", lambda: app.post(app.show_help)),
                pystray.Menu.SEPARATOR,
                M("結束", lambda: app.post(app._quit_from_menu)),
            ))

    def start(self):
        if self.icon is not None:
            threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            self.icon.run()
        except Exception:
            log_error("tray run")

    def set_tooltip(self, text):
        if self.icon is not None:
            try:
                self.icon.title = text[:127]
            except Exception:
                pass

    def refresh_menu(self):
        if self.icon is not None:
            try:
                self.icon.update_menu()
            except Exception:
                pass

    def stop(self):
        if self.icon is not None:
            try:
                self.icon.visible = False
                self.icon.stop()
            except Exception:
                pass


class Switch(tk.Canvas):
    """開關按鈕（像手機設定那種）"""

    def __init__(self, parent, value, command, bg=UI_BG):
        super().__init__(parent, width=38, height=20, bg=bg, highlightthickness=0, cursor="hand2")
        self.value = bool(value)
        self.command = command
        self.bind("<ButtonRelease-1>", self._click)
        self.draw()

    def draw(self):
        self.delete("all")
        on = self.value
        c = UI_ACCENT if on else "#5a5a5a"
        self.create_oval(1, 1, 19, 19, fill=c, outline=c)
        self.create_oval(19, 1, 37, 19, fill=c, outline=c)
        self.create_rectangle(10, 1, 28, 19, fill=c, outline=c)
        x = 21 if on else 3
        self.create_oval(x, 3, x + 14, 17, fill="white", outline="white")

    def set(self, v):
        self.value = bool(v)
        self.draw()

    def _click(self, e):
        self.value = not self.value
        self.draw()
        self.command(self.value)


def rounded_rect(cv, x1, y1, x2, y2, r, **kw):
    """在 Canvas 上畫圓角矩形（用平滑多邊形）"""
    r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
    # 直線段的端點重複一次，平滑後邊才會是直的、只有角是圓的
    pts = [x1 + r, y1, x1 + r, y1, x2 - r, y1, x2 - r, y1, x2, y1,
           x2, y1 + r, x2, y1 + r, x2, y2 - r, x2, y2 - r, x2, y2,
           x2 - r, y2, x2 - r, y2, x1 + r, y2, x1 + r, y2, x1, y2,
           x1, y2 - r, x1, y2 - r, x1, y1 + r, x1, y1 + r, x1, y1]
    return cv.create_polygon(pts, smooth=True, splinesteps=24, **kw)


def _font_px(font):
    import tkinter.font as tkfont
    f = tkfont.Font(font=font)
    return f.measure, f.metrics("linespace")


class RoundButton(tk.Canvas):
    """圓角按鈕"""

    def __init__(self, parent, text, command, primary=False, bg=UI_BG, font=None,
                 padx=14, pady=5, radius=7, min_width=0, hover_fill=None):
        self.font = font or (UI_FONT, 10)
        measure, line_h = _font_px(self.font)
        w = max(measure(text) + padx * 2, min_width)
        h = line_h + pady * 2
        super().__init__(parent, width=w, height=h, bg=bg, highlightthickness=0, bd=0,
                         cursor="hand2")
        self.text, self.command, self.radius = text, command, radius
        self.fill = UI_ACCENT if primary else "#3a3a3a"
        self.hover_fill = hover_fill or ("#6aa0ff" if primary else "#4a4a4a")
        self.fg = "white" if primary else UI_TXT
        self._hover = False
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<ButtonRelease-1>", lambda e: self.command())
        self.bind("<Configure>", lambda e: self.draw())
        self.draw()

    def _set_hover(self, on):
        self._hover = on
        self.draw()

    def draw(self):
        self.delete("all")
        w, h = int(self["width"]), int(self["height"])
        rounded_rect(self, 0, 0, w - 1, h - 1, self.radius,
                     fill=self.hover_fill if self._hover else self.fill, outline="")
        self.create_text(w / 2, h / 2, text=self.text, font=self.font, fill=self.fg)


def flat_button(parent, text, command, primary=False, bg=UI_BG):
    return RoundButton(parent, text, command, primary=primary, bg=bg)


class RoundSlider(tk.Canvas):
    """圓角滑桿：圓角軌道＋圓角拉鈕，支援點擊、拖曳、滾輪"""
    KNOB_W, KNOB_H, TRACK_H = 20, 16, 8

    def __init__(self, parent, lo, hi, value, command, step=1, length=180, bg=UI_CARD):
        super().__init__(parent, width=length, height=self.KNOB_H + 4, bg=bg,
                         highlightthickness=0, bd=0, cursor="hand2")
        self.lo, self.hi, self.step, self.length = lo, hi, step, length
        self.command = command
        self.value = self._snap(value)
        self._hover = False
        self.bind("<Button-1>", self._drag)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.draw()

    def _snap(self, v):
        v = round((v - self.lo) / self.step) * self.step + self.lo
        return max(self.lo, min(self.hi, v))

    def _x_of(self, v):
        span = (self.length - self.KNOB_W) or 1
        return self.KNOB_W / 2 + (v - self.lo) / ((self.hi - self.lo) or 1) * span

    def draw(self):
        self.delete("all")
        h = self.KNOB_H + 4
        cy = h / 2
        th = self.TRACK_H
        rounded_rect(self, 1, cy - th / 2, self.length - 1, cy + th / 2, th / 2,
                     fill="#5c5c5c", outline="")
        x = self._x_of(self.value)
        kw, kh = self.KNOB_W, self.KNOB_H
        rounded_rect(self, x - kw / 2, cy - kh / 2, x + kw / 2, cy + kh / 2, 6,
                     fill="#ffffff" if self._hover else "#d4d4d4", outline="")

    def _set_hover(self, on):
        self._hover = on
        self.draw()

    def _set_from_user(self, v):
        v = self._snap(v)
        if v != self.value:
            self.value = v
            self.draw()
            self.command(v)

    def _drag(self, e):
        span = (self.length - self.KNOB_W) or 1
        frac = (e.x - self.KNOB_W / 2) / span
        self._set_from_user(self.lo + frac * (self.hi - self.lo))

    def _wheel(self, e):
        self._set_from_user(self.value + (self.step if e.delta > 0 else -self.step))

    def set(self, v):
        """程式設定數值（不觸發 command，同 tk.Scale 的變數行為）"""
        self.value = self._snap(v)
        self.draw()

    def get(self):
        return self.value


def round_card(parent, fill, outer_bg, radius=10, padx=14, pady=6):
    """圓角底板：回傳內層 Frame，往裡面放東西即可"""
    inset = 4  # 讓內層方框完全落在圓角範圍內
    cv = tk.Canvas(parent, bg=outer_bg, highlightthickness=0, bd=0, width=10, height=10)
    inner = tk.Frame(cv, bg=fill, padx=max(0, padx - inset), pady=max(0, pady - inset))
    win = cv.create_window(inset, inset, window=inner, anchor="nw")

    def redraw(_=None):
        w, h = cv.winfo_width(), cv.winfo_height()
        cv.delete("bgshape")
        rounded_rect(cv, 0, 0, w - 1, h - 1, radius, fill=fill, outline="", tags="bgshape")
        cv.tag_lower("bgshape")
        cv.itemconfig(win, width=max(1, w - inset * 2))

    def fit(_=None):
        cv.config(width=inner.winfo_reqwidth() + inset * 2,
                  height=inner.winfo_reqheight() + inset * 2)

    cv.bind("<Configure>", redraw)
    inner.bind("<Configure>", fit)
    inner.card_canvas = cv
    inner.card_fit = fit  # 視窗量尺寸前可先呼叫，讓底板先撐到內容大小
    return inner


BG = "#1f1f1f"
FG = "#f5f5f5"
SUB = "#9ca3af"
WARN = "#facc15"
ALERT = "#f87171"
METRICS = [  # key, 標籤, 標籤顏色
    ("cpu", "CPU", "#60a5fa"),
    ("gpu", "GPU", "#4ade80"),
    ("ram", "RAM", "#22d3ee"),
    ("five_hour", "5h", "#fb923c"),
    ("seven_day", "週", "#c084fc"),
]


class Widget:
    def __init__(self):
        self.cfg = load_config()
        save_config(self.cfg)
        self.values = {k: None for k, _, _ in METRICS}
        self.resets = {"five_hour": "", "seven_day": ""}
        self.usage_snapshot = {
            "five_hour": {"pct": None, "resets_at": None},
            "seven_day": {"pct": None, "resets_at": None},
            "updated_at": None,   # 上次成功查到用量的時間
            "checked_at": None,   # 上次嘗試查詢的時間
            "error": "",
            "interval_sec": None,
            "next_check_at": None,  # 下次查詢時間（被 429 擋下時會延後）
        }
        self.claude_err = ""
        self.claude_kind = ""
        self.help_shown = False
        self.menu_open = False
        self.refreshing = False
        self.help_win = None
        self.claude_time = ""
        self.stop = threading.Event()
        self.claude_now = threading.Event()
        import queue
        self._calls = queue.Queue()

        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass

        self.root = root = tk.Tk()
        root.title(APP_NAME)
        root.overrideredirect(True)
        root.configure(bg=BG)
        root.attributes("-topmost", bool(self.cfg["topmost"]))
        root.attributes("-alpha", float(self.cfg["opacity"]))

        import tkinter.font as tkfont
        fs = max(FONT_MIN, min(FONT_MAX, int(self.cfg["font_size"])))
        self.f_label = f_label = tkfont.Font(root, family="Microsoft JhengHei UI", size=fs)
        self.f_val = f_val = tkfont.Font(root, family="Segoe UI", size=fs, weight="bold")
        self.f_sub = f_sub = tkfont.Font(root, family="Microsoft JhengHei UI", size=max(fs - 2, FONT_MIN))
        self.f_btn = tkfont.Font(root, family="Segoe UI Symbol", size=fs + 1)

        box = tk.Frame(root, bg=BG, padx=8, pady=3)
        box.pack()
        row = tk.Frame(box, bg=BG)
        row.pack(anchor="w")
        self.row = row
        self.cells = {}
        self.cell_labels = {}
        for key, label, color in METRICS:
            self.cell_labels[key] = tk.Label(row, text=label, fg=color, bg=BG, font=f_label)
            self.cells[key] = tk.Label(row, text="--", fg=FG, bg=BG, font=f_val, width=4, anchor="w")
        self.btn = tk.Label(row, text="⟳", fg=SUB, bg=BG, cursor="hand2",
                            font=self.f_btn)
        self.sub = tk.Label(box, text="Claude 讀取中…", fg=SUB, bg=BG, font=f_sub, anchor="w")
        self.settings_win = None
        self.apply_visibility()

        # 右鍵選單
        self.top_var = tk.BooleanVar(value=bool(self.cfg["topmost"]))
        self.alpha_var = tk.DoubleVar(value=float(self.cfg["opacity"]))
        self.size_var = tk.IntVar(value=fs)
        self.boot_var = tk.BooleanVar(value=os.path.exists(startup_lnk()))
        self.menu_win = None

        self._bind_all(root)
        self.sub.bind("<Double-Button-1>", lambda e: self.show_help())
        self.btn.bind("<ButtonRelease-1>", self._btn_click, add="+")
        root.bind_all("<Control-MouseWheel>",
                      lambda e: self.set_font_size(self.size_var.get() + (1 if e.delta > 0 else -1)))
        self.btn.bind("<Enter>", lambda e: self.btn.config(fg=FG))
        self.btn.bind("<Leave>", lambda e: self.btn.config(fg=SUB))
        self.sub.bind("<ButtonRelease-1>", self._sub_click, add="+")
        root.update_idletasks()
        self._place()
        round_corners(root)
        hide_from_taskbar(root)
        if not self.cfg.get("widget_visible", True):
            root.after(50, root.withdraw)
        self.tray = Tray(self)

    def post(self, fn):
        """從系統列圖示（另一個執行緒）安全地叫主畫面做事"""
        self._calls.put(fn)

    def _drain_calls(self):
        try:
            while True:
                fn = self._calls.get_nowait()
                try:
                    fn()
                except Exception:
                    log_error("tray call")
        except Exception:
            pass
        if not self.stop.is_set():
            self.root.after(100, self._drain_calls)

    def toggle_widget(self, show=None):
        show = (not self.cfg.get("widget_visible", True)) if show is None else show
        self.cfg["widget_visible"] = show
        save_config(self.cfg)
        if show:
            self.root.deiconify()
            self.root.lift()
        else:
            self._close_menu()
            self.root.withdraw()
        self.tray.refresh_menu()

    def claude_shown(self):
        sh = self.cfg["show"]
        return bool(sh.get("five_hour", True) or sh.get("seven_day", True))

    def apply_visibility(self):
        """依設定顯示／隱藏各個項目"""
        for key, _, _ in METRICS:
            self.cell_labels[key].pack_forget()
            self.cells[key].pack_forget()
        self.btn.pack_forget()
        self.sub.pack_forget()
        any_shown = False
        for key, _, _ in METRICS:
            if self.cfg["show"].get(key, True):
                self.cell_labels[key].pack(side="left")
                self.cells[key].pack(side="left", padx=(2, 4))
                any_shown = True
        if not any_shown:  # 全部都關掉時至少留 CPU，免得小工具消失
            self.cfg["show"]["cpu"] = True
            self.cell_labels["cpu"].pack(side="left")
            self.cells["cpu"].pack(side="left", padx=(2, 4))
        if self.claude_shown():
            self.btn.pack(side="left", padx=(2, 0))
            self.sub.pack(anchor="w", fill="x")
        try:
            self._keep_on_screen()
        except Exception:
            pass

    # ---- 拖曳與選單
    def _bind_all(self, w):
        w.bind("<ButtonPress-1>", self._press)
        w.bind("<B1-Motion>", self._drag)
        w.bind("<ButtonRelease-1>", self._release)
        w.bind("<Button-3>", self._popup_menu)
        for c in w.winfo_children():
            if not isinstance(c, tk.Menu):
                self._bind_all(c)

    # ---- 自製右鍵選單（不用 Windows 內建選單，避免關閉後殘影）
    def _close_menu(self):
        if self.menu_win is not None:
            try:
                self.menu_win.destroy()
            except tk.TclError:
                pass
        self.menu_win = None
        self.menu_open = False

    def _popup_menu(self, e):
        self._close_menu()
        self.menu_open = True
        F = (UI_FONT, 10)
        FI = (ICON_FONT, 10)
        w = self.menu_win = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=UI_LINE)
        inner = tk.Frame(w, bg=UI_BG, pady=6)
        inner.pack(padx=1, pady=1)

        def hover(widgets, on):
            for x in widgets:
                x.config(bg=UI_HOVER if on else UI_BG)

        def row_frame():
            r = tk.Frame(inner, bg=UI_BG, padx=6)
            r.pack(fill="x", padx=4)
            return r

        def item(icon, text, cmd, danger=False, keep_open=False, right=None):
            r = row_frame()
            ic = tk.Label(r, text=icon, font=FI, bg=UI_BG, fg="#ff8080" if danger else UI_MUTED,
                          width=3, pady=6)
            ic.pack(side="left")
            tx = tk.Label(r, text=text, font=F, bg=UI_BG, fg="#ff8080" if danger else UI_TXT,
                          anchor="w", pady=6)
            tx.pack(side="left", fill="x", expand=True, padx=(2, 16))
            parts = [r, ic, tx]
            if right is not None:
                right(r, parts)

            def run(ev):
                if not keep_open:
                    self._close_menu()
                    self.root.after(10, cmd)
                else:
                    cmd()
            for x in parts:
                x.bind("<Enter>", lambda ev: hover(parts, True))
                x.bind("<Leave>", lambda ev: hover(parts, False))
                if not isinstance(x, Switch):
                    x.bind("<ButtonRelease-1>", run)

        def sep():
            tk.Frame(inner, bg=UI_LINE, height=1).pack(fill="x", pady=5, padx=12)

        def switch_right(get, toggle):
            def build(r, parts):
                sw = Switch(r, get(), lambda v: toggle())
                sw.pack(side="right", padx=(0, 6))
                parts.append(sw)
                r._sw = sw
            return build

        # 項目
        item("\uE72C", "立即更新 Claude 用量", lambda: self._btn_click(None))
        item("\uE713", "設定…", self.open_settings)
        item("\uE897", "Claude Code 安裝／登入說明", self.show_help)
        sep()

        def toggle_top():
            self.top_var.set(not self.top_var.get())
            self._toggle_top()
            sw_top.set(self.top_var.get())
        item("\uE718", "永遠在最上層", toggle_top, keep_open=True,
             right=switch_right(lambda: self.top_var.get(), lambda: toggle_top()))
        sw_top = inner.winfo_children()[-1]._sw

        # 文字大小：－ 數字 ＋
        r = row_frame()
        tk.Label(r, text="\uE8D2", font=FI, bg=UI_BG, fg=UI_MUTED, width=3, pady=6).pack(side="left")
        tk.Label(r, text="文字大小", font=F, bg=UI_BG, fg=UI_TXT, pady=6).pack(side="left", padx=(2, 16))
        num = tk.Label(r, text=str(self.size_var.get()), font=F, bg=UI_BG, fg=UI_TXT, width=3)

        def bump(d):
            self.set_font_size(self.size_var.get() + d)
            num.config(text=str(self.size_var.get()))

        def small_btn(t, cmd):
            return RoundButton(r, t, cmd, bg=UI_BG, font=(UI_FONT, 10, "bold"),
                               padx=6, pady=2, radius=6, min_width=26, hover_fill=UI_ACCENT)
        small_btn("＋", lambda: bump(+1)).pack(side="right", padx=(0, 6))
        num.pack(side="right")
        small_btn("－", lambda: bump(-1)).pack(side="right")

        sep()
        item("\uE7C2", "移到右下角", self._reset_pos)
        item("\uED1A", "隱藏小工具（只留系統列圖示）", lambda: self.toggle_widget(False))
        item("\uE7E8", "結束", self._quit_from_menu, danger=True)

        # 位置：在滑鼠旁邊打開，靠近螢幕邊緣時自動往內
        w.update_idletasks()
        W, H = w.winfo_reqwidth(), w.winfo_reqheight()
        l, t, rr, bb = self._monitor_rect(e.x_root, e.y_root)
        x = min(e.x_root, rr - W)
        y = e.y_root - H if e.y_root + H > bb else e.y_root
        w.geometry(f"+{max(x, l)}+{max(y, t)}")
        round_corners(w)
        w.bind("<Escape>", lambda ev: self._close_menu())
        w.lift()
        w.focus_force()
        self._menu_armed_at = time.time()
        self.root.after(150, self._menu_watch)

    # ---- 設定視窗（即時套用、自動存檔）
    def open_settings(self):
        if self.settings_win is not None and self.settings_win.winfo_exists():
            self.settings_win.deiconify()
            self._show_dialog(self.settings_win)
            return
        w = self.settings_win = tk.Toplevel(self.root)
        w.title("ClaudeWidget 設定")
        w.attributes("-toolwindow", True)
        w.configure(bg=UI_BG)
        w.resizable(False, False)
        F = (UI_FONT, 10)
        FS = (UI_FONT, 9)
        FH = (UI_FONT, 11, "bold")
        body = tk.Frame(w, bg=UI_BG, padx=18, pady=14)
        body.pack(fill="both")
        tk.Label(body, text="設定", font=(UI_FONT, 16, "bold"), bg=UI_BG, fg=UI_TXT).pack(anchor="w")
        tk.Label(body, text="所有變更都會立即套用並自動儲存", font=FS, bg=UI_BG,
                 fg=UI_MUTED).pack(anchor="w", pady=(0, 8))

        cards = []

        def section(title):
            tk.Label(body, text=title, font=FH, bg=UI_BG, fg=UI_TXT).pack(anchor="w", pady=(10, 4))
            card = round_card(body, UI_CARD, UI_BG, radius=10, padx=14, pady=6)
            card.card_canvas.pack(fill="x")
            cards.append(card)
            return card

        def row(card, title, desc=None):
            r = tk.Frame(card, bg=UI_CARD, pady=6)
            r.pack(fill="x")
            left = tk.Frame(r, bg=UI_CARD)
            left.pack(side="left", fill="x", expand=True)
            tk.Label(left, text=title, font=F, bg=UI_CARD, fg=UI_TXT).pack(anchor="w")
            if desc:
                tk.Label(left, text=desc, font=FS, bg=UI_CARD, fg=UI_MUTED).pack(anchor="w")
            return r

        def switch_row(card, title, desc, value, on_change):
            r = row(card, title, desc)
            sw = Switch(r, value, on_change, bg=UI_CARD)
            sw.pack(side="right")
            return sw

        def slider_row(card, title, desc, lo, hi, value, fmt, on_change, step=1):
            r = row(card, title, desc)
            val_lbl = tk.Label(r, text=fmt(value), font=(UI_FONT, 10, "bold"), bg=UI_CARD, fg=UI_ACCENT,
                               width=7, anchor="e")

            def changed(v):
                val_lbl.config(text=fmt(v))
                on_change(v)
            # 圓角軌道＋灰白色圓角拉鈕
            sc = RoundSlider(r, lo, hi, value, changed, step=step, length=180, bg=UI_CARD)
            val_lbl.pack(side="right")
            sc.pack(side="right", padx=(10, 4))
            return sc, val_lbl

        def set_cfg(key, v):
            self.cfg[key] = v
            save_config(self.cfg)

        # 顯示項目
        card = section("顯示項目")
        names = {"cpu": ("CPU", "處理器使用率"), "gpu": ("GPU", "顯示卡使用率"),
                 "ram": ("RAM", "記憶體使用率"), "five_hour": ("Claude 5 小時用量", "需要登入 Claude Code"),
                 "seven_day": ("Claude 每週用量", "需要登入 Claude Code")}
        self._show_switches = {}
        for key, _, _ in METRICS:
            t, d = names[key]

            def toggle(v, key=key):
                self.cfg["show"][key] = v
                self.apply_visibility()
                self._show_switches[key].set(self.cfg["show"][key])
                save_config(self.cfg)
                if v and key in ("five_hour", "seven_day"):
                    self.claude_now.set()
            self._show_switches[key] = switch_row(card, t, d, self.cfg["show"].get(key, True), toggle)
        tk.Label(card, text="※ 兩個 Claude 項目都關閉時，小工具就不會查詢 Claude 用量。",
                 font=FS, bg=UI_CARD, fg=UI_MUTED).pack(anchor="w", pady=(2, 4))

        # 外觀
        card = section("外觀")
        slider_row(card, "文字大小", f"{FONT_MIN}～{FONT_MAX}，預設 10", FONT_MIN, FONT_MAX,
                   self.size_var.get(), lambda v: f"{int(v)}", lambda v: self.set_font_size(int(v)))

        def set_alpha(v):
            self.alpha_var.set(v / 100)
            self._set_alpha()
        slider_row(card, "不透明度", "數字越小越透明", 30, 100, int(round(self.cfg["opacity"] * 100)),
                   lambda v: f"{int(v)}%", set_alpha, step=5)

        def set_top(v):
            self.top_var.set(v)
            self._toggle_top()
        switch_row(card, "永遠在最上層", "不會被其他視窗蓋住", self.cfg["topmost"], set_top)

        # 更新頻率
        card = section("更新頻率")
        slider_row(card, "CPU／GPU／RAM", "每隔幾秒更新一次", 1, 10, self.cfg["cpu_gpu_interval_sec"],
                   lambda v: f"{int(v)} 秒", lambda v: set_cfg("cpu_gpu_interval_sec", int(v)))
        slider_row(card, "Claude 用量", "建議 5 分鐘以上", 5, 60, self.cfg["claude_interval_sec"] // 60,
                   lambda v: f"{int(v)} 分鐘", lambda v: set_cfg("claude_interval_sec", int(v) * 60))

        # 警示門檻
        card = section("警示顏色")
        warn_var = alert_var = None

        def set_warn(v):
            set_cfg("warn_pct", int(v))
            if self.cfg["alert_pct"] <= v and alert_var is not None:
                alert_var[0].set(min(100, v + 5))
                alert_var[1].config(text=f"{int(min(100, v + 5))}%")
                set_cfg("alert_pct", int(min(100, v + 5)))

        def set_alert(v):
            set_cfg("alert_pct", int(v))
            if self.cfg["warn_pct"] >= v and warn_var is not None:
                warn_var[0].set(max(5, v - 5))
                warn_var[1].config(text=f"{int(max(5, v - 5))}%")
                set_cfg("warn_pct", int(max(5, v - 5)))
        warn_var = slider_row(card, "黃色警示", "超過這個百分比變黃色", 5, 95, self.cfg["warn_pct"],
                              lambda v: f"{int(v)}%", set_warn, step=5)
        alert_var = slider_row(card, "紅色警示", "超過這個百分比變紅色", 10, 100, self.cfg["alert_pct"],
                               lambda v: f"{int(v)}%", set_alert, step=5)

        # 系統
        card = section("系統")

        def set_boot(v):
            self.boot_var.set(v)
            self._toggle_boot()
            boot_sw.set(os.path.exists(startup_lnk()))
        boot_sw = switch_row(card, "開機自動啟動", "登入 Windows 後自動開啟小工具",
                             os.path.exists(startup_lnk()), set_boot)

        # 底部按鈕
        foot = tk.Frame(body, bg=UI_BG)
        foot.pack(fill="x", pady=(14, 0))

        def reset_defaults():
            keep = {k: self.cfg.get(k) for k in ("x", "y", "claude_session_key", "claude_credentials_path")}
            self.cfg.clear()
            self.cfg.update(json.loads(json.dumps(DEFAULT_CONFIG)))
            self.cfg.update(keep)
            save_config(self.cfg)
            self.top_var.set(self.cfg["topmost"])
            self._toggle_top()
            self.alpha_var.set(self.cfg["opacity"])
            self._set_alpha()
            self.set_font_size(self.cfg["font_size"])
            self.apply_visibility()
            w.destroy()
            self.root.after(50, self.open_settings)

        flat_button(foot, "還原預設值", reset_defaults).pack(side="left")
        flat_button(foot, "開啟資料夾", lambda: os.startfile(APP_DIR)).pack(side="left", padx=6)
        flat_button(foot, "完成", w.destroy, primary=True).pack(side="right")

        w.update_idletasks()
        for c in cards:  # 圓角底板先撐到內容大小，視窗尺寸才算得準
            c.card_fit()
        w.update_idletasks()
        sw_, sh_ = w.winfo_reqwidth(), w.winfo_reqheight()
        l, t, r_, b_ = self._monitor_rect(self.root.winfo_x(), self.root.winfo_y())
        w.geometry(f"+{l + (r_ - l - sw_) // 2}+{t + max(20, (b_ - t - sh_) // 2)}")
        dark_titlebar(w)
        self._show_dialog(w)

    def _menu_watch(self):
        """點到選單以外的地方就關閉選單"""
        w = self.menu_win
        if w is None or not w.winfo_exists():
            return
        try:
            u = ctypes.windll.user32
            pressed = any(u.GetAsyncKeyState(k) & 0x8000 for k in (0x01, 0x02, 0x04))
            if pressed and time.time() - self._menu_armed_at > 0.2:
                px, py = self.root.winfo_pointerxy()
                x, y = w.winfo_rootx(), w.winfo_rooty()
                if not (x <= px < x + w.winfo_width() and y <= py < y + w.winfo_height()):
                    self._close_menu()
                    return
        except Exception:
            pass
        self.root.after(80, self._menu_watch)

    def _dialog_open(self):
        return any(isinstance(c, tk.Toplevel) and c.winfo_exists()
                   for c in self.root.winfo_children())

    def _show_dialog(self, w):
        """讓說明／自訂大小等視窗出現在小工具之上，並取得焦點"""
        w.attributes("-topmost", True)
        w.lift()
        w.after(50, lambda: (w.lift(), w.focus_force()))

    def _press(self, e):
        self._dx = e.x_root - self.root.winfo_x()
        self._dy = e.y_root - self.root.winfo_y()

    def _drag(self, e):
        self.root.geometry(f"+{e.x_root - self._dx}+{e.y_root - self._dy}")

    def _release(self, e):
        self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
        save_config(self.cfg)
        self._keep_on_screen()

    def _toggle_top(self):
        self.cfg["topmost"] = self.top_var.get()
        self.root.attributes("-topmost", self.cfg["topmost"])
        save_config(self.cfg)

    def set_font_size(self, n):
        n = max(FONT_MIN, min(FONT_MAX, int(n)))
        self.size_var.set(n)
        self.f_label.configure(size=n)
        self.f_val.configure(size=n)
        self.f_sub.configure(size=max(n - 2, FONT_MIN))
        self.f_btn.configure(size=n + 1)
        self.cfg["font_size"] = n
        save_config(self.cfg)
        # 字變大時，保持右下角對齊，避免超出螢幕
        old_r = self.root.winfo_x() + self.root.winfo_width()
        old_b = self.root.winfo_y() + self.root.winfo_height()
        self.root.update_idletasks()
        x = old_r - self.root.winfo_reqwidth()
        y = old_b - self.root.winfo_reqheight()
        self.root.geometry(f"+{x}+{y}")
        self.cfg["x"], self.cfg["y"] = x, y
        save_config(self.cfg)
        self._keep_on_screen()

    def _btn_click(self, e):
        # 只是點一下（沒有拖曳）才更新
        if e is not None and abs(e.x_root - self._dx - self.root.winfo_x()) >= 3:
            return
        if self.refreshing:
            return
        self.refreshing = True
        self.btn.config(text="…")
        self.sub.config(text="Claude 更新中…", fg=SUB)
        self.claude_now.set()

    def _sub_click(self, e):
        # 沒有拖曳、只是點一下錯誤訊息 → 開說明
        if self.claude_kind in ("install", "login") and abs(e.x_root - self._dx - self.root.winfo_x()) < 3:
            self.show_help()

    def show_help(self, kind=None):
        kind = kind or self.claude_kind or ("install" if not find_claude_code() else "login")
        if self.help_win is not None and self.help_win.winfo_exists():
            self.help_win.destroy()
        w = self.help_win = tk.Toplevel(self.root)
        w.title("Claude Code 說明")
        w.attributes("-toolwindow", True)
        w.attributes("-topmost", True)
        w.configure(bg=UI_BG, padx=20, pady=16)
        w.resizable(False, False)
        f = ("Microsoft JhengHei UI", 10)
        fb = ("Microsoft JhengHei UI", 12, "bold")
        if kind == "install":
            title = "這台電腦還沒有安裝 Claude Code"
            body = ("小工具需要透過 Claude Code 的登入資訊，才能讀取你的 Claude 用量。\n"
                    "（CPU、GPU 不需要，照常顯示。）\n\n"
                    "安裝步驟：\n"
                    "1. 按 Win + X，選「終端機」或「Windows PowerShell」\n"
                    "2. 按下方「複製安裝指令」，在 PowerShell 裡按右鍵貼上，再按 Enter\n"
                    "3. 裝好後關掉視窗，再開一個新的 PowerShell\n"
                    "4. 輸入 claude 按 Enter，選「Claude account with subscription」登入\n"
                    "5. 瀏覽器按「Authorize」授權，回到 PowerShell 輸入 /exit 離開\n"
                    "6. 在小工具上按右鍵 →「立即更新 Claude 用量」")
        else:
            title = "Claude Code 尚未登入，或登入已過期"
            body = ("Claude Code 已經安裝，但小工具讀不到有效的登入資訊。\n\n"
                    "解決方式：\n"
                    "1. 按 Win + X，選「終端機」或「Windows PowerShell」\n"
                    "2. 輸入 claude 按 Enter\n"
                    "   （找不到指令的話，按下方「複製啟動指令」貼上執行）\n"
                    "3. 依畫面指示登入；已登入的話它會自動更新登入資訊\n"
                    "4. 輸入 /exit 離開\n"
                    "5. 在小工具上按右鍵 →「立即更新 Claude 用量」\n\n"
                    "小提醒：登入資訊會定期過期，久久打開一次 Claude Code 就會自動更新。")
        tk.Label(w, text=title, font=fb, bg=UI_BG, fg=UI_TXT).pack(anchor="w")
        tk.Label(w, text=body, font=f, bg=UI_BG, fg="#d0d0d0",
                 justify="left").pack(anchor="w", pady=(8, 12))
        btns = tk.Frame(w, bg=UI_BG)
        btns.pack(anchor="e")
        status = tk.Label(w, text="", font=f, bg=UI_BG, fg="#4ade80")
        status.pack(anchor="w", pady=(6, 0))

        def copy(text):
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            status.config(text="已複製到剪貼簿，可以到 PowerShell 按右鍵貼上")

        if kind == "install":
            flat_button(btns, "複製安裝指令", lambda: copy(INSTALL_CMD), primary=True).pack(side="left", padx=4)
        else:
            flat_button(btns, "複製啟動指令",
                        lambda: copy('& "$env:USERPROFILE\\.local\\bin\\claude.exe"'),
                        primary=True).pack(side="left", padx=4)
        flat_button(btns, "官方說明（英文）",
                    lambda: __import__("webbrowser").open(DOCS_URL)).pack(side="left", padx=4)
        flat_button(btns, "關閉", w.destroy).pack(side="left", padx=4)
        w.update_idletasks()
        x = (w.winfo_screenwidth() - w.winfo_reqwidth()) // 2
        y = (w.winfo_screenheight() - w.winfo_reqheight()) // 3
        w.geometry(f"+{x}+{y}")
        dark_titlebar(w)
        self._show_dialog(w)

    def _toggle_boot(self):
        try:
            if self.boot_var.get():
                install_startup()
            else:
                remove_startup()
        except Exception:
            log_error("toggle_boot", popup=True)
        self.boot_var.set(os.path.exists(startup_lnk()))

    def _set_alpha(self):
        self.cfg["opacity"] = self.alpha_var.get()
        self.root.attributes("-alpha", self.cfg["opacity"])
        save_config(self.cfg)

    # ---- 位置
    def _work_area(self):
        try:
            class RECT(ctypes.Structure):
                _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                            ("r", ctypes.c_long), ("b", ctypes.c_long)]
            r = RECT()
            ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0)
            return r.l, r.t, r.r, r.b
        except Exception:
            return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight() - 48

    def _on_screen(self, x, y):
        try:
            gm = ctypes.windll.user32.GetSystemMetrics
            vx, vy, vw, vh = gm(76), gm(77), gm(78), gm(79)
            return vx <= x < vx + vw - 20 and vy <= y < vy + vh - 10
        except Exception:
            return True

    def _monitor_rect(self, x, y):
        """回傳包含 (x, y) 這個點的螢幕範圍 (左, 上, 右, 下)；多螢幕也適用"""
        try:
            class RECT(ctypes.Structure):
                _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long),
                            ("r", ctypes.c_long), ("b", ctypes.c_long)]

            class MONITORINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", RECT),
                            ("rcWork", RECT), ("dwFlags", ctypes.c_ulong)]

            class POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            u = ctypes.windll.user32
            u.MonitorFromPoint.restype = ctypes.c_void_p
            hmon = u.MonitorFromPoint(POINT(int(x), int(y)), 2)  # 2 = 最近的螢幕
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            u.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi))
            r = mi.rcMonitor
            return r.l, r.t, r.r, r.b
        except Exception:
            return 0, 0, self.root.winfo_screenwidth(), self.root.winfo_screenheight()

    def _keep_on_screen(self):
        """小工具變寬或變高時，如果超出螢幕就往內推回來"""
        self.root.update_idletasks()
        x, y = self.root.winfo_x(), self.root.winfo_y()
        w, h = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        l, t, r, b = self._monitor_rect(x + w // 2, y + h // 2)
        nx = max(l, min(x, r - w))
        ny = max(t, min(y, b - h))
        if (nx, ny) != (x, y):
            self.root.geometry(f"+{nx}+{ny}")
            self.cfg["x"], self.cfg["y"] = nx, ny
            save_config(self.cfg)

    def _reset_pos(self):
        self.cfg["x"] = self.cfg["y"] = None
        self._place()
        save_config(self.cfg)

    def _place(self):
        x, y = self.cfg.get("x"), self.cfg.get("y")
        if x is None or y is None or not self._on_screen(x, y):
            _, _, r, b = self._work_area()
            x = r - self.root.winfo_reqwidth() - 8
            y = b - self.root.winfo_reqheight() - 8
        self.root.geometry(f"+{int(x)}+{int(y)}")
        self._keep_on_screen()

    # ---- 更新畫面（只在主執行緒）
    def _color(self, v):
        if v is None:
            return SUB
        if v >= self.cfg["alert_pct"]:
            return ALERT
        if v >= self.cfg["warn_pct"]:
            return WARN
        return FG

    def _tick(self):
        try:
            if not self.refreshing and self.btn.cget("text") != "⟳":
                self.btn.config(text="⟳")
            for key, _, _ in METRICS:
                v = self.values[key]
                self.cells[key].config(text="--" if v is None else f"{v:.0f}%", fg=self._color(v))
            if self.refreshing:
                self.btn.config(text="…")
                self.sub.config(text="Claude 更新中…", fg=SUB, cursor="")
            elif getattr(self, "usage_file_err", ""):
                self.sub.config(text=f"usage.json 寫入失敗：{self.usage_file_err}", fg=ALERT, cursor="")
            elif self.claude_err:
                self.sub.config(text=f"Claude：{self.claude_err}", fg=ALERT,
                                cursor="hand2" if self.claude_kind in ("install", "login") else "")
                if self.claude_kind == "install" and not self.help_shown:
                    self.help_shown = True
                    self.show_help("install")
            elif self.claude_time:
                parts = []
                if self.resets["five_hour"]:
                    parts.append(f"5h 重置 {self.resets['five_hour']}")
                if self.resets["seven_day"]:
                    parts.append(f"週重置 {self.resets['seven_day']}")
                parts.append(f"更新 {self.claude_time}")
                self.sub.config(text="｜".join(parts), fg=SUB)
            tip = "  ".join(f"{lbl} {'--' if self.values[k] is None else f'{self.values[k]:.0f}%'}"
                            for k, lbl, _ in METRICS if self.cfg["show"].get(k, True))
            self.tray.set_tooltip(tip)
            if not self.cfg.get("widget_visible", True):
                raise StopIteration
            self._keep_on_screen()  # 文字變長（例如錯誤訊息）時避免超出螢幕
            if self.cfg["topmost"] and not self.menu_open and not self._dialog_open():
                # 點到工作列時工作列會蓋過來，定期拉回最上層
                self.root.attributes("-topmost", True)
                self.root.lift()
        except StopIteration:
            pass
        except Exception:
            log_error("tick")
        if not self.stop.is_set():
            self.root.after(1000, self._tick)

    # ---- 背景執行緒
    def sampler(self):
        gpu = GpuReader()
        psutil.cpu_percent(None)
        while not self.stop.is_set():
            self.values["cpu"] = psutil.cpu_percent(None)
            try:
                vm = psutil.virtual_memory()
                self.values["ram"] = vm.percent
            except Exception:
                self.values["ram"] = None
            try:
                self.values["gpu"] = gpu.read()
            except Exception:
                self.values["gpu"] = None
            self.stop.wait(self.cfg["cpu_gpu_interval_sec"])

    def claude_loop(self):
        # 啟動時先寫一次，讓 Claude 知道小工具已在執行
        self.usage_snapshot["error"] = "啟動中，尚未查詢"
        self.usage_file_err = write_usage_file(self.usage_snapshot)
        rate_fails = 0  # 連續 429 次數，用來拉長等待時間
        while not self.stop.is_set():
            if not self.claude_shown():
                # 兩個 Claude 項目都關閉 → 不查詢
                self.refreshing = False
                self.claude_now.wait(5)
                self.claude_now.clear()
                continue
            try:
                data = fetch_claude_usage(self.cfg)
                for key in ("five_hour", "seven_day"):
                    p = data.get(key) or {}
                    u = p.get("utilization")
                    self.values[key] = float(u) if u is not None else None
                    self.resets[key] = _fmt_reset(p.get("resets_at"), key == "seven_day")
                    self.usage_snapshot[key] = {
                        "pct": float(u) if u is not None else None,
                        "resets_at": p.get("resets_at"),
                    }
                self.claude_err = ""
                self.claude_kind = ""
                self.claude_time = datetime.now().strftime("%H:%M")
                self.usage_snapshot["updated_at"] = _now_iso()
                rate_fails = 0
            except UsageError as e:
                self.claude_err = str(e)
                self.claude_kind = e.kind
                self._last_retry_after = e.retry_after
                if e.kind == "rate":
                    rate_fails += 1
            except Exception as e:
                self.claude_err = f"讀取失敗：{type(e).__name__}"
                self.claude_kind = ""
                log_error("claude_loop")
            # 不論成功或失敗都寫檔：失敗時保留上次的數字，並在 error 註明
            # 決定下次查詢時間：被 429 擋下時逐次加倍等待（最長 60 分鐘），
            # 伺服器有給 Retry-After 時取較長者
            wait = self.cfg["claude_interval_sec"]
            if self.claude_kind == "rate" and rate_fails:
                wait = min(wait * (2 ** (rate_fails - 1)), 3600)
                wait = max(wait, getattr(self, "_last_retry_after", 0))
            if self.claude_kind == "rate":
                nxt = datetime.fromtimestamp(time.time() + wait)
                self.claude_err = f"查詢太頻繁 (429)，{nxt.strftime('%H:%M')} 再試"
                if self.claude_time:
                    self.claude_err += f"｜數字為 {self.claude_time} 的資料"
            self.usage_snapshot["checked_at"] = _now_iso()
            self.usage_snapshot["next_check_at"] = datetime.fromtimestamp(
                time.time() + wait).astimezone().isoformat(timespec="seconds")
            self.usage_snapshot["interval_sec"] = self.cfg["claude_interval_sec"]
            self.usage_snapshot["error"] = self.claude_err
            self.usage_file_err = write_usage_file(self.usage_snapshot)
            self.refreshing = False
            self.claude_now.wait(wait)
            self.claude_now.clear()

    def _quit_from_menu(self):
        self._close_menu()
        try:
            self.root.withdraw()
        except Exception:
            pass
        self.root.after(200, self.quit)

    def quit(self):
        # 只讓主迴圈結束；真正關閉視窗與程式在 run() 最後處理，
        # 避免選單還開著時就銷毀視窗，造成白框殘留
        self.stop.set()
        remove_usage_file()
        self.claude_now.set()
        self.quitting = True
        try:
            self.root.withdraw()
        except Exception:
            pass
        self.root.quit()

    def run(self):
        threading.Thread(target=self.sampler, daemon=True).start()
        threading.Thread(target=self.claude_loop, daemon=True).start()
        self.root.after(300, self._tick)
        self.root.after(100, self._drain_calls)
        self.tray.start()
        atexit.register(remove_usage_file)  # 其他結束方式（例如關機）也盡量刪除
        self.root.mainloop()
        remove_usage_file()
        self.tray.stop()
        try:
            self._close_menu()
            self.root.destroy()
        except Exception:
            pass
        try:
            # 請 Windows 重畫整個桌面，清掉任何殘留的選單影像
            # RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN | RDW_UPDATENOW
            ctypes.windll.user32.RedrawWindow(None, None, None, 0x0001 | 0x0004 | 0x0080 | 0x0100)
            time.sleep(0.1)
        except Exception:
            pass
        # 強制結束整個程式（包含背景執行緒），確保畫面上不會留下任何殘影
        os._exit(0)


# ---------------------------------------------------------------- 開機啟動 / 單一執行個體
def _startup_dir():
    return os.path.join(os.environ["APPDATA"], r"Microsoft\Windows\Start Menu\Programs\Startup")


def startup_lnk():
    return os.path.join(_startup_dir(), f"{APP_NAME}.lnk")


def install_startup():
    import win32com.client
    lnk = startup_lnk()
    sc = win32com.client.Dispatch("WScript.Shell").CreateShortcut(lnk)
    if FROZEN:
        sc.TargetPath = sys.executable
        sc.Arguments = ""
    else:
        pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        sc.TargetPath = pyw if os.path.exists(pyw) else sys.executable
        sc.Arguments = f'"{os.path.abspath(__file__)}"'
    sc.WorkingDirectory = APP_DIR
    sc.Save()
    print("已加入開機自動啟動：", lnk)
    old = os.path.join(_startup_dir(), "ClaudeTray.lnk")  # 移除舊版系統列程式
    if os.path.exists(old):
        os.remove(old)
        print("已移除舊版 ClaudeTray 的開機啟動")


def remove_startup():
    try:
        os.remove(startup_lnk())
        print("已移除開機自動啟動")
    except FileNotFoundError:
        print("原本就沒有設定開機自動啟動")


def already_running():
    k = ctypes.windll.kernel32
    k.CreateMutexW(None, False, "Local\\ClaudeWidget_single_instance")
    return k.GetLastError() == 183  # ERROR_ALREADY_EXISTS


if __name__ == "__main__":
    try:
        if "--install-startup" in sys.argv:
            install_startup()
        elif "--remove-startup" in sys.argv:
            remove_startup()
        elif already_running():
            message_box("ClaudeWidget 已經在執行了。", icon=0x40)
        else:
            Widget().run()
    except Exception:
        log_error("啟動失敗", popup=True)
        raise
