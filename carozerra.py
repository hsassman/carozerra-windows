#!/usr/bin/env python3
"""
Carozerra — a Pioneer DEH-P7600MP desktop visualizer.

A frameless, transparent, stereo-shaped window that plays the decoded `.lkd`
OEL animations on the head-unit's blue screen. The stereo's own controls work:

  presets 1-6      select a theme, then cycle its clips
  left knob        rotate / scroll to control system volume
  right nav knob   left|right change music track on Windows, up|down change speed
  AUDIO button     play/pause music on Windows
  MODE button      toggle the scrolling track title on Windows
  left EQ button   toggle the live spectrum on Windows
  FUNC button      toggle retro glow
  ESC (top-right)  quit
  body / edges     drag to move / resize the window
  Pioneer logo     toggle the control guide

...and the keyboard mirrors them:

  <- ->            prev / next clip
  up / down        animation speed
  F                toggle retro glow
  1-6              select / cycle a theme
  Ctrl+Left/Right  previous / next music track on Windows
  T / E            toggle track title / live spectrum on Windows
  Esc              quit
  Ctrl+wheel       scale the widget around the pointer
  F1               toggle the control guide
  F2 / F3 / F4      pin overlay / compact view / set global shortcut
  Ctrl+Alt+Space   show or hide the Windows overlay from anywhere

Native PyQt6 — reuses decode_lkd() from decode.py for decoding only.

Run with `--selftest <out.png>` to render a single frame and exit; CI uses it
to prove a packaged build actually draws (see packaging/smoke-windows.ps1).
"""
from functools import lru_cache
import math
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic

from PIL import Image, ImageChops, ImageFilter
from PyQt6.QtCore import Qt, QRectF, QTimer, QPointF, QAbstractNativeEventFilter, QSettings
from PyQt6.QtGui import (QImage, QPixmap, QPainter, QColor, QPainterPath,
                         QGuiApplication, QFont, QFontMetricsF, QPen, QCursor)
from PyQt6.QtWidgets import QApplication, QWidget, QInputDialog

from decode import decode_lkd

WINDOWS = sys.platform == "win32"
if WINDOWS:
    import ctypes
    from ctypes import wintypes
    from windows_media import read_media_title, read_volume, send_media_key, write_volume
    from windows_spectrum import BAND_COUNT, PlaybackSpectrum

# Running from source, assets/ sits next to this file. A PyInstaller build
# unpacks the bundled assets/ into a temp dir and points sys._MEIPASS at it,
# so the frozen exe has to look there instead (see packaging/carozerra.spec).
APP_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
# pioneer.png is 1600x893 but the visible faceplate (non-transparent bbox, via
# PIL Image.open("assets/pioneer.png").getbbox() -> (22, 204, 1581, 707) as
# (left, top, right, bottom)) is only 1559x503 -> crop to that so the floating
# window isn't padded with dead transparent space.
FACE_BBOX = (22, 204, 1559, 503)                # (left, top, w, h) for QPixmap.copy()
BASE_W, BASE_H = FACE_BBOX[2], FACE_BBOX[3]      # cropped faceplate size (was 1600, 893)

THEMES = ("Movies", "Backgrounds", "Stills", "Level Meters", "Color Movies", "Color Scenes")
CLIP_DIR = Path(APP_DIR) / "assets" / "clips"


def clip_theme(name):
    if name.startswith(("color_still_", "color_bgv")):
        return 5
    if name.startswith("color_"):
        return 4
    if name.startswith(("meter_", "alt_meter_")):
        return 3
    if name.startswith(("still_", "alt_still_")):
        return 2
    if name.startswith("alt_bgv"):
        return 1
    return 0


def clip_library(directory):
    def order(path):
        parts = tuple(int(part) if part.isdigit() else part for part in re.split(r"(\d+)", path.stem))
        return path.name.startswith("alt_"), parts

    themes = [[] for _ in THEMES]
    for path in sorted(directory.glob("*.lkd"), key=order):
        themes[clip_theme(path.name)].append(path)
    return themes


def parse_global_hotkey(sequence):
    """Convert a portable Ctrl+Alt+Key description to the Win32 hotkey pair."""
    parts = [part.strip() for part in sequence.split("+") if part.strip()]
    if len(parts) < 2:
        raise ValueError("Include at least one modifier, for example Ctrl+Alt+Space")
    modifiers = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL,
                 "alt": MOD_ALT, "shift": MOD_SHIFT, "win": MOD_WIN}
    flags = 0
    key = None
    labels = []
    for part in parts:
        lower = part.casefold()
        if lower in modifiers:
            flag = modifiers[lower]
            if flags & flag:
                raise ValueError("A modifier can only appear once")
            flags |= flag
            labels.append({"ctrl": "Ctrl", "control": "Ctrl", "alt": "Alt",
                           "shift": "Shift", "win": "Win"}[lower])
        elif key is None:
            if len(part) == 1 and part.isascii() and part.isalnum():
                key = ord(part.upper())
                labels.append(part.upper())
            elif lower == "space":
                key = 0x20; labels.append("Space")
            elif lower.startswith("f") and lower[1:].isdigit() and 1 <= int(lower[1:]) <= 24:
                key = 0x6F + int(lower[1:]); labels.append(f"F{int(lower[1:])}")
            else:
                named = {"insert": (0x2D, "Insert"), "delete": (0x2E, "Delete"),
                         "home": (0x24, "Home"), "end": (0x23, "End"),
                         "pageup": (0x21, "PageUp"), "pagedown": (0x22, "PageDown"),
                         "up": (0x26, "Up"), "down": (0x28, "Down"),
                         "left": (0x25, "Left"), "right": (0x27, "Right")}
                if lower not in named:
                    raise ValueError("Use a letter, number, Space, F1–F24, or navigation key")
                key, label = named[lower]
                labels.append(label)
        else:
            raise ValueError("Enter one key with one or more modifiers")
    if key is None or flags == 0:
        raise ValueError("Include a key and at least one modifier")
    canonical = "+".join(labels)
    if canonical in ("Alt+F4", "Win+L", "Ctrl+Alt+Delete", "Ctrl+Shift+Escape"):
        raise ValueError("That shortcut is reserved by Windows")
    return flags | MOD_NOREPEAT, key, canonical

# geometry as fractions of the faceplate (so it scales with the window) —
# recomputed for the cropped FACE_BBOX (was fractions of the full 1600x893 image)
G = {
    "screen": (0.2250, 0.3117, 0.4608, 0.3213),  # left, top, w, h
    "lknob":  (0.1430, 0.4990),                   # center x,y
    "lknob_disc_x": 0.0475, "lknob_disc_y": 0.0822,  # knob art crop radii (x/y independent — see _build_knob)
    "lknob_hit": 0.0629,                          # hit-test radius (of width)
    "rknob":  (0.8743, 0.5089), "rknob_hit": 0.0657,
    "presets_y": 0.8070,
    "presets_x": [0.3194, 0.3903, 0.4606, 0.5309, 0.6017, 0.6735],
    "preset_hw": 0.0339, "preset_hh": 0.0533,     # half-width/height of hitbox
    "func": (0.7525, 0.6082), "func_hw": 0.0308, "func_hh": 0.0497,
    "audio": (0.7525, 0.4230),
    "mode": (0.938, 0.755, 0.041, 0.056),
    "eq": (0.184, 0.810, 0.046, 0.048),
    "logo": (0.493, 0.235, 0.063, 0.048),
    "lock": (0.894, 0.210),
    "esc":  (0.9480, 0.2797), "esc_hw": 0.0390, "esc_hh": 0.0675,
}

