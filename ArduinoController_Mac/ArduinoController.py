#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Arduino Controller Bridge — Версия для macOS, Windows и Linux.
Поддерживает управление для 1 или 2 игроков с датчиков гироскопа Arduino:
  - Игрок 1: UDP 127.0.0.1:5005 + клавиши WASD
  - Игрок 2: UDP 127.0.0.1:5006 + клавиши Стрелки (↑↓←→)

Напрямую транслирует координаты в игру через локальный UDP без задержек.
"""

import platform
import os
import sys
import time
import threading
import queue
import socket
import tkinter as tk
from tkinter import ttk, messagebox

# ---------- Платформенное определение ----------
SYSTEM = platform.system()
IS_WINDOWS = SYSTEM == "Windows"
IS_MAC = SYSTEM == "Darwin"
IS_LINUX = SYSTEM == "Linux"

# ---------- serial порт ----------
try:
    import serial
    import serial.tools.list_ports
    HAS_SERIAL = True
except ImportError:
    HAS_SERIAL = False

# ---------- Опциональные библиотеки ввода ----------
try:
    from pynput import mouse, keyboard
    HAS_PYNPUT = True
except ImportError:
    HAS_PYNPUT = False

# Gamepad backends (Windows / Linux)
vg = None
if IS_WINDOWS:
    try:
        import vgamepad as vg
    except Exception:
        vg = None

HAS_UINPUT = False
if IS_LINUX:
    try:
        import uinput
        HAS_UINPUT = True
    except ImportError:
        HAS_UINPUT = False

HAS_GAMEPAD = (vg is not None) or HAS_UINPUT

# ---------- Настройки и константы ----------
CENTER = 500
CTRL_OFFSET = 100
POLL_INTERVAL = 0.02
RETRY = 2.0
DEAD_MAX = 20
DEAD_DISPLAY = 50
DOUBLE_CLICK = 0.3
RIGHT_HOLD = 0.2
RIGHT_DOUBLE = 0.2

UDP_HOST = "127.0.0.1"
UDP_PORT_P1 = 5005
UDP_PORT_P2 = 5006

CHIPS = {
    (0x1A86, 0x7523): "CH340", (0x1A86, 0x5523): "CH341",
    (0x1A86, 0x5512): "CH341", (0x0403, 0x6001): "FTDI",
    (0x0403, 0x6015): "FTDI", (0x10C4, 0xEA60): "CP2102",
    (0x2341, 0x0043): "Arduino Uno", (0x2341, 0x0001): "Arduino Uno",
    (0x2A03, 0x0043): "Arduino.org Uno", (0x1B4F, 0x9206): "Pro Micro"
}

HINTS = (
    "CH340", "CH341", "FTDI", "FT232", "CP210",
    "USB2.0-SERIAL", "USB-SERIAL", "SILICON LABS",
    "USB SERIAL", "ARDUINO", "MODEM", "WCH"
)

# Синхронизация выбора портов
PORT_LOCK = threading.Lock()
CLAIMED_PORTS = set()
SWAP_AUTO_ORDER = False


# ---------- Поиск портов ----------
def get_candidate_ports():
    """
    Возвращает упорядоченный список подходящих портов.
    На macOS фильтрует /dev/cu.* вместо /dev/tty.* (чтобы избежать зависания DCD)
    и исключает Bluetooth-порты.
    """
    if not HAS_SERIAL:
        return []

    raw_ports = sorted(serial.tools.list_ports.comports(), key=lambda x: x.device)
    all_ports = []

    for p in raw_ports:
        dev = p.device
        if IS_MAC:
            # На macOS используем исключительно callout устройства (/dev/cu.*)
            if not dev.startswith("/dev/cu."):
                continue
            # Исключаем встроенные bluetooth и debug порты
            dev_lower = dev.lower()
            if "bluetooth" in dev_lower or "debug" in dev_lower:
                continue
        all_ports.append(p)

    candidates = []

    # 1. По совпадению VID / PID
    for p in all_ports:
        if (p.vid, p.pid) in CHIPS and p.device not in candidates:
            candidates.append(p.device)

    # 2. По ключевым словам в описании
    for p in all_ports:
        s = " ".join(filter(None, (p.description, p.manufacturer, p.hwid))).upper()
        if any(h in s for h in HINTS) and p.device not in candidates:
            candidates.append(p.device)

    # 3. Любые USB / ACM / usbmodem / usbserial устройства
    for p in all_ports:
        dev_u = p.device.upper()
        if ("USB" in dev_u or "ACM" in dev_u or "MODEM" in dev_u) and p.device not in candidates:
            candidates.append(p.device)

    # 4. Если ничего не найдено, берем все оставшиеся порты
    for p in all_ports:
        if p.device not in candidates:
            candidates.append(p.device)

    if SWAP_AUTO_ORDER and len(candidates) >= 2:
        candidates = list(reversed(candidates))

    return candidates


def find_available_port(exclude=None):
    ex = set(exclude or ())
    for dev in get_candidate_ports():
        if dev not in ex:
            return dev
    return None


def ports():
    if not HAS_SERIAL:
        return []
    res = []
    for p in sorted(serial.tools.list_ports.comports(), key=lambda x: x.device):
        dev = p.device
        if IS_MAC:
            if not dev.startswith("/dev/cu."):
                continue
            dev_lower = dev.lower()
            if "bluetooth" in dev_lower or "debug" in dev_lower:
                continue
        res.append(dev)
    return res


def packet(h, l):
    """Декодирование 2-байтового пакета Arduino"""
    return (h >> 3) & 15, ((h & 7) << 7) | (l & 127)


def clamp(v, a, b):
    return max(a, min(b, v))


# ---------- Эмуляция клавиатуры (Windows / macOS / Universal) ----------
_send_key_fn = None

if IS_WINDOWS:
    import ctypes
    ULONG_PTR = ctypes.c_ulonglong if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_ulong

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long),
                    ("mouseData", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
                    ("time", ctypes.c_ulong), ("dwExtraInfo", ULONG_PTR)]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [("wVk", ctypes.c_ushort), ("wScan", ctypes.c_ushort),
                    ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong),
                    ("dwExtraInfo", ULONG_PTR)]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", ctypes.c_ulong), ("wParamL", ctypes.c_short), ("wParamH", ctypes.c_ushort)]

    class _INPUT(ctypes.Structure):
        class _U(ctypes.Union):
            _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]
        _anonymous_ = ("_u",)
        _fields_ = [("type", ctypes.c_ulong), ("_u", _U)]

    _KEYEVENTF_EXTENDEDKEY = 0x0001
    _KEYEVENTF_KEYUP = 0x0002

    _KEYS_WIN = {
        "w": (87, 17, False), "a": (65, 30, False), "s": (83, 31, False), "d": (68, 32, False),
        "up": (38, 72, True), "down": (40, 80, True), "left": (37, 75, True), "right": (39, 77, True),
        "e": (69, 18, False), "space": (32, 57, False), "shift": (160, 42, False),
        "ctrl": (162, 29, False), "rctrl": (163, 29, True), "f5": (116, 63, False)
    }

    def _send_key_win(k, up=False):
        entry = _KEYS_WIN.get(k)
        if not entry:
            return
        vk, sc, ext = entry
        flags = (_KEYEVENTF_EXTENDEDKEY if ext else 0) | (_KEYEVENTF_KEYUP if up else 0)
        inp = _INPUT(type=1, ki=_KEYBDINPUT(wVk=vk, wScan=sc, dwFlags=flags, time=0, dwExtraInfo=0))
        ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))

    _send_key_fn = _send_key_win

elif IS_MAC:
    import ctypes
    import ctypes.util

    try:
        cg_path = ctypes.util.find_library("CoreGraphics") or "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        _cg = ctypes.cdll.LoadLibrary(cg_path)
        _cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
        _cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_ushort, ctypes.c_bool]
        _cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        _cg.CFRelease.argtypes = [ctypes.c_void_p]

        # Виртуальные коды клавиш macOS Quartz
        _MAC_VK = {
            "a": 0, "s": 1, "d": 2, "w": 13, "e": 14,
            "left": 123, "right": 124, "down": 125, "up": 126,
            "space": 49, "shift": 56, "ctrl": 59, "rctrl": 62, "f5": 96
        }

        def _send_key_mac(k, up=False):
            vk = _MAC_VK.get(k)
            if vk is not None:
                ev = _cg.CGEventCreateKeyboardEvent(None, vk, not up)
                if ev:
                    _cg.CGEventPost(0, ev)  # kCGHIDEventTap = 0
                    _cg.CFRelease(ev)

        _send_key_fn = _send_key_mac
    except Exception:
        _send_key_fn = None

# Fallback через pynput
_pynput_kb = None
if HAS_PYNPUT:
    try:
        _pynput_kb = keyboard.Controller()
    except Exception:
        _pynput_kb = None

_PYNPUT_MAP = {}
if HAS_PYNPUT and _pynput_kb:
    _PYNPUT_MAP = {
        "w": "w", "a": "a", "s": "s", "d": "d", "e": "e",
        "up": keyboard.Key.up, "down": keyboard.Key.down,
        "left": keyboard.Key.left, "right": keyboard.Key.right,
        "space": keyboard.Key.space, "shift": keyboard.Key.shift,
        "ctrl": keyboard.Key.ctrl, "rctrl": keyboard.Key.ctrl_r,
        "f5": keyboard.Key.f5
    }


def universal_send_key(k, up=False):
    """Отправка нажатия клавиши на текущей ОС с безопасной обработкой ошибок"""
    if _send_key_fn:
        try:
            _send_key_fn(k, up)
            return
        except Exception:
            pass

    if _pynput_kb and k in _PYNPUT_MAP:
        try:
            target = _PYNPUT_MAP[k]
            if up:
                _pynput_kb.release(target)
            else:
                _pynput_kb.press(target)
        except Exception:
            pass


KEY_LABELS = {
    "w": "W", "a": "A", "s": "S", "d": "D",
    "up": "↑", "down": "↓", "left": "←", "right": "→",
    "ctrl": "CTRL", "shift": "SHIFT", "space": "SPACE", "f5": "F5", "e": "E"
}


# ---------- Вывод клавиатуры ----------
class KeyboardOutput:
    def __init__(self, output_q, scheme="wasd", use_ctrl=True):
        self.q = output_q
        self.scheme = scheme
        self.use_ctrl = use_ctrl

        if scheme == "arrows":
            self.k_up, self.k_down = "up", "down"
            self.k_left, self.k_right = "left", "right"
            self.main_keys = ("up", "down", "left", "right")
            self.use_ctrl = False
        else:
            self.k_up, self.k_down = "w", "s"
            self.k_left, self.k_right = "a", "d"
            self.main_keys = ("w", "s", "a", "d", "ctrl") if use_ctrl else ("w", "s", "a", "d")

        self.down = {k: False for k in self.main_keys}
        self.extra = {"shift": False, "space": False}

    def _emit(self, k, up=False):
        universal_send_key(k, up)

    def show(self):
        keys = [KEY_LABELS.get(k, k.upper()) for k, v in self.down.items() if v]
        keys += [KEY_LABELS.get(k, k.upper()) for k, v in self.extra.items() if v]

        active_dirs = set()
        for k in (self.k_up, self.k_down, self.k_left, self.k_right):
            if self.down.get(k):
                if k in ("up", "w"): active_dirs.add("up")
                elif k in ("down", "s"): active_dirs.add("down")
                elif k in ("left", "a"): active_dirs.add("left")
                elif k in ("right", "d"): active_dirs.add("right")

        text = " + ".join(keys) if keys else "—"
        try:
            self.q.put_nowait(("keys", text, active_dirs))
        except queue.Full:
            try:
                self.q.get_nowait()
                self.q.put_nowait(("keys", text, active_dirs))
            except Exception:
                pass

    def press(self, k):
        if not self.down.get(k, False):
            self._emit(k, up=False)
            self.down[k] = True
            self.show()

    def release(self, k):
        if self.down.get(k, False):
            self._emit(k, up=True)
            self.down[k] = False
            self.show()

    def extra_press(self, k):
        if not self.extra.get(k, False):
            self._emit(k, up=False)
            self.extra[k] = True
            self.show()

    def extra_release(self, k):
        if self.extra.get(k, False):
            self._emit(k, up=True)
            self.extra[k] = False
            self.show()

    def update_axes(self, x, y, dead, invert=False):
        th = max(dead, 15)
        dx = (x - CENTER) * (-1 if invert else 1)
        dy = (y - CENTER) * (-1 if invert else 1)

        # Ось X -> Вперед / Назад
        if dx > th:
            self.press(self.k_down)
            self.release(self.k_up)
        elif dx < -th:
            self.press(self.k_up)
            self.release(self.k_down)
        else:
            self.release(self.k_up)
            self.release(self.k_down)

        # Ось Y -> Влево / Вправо
        if dy > th:
            self.press(self.k_right)
            self.release(self.k_left)
        elif dy < -th:
            self.press(self.k_left)
            self.release(self.k_right)
        else:
            self.release(self.k_left)
            self.release(self.k_right)

        if self.use_ctrl:
            if dx < -CTRL_OFFSET:
                self.press("ctrl")
            else:
                self.release("ctrl")

    def jump(self): self.extra_press("space")
    def stop_jump(self): self.extra_release("space")
    def middle_down(self): self.extra_press("shift")
    def middle_up(self): self.extra_release("shift")
    def middle_double(self):
        self._emit("f5", False)
        self._emit("f5", True)
    def right_double(self):
        self._emit("e", False)
        self._emit("e", True)

    def release_all(self):
        for k in list(self.down.keys()):
            self.release(k)
        self.extra_release("shift")
        self.extra_release("space")


# ---------- Вывод геймпада (Fallback) ----------
class GamepadOutput:
    def __init__(self, output_q):
        self.q = output_q
        if vg is not None:
            self.kind = "vgamepad"
            self.pad = vg.VX360Gamepad()
        elif HAS_UINPUT:
            self.kind = "uinput"
            self.pad = uinput.Device(
                (uinput.ABS_X + (-32768, 32767, 0, 0),
                 uinput.ABS_Y + (-32768, 32767, 0, 0)),
                name="Arduino Virtual Gamepad"
            )
        else:
            raise RuntimeError("Драйвер виртуального геймпада не поддерживается на этой ОС")

    def stick(self, x, y):
        if self.kind == "vgamepad":
            self.pad.left_joystick(x_value=int(x), y_value=int(y))
            self.pad.update()
        elif self.kind == "uinput":
            self.pad.emit(uinput.ABS_X, int(x), syn=False)
            self.pad.emit(uinput.ABS_Y, int(y), syn=True)
        try:
            self.q.put_nowait(("keys", f"LX: {x:+6d}   LY: {y:+6d}", set()))
        except Exception:
            pass

    def update_axes(self, ax, ay, dead, invert=False):
        x = ay - CENTER
        y = CENTER - ax
        if invert:
            x, y = -x, -y
        x = 0 if abs(x) < dead else x
        y = 0 if abs(y) < dead else y
        m = 50
        self.stick(clamp(x / m * 32767, -32768, 32767),
                   clamp(y / m * 32767, -32768, 32767))

    def release_all(self):
        self.stick(0, 0)

    jump = stop_jump = middle_down = middle_up = middle_double = right_double = lambda self: None


# ---------- Мост датчика (Bridge) ----------
class Bridge:
    def __init__(self, player_id, status_q, data_q, output_q, enable_mouse=False, udp_port=5005):
        self.player_id = player_id
        self.status_q = status_q
        self.data_q = data_q
        self.output_q = output_q
        self.enable_mouse = enable_mouse
        self.udp_port = udp_port

        self.ser = None
        self.current_port = None
        self.running = False
        self.output = None
        self.mode = "wasd" if player_id == 1 else "arrows"
        self.dead = 0
        self.invert = False
        self.autoconnect = True
        self.manual = None

        self.right = False
        self.right_t = 0
        self.mid_t = 0
        self._mouse = None
        self._ser_lock = threading.Lock()

        try:
            self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except Exception:
            self._udp_sock = None

    def status(self, s, kind="status"):
        self.status_q.put((kind, s))

    def set_dead(self, v):
        self.dead = v

    def set_invert(self, v):
        self.invert = bool(v)

    def set_mode_live(self, new_mode):
        self.mode = new_mode
        if self.running and self.output:
            self.output.release_all()
            if new_mode in ("wasd", "arrows"):
                self.output = KeyboardOutput(self.output_q, scheme=new_mode)
            elif new_mode == "joystick":
                try:
                    self.output = GamepadOutput(self.output_q)
                except RuntimeError as e:
                    self.status(str(e), "error")

    def click(self, x, y, b, pressed):
        if not self.output or not HAS_PYNPUT or not self.enable_mouse:
            return
        now = time.time()
        if b == mouse.Button.middle:
            if pressed:
                if now - self.mid_t < DOUBLE_CLICK:
                    self.output.middle_double()
                self.mid_t = now
                self.output.middle_down()
            else:
                self.output.middle_up()
        elif b == mouse.Button.right:
            if pressed:
                if now - self.right_t < RIGHT_DOUBLE:
                    self.output.right_double()
                self.right = True
                self.right_t = now
            else:
                self.right = False
                self.output.stop_jump()

    def start(self, mode=None, auto=True, manual=None):
        if self.running:
            return
        if mode:
            self.mode = mode
        self.autoconnect = auto
        self.manual = manual

        try:
            if self.mode in ("wasd", "arrows"):
                self.output = KeyboardOutput(self.output_q, scheme=self.mode)
            else:
                self.output = GamepadOutput(self.output_q)
        except RuntimeError as e:
            self.status(str(e), "error")
            return

        if self.enable_mouse and HAS_PYNPUT and not self._mouse:
            try:
                self._mouse = mouse.Listener(on_click=self.click)
                self._mouse.start()
            except Exception:
                self._mouse = None

        self.running = True
        threading.Thread(target=self.run, daemon=True).start()

    def _close_serial(self):
        with self._ser_lock:
            with PORT_LOCK:
                if self.current_port:
                    CLAIMED_PORTS.discard(self.current_port)
                    self.current_port = None
            if self.ser:
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None

    def stop(self):
        self.running = False
        self._close_serial()
        if self.output:
            self.output.release_all()
            self.output = None
        self.status("Остановлено", "stopped")

    def connect(self):
        while self.running and not self.ser:
            chosen_port = None
            with PORT_LOCK:
                if self.autoconnect:
                    chosen_port = find_available_port(exclude=CLAIMED_PORTS)
                else:
                    if self.manual in CLAIMED_PORTS:
                        self.status(f"Порт {self.manual} занят другим игроком", "error")
                    else:
                        chosen_port = self.manual

                if chosen_port:
                    CLAIMED_PORTS.add(chosen_port)
                    self.current_port = chosen_port

            if not chosen_port:
                self.status("Ожидание датчика (поиск порта)...", "waiting")
                time.sleep(RETRY)
                continue

            try:
                with self._ser_lock:
                    self.ser = serial.Serial(chosen_port, 38400, timeout=0)
                # Короткое имя порта для компактности
                short_port = os.path.basename(chosen_port) if IS_MAC else chosen_port
                self.status(f"Подключено ({short_port})", "connected")
            except Exception as e:
                self.status(f"Ошибка подключения: {chosen_port}", "error")
                with PORT_LOCK:
                    CLAIMED_PORTS.discard(chosen_port)
                    self.current_port = None
                time.sleep(RETRY)

    def run(self):
        buf = []
        data = {}
        self.connect()

        while self.running:
            t = time.perf_counter()
            try:
                if not self.ser:
                    self.connect()
                    continue

                waiting = 0
                with self._ser_lock:
                    if self.ser and self.ser.is_open:
                        waiting = self.ser.in_waiting

                if waiting:
                    with self._ser_lock:
                        raw_bytes = self.ser.read(waiting) if self.ser else b''
                    for b in raw_bytes:
                        if not buf:
                            if b >= 128:
                                buf = [b]
                        elif b < 128:
                            buf.append(b)
                            ch, v = packet(*buf)
                            data[ch] = v
                            buf = []
                        else:
                            buf = [b] if b >= 128 else []

                if 0 in data and 1 in data and self.output:
                    ax, ay = data[0], data[1]
                    self.output.update_axes(ax, ay, self.dead, invert=self.invert)

                    # Трансляция координат по UDP на 127.0.0.1
                    if self._udp_sock:
                        try:
                            msg = f"{ax},{ay}".encode()
                            self._udp_sock.sendto(msg, (UDP_HOST, self.udp_port))
                        except Exception:
                            pass

                    if self.right and time.time() - self.right_t >= RIGHT_HOLD:
                        self.output.jump()

                    try:
                        self.data_q.put_nowait((ax, ay))
                    except queue.Full:
                        pass

            except (serial.SerialException, OSError):
                self.status("Датчик отключен — переподключение...", "waiting")
                self._close_serial()
                buf = []
                data = {}
                if self.output:
                    self.output.release_all()

            d = POLL_INTERVAL - (time.perf_counter() - t)
            if d > 0:
                time.sleep(d)


# ---------- Цвета интерфейса ----------
BG_MAIN = "#F1F5F9"
BG_CARD = "#FFFFFF"
BORDER_COLOR = "#CBD5E1"
TEXT_MAIN = "#0F172A"
TEXT_MUTED = "#64748B"

ACCENT_P1 = "#16A34A"
ACCENT_P1_BG = "#DCFCE7"
ACCENT_P2 = "#2563EB"
ACCENT_P2_BG = "#DBEAFE"

STATUS_COLORS = {
    "connected": ("#15803D", "#DCFCE7"),
    "waiting":   ("#B45309", "#FEF3C7"),
    "error":     ("#B91C1C", "#FEE2E2"),
    "stopped":   ("#4B5563", "#E5E7EB"),
}

FONT_FAMILY = "Helvetica Neue" if IS_MAC else "Segoe UI"


# ---------- Панель игрока (PlayerPanel) ----------
class PlayerPanel(tk.Frame):
    def __init__(self, parent, player_id, title, default_mode, accent, accent_bg):
        super().__init__(parent, bg=BG_CARD, highlightbackground=BORDER_COLOR,
                         highlightthickness=1, bd=0, padx=12, pady=10)
        self.player_id = player_id
        self.accent = accent
        self.accent_bg = accent_bg

        self.sq = queue.Queue()
        self.dq = queue.Queue(maxsize=1)
        self.oq = queue.Queue(maxsize=1)

        udp_port = 5004 + player_id
        self.bridge = Bridge(player_id, self.sq, self.dq, self.oq,
                             enable_mouse=False, udp_port=udp_port)

        self.mode = tk.StringVar(value=default_mode)
        self.dead = tk.IntVar(value=0)
        self.invert = tk.BooleanVar(value=False)
        self.auto = tk.BooleanVar(value=True)
        self.port = tk.StringVar()

        self._build_ui(title)

    def _build_ui(self, title):
        # 1. Заголовок и статус
        header = tk.Frame(self, bg=BG_CARD)
        header.pack(fill="x", pady=(0, 8))

        badge = tk.Label(header, text=f"ДАТЧИК {self.player_id}",
                         font=(FONT_FAMILY, 8, "bold"),
                         fg=self.accent, bg=self.accent_bg, padx=6, pady=2)
        badge.pack(side="left")

        title_lbl = tk.Label(header, text=title, font=(FONT_FAMILY, 11, "bold"),
                             fg=TEXT_MAIN, bg=BG_CARD, padx=8)
        title_lbl.pack(side="left")

        self.status_lbl = tk.Label(header, text="Готов к запуску",
                                   font=(FONT_FAMILY, 9),
                                   fg=STATUS_COLORS["stopped"][0],
                                   bg=STATUS_COLORS["stopped"][1],
                                   padx=6, pady=2)
        self.status_lbl.pack(side="right")

        # 2. Режим управления
        sec_mode = tk.LabelFrame(self, text=" Режим управления ",
                                 font=(FONT_FAMILY, 9, "bold"),
                                 fg=TEXT_MAIN, bg=BG_CARD, bd=1, relief="solid",
                                 padx=6, pady=4)
        sec_mode.pack(fill="x", pady=(0, 6))

        modes_row = tk.Frame(sec_mode, bg=BG_CARD)
        modes_row.pack(fill="x")

        ttk.Radiobutton(modes_row, text="WASD", variable=self.mode, value="wasd",
                        command=self._on_mode_change).pack(side="left", padx=(0, 8))
        ttk.Radiobutton(modes_row, text="Стрелки (↑↓←→)", variable=self.mode, value="arrows",
                        command=self._on_mode_change).pack(side="left", padx=(0, 8))
        ttk.Radiobutton(modes_row, text="Геймпад", variable=self.mode, value="joystick",
                        state="normal" if HAS_GAMEPAD else "disabled",
                        command=self._on_mode_change).pack(side="left")

        # 3. Настройка осей и Deadzone
        sec_dead = tk.LabelFrame(self, text=" Настройка осей ",
                                 font=(FONT_FAMILY, 9, "bold"),
                                 fg=TEXT_MAIN, bg=BG_CARD, bd=1, relief="solid",
                                 padx=6, pady=4)
        sec_dead.pack(fill="x", pady=(0, 6))

        dead_top = tk.Frame(sec_dead, bg=BG_CARD)
        dead_top.pack(fill="x")
        tk.Label(dead_top, text="Мертвая зона (Dead zone):",
                 font=(FONT_FAMILY, 9), fg=TEXT_MAIN, bg=BG_CARD).pack(side="left")
        self.dlabel = tk.Label(dead_top, text="0%", font=(FONT_FAMILY, 9, "bold"),
                               fg=TEXT_MUTED, bg=BG_CARD)
        self.dlabel.pack(side="right")

        ttk.Scale(sec_dead, from_=0, to=DEAD_MAX, variable=self.dead,
                  command=self._on_dead_change).pack(fill="x", pady=(2, 4))

        tk.Checkbutton(sec_dead, text="Инверсия осей датчика", variable=self.invert,
                       font=(FONT_FAMILY, 9), fg=TEXT_MAIN, bg=BG_CARD,
                       activebackground=BG_CARD,
                       command=lambda: self.bridge.set_invert(self.invert.get())).pack(anchor="w")

        # 4. Подключение к порту
        sec_conn = tk.LabelFrame(self, text=" Подключение ",
                                 font=(FONT_FAMILY, 9, "bold"),
                                 fg=TEXT_MAIN, bg=BG_CARD, bd=1, relief="solid",
                                 padx=6, pady=4)
        sec_conn.pack(fill="x", pady=(0, 6))

        tk.Checkbutton(sec_conn, text="Автоподключение порта", variable=self.auto,
                       font=(FONT_FAMILY, 9), fg=TEXT_MAIN, bg=BG_CARD,
                       activebackground=BG_CARD,
                       command=self._on_auto_change).pack(anchor="w", pady=(0, 3))

        port_row = tk.Frame(sec_conn, bg=BG_CARD)
        port_row.pack(fill="x")

        self.combo = ttk.Combobox(port_row, textvariable=self.port, values=ports(),
                                  state="disabled", width=22)
        self.combo.pack(side="left", fill="x", expand=True, padx=(0, 4))

        ttk.Button(port_row, text="Обновить", width=9,
                   command=self.refresh_ports).pack(side="right")

        # 5. Индикация положения и нажатий
        sec_live = tk.LabelFrame(self, text=" Положение и клавиши ",
                                 font=(FONT_FAMILY, 9, "bold"),
                                 fg=TEXT_MAIN, bg=BG_CARD, bd=1, relief="solid",
                                 padx=6, pady=4)
        sec_live.pack(fill="both", expand=True, pady=(0, 8))

        vis_row = tk.Frame(sec_live, bg=BG_CARD)
        vis_row.pack(fill="both", expand=True)

        self.canvas_size = 110
        c = self.canvas_size // 2

        self.canvas = tk.Canvas(vis_row, width=self.canvas_size, height=self.canvas_size,
                                bg="#F8FAFC", highlightbackground="#CBD5E1",
                                highlightthickness=1)
        self.canvas.pack(side="left", padx=(0, 10))

        # Сетка и прицел
        self.canvas.create_line(c, 4, c, self.canvas_size - 4, fill="#E2E8F0")
        self.canvas.create_line(4, c, self.canvas_size - 4, c, fill="#E2E8F0")
        self.dead_rect = self.canvas.create_rectangle(c - 2, c - 2, c + 2, c + 2,
                                                      outline="#CBD5E1", dash=(2, 2))
        self.dot = self.canvas.create_oval(c - 4, c - 4, c + 4, c + 4,
                                           fill=self.accent, outline="#FFFFFF", width=1)

        # D-pad индикатор кнопок
        right_vis = tk.Frame(vis_row, bg=BG_CARD)
        right_vis.pack(side="left", fill="both", expand=True)

        dpad = tk.Frame(right_vis, bg=BG_CARD)
        dpad.pack(pady=(2, 4))

        self.key_boxes = {}
        layout = (("up", 0, 1), ("left", 1, 0), ("down", 1, 1), ("right", 1, 2))
        for k_dir, r, col in layout:
            lbl = tk.Label(dpad, text="", width=3, height=1,
                           font=(FONT_FAMILY, 9, "bold"),
                           bg="#F1F5F9", fg="#64748B", relief="solid", bd=1)
            lbl.grid(row=r, column=col, padx=2, pady=2)
            self.key_boxes[k_dir] = lbl

        self._update_dpad_labels()

        self.xy_lbl = tk.Label(right_vis, text="X:  500   Y:  500",
                               font=("Courier", 10 if IS_MAC else "Consolas", 10),
                               fg=TEXT_MUTED, bg=BG_CARD)
        self.xy_lbl.pack(pady=(2, 0))

        self.out_lbl = tk.Label(right_vis, text="Нажато: —",
                                font=(FONT_FAMILY, 10, "bold"),
                                fg=TEXT_MAIN, bg=BG_CARD)
        self.out_lbl.pack(pady=(2, 0))

        # 6. Кнопки управления мостом
        btn_row = tk.Frame(self, bg=BG_CARD)
        btn_row.pack(fill="x", pady=(2, 0))

        self.btn_start = tk.Button(btn_row, text=f"Старт (Игрок {self.player_id})",
                                   font=(FONT_FAMILY, 9, "bold"),
                                   bg=self.accent, fg="#FFFFFF",
                                   activebackground=self.accent, activeforeground="#FFFFFF",
                                   relief="flat", pady=4, cursor="hand2",
                                   command=self.start_bridge)
        self.btn_start.pack(side="left", fill="x", expand=True, padx=(0, 4))

        self.btn_stop = tk.Button(btn_row, text="Стоп",
                                  font=(FONT_FAMILY, 9),
                                  bg="#E5E7EB", fg="#374151",
                                  relief="flat", pady=4, state="disabled",
                                  command=self.stop_bridge)
        self.btn_stop.pack(side="left", fill="x", expand=True)

    def _update_dpad_labels(self):
        m = self.mode.get()
        if m == "arrows":
            mapping = {"up": "↑", "left": "←", "down": "↓", "right": "→"}
        elif m == "wasd":
            mapping = {"up": "W", "left": "A", "down": "S", "right": "D"}
        else:
            mapping = {"up": "▲", "left": "◄", "down": "▼", "right": "►"}

        for k_dir, text in mapping.items():
            if k_dir in self.key_boxes:
                self.key_boxes[k_dir].config(text=text)

    def _highlight_dpad(self, active_dirs):
        for k_dir, lbl in self.key_boxes.items():
            if k_dir in active_dirs:
                lbl.config(bg=self.accent, fg="#FFFFFF")
            else:
                lbl.config(bg="#F1F5F9", fg="#64748B")

    def _on_mode_change(self):
        m = self.mode.get()
        if m == "joystick" and not HAS_GAMEPAD:
            messagebox.showerror("Ошибка", "Драйвер геймпада не поддерживается на этой системе.")
            self.mode.set("wasd" if self.player_id == 1 else "arrows")
            return
        self._update_dpad_labels()
        self.bridge.set_mode_live(self.mode.get())

    def _on_dead_change(self, v):
        v = int(float(v))
        self.dead.set(v)
        pct = (v / DEAD_MAX) * DEAD_DISPLAY
        self.dlabel.config(text=f"{pct:.0f}%")
        self.bridge.set_dead(v)

        c = self.canvas_size / 2
        r = max(2, int((v / 500) * c * 10))
        self.canvas.coords(self.dead_rect, c - r, c - r, c + r, c + r)

    def _on_auto_change(self):
        self.combo.config(state="disabled" if self.auto.get() else "readonly")

    def refresh_ports(self):
        self.combo.configure(values=ports())

    def start_bridge(self):
        if self.mode.get() == "joystick" and not HAS_GAMEPAD:
            messagebox.showerror("Ошибка", "Нет бэкенда виртуального геймпада")
            return
        if not self.auto.get() and not self.port.get():
            messagebox.showerror("Ошибка", f"Выберите порт для Датчика {self.player_id}")
            return

        self.bridge.start(mode=self.mode.get(), auto=self.auto.get(),
                          manual=self.port.get() or None)
        self.btn_start.config(state="disabled", bg="#9CA3AF")
        self.btn_stop.config(state="normal", bg="#FEE2E2", fg="#991B1B")
        self.set_status("Поиск датчика...", "waiting")

    def stop_bridge(self):
        self.bridge.stop()
        self.btn_start.config(state="normal", bg=self.accent)
        self.btn_stop.config(state="disabled", bg="#E5E7EB", fg="#374151")
        self._highlight_dpad(set())
        self.out_lbl.config(text="Нажато: —")

        c = self.canvas_size / 2
        self.canvas.coords(self.dot, c - 4, c - 4, c + 4, c + 4)

    def set_status(self, msg, kind="waiting"):
        fg, bg = STATUS_COLORS.get(kind, STATUS_COLORS["waiting"])
        self.status_lbl.config(text=msg, fg=fg, bg=bg)

    def poll(self):
        # 1. Очередь статуса
        try:
            while True:
                kind, m = self.sq.get_nowait()
                self.set_status(m, kind)
        except queue.Empty:
            pass

        # 2. Очередь данных датчика (ax, ay)
        try:
            ax, ay = self.dq.get_nowait()
            self.xy_lbl.config(text=f"X: {ax:4d}   Y: {ay:4d}")

            c = self.canvas_size / 2
            inv = -1 if self.invert.get() else 1
            px = c + clamp((ay - CENTER) / 520, -1, 1) * (c - 8) * inv
            py = c + clamp((ax - CENTER) / 520, -1, 1) * (c - 8) * inv
            self.canvas.coords(self.dot, px - 4, py - 4, px + 4, py + 4)
        except queue.Empty:
            pass

        # 3. Очередь нажатий клавиш
        try:
            item = self.oq.get_nowait()
            if len(item) == 3:
                _, text, active_dirs = item
                self.out_lbl.config(text="Нажато: " + text)
                self._highlight_dpad(active_dirs)
        except queue.Empty:
            pass


# ---------- Главное окно приложения (App) ----------
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Arduino Controller Bridge — 2 датчика")
        self.configure(bg=BG_MAIN)
        self.resizable(False, False)

        self._configure_styles()
        self._build()

        self.update_idletasks()
        w = max(760, self.winfo_reqwidth())
        h = max(580, self.winfo_reqheight())
        self.geometry(f"{w}x{h}")

        self.protocol("WM_DELETE_WINDOW", self.close)

        # Автозапуск обоих датчиков через 300 мс
        self.after(300, self.start_all)
        self.after(40, self._poll)

    def _configure_styles(self):
        style = ttk.Style()
        try:
            if IS_MAC and "aqua" in style.theme_names():
                style.theme_use("aqua")
            elif IS_WINDOWS and "vista" in style.theme_names():
                style.theme_use("vista")
            elif "clam" in style.theme_names():
                style.theme_use("clam")
        except Exception:
            pass

        style.configure("TRadiobutton", background=BG_CARD, font=(FONT_FAMILY, 9))
        style.configure("TCheckbutton", background=BG_CARD, font=(FONT_FAMILY, 9))

    def _build(self):
        # Верхняя плашка управления
        top_bar = tk.Frame(self, bg=BG_CARD, highlightbackground=BORDER_COLOR,
                           highlightthickness=1, padx=14, pady=10)
        top_bar.pack(fill="x", padx=12, pady=(10, 6))

        title_box = tk.Frame(top_bar, bg=BG_CARD)
        title_box.pack(side="left")

        tk.Label(title_box, text="Arduino Controller — Управление на 2 игрока",
                 font=(FONT_FAMILY, 12, "bold"), fg=TEXT_MAIN, bg=BG_CARD).pack(anchor="w")
        tk.Label(title_box, text="Игрок 1: WASD (UDP 5005)   •   Игрок 2: Стрелки (UDP 5006)",
                 font=(FONT_FAMILY, 9), fg=TEXT_MUTED, bg=BG_CARD).pack(anchor="w")

        actions_box = tk.Frame(top_bar, bg=BG_CARD)
        actions_box.pack(side="right")

        tk.Button(actions_box, text="⇄ Поменять датчики", font=(FONT_FAMILY, 9),
                  bg="#F3F4F6", fg=TEXT_MAIN, relief="solid", bd=1,
                  padx=8, pady=4, cursor="hand2",
                  command=self.swap_sensors).pack(side="left", padx=4)

        tk.Button(actions_box, text="Запустить оба", font=(FONT_FAMILY, 9, "bold"),
                  bg="#16A34A", fg="#FFFFFF", activebackground="#15803D", activeforeground="#FFFFFF",
                  relief="flat", padx=10, pady=4, cursor="hand2",
                  command=self.start_all).pack(side="left", padx=4)

        tk.Button(actions_box, text="Остановить все", font=(FONT_FAMILY, 9),
                  bg="#DC2626", fg="#FFFFFF", activebackground="#B91C1C", activeforeground="#FFFFFF",
                  relief="flat", padx=10, pady=4, cursor="hand2",
                  command=self.stop_all).pack(side="left", padx=4)

        # Контейнер карточек 2 игроков
        cards = tk.Frame(self, bg=BG_MAIN)
        cards.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        cards.columnconfigure(0, weight=1)
        cards.columnconfigure(1, weight=1)
        cards.rowconfigure(0, weight=1)

        self.p1 = PlayerPanel(cards, player_id=1, title="Игрок 1 (WASD)",
                              default_mode="wasd", accent=ACCENT_P1, accent_bg=ACCENT_P1_BG)
        self.p1.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        self.p2 = PlayerPanel(cards, player_id=2, title="Игрок 2 (Стрелки)",
                              default_mode="arrows", accent=ACCENT_P2, accent_bg=ACCENT_P2_BG)
        self.p2.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

    def start_all(self):
        self.p1.start_bridge()
        self.p2.start_bridge()

    def stop_all(self):
        self.p1.stop_bridge()
        self.p2.stop_bridge()

    def swap_sensors(self):
        """Меняет местами подключенные COM-порты между Игроком 1 и Игроком 2"""
        global SWAP_AUTO_ORDER
        SWAP_AUTO_ORDER = not SWAP_AUTO_ORDER
        b1, b2 = self.p1.bridge, self.p2.bridge
        with b1._ser_lock, b2._ser_lock, PORT_LOCK:
            b1.ser, b2.ser = b2.ser, b1.ser
            b1.current_port, b2.current_port = b2.current_port, b1.current_port

        for panel, b in ((self.p1, b1), (self.p2, b2)):
            if b.running:
                if b.ser:
                    p_name = os.path.basename(b.current_port) if IS_MAC else b.current_port
                    panel.set_status(f"Подключено ({p_name})", "connected")
                else:
                    panel.set_status("Ожидание датчика (поиск порта)...", "waiting")

    def _poll(self):
        self.p1.poll()
        self.p2.poll()
        self.after(40, self._poll)

    def close(self):
        self.p1.bridge.stop()
        self.p2.bridge.stop()
        self.destroy()


if __name__ == "__main__":
    if not HAS_SERIAL:
        print("[ВНИМАНИЕ] Модуль pyserial не установлен. Установите: pip3 install pyserial")
    app = App()
    app.mainloop()
