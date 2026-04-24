#!/usr/bin/env python3
"""
Binaural Beat Tray Controller v2.1
- System tray icon with live Hz display
- Start / Stop daemon with auto-restart watchdog
- Switch modes
- Toggle Windows autostart (Startup folder)
- Single instance (Windows mutex)
"""

__version__ = '2.1.0'

import sys
import os
import json
import time
import subprocess
import threading
import ctypes
from pathlib import Path

import pystray
from pystray import MenuItem as Item, Menu
from PIL import Image, ImageDraw, ImageFont

# ── Paths ─────────────────────────────────────────────────────────────────────

BASE      = Path(__file__).parent
DAEMON    = BASE / 'binaural_daemon.py'
STATE     = BASE / 'state.json'
PYTHONW   = Path(sys.executable).parent / 'pythonw.exe'

# Startup folder for autostart
STARTUP_FOLDER = Path(os.environ.get('APPDATA', '')) / 'Microsoft/Windows/Start Menu/Programs/Startup'
AUTOSTART_LNK  = STARTUP_FOLDER / 'BinauralBeat.lnk'

# ── Single instance mutex ───────────────────────────────────────────────────

def acquire_mutex() -> bool:
    """Try to acquire a Windows mutex. Returns False if already running."""
    kernel32 = ctypes.windll.kernel32
    mutex = kernel32.CreateMutexW(None, True, 'BinauralBeatTrayMutex')
    return kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS

# ── Icon drawing ──────────────────────────────────────────────────────────────

try:
    _ICON_FONT = ImageFont.truetype('arialbd.ttf', 22)
except Exception:
    _ICON_FONT = ImageFont.load_default()

def make_icon(hz: float, running: bool) -> Image.Image:
    size  = 64
    img   = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw  = ImageDraw.Draw(img)
    color = (50, 200, 80) if running else (180, 60, 60)
    draw.ellipse([2, 2, size - 2, size - 2], fill=color)
    label = f'{hz:.0f}' if running else 'OFF'
    bbox = draw.textbbox((0, 0), label, font=_ICON_FONT)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(((size - tw) / 2, (size - th) / 2 - 2), label,
              fill=(255, 255, 255), font=_ICON_FONT)
    return img

# ── State reading ─────────────────────────────────────────────────────────────

def read_state() -> dict:
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {}

# ── Startup folder autostart ─────────────────────────────────────────────────

def is_autostart() -> bool:
    """Check if autostart shortcut exists."""
    return AUTOSTART_LNK.exists()

def enable_autostart():
    """Create autostart shortcut in Startup folder."""
    try:
        import win32com.client
        shell = win32com.client.Dispatch('WScript.Shell')
        shortcut = shell.CreateShortCut(str(AUTOSTART_LNK))
        shortcut.TargetPath = str(PYTHONW)
        shortcut.Arguments = f'"{__file__}"'
        shortcut.WorkingDirectory = str(BASE)
        shortcut.WindowStyle = 7  # minimized
        shortcut.save()
    except ImportError:
        # Fallback: use PowerShell
        ps = f'''
$ws = New-Object -ComObject WScript.Shell
$lnk = $ws.CreateShortcut("{AUTOSTART_LNK}")
$lnk.TargetPath = "{PYTHONW}"
$lnk.Arguments = '"{__file__}"'
$lnk.WorkingDirectory = "{BASE}"
$lnk.WindowStyle = 7
$lnk.Save()
'''
        subprocess.run(['powershell', '-Command', ps], capture_output=True)

def disable_autostart():
    """Remove autostart shortcut."""
    try:
        AUTOSTART_LNK.unlink(missing_ok=True)
    except Exception:
        pass

# ── Daemon process management ─────────────────────────────────────────────────

class DaemonManager:
    def __init__(self):
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._mode: str | None = None  # None = auto
        self._should_run: bool = False  # For watchdog

    @property
    def running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self, mode: str | None = None):
        self.stop()
        args = [str(PYTHONW), str(DAEMON)]
        if mode:
            args += ['--mode', mode]
        env = {**os.environ, 'PYTHONIOENCODING': 'utf-8'}
        with self._lock:
            self._proc = subprocess.Popen(args, cwd=str(BASE), env=env)
            self._mode = mode
            self._should_run = True

    def stop(self):
        # Capture and clear proc under lock, then wait outside
        with self._lock:
            self._should_run = False
            proc = self._proc
            self._proc = None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def restart_mode(self, mode: str | None):
        self.start(mode)