FPS_MIN, FPS_MAX = 4, 30
EDGE = 8  # px border for resize grab
ZOOM_STEP = 1.10
OEL_WIDTH, OEL_HEIGHT = 512, 128
DOT_PITCH = 4
TITLE_SPEED = 112  # OEL pixels per second

# ---- control-map overlay ----------------------------------------------------
# The faceplate controls and keyboard shortcuts share a scrollable guide.
DEFAULT_HOTKEY = "Ctrl+Alt+Space"
HELP_GROUPS = (
    ("FACEPLATE", (("PIONEER", "toggle this guide"),
                   ("PRESETS 1–6", "choose a theme; press again to cycle its animations"),
                   ("LEFT KNOB", "drag to set system volume; scroll for fine changes"),
                   ("NAV ← →", "previous / next music track" if WINDOWS else "previous / next animation"),
                   ("NAV ↑ ↓", "increase / decrease animation speed"),
                   *(((("AUDIO", "play or pause the current music player"),
                       ("MODE", "show or hide the scrolling track title"),
                       ("LEFT EQ", "show or hide the live audio spectrum")) if WINDOWS else ())),
                   ("FUNC", "toggle the phosphor glow effect"),
                   ("OPEN (beside ESC)", "lock / unlock faceplate position"),
                   ("ESC BUTTON", "close the app (Esc closes the guide first)"),
                   ("BODY / EDGE", "drag the body to move; drag an edge to resize"))),
    ("SHORTCUTS", (("Ctrl + wheel", "scale around the pointer"),
                   ("← / →", "previous / next animation"),
                   ("↑ / ↓", "animation speed"),
                   ("F", "toggle retro glow"),
                   ("1–6", "select / cycle theme"),
                   ("F3", "toggle compact display"),
                   *(((("Ctrl + ← / →", "previous / next track"),
                       ("T / E", "track title / spectrum"),
                       ("F2", "toggle always-on-top overlay"),
                       ("F4", "change global shortcut"),
                       ("F5", "enable phone remote / show pairing key"),
                       ("GLOBAL", "show / hide: " + DEFAULT_HOTKEY)) if WINDOWS else ())),
                   ("F1", "toggle this guide"),
                   ("Esc", "close guide / quit"))),
)
HELP_FS = 20.0
HELP_OEL = QColor(18, 224, 255)   # the OEL cyan the web player uses (#12e0ff)
HELP_EDGE = QColor(18, 224, 255, 150)     # panel border
HELP_HDR = QColor(18, 224, 255, 165)      # group headers, dimmed
HELP_BG = QColor(8, 12, 16, 234)          # backdrop, opaque enough to read over
HELP_TXT = QColor(214, 226, 234)          # action descriptions
HELP_DIM = QColor(140, 162, 176)          # footer hint
OEL_BLACK = QColor(2, 2, 3)
OEL_TITLE_CELLS = tuple(
    (QColor(30 + grain * 8, 158 + grain * 13, 178 + grain * 13),
     QColor(98 + grain * 16, 224 + grain * 8, 230 + grain * 8))
    for grain in range(4)
)
OEL_BAR_CELL = (QColor(19, 134, 148), QColor(71, 190, 198))
OEL_BAR_BRIGHT = (QColor(24, 171, 183), QColor(104, 220, 222))
OEL_PEAK_CELL = (QColor(100, 203, 204), QColor(157, 244, 241))
OEL_PEAK_BRIGHT = (QColor(130, 228, 222), QColor(196, 255, 248))
WM_HOTKEY = 0x0312
MOD_CONTROL, MOD_ALT, MOD_NOREPEAT = 0x0002, 0x0001, 0x4000
MOD_SHIFT, MOD_WIN = 0x0004, 0x0008
HOTKEY_ID = 0xCA20
VK_SPACE = 0x20
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x0001, 0x0002, 0x0010, 0x0040
HWND_TOPMOST = wintypes.HWND(-1) if WINDOWS else None
HWND_NOTOPMOST = wintypes.HWND(-2) if WINDOWS else None


if WINDOWS:
    class GlobalOverlayHotkey(QAbstractNativeEventFilter):
        """Deliver Ctrl+Alt+Space even while another application has focus."""
        def __init__(self, callback, sequence=DEFAULT_HOTKEY):
            super().__init__()
            self.callback = callback
            self.sequence = DEFAULT_HOTKEY
            self.registered = False
            self.set_sequence(sequence)

        def nativeEventFilter(self, event_type, message):
            if not self.registered or bytes(event_type) != b"windows_generic_MSG":
                return False, 0
            msg = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                QTimer.singleShot(0, self.callback)
                return True, 0
            return False, 0

        def set_sequence(self, sequence):
            try:
                modifiers, key, canonical = parse_global_hotkey(sequence)
            except ValueError:
                return False
            user32 = ctypes.windll.user32
            was_registered = self.registered
            if was_registered:
                user32.UnregisterHotKey(None, HOTKEY_ID)
                self.registered = False
            registered = bool(user32.RegisterHotKey(None, HOTKEY_ID, modifiers, key))
            if not registered and was_registered:
                old_modifiers, old_key, _ = parse_global_hotkey(self.sequence)
                self.registered = bool(user32.RegisterHotKey(
                    None, HOTKEY_ID, old_modifiers, old_key
                ))
            elif registered:
                self.sequence = canonical
                self.registered = True
            return registered

        def close(self):
            if self.registered:
                ctypes.windll.user32.UnregisterHotKey(None, HOTKEY_ID)
                self.registered = False

# ---- system volume (PipeWire wpctl, fallback PulseAudio pactl) --------------
_WPCTL = shutil.which("wpctl")
_PACTL = shutil.which("pactl")

def get_volume():
    try:
        if WINDOWS:
            return read_volume()
        if _WPCTL:
            out = subprocess.check_output([_WPCTL, "get-volume",
                                           "@DEFAULT_AUDIO_SINK@"], text=True)
            return int(round(float(re.search(r"([0-9.]+)", out).group(1)) * 100))
        if _PACTL:
            out = subprocess.check_output([_PACTL, "get-sink-volume",
                                           "@DEFAULT_SINK@"], text=True)
            return int(re.search(r"(\d+)%", out).group(1))
    except Exception:
        pass
    return None

def set_volume(pct):
    pct = max(0, min(100, int(pct)))
    try:
        if WINDOWS:
            return write_volume(pct)
        if _WPCTL:
            return subprocess.run(
                [_WPCTL, "set-volume", "@DEFAULT_AUDIO_SINK@", f"{pct/100:.2f}"], check=False
            ).returncode == 0
        elif _PACTL:
            return subprocess.run(
                [_PACTL, "set-sink-volume", "@DEFAULT_SINK@", f"{pct}%"], check=False
            ).returncode == 0
    except Exception:
        pass
    return False


def pil_to_qimage(pil):
    pil = pil.convert("RGB")
    data = pil.tobytes("raw", "RGB")
    return QImage(data, pil.width, pil.height, pil.width * 3,
                  QImage.Format.Format_RGB888).copy()


def phosphor_glow(lit):
    core = lit.filter(ImageFilter.GaussianBlur(2.5)).point(lambda c: round(c * .85))
    spill = lit.filter(ImageFilter.GaussianBlur(8)).point(lambda c: round(c * .50))
    return ImageChops.screen(ImageChops.screen(lit, core), spill)


@lru_cache(maxsize=4)
def matrix_mask(width, height):
    rows = [bytes(255 if y % DOT_PITCH == 2 and x % DOT_PITCH == 1 + 2 * (y // DOT_PITCH % 2)
                  else 0 for x in range(width)) for y in range(2 * DOT_PITCH)]
    return Image.frombytes("L", (width, height), b"".join(rows[y % len(rows)] for y in range(height)))


def dot_matrix_image(image):
    # Isolated single-pixel sockets leave the surrounding strokes connected.
    # Offset alternate rows to avoid a checkerboard of equally sized squares.
    mask = matrix_mask(image.width, image.height)
    image.paste((0, 0, 0), mask=mask)
    return QImage(image.tobytes(), image.width, image.height, image.width * 3,
                  QImage.Format.Format_RGB888).copy()


def make_oel_text(text):
    font = QFont("Consolas")
    font.setBold(True)
    font.setPixelSize(22)
    font.setStyleStrategy(QFont.StyleStrategy.NoAntialias)
    metrics = QFontMetricsF(font)
    label = text.upper()
    mask = QImage(math.ceil(metrics.horizontalAdvance(label)) + 2,
                  math.ceil(metrics.height()), QImage.Format.Format_Grayscale8)
    mask.fill(0)
    painter = QPainter(mask)
    painter.setFont(font)
    painter.setPen(Qt.GlobalColor.white)
    painter.drawText(1, math.ceil(metrics.ascent()), label)
    painter.end()

    glyphs = Image.frombytes("L", (mask.width(), mask.height()),
                             mask.constBits().asstring(mask.sizeInBytes()),
                             "raw", "L", mask.bytesPerLine(), 1)
    bounds = glyphs.getbbox()
    if bounds:
        glyphs = glyphs.crop(bounds)
    width, height = glyphs.width * DOT_PITCH, glyphs.height * DOT_PITCH
    dots = glyphs.resize((width, height), Image.Resampling.NEAREST)
    # Leave space for the wide halo beyond the first and last lit cells.
    pad = 24
    lit = Image.new("RGB", (width + 2 * pad, height + 2 * pad))
    tile = Image.new("RGB", (DOT_PITCH, height))
    top, bottom = (98, 224, 229), (35, 148, 161)
    for y in range(height):
        t = y / max(1, height - 1)
        tint = tuple(round(a + (b - a) * t) for a, b in zip(top, bottom))
        for x in range(DOT_PITCH):
            # The one-pixel gutters deepen gradually toward the baseline.
            lower = max(0.0, (t - .48) / .52)
            seam = .06 if x == DOT_PITCH - 1 else 0.0
            if x == DOT_PITCH - 1 or y % DOT_PITCH == DOT_PITCH - 1:
                seam += .22 * lower
            tile.putpixel((x, y), tuple(round(c * (1 - seam)) for c in tint))
    color = Image.new("RGB", (width, height))
    for x in range(0, width, DOT_PITCH):
        color.paste(tile, (x, 0))
    lit.paste(color, (pad, pad), dots)
    # Screen blend, as on the preset faces: a tight phosphor core and a
    # wider diffuse spill, both driven by the actual brightness of the cells.
    bloom = phosphor_glow(lit)
    return dot_matrix_image(lit), dot_matrix_image(bloom)


class Stereo(QWidget):
    from PyQt6.QtCore import pyqtSignal
    remote_command = pyqtSignal(str)

    def enable_remote(self):
        import secrets
        from phone_remote import start
        from PyQt6.QtWidgets import QMessageBox
        key = self.settings.value("phoneKey") or secrets.token_urlsafe(15)
        if not hasattr(self, "_remote"):
            try:
                self._remote = start(key, self.remote_command.emit)
            except OSError as exc:
                QMessageBox.warning(self, "Phone remote", str(exc))
                return
            self.settings.setValue("phoneKey", key)
            self.remote_command.connect(self._remote_action)
            self._next_title_query = 0
            self._remote_timer = QTimer(self)
            self._remote_timer.timeout.connect(self._publish_remote)
            self._remote_timer.start(30)
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Phone remote")
        dialog.setText("Pairing key: " + key)
        dialog.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dialog.setInformativeText("Open your Tailscale Serve address on your phone. "
                                  "For first-time setup, run tailscale serve --bg 8765.")
        copy = dialog.addButton("Copy pairing key", QMessageBox.ButtonRole.ActionRole)
        dialog.addButton(QMessageBox.StandardButton.Close)
        dialog.exec()
        if dialog.clickedButton() is copy:
            QApplication.clipboard().setText(key)


    def _publish_remote(self):
        if self._display_mode != "title":
            self._refresh_title()
        if self._remote.frame_requested.is_set():
            self._remote.frame_requested.clear()
            server = self._remote
            with server.ready:
                legacy = server.full_requested.is_set()
                server.full_requested.clear()
            version, full, _, _ = server.packet
            chrome = (self.vol, self.help_on, self.position_locked)
            width, height = 960, 310
            x, y, w, h = G["screen"]
            screen = QRectF(x * width, y * height, w * width, h * height)
            if legacy or self.help_on or chrome != getattr(self, "_remote_chrome", None):
                image = QImage(width, height, QImage.Format.Format_RGB32)
                image.fill(QColor("#000000"))
                painter = QPainter(image)
                self._paint_faceplate(painter, QRectF(image.rect()), width / BASE_W)
                painter.end()
                full = self._remote_jpeg(image)
                version = str(server.sequence + 1)
                self._remote_chrome = chrome
            # Paint only pixels fully inside the display. Its surrounding bezel stays cached.
            rect = screen.toAlignedRect()
            patch = QImage(rect.size(), QImage.Format.Format_RGB32)
            patch.fill(QColor("#000000"))
            painter = QPainter(patch)
            painter.translate(-rect.x(), -rect.y())
            self._draw_screen(painter, screen)
            painter.end()
            data = b"" if self.help_on else self._remote_jpeg(patch)
            with server.ready:
                server.packet = version, full, data, f"{rect.x()},{rect.y()}"
                server.sequence += 1
                server.ready.notify_all()
        self._remote.state = {"title": self._track_title, "volume": self.vol}

    @staticmethod
    def _remote_jpeg(image):
        from PyQt6.QtCore import QBuffer, QIODevice
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        image.save(buffer, "JPEG", 77)
        return bytes(buffer.data())

    def _remote_action(self, action):
        if action.startswith("touch/"):
            _, x, y, delta = action.split("/")
            kind, value = self._hit(int(x) * BASE_W / 1000, int(y) * BASE_H / 1000)
            if kind == "lock":
                self._toggle_position_lock()
            elif kind == "knob" and self.vol is not None:
                self._set_vol(self.vol + int(delta))
            elif kind == "media":
                self._media(value)
            elif kind == "preset":
                self._select_theme(value)
            elif kind == "fps":
                self._set_fps(self.fps + value)
            elif kind == "display":
                self._toggle_display(value)
            elif kind == "help":
                self._toggle_help()
            elif kind == "glow":
                self.glow = not self.glow
            self.update()
        elif action.startswith("volume/"):
            self._set_vol(int(action.split("/")[1]))
        else:
            self._media(action)

    def __init__(self):
        super().__init__()
        self.setWindowTitle("Carozerra")
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.settings = QSettings("Carozerra", "Carozerra")
        self.position_locked = self.settings.value("positionLocked", False, type=bool)
        self._compact_mode = False
        self._restoring_geometry = False
        self._geometry_save_timer = QTimer(self)
        self._geometry_save_timer.setSingleShot(True)
        self._geometry_save_timer.setInterval(400)
        self._geometry_save_timer.timeout.connect(self._save_window_geometry)
        self.setMinimumSize(BASE_W // 3, BASE_H // 3)
        self.resize(BASE_W * 3 // 5, BASE_H * 3 // 5)
        self.setMouseTracking(True)

        self.face = QPixmap(os.path.join(APP_DIR, "assets", "pioneer.png"))
        self.face = self.face.copy(*FACE_BBOX)   # crop dead transparent margin; source file untouched
        self.themes = clip_library(CLIP_DIR)
        self.clips = [path for theme in self.themes for path in theme]
        if not self.clips:
            raise RuntimeError(f"No animations found in {CLIP_DIR}")
        self.frames = self._decode_clip(self.clips[0])
        self._build_knob()

        self.clip = 0
        self.frame = 0
        self.fps = 16
        self.glow = True
        self.vol = get_volume()
        self._drag_knob = False
        self.status_message = ""
        self._display_mode = "visuals"
        self._oel_panel = QImage(OEL_WIDTH, OEL_HEIGHT, QImage.Format.Format_RGB888)
        self._oel_panel.fill(Qt.GlobalColor.black)
        self._track_title = ""
        self._title_strip = None
        self._title_query = None
        self._spectrum = None
        self._overlay_enabled = False
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(self._clear_status)
        if WINDOWS:
            self._title_worker = ThreadPoolExecutor(max_workers=1)
            self._display_timer = QTimer(self)
            self._display_timer.setInterval(30)
            self._display_timer.timeout.connect(self._tick_display)
            self._spectrum_last_tick = monotonic()
            self._volume_timer = QTimer(self)
            self._volume_timer.timeout.connect(self._sync_volume)
            self._volume_timer.start(750)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._advance)
        self.timer.start(1000 // self.fps)

        self.help_on = False
        self._help_scroll = 0.0
        self._restore_window_geometry()

    @staticmethod
    def _screen_key(screen):
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", screen.name() or "display")

    def _screen_for_geometry(self):
        return (QGuiApplication.screenAt(self.frameGeometry().center()) or
                self.screen() or QGuiApplication.primaryScreen())

    def _geometry_key(self, screen, mode):
        return f"window/{self._screen_key(screen)}/{mode}"

    def _clamped_geometry(self, values, screen, minimum):
        bounds = screen.availableGeometry()
        x, y, width, height = map(int, values)
        width = max(minimum[0], min(width, bounds.width()))
        height = max(minimum[1], min(height, bounds.height()))
        x = max(bounds.left(), min(x, bounds.right() - width + 1))
        y = max(bounds.top(), min(y, bounds.bottom() - height + 1))
        return x, y, width, height

    def _restore_window_geometry(self):
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        values = self.settings.value(self._geometry_key(screen, "expanded"))
        if isinstance(values, (list, tuple)) and len(values) == 4:
            rect = self._clamped_geometry(
                values, screen, (self.minimumWidth(), self.minimumHeight())
            )
        else:
            bounds = screen.availableGeometry()
            width, height = self.size().width(), self.size().height()
            rect = (bounds.center().x() - width // 2,
                    bounds.center().y() - height // 2, width, height)
        self.setGeometry(*rect)

    def _save_window_geometry(self):
        if self._restoring_geometry or not self.isVisible():
            return
        screen = self._screen_for_geometry()
        if screen is None:
            return
        key = self._geometry_key(screen, "compact" if self._compact_mode else "expanded")
        rect = self.geometry()
        self.settings.setValue(key, [rect.x(), rect.y(), rect.width(), rect.height()])
        self.settings.sync()

    def _queue_geometry_save(self):
        if self.isVisible() and not self._restoring_geometry:
            self._geometry_save_timer.start()

    def moveEvent(self, event):
        super().moveEvent(event)
        self._queue_geometry_save()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._queue_geometry_save()

    def _toggle_compact(self):
        screen = self._screen_for_geometry()
        if screen is None:
            return
        self._geometry_save_timer.stop()
        self._save_window_geometry()
        self._restoring_geometry = True
        bounds = screen.availableGeometry()
        if not self._compact_mode:
            self._compact_mode = True
            self.setMinimumSize(192, 48)
            saved = self.settings.value(self._geometry_key(screen, "compact"))
            if isinstance(saved, (list, tuple)) and len(saved) == 4:
                rect = self._clamped_geometry(saved, screen, (192, 48))
            else:
                width, height = min(640, bounds.width()), min(160, bounds.height())
                rect = (self.x() + (self.width() - width) // 2,
                        self.y() + (self.height() - height) // 2, width, height)
        else:
            self._compact_mode = False
            self.setMinimumSize(BASE_W // 3, BASE_H // 3)
            saved = self.settings.value(self._geometry_key(screen, "expanded"))
            if isinstance(saved, (list, tuple)) and len(saved) == 4:
                rect = self._clamped_geometry(
                    saved, screen, (self.minimumWidth(), self.minimumHeight())
                )
            else:
                width, height = BASE_W * 3 // 5, BASE_H * 3 // 5
                rect = (self.x() + (self.width() - width) // 2,
                        self.y() + (self.height() - height) // 2, width, height)
        self.setGeometry(*rect)
        self._restoring_geometry = False
        self._queue_geometry_save()
        self.update()

    def _set_overlay(self, enabled):
        if not WINDOWS:
            return
        self._overlay_enabled = bool(enabled)
        hwnd = wintypes.HWND(int(self.winId()))
        ctypes.windll.user32.SetWindowPos(
            hwnd, HWND_TOPMOST if self._overlay_enabled else HWND_NOTOPMOST,
            0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        self._show_status("Game overlay on top" if enabled else "Game overlay off")

    def _toggle_visibility_global(self):
        if self.isVisible():
            self.hide()
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            self.show()
            self._set_overlay(True)

    def _edit_global_hotkey(self):
        if not WINDOWS or not hasattr(self, "_global_hotkey"):
            return
        sequence, accepted = QInputDialog.getText(
            self, "Global shortcut", "Enter a shortcut such as Ctrl+Alt+Space or Alt+F10:",
            text=self._global_hotkey.sequence,
        )
        if not accepted:
            return
        if not self._global_hotkey.set_sequence(sequence):
            self._show_status("Shortcut is invalid or already in use")
            return
        self.settings.setValue("globalHotkey", self._global_hotkey.sequence)
        self.settings.sync()
        self.update()
        self._show_status(f"Global shortcut: {self._global_hotkey.sequence}")

    # --- assets -------------------------------------------------------------
    @staticmethod
    def _decode_clip(path):
        return [pil_to_qimage(frame) for frame in decode_lkd(path)[0]]

    def _build_knob(self):
        cx, cy = G["lknob"]
        rx, ry = G["lknob_disc_x"], G["lknob_disc_y"]
        px = self.face.copy(int((cx - rx) * BASE_W), int((cy - ry) * BASE_H),
                            int(2 * rx * BASE_W), int(2 * ry * BASE_H))
        masked = QPixmap(px.size()); masked.fill(Qt.GlobalColor.transparent)
        p = QPainter(masked)
        path = QPainterPath(); path.addEllipse(0, 0, px.width(), px.height())
        p.setClipPath(path); p.drawPixmap(0, 0, px); p.end()
        self.knob = masked

    # --- coordinate mapping (contain-fit, keeps aspect, centered) -----------
    def fit(self):
        w, h = self.width(), self.height()
        s = min(w / BASE_W, h / BASE_H)
        fw, fh = BASE_W * s, BASE_H * s
        return QRectF((w - fw) / 2, (h - fh) / 2, fw, fh), s

    def to_base(self, pos):
        fr, s = self.fit()
        return (pos.x() - fr.x()) / s, (pos.y() - fr.y()) / s

    def _zoom_at(self, position, pointer, steps):
        if self.position_locked:
            return
        screen = QGuiApplication.screenAt(pointer.toPoint()) or self.screen()
        bounds = screen.availableGeometry()
        if self._compact_mode:
            scale = self.width() / OEL_WIDTH
            minimum = 192 / OEL_WIDTH
            maximum = max(minimum, min(bounds.width() / OEL_WIDTH,
                                       bounds.height() / OEL_HEIGHT))
            target = min(max(scale * ZOOM_STEP ** max(-32, min(32, steps)), minimum), maximum)
            width, height = round(OEL_WIDTH * target), round(OEL_HEIGHT * target)
            u = min(1, max(0, position.x() / max(1, self.width())))
            v = min(1, max(0, position.y() / max(1, self.height())))
            x = max(bounds.left(), min(round(pointer.x() - u * width), bounds.right() + 1 - width))
            y = max(bounds.top(), min(round(pointer.y() - v * height), bounds.bottom() + 1 - height))
            self.setGeometry(x, y, width, height)
            return
        face, scale = self.fit()
        minimum = max(self.minimumWidth() / BASE_W, self.minimumHeight() / BASE_H)
        maximum = max(minimum, min(bounds.width() / BASE_W, bounds.height() / BASE_H))
        target = min(max(scale * ZOOM_STEP ** max(-32, min(32, steps)), minimum), maximum)
        width, height = round(BASE_W * target), round(BASE_H * target)
        if width == self.width() and height == self.height():
            return

        u = min(1, max(0, (position.x() - face.x()) / face.width()))
        v = min(1, max(0, (position.y() - face.y()) / face.height()))
        x = max(bounds.left(), min(round(pointer.x() - u * width), bounds.right() + 1 - width))
        y = max(bounds.top(), min(round(pointer.y() - v * height), bounds.bottom() + 1 - height))
        self.setGeometry(x, y, width, height)

    # --- painting -----------------------------------------------------------
    def paintEvent(self, _):
        if self._compact_mode:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self._display_mode == "title")
            if self._display_mode == "title":
                img = self._title_frame()
            elif self._display_mode == "spectrum":
                img = self._spectrum_frame()
            else:
                img = self.frames[self.frame]
            p.drawImage(self.rect(), img)
            p.setPen(QPen(HELP_EDGE, 1))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(self.rect().adjusted(0, 0, -1, -1))
            p.end()
            return
        fr, s = self.fit()
        p = QPainter(self)
        self._paint_faceplate(p, fr, s)

    def _paint_faceplate(self, p, fr, s):
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawPixmap(fr, self.face, QRectF(self.face.rect()))

        sx, sy, sw, sh = G["screen"]
        scr = QRectF(fr.x() + sx * fr.width(), fr.y() + sy * fr.height(),
                     sw * fr.width(), sh * fr.height())
        self._draw_screen(p, scr)
        self._draw_knob(p, fr)
        if self.position_locked:
            x, y = G["lock"]
            center = QPointF(fr.left() + x * fr.width(), fr.top() + y * fr.height())
            p.save()
            p.setPen(QPen(HELP_OEL, max(1, fr.width() / 650)))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(center, fr.width() * .013, fr.width() * .013)
            p.restore()
        if self.help_on:
            self._draw_help(p, fr, s)

    def _draw_screen(self, p, rect):
        if self._display_mode == "title":
            img = self._title_frame()
        elif self._display_mode == "spectrum":
            img = self._spectrum_frame()
        else:
            img = self.frames[self.frame]
        p.save(); p.setClipRect(rect)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self._display_mode == "title")
        p.drawImage(rect, img)                       # crisp OEL pixels
        if self.glow and self._display_mode == "visuals":
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            blur = img.scaled(img.width() // 3, img.height() // 3,
                              Qt.AspectRatioMode.IgnoreAspectRatio,
                              Qt.TransformationMode.SmoothTransformation)
            blur = blur.scaled(int(rect.width()), int(rect.height()),
                               Qt.AspectRatioMode.IgnoreAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Screen)
            for op in (0.85, 0.5):
                p.setOpacity(op); p.drawImage(rect, blur)
            p.setOpacity(1.0)
            p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            step = max(2.0, rect.height() / 64.0)     # ~1 line per source row
            y = rect.top()
            while y < rect.bottom():
                p.fillRect(QRectF(rect.left(), y, rect.width(), 1),
                           QColor(0, 0, 0, 70))
                y += step
        if self.status_message and self._display_mode == "visuals":
            font = QFont(self.font())
            font.setPixelSize(max(9, round(rect.height() * 0.15)))
            p.setFont(font)
            margin = max(3.0, rect.height() * 0.07)
            band = QRectF(rect.left(), rect.bottom() - QFontMetricsF(font).height() - margin,
                          rect.width(), QFontMetricsF(font).height() + margin)
            p.fillRect(band, HELP_BG)
            p.setPen(HELP_OEL)
            label = QFontMetricsF(font).elidedText(
                self.status_message, Qt.TextElideMode.ElideRight, round(band.width() - 2 * margin)
            )
            p.drawText(band.adjusted(margin, 0, -margin, 0),
                       Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, label)
        p.restore()

    def _title_frame(self):
        frame = QImage(OEL_WIDTH, OEL_HEIGHT, QImage.Format.Format_RGB32)
        frame.fill(Qt.GlobalColor.black)
        if self._title_strip is None:
            return frame
        strip = self._title_strip[int(self.glow)]
        gap = 32
        moving = strip.width() > OEL_WIDTH - gap
        if moving:
            elapsed = max(0, monotonic() - self._title_started - 1.0)
            offset = elapsed * TITLE_SPEED
            x = gap // 2 - offset % (strip.width() + gap)
        else:
            x = (OEL_WIDTH - strip.width()) // 2
        y = ((OEL_HEIGHT - strip.height()) // (2 * DOT_PITCH)) * DOT_PITCH
        painter = QPainter(frame)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.drawImage(QPointF(x, y), strip)
        if moving:
            painter.drawImage(QPointF(x + strip.width() + gap, y), strip)
        painter.end()
        return frame

    def _spectrum_frame(self):
        frame = self._oel_panel.copy()
        painter = QPainter(frame)
        segments = 26
        bar_colors = OEL_BAR_BRIGHT if self.glow else OEL_BAR_CELL
        peak_colors = OEL_PEAK_BRIGHT if self.glow else OEL_PEAK_CELL
        # A single strip supplies all twenty columns. Drawing a cropped strip
        # per band preserves the segmented artwork at every signal level.
        if getattr(self, "_meter_style", None) != self.glow:
            self._meter_style = self.glow
            self._meter_strip = QImage(20, segments * DOT_PITCH, QImage.Format.Format_ARGB32)
            self._meter_strip.fill(Qt.GlobalColor.transparent)
            cells = QPainter(self._meter_strip)
            for segment in range(segments):
                y = (segments - 1 - segment) * DOT_PITCH
                intensity = 76 + segment * 2
                color = bar_colors[0].lighter(intensity)
                cells.fillRect(0, y, 20, DOT_PITCH, color)
                # Concentrate the dark sockets in the bottom third. The
                # cropped strip anchors them to the baseline as levels change.
                depth = max(0.0, 1 - segment / (segments / 3))
                if depth:
                    opacity = round(255 * depth * depth * (3 - 2 * depth))
                    for dot_x in range(1 + 2 * (segment % 2), 20, DOT_PITCH):
                        cells.fillRect(dot_x, y + 2, 1, 1, QColor(0, 0, 0, opacity))
            cells.end()
        for band, (level, peak) in enumerate(zip(self._bars, self._bar_peaks)):
            lit = min(segments, max(0, round(level * segments)))
            height = lit * DOT_PITCH
            x = 18 + band * 24
            if height:
                painter.drawImage(x, 116 - height, self._meter_strip,
                                  0, segments * DOT_PITCH - height, 20, height)
            cap = min(segments, max(0, round(peak * segments)))
            if cap:
                painter.fillRect(x, 116 - cap * DOT_PITCH, 20, DOT_PITCH, peak_colors[1])
            painter.fillRect(x, 120, 19, 2, QColor(32, 85, 91))
        painter.end()
        lit = Image.frombytes("RGB", (frame.width(), frame.height()),
                              frame.constBits().asstring(frame.sizeInBytes()))
        return pil_to_qimage(phosphor_glow(lit)) if self.glow else frame

    def _draw_knob(self, p, fr):
        cx = fr.x() + G["lknob"][0] * fr.width()
        cy = fr.y() + G["lknob"][1] * fr.height()
        R = G["lknob_disc_x"] * fr.width()
        ang = -140 + ((self.vol if self.vol is not None else 50) / 100.0) * 280
        p.save(); p.translate(cx, cy); p.rotate(ang)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawPixmap(QRectF(-R, -R, 2 * R, 2 * R), self.knob,
                     QRectF(self.knob.rect()))
        p.restore()

    # --- help overlay -------------------------------------------------------
    def _help_layout(self, fr, s):
        """Fit below the logo and reserve space to scroll the complete guide."""
        fs = max(10.0, HELP_FS * s)
        f_row = QFont(self.font()); f_row.setPixelSize(int(round(fs)))
        f_key = QFont(f_row); f_key.setBold(True)
        f_ttl = QFont(f_key); f_ttl.setPixelSize(int(round(fs * 1.15)))
        f_ft = QFont(f_row); f_ft.setPixelSize(max(8, int(round(fs * 0.85))))
        mk, md = QFontMetricsF(f_key), QFontMetricsF(f_row)
        mt, mf = QFontMetricsF(f_ttl), QFontMetricsF(f_ft)

        pad, gkd, gcol, rowh = fs * 1.1, fs * 0.9, fs * 2.0, fs * 1.45
        cols, rows = [], 0
        groups = HELP_GROUPS
        if WINDOWS and hasattr(self, "_global_hotkey"):
            groups = tuple(
                (name, tuple((key, "show / hide: " + self._global_hotkey.sequence)
                             if key == "GLOBAL" else (key, desc)
                             for key, desc in items))
                for name, items in HELP_GROUPS
            )
        for name, items in groups:
            kw = max(mk.horizontalAdvance(k) for k, _ in items)
            dw = max(md.horizontalAdvance(d) for _, d in items)
            cols.append((name, items, kw,
                         max(kw + gkd + dw, mk.horizontalAdvance(name))))
            rows = max(rows, len(items))
        if sum(col[3] for col in cols) + gcol + 2 * pad > fr.width():
            items = tuple(item for _, group in groups for item in group)
            kw = max(mk.horizontalAdvance(key) for key, _ in items)
            dw = max(md.horizontalAdvance(desc) for _, desc in items)
            cols = [("CONTROLS", items, kw, kw + gkd + dw)]
            rows = len(items)
        title = "CAROZERRA — CONTROLS"
        foot = "Pioneer logo or F1 to close · Scroll or PgUp/PgDn for more"
        inner_w = max(sum(c[3] for c in cols) + gcol * (len(cols) - 1),
                      mt.horizontalAdvance(title), mf.horizontalAdvance(foot))
        content_height = (rows + 1) * rowh
        heading = pad + mt.height() + fs * .6
        footer = pad + mf.height() + fs * .6
        width = inner_w + 2 * pad
        height = min(heading + content_height + footer, fr.height() * .65)
        left = fr.center().x() - width / 2
        top = fr.top() + fr.height() * .30
        box = QRectF(left, top, width, height)
        viewport = QRectF(left + pad, top + heading, inner_w, height - heading - footer)
        max_scroll = max(0, content_height - viewport.height())
        if not max_scroll:
            foot = "Pioneer logo or F1 to close"
        return dict(fs=fs, row=f_row, key=f_key, ttl=f_ttl, ft=f_ft, md=md,
                    mt=mt, mf=mf, pad=pad, gkd=gkd, gcol=gcol, rowh=rowh,
                    cols=cols, title=title, foot=foot, box=box,
                    viewport=viewport, max_scroll=max_scroll)

    def _draw_help(self, p, fr, s):
        """Dark rounded panel over the faceplate listing every control."""
        L = self._help_layout(fr, s)

        p.save()
        p.setOpacity(1.0)
        p.setBrush(Qt.BrushStyle.NoBrush)
        box = L["box"]
        viewport = L["viewport"]
        path = QPainterPath(); path.addRoundedRect(box, L["fs"], L["fs"])
        p.fillPath(path, HELP_BG)
        pen = QPen(HELP_EDGE); pen.setWidthF(max(1.0, s * 1.6))
        p.setPen(pen); p.drawPath(path)

        asc, x = L["md"].ascent(), box.x() + L["pad"]
        y = box.y() + L["pad"]
        p.setFont(L["ttl"]); p.setPen(HELP_OEL)
        p.drawText(QPointF(x, y + L["mt"].ascent()), L["title"])
        p.save()
        p.setClipRect(viewport)
        scroll = min(self._help_scroll, L["max_scroll"])
        y = viewport.top() - scroll

        gx = x
        for name, items, kw, gw in L["cols"]:
            ry = y
            p.setFont(L["key"]); p.setPen(HELP_HDR)
            p.drawText(QPointF(gx, ry + asc), name)
            ry += L["rowh"]
            for k, d in items:
                p.setFont(L["key"]); p.setPen(HELP_OEL)
                p.drawText(QPointF(gx, ry + asc), k)
                p.setFont(L["row"]); p.setPen(HELP_TXT)
                p.drawText(QPointF(gx + kw + L["gkd"], ry + asc), d)
                ry += L["rowh"]
            gx += gw + L["gcol"]

        p.restore()
        if L["max_scroll"]:
            thumb = viewport.height() ** 2 / (viewport.height() + L["max_scroll"])
            thumb_y = viewport.top() + (viewport.height() - thumb) * scroll / L["max_scroll"]
            p.fillRect(QRectF(box.right() - L["pad"] / 2, thumb_y, 2, thumb), HELP_EDGE)

        p.setFont(L["ft"]); p.setPen(HELP_DIM)
        p.drawText(QPointF(x, box.bottom() - L["pad"] - L["mf"].descent()), L["foot"])
        p.restore()

    def _show_help(self):
        self.help_on = True
        self._help_scroll = 0.0
        self.update()

    def _hide_help(self):
        if self.help_on:
            self.help_on = False
            self.update()

    def _toggle_help(self):
        self._hide_help() if self.help_on else self._show_help()

    def _scroll_help(self, steps):
        layout = self._help_layout(*self.fit())
        offset = min(self._help_scroll, layout["max_scroll"])
        self._help_scroll = max(0, min(layout["max_scroll"], offset - steps * 3 * layout["rowh"]))
        self.update()

    # --- animation ----------------------------------------------------------
    def _advance(self):
        self.frame = (self.frame + 1) % len(self.frames)
        if self._display_mode == "visuals":
            self.update()

    def _set_fps(self, f):
        self.fps = max(FPS_MIN, min(FPS_MAX, f))
        self.timer.setInterval(1000 // self.fps)

    def _set_clip(self, i):
        index = i % len(self.clips)
        path = self.clips[index]
        if index != self.clip:
            try:
                frames = self._decode_clip(path)
            except Exception as exc:
                self._show_status(f"Could not open {path.stem}")
                print(f"Could not decode {path.name}: {exc}", file=sys.stderr)
                return
            self.frames = frames
            self.clip = index
        self.frame = 0
        theme = clip_theme(path.name)
        group = self.themes[theme]
        self._show_status(f"{THEMES[theme]} · {group.index(path) + 1}/{len(group)} · {path.stem}")

    def _select_theme(self, index):
        group = self.themes[index]
        if not group:
            self._show_status(f"No clips in {THEMES[index]}")
            return
        current = self.clips[self.clip]
        offset = (group.index(current) + 1) % len(group) if current in group else 0
        self._set_clip(self.clips.index(group[offset]))

    def _show_status(self, message):
        self.status_message = message
        self._status_timer.start(2400)
        self.update()

    def _clear_status(self):
        self.status_message = ""
        self.update()

    def _sync_volume(self):
        if not self._drag_knob:
            volume = get_volume()
            if volume != self.vol:
                self.vol = volume
                self.update()

    def _set_vol(self, v):
        v = max(0, min(100, int(round(v))))
        if v == self.vol:
            return
        if set_volume(v):
            self.vol = v
            self._show_status(f"Volume {v}%")
        else:
            self._show_status("System volume unavailable")

    def _media(self, action):
        messages = {"previous": "Previous track", "next": "Next track", "play_pause": "Play / pause"}
        self._show_status(messages[action] if send_media_key(action) else "Media control unavailable")

    def _toggle_display(self, mode):
        destination = "visuals" if self._display_mode == mode else mode
        if self._title_query is not None:
            self._title_query.cancel()
            self._title_query = None
        if self._spectrum is not None:
            self._spectrum.close()
            self._spectrum = None

        self._display_mode = destination
        self._clear_status()
        if destination == "visuals":
            self._display_timer.stop()
            return
        if destination == "title":
            self._track_title = ""
            self._title_strip = None
            self._next_title_query = 0
        else:
            self._bars = [0.0] * BAND_COUNT
            self._bar_peaks = self._bars.copy()
            self._peak_velocity = [0.0] * BAND_COUNT
            self._spectrum_last_tick = monotonic()
            self._spectrum = PlaybackSpectrum()
        self._display_timer.start()

    def _tick_display(self):
        if self._display_mode == "title":
            self._refresh_title()
        elif self._display_mode == "spectrum":
            if self._spectrum.failed:
                self._toggle_display("spectrum")
                self._show_status("Windows audio output unavailable")
                return
            now = monotonic()
            dt = max(.001, min(.08, now - self._spectrum_last_tick))
            self._spectrum_last_tick = now
            for index, level in enumerate(self._spectrum.levels()):
                bar = max(level, self._bars[index] - .95 * dt)
                self._bars[index] = bar
                peak = self._bar_peaks[index]
                velocity = self._peak_velocity[index]
                velocity -= (1.8 + .09 * ((index * 7) % 9)) * dt
                peak += velocity * dt
                if level > peak:
                    peak = level
                    velocity = .35 + .11 * ((index * 11) % 8)
                elif peak <= bar:
                    peak = bar
                    velocity = max(.12, abs(velocity) * (.18 + .025 * (index % 7)))
                self._bar_peaks[index] = peak
                self._peak_velocity[index] = velocity
        self.update()

    def _refresh_title(self):
        now = monotonic()
        if self._title_query is None:
            if now >= self._next_title_query:
                self._title_query = self._title_worker.submit(read_media_title)
            return
        if not self._title_query.done():
            return
        try:
            title = self._title_query.result() or ""
        except (OSError, RuntimeError):
            title = ""
        self._title_query = None
        self._next_title_query = now + 2
        if title != self._track_title or self._title_strip is None:
            self._track_title = title
            self._title_strip = make_oel_text(title[:240] or "NO TRACK")
            self._title_started = now

    def closeEvent(self, event):
        self._geometry_save_timer.stop()
        self._save_window_geometry()
        if WINDOWS:
            if hasattr(self, "_remote"):
                self._remote_timer.stop()
                self._remote.shutdown()
                self._remote.server_close()
            self._display_timer.stop()
            if self._spectrum is not None:
                self._spectrum.close(wait=True)
            self._title_worker.shutdown(wait=False, cancel_futures=True)
            if hasattr(self, "_global_hotkey"):
                self._global_hotkey.close()
        super().closeEvent(event)

    # --- input --------------------------------------------------------------
    def _edges(self, pos):
        m = 0
        if pos.x() < EDGE: m |= Qt.Edge.LeftEdge.value
        if pos.x() > self.width() - EDGE: m |= Qt.Edge.RightEdge.value
        if pos.y() < EDGE: m |= Qt.Edge.TopEdge.value
        if pos.y() > self.height() - EDGE: m |= Qt.Edge.BottomEdge.value
        return m

    def _hit(self, bx, by):
        """Map a faceplate-space point to a control action (pure, testable)."""
        x, y = G["lock"]
        if math.hypot(bx - x * BASE_W, by - y * BASE_H) <= .016 * BASE_W:
            return ("lock", None)
        x, y, w, h = G["logo"]
        if abs(bx - x * BASE_W) <= w * BASE_W and abs(by - y * BASE_H) <= h * BASE_H:
            return ("help", None)
        lx, ly = G["lknob"][0] * BASE_W, G["lknob"][1] * BASE_H
        if math.hypot(bx - lx, by - ly) <= G["lknob_hit"] * BASE_W:
            return ("knob", None)
        rx, ry = G["rknob"][0] * BASE_W, G["rknob"][1] * BASE_H
        if math.hypot(bx - rx, by - ry) <= G["rknob_hit"] * BASE_W:
            a = math.degrees(math.atan2(by - ry, bx - rx))
            if -45 <= a < 45:          return ("media", "next") if WINDOWS else ("clip", +1)
            if 45 <= a < 135:          return ("fps", -2)     # down
            if a >= 135 or a < -135:   return ("media", "previous") if WINDOWS else ("clip", -1)
            return ("fps", +2)                                 # up
        py = G["presets_y"] * BASE_H
        for i, fx in enumerate(G["presets_x"]):
            if abs(bx - fx * BASE_W) <= G["preset_hw"] * BASE_W and \
               abs(by - py) <= G["preset_hh"] * BASE_H:
                return ("preset", i)
        fx, fy = G["func"][0] * BASE_W, G["func"][1] * BASE_H
        if abs(bx - fx) <= G["func_hw"] * BASE_W and abs(by - fy) <= G["func_hh"] * BASE_H:
            return ("glow", None)
        if WINDOWS:
            for button, mode in (("mode", "title"), ("eq", "spectrum")):
                x, y, w, h = G[button]
                if abs(bx - x * BASE_W) <= w * BASE_W and abs(by - y * BASE_H) <= h * BASE_H:
                    return ("display", mode)
            ax, ay = G["audio"]
            if abs(bx - ax * BASE_W) <= G["func_hw"] * BASE_W and \
               abs(by - ay * BASE_H) <= G["func_hh"] * BASE_H:
                return ("media", "play_pause")
        ex, ey = G["esc"][0] * BASE_W, G["esc"][1] * BASE_H
        if abs(bx - ex) <= G["esc_hw"] * BASE_W and abs(by - ey) <= G["esc_hh"] * BASE_H:
            return ("quit", None)
        return (None, None)

    def _toggle_position_lock(self):
        self.position_locked = not self.position_locked
        self.settings.setValue("positionLocked", self.position_locked)
        self._show_status("Position locked" if self.position_locked else "Position unlocked")
        self.update()

    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        if self._compact_mode:
            if not self.position_locked:
                self.windowHandle().startSystemMove()
            return
        kind, data = self._hit(*self.to_base(e.position()))
        if kind == "help":
            self._toggle_help()
            return
        if self.help_on:
            if not self._help_layout(*self.fit())["box"].contains(e.position()):
                self._hide_help()
            return
        mask = self._edges(e.position())
        if mask and not self.position_locked:
            self.windowHandle().startSystemResize(Qt.Edge(mask)); return

        if kind == "knob":
            self._sync_volume()
            if self.vol is None:
                self._show_status("System volume unavailable")
                return
            self._drag_knob = True
            lx, ly = G["lknob"][0] * BASE_W, G["lknob"][1] * BASE_H
            bx, by = self.to_base(e.position())
            self._drag_ang = math.degrees(math.atan2(by - ly, bx - lx))
            self._drag_vol = self.vol
        elif kind == "clip":   self._set_clip(self.clip + data)
        elif kind == "fps":    self._set_fps(self.fps + data)
        elif kind == "preset": self._select_theme(data)
        elif kind == "media":  self._media(data)
        elif kind == "display": self._toggle_display(data)
        elif kind == "glow":   self.glow = not self.glow; self.update()
        elif kind == "quit":   self.close()
        elif kind == "lock":   self._toggle_position_lock()
        elif not self.position_locked: self.windowHandle().startSystemMove()

    def mouseMoveEvent(self, e):
        if self._compact_mode:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            tooltip = "Compact overlay · drag to move · double-click or F3 to expand"
            if tooltip != self.toolTip():
                self.setToolTip(tooltip)
            return
        bx, by = self.to_base(e.position())
        if self._drag_knob:
            lx, ly = G["lknob"][0] * BASE_W, G["lknob"][1] * BASE_H
            a = math.degrees(math.atan2(by - ly, bx - lx))
            d = (a - self._drag_ang + 180) % 360 - 180
            self._drag_ang = a
            self._drag_vol = max(0, min(100, self._drag_vol + d / 280.0 * 100))
            self._set_vol(self._drag_vol)
        else:
            kind, data = self._hit(bx, by)
            clickable = kind is not None and (not self.help_on or kind == "help")
            self.setCursor(Qt.CursorShape.PointingHandCursor if clickable else Qt.CursorShape.ArrowCursor)
            tooltip = (f"{data + 1} · {THEMES[data]} · {len(self.themes[data])} animations; "
                       "click again to cycle" if kind == "preset" else "")
            if kind == "lock":
                tooltip = "Unlock faceplate position" if self.position_locked else "Lock faceplate position"
            elif kind == "display":
                tooltip = "Toggle track title" if data == "title" else "Toggle live spectrum"
            elif kind == "help":
                tooltip = "Show or hide controls (F1)"
            elif kind == "knob":
                tooltip = "Drag to change system volume · scroll for fine adjustment"
            elif kind == "clip":
                tooltip = "Previous / next music track" if WINDOWS else "Previous / next animation"
            elif kind == "fps":
                tooltip = "Increase / decrease animation speed"
            elif kind == "glow":
                tooltip = "Toggle phosphor glow"
            elif kind == "media":
                tooltip = "Play or pause the current music player"
            elif kind == "quit":
                tooltip = "Close Carozerra"
            if tooltip != self.toolTip():
                self.setToolTip(tooltip)

    def mouseReleaseEvent(self, _):
        self._drag_knob = False

    def wheelEvent(self, e):
        angle = e.angleDelta().y()
        steps = angle / 120 if angle else e.pixelDelta().y() / 80
        if not steps:
            e.ignore()
            return
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._zoom_at(e.position(), e.globalPosition(), steps)
            e.accept()
            return
        if self.help_on:
            self._scroll_help(steps)
            e.accept()
            return

        self._sync_volume()
        if self.vol is None:
            self._show_status("System volume unavailable")
        else:
            self._set_vol(self.vol + (3 if steps > 0 else -3))

    def keyPressEvent(self, e):
        k = e.key()
        if k == Qt.Key.Key_F2 and not e.isAutoRepeat():
            self._set_overlay(not self._overlay_enabled)
            return
        if WINDOWS and k == Qt.Key.Key_F5 and not e.isAutoRepeat():
            self.enable_remote()
            return
        if k == Qt.Key.Key_F1:
            if not e.isAutoRepeat():
                if self._compact_mode:
                    self._toggle_compact()
                self._toggle_help()
            return
        if k == Qt.Key.Key_F3 and not e.isAutoRepeat():
            self._hide_help()
            self._toggle_compact()
            return
        if k == Qt.Key.Key_F4 and not e.isAutoRepeat():
            self._edit_global_hotkey()
            return
        if self.help_on and k in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            self._scroll_help(1 if k == Qt.Key.Key_PageUp else -1)
            return
        # Esc closes the overlay before it quits: dismissing a popup with Esc is
        # the near-universal instinct, and the costs are lopsided — an extra
        # keypress if you did mean quit, versus losing the app if you didn't.
        if k == Qt.Key.Key_Escape and self.help_on:
            self._hide_help()
            return
        # otherwise a keypress is unambiguous (unlike a click), so it dismisses
        # the help AND still performs its action
        self._hide_help()
        if WINDOWS and e.modifiers() & Qt.KeyboardModifier.ControlModifier and k in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            self._media("previous" if k == Qt.Key.Key_Left else "next")
        elif WINDOWS and k in (Qt.Key.Key_T, Qt.Key.Key_E) and not e.isAutoRepeat():
            self._toggle_display("title" if k == Qt.Key.Key_T else "spectrum")
        elif k == Qt.Key.Key_Escape:    self.close()
        elif k == Qt.Key.Key_Right:     self._set_clip(self.clip + 1)
        elif k == Qt.Key.Key_Left:      self._set_clip(self.clip - 1)
        elif k == Qt.Key.Key_Up:        self._set_fps(self.fps + 2)
        elif k == Qt.Key.Key_Down:      self._set_fps(self.fps - 2)
        elif k == Qt.Key.Key_F:         self.glow = not self.glow; self.update()
        elif Qt.Key.Key_1 <= k <= Qt.Key.Key_6: self._select_theme(k - Qt.Key.Key_1)

    def mouseDoubleClickEvent(self, event):
        if self._compact_mode and event.button() == Qt.MouseButton.LeftButton:
            self._toggle_compact()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


def _selftest(out_path):
    """Render one frame to `out_path`; return an exit code. Used by CI.

    A frozen build's failure modes are quiet: a missing Qt platform plugin, an
    assets/ tree that never got unpacked next to sys._MEIPASS, a paint path
    that draws nothing. "The process stayed alive" catches none of those, so
    grab the widget and check the pixels actually vary — that proves the
    faceplate pixmap and a decoded clip frame both rendered.
    """
    w = Stereo()
    w.resize(BASE_W // 2, BASE_H // 2)
    w.show()
    QApplication.processEvents()
    img = w.grab().toImage()
    if img.isNull():
        print("selftest: grab() returned a null image", file=sys.stderr)
        return 1
    # every 7th pixel on both axes — enough to tell a drawn faceplate from a
    # flat fill without walking ~350k pixels
    seen = {img.pixel(x, y)
            for y in range(0, img.height(), 7)
            for x in range(0, img.width(), 7)}
    img.save(out_path)
    print(f"selftest: {img.width()}x{img.height()}, {len(seen)} distinct "
          f"sampled colours -> {out_path}")
    if len(seen) < 32:
        print("selftest: looks blank (too few distinct colours)", file=sys.stderr)
        return 1
    return 0


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Carozerra")
    argv = sys.argv[1:]
    if "--selftest" in argv:
        rest = [a for a in argv if a != "--selftest"]
        sys.exit(_selftest(rest[0] if rest else "selftest.png"))
    w = Stereo()
    if WINDOWS:
        configured_hotkey = w.settings.value("globalHotkey", DEFAULT_HOTKEY)
        w._global_hotkey = GlobalOverlayHotkey(w._toggle_visibility_global, configured_hotkey)
        app.installNativeEventFilter(w._global_hotkey)
        if not w._global_hotkey.registered:
            w._show_status("Global shortcut unavailable; press F4 to change it")
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