daemon = DaemonManager()

# ── Tray app ──────────────────────────────────────────────────────────────────

class TrayApp:
    def __init__(self):
        self._icon: pystray.Icon | None = None
        self._current_hz  = 0.0
        self._current_lbl = 'Stopped'
        self._last_icon_key: tuple = (-1, None)  # (hz_rounded, running)

    def _update_loop(self):
        _restart_count   = 0
        _last_restart_ts = 0.0
        _last_stable_ts  = time.time()

        while True:
            time.sleep(3)
            if not self._icon:
                continue

            # Watchdog: auto-restart daemon if it crashed (with exponential backoff)
            if daemon._should_run and not daemon.running:
                now   = time.time()
                delay = min(30.0, 2.0 ** _restart_count)  # 1, 2, 4, 8, 16, 30s
                if now - _last_restart_ts >= delay:
                    daemon.start(daemon._mode)
                    _restart_count  += 1
                    _last_restart_ts = now
                    _last_stable_ts  = now
            elif daemon.running:
                # Reset backoff after 60s of stable run
                if time.time() - _last_stable_ts > 60:
                    _restart_count  = 0
                    _last_stable_ts = time.time()

            st = read_state()
            running = daemon.running

            if running and st:
                hz  = st.get('hz', 0.0)
                lbl = st.get('label', '')
                # Stale state (daemon just stopped)
                if time.time() - st.get('ts', 0) > 15:
                    running = False
            else:
                hz, lbl = 0.0, 'Stopped'

            self._current_hz  = hz
            self._current_lbl = lbl

            try:
                icon_key = (round(hz), running)
                if icon_key != self._last_icon_key:
                    self._icon.icon = make_icon(hz, running)
                    self._last_icon_key = icon_key
                self._icon.title = f'Binaural: {hz:.1f}Hz | {lbl}' if running else 'Binaural: OFF'
            except Exception:
                pass

    # ── Menu actions ──────────────────────────────────────────────────────────

    def on_start(self):
        daemon.start(None)

    def on_stop(self):
        daemon.stop()

    def on_mode(self, mode: str | None):
        daemon.restart_mode(mode)

    def on_toggle_autostart(self):
        if is_autostart():
            disable_autostart()
        else:
            enable_autostart()

    def on_exit(self):
        threading.Thread(target=daemon.stop, daemon=True).start()
        self._icon.stop()

    # ── Menu builder ──────────────────────────────────────────────────────────

    def _build_menu(self) -> Menu:
        def checked_mode(m):
            return lambda item: daemon._mode == m

        return Menu(
            Item('▶ Start',  lambda: self.on_start(),
                 enabled=lambda item: not daemon.running),
            Item('■ Stop',   lambda: self.on_stop(),
                 enabled=lambda item: daemon.running),
            Menu.SEPARATOR,
            Item('Mode', Menu(
                Item('Auto (smart)',  lambda: self.on_mode(None),
                     checked=checked_mode(None), radio=True),
                Item('Gamma 40Hz',   lambda: self.on_mode('gamma'),
                     checked=checked_mode('gamma'), radio=True),
                Item('Beta 18Hz',    lambda: self.on_mode('beta'),
                     checked=checked_mode('beta'), radio=True),
                Item('Alpha 10Hz',   lambda: self.on_mode('alpha'),
                     checked=checked_mode('alpha'), radio=True),
                Item('Theta 6Hz',    lambda: self.on_mode('theta'),
                     checked=checked_mode('theta'), radio=True),
                Item('Delta 2Hz',    lambda: self.on_mode('delta'),
                     checked=checked_mode('delta'), radio=True),
            )),
            Menu.SEPARATOR,
            Item('Autostart with Windows',
                 lambda: self.on_toggle_autostart(),
                 checked=lambda item: is_autostart()),
            Menu.SEPARATOR,
            Item('Exit', lambda: self.on_exit()),
        )

    def run(self):
        daemon.start(None)  # auto-start daemon on tray launch

        threading.Thread(target=self._update_loop, daemon=True).start()

        self._icon = pystray.Icon(
            name  = 'BinauralBeat',
            icon  = make_icon(0.0, False),
            title = 'Binaural Beat',
            menu  = self._build_menu(),
        )
        self._icon.run()


if __name__ == '__main__':
    # Single instance check
    if not acquire_mutex():
        print('Binaural Tray is already running.')
        sys.exit(0)

    TrayApp().run()
