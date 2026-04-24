#!/usr/bin/env python3
"""
Binaural Beat Daemon v2.1 — Smart Auto Mode

Features:
  - Activity-based frequency (idle detection)
  - Audio output detection (pycaw, optional)
  - Device adaptation (auto-switch when headphones change)
  - Config file (config.json)

Idle → frequency mapping (configurable):
  Active  < 1 min   → Gamma 40Hz (focus)
  Idle    1-3 min   → Beta  18Hz (micro break)
  Idle    3-10 min  → Alpha 10Hz (short break)
  Idle   10-30 min  → Theta  6Hz (zoning out)
  Away   > 30 min   → Delta  3Hz (away / asleep)
  Audio playing + idle → capped at audio_idle_cap_hz (default 8Hz)

Transition: slow going DOWN (0.06 Hz/s), fast going UP (0.4 Hz/s)

Usage:
  python binaural_daemon.py               # Smart auto (recommended)
  python binaural_daemon.py --mode beta   # Fixed mode
  python binaural_daemon.py --freq 7.83  # Custom Hz
  python binaural_daemon.py --volume 5 --base 150
  python binaural_daemon.py --config path/to/config.json
"""

__version__ = '2.1.0'

import numpy as np
import sounddevice as sd
import argparse
import sys
import ctypes
import threading
import time
import json
import atexit
from pathlib import Path
from datetime import datetime

# ── Optional pycaw (audio detection + device monitor) ───────────────────────
try:
    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation
    _PYCAW = True
except ImportError:
    _PYCAW = False

_device_changed = threading.Event()  # set by monitor thread on default device change

MODES = {'delta': 2.0, 'theta': 6.0, 'alpha': 10.0, 'beta': 18.0, 'gamma': 40.0}

# ── Config ────────────────────────────────────────────────────────────────────

DEFAULT_CONFIG: dict = {
    'base_freq':            200.0,  # Carrier frequency (Hz) - standard research value
    'volume_pct':             4.0,  # Output volume %
    # Idle thresholds (seconds)
    'idle_active_s':           60,  # < this  → active state
    'idle_micro_s':           180,  # 1-3 min → micro break
    'idle_short_s':           600,  # 3-10 min → short break
    'idle_long_s':           1800,  # 10-30 min → long break
    # Beat frequencies per state (Hz) - synced with config.json
    'freq_active':           40.0,  # Gamma — high focus/cognition
    'freq_micro':            18.0,  # Beta — micro break
    'freq_short':            10.0,  # Alpha — short break
    'freq_long':              6.0,  # Theta — zoning out
    'freq_away':              3.0,  # Delta — away/sleep
    # Audio detection
    'audio_min_peak':        0.01,  # Audio level threshold (0-1)
    'audio_idle_cap_hz':      8.0,  # Min freq when audio playing + idle
    # Transition
    'transition_down_hz_s':  0.06,  # Hz/s going DOWN (slow)
    'transition_up_hz_s':     0.4,  # Hz/s going UP (fast)
    'poll_interval_s':        5.0,  # Controller check interval
}

def load_config(path: Path) -> dict:
    cfg = DEFAULT_CONFIG.copy()
    if path.exists():
        try:
            with open(path) as f:
                cfg.update(json.load(f))
            print(f'[Config] Loaded {path}')
        except Exception as e:
            print(f'[Config] Warning: {e} — using defaults')
    else:
        with open(path, 'w') as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        print(f'[Config] Created default config at {path}')
    return cfg

# ── Windows idle time ─────────────────────────────────────────────────────────

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_uint), ('dwTime', ctypes.c_ulong)]

def get_idle_seconds() -> float:
    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(lii)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
    return max(0.0, (ctypes.windll.kernel32.GetTickCount64() - lii.dwTime) / 1000.0)

# ── Background device monitor ────────────────────────────────────────────────

def _device_monitor():
    """Poll Windows default output device via pycaw every 2s.
    Sets _device_changed event when the default device ID changes.
    Runs as a daemon thread; requires pycaw.
    """
    try:
        import comtypes
        comtypes.CoInitialize()
        last_id: str | None = None
        while True:
            try:
                current_id = AudioUtilities.GetSpeakers().GetId()
                if last_id is None or current_id != last_id:
                    _device_changed.set()
                    if last_id is not None:
                        print(f'[{datetime.now().strftime("%H:%M:%S")}] '
                              f'Default device changed -> {current_id}')
                last_id = current_id
            except Exception:
                pass
            time.sleep(2)
    except Exception:
        pass

# ── Audio output detection ────────────────────────────────────────────────────

def get_audio_peak() -> float:
    if not _PYCAW:
        return 0.0
    try:
        peak = 0.0
        for session in AudioUtilities.GetAllSessions():
            if session.Process:
                meter = session._ctl.QueryInterface(IAudioMeterInformation)
                peak = max(peak, meter.GetPeakValue())
        return peak
    except Exception:
        return 0.0

# ── Frequency band helper ───────────────────────────────────────────────────

def freq_to_band(hz: float) -> str:
    """Convert frequency to brainwave band name."""
    if hz >= 30:
        return 'Gamma'
    elif hz >= 13:
        return 'Beta'
    elif hz >= 8:
        return 'Alpha'
    elif hz >= 4:
        return 'Theta'
    else:
        return 'Delta'

# ── Smart frequency ───────────────────────────────────────────────────────────

def smart_freq(cfg: dict) -> tuple[float, str]:
    idle        = get_idle_seconds()
    audio_peak  = get_audio_peak()
    has_audio   = audio_peak > cfg['audio_min_peak']

    fa, fm, fs, fl, fw = (
        cfg['freq_active'], cfg['freq_micro'],
        cfg['freq_short'],  cfg['freq_long'], cfg['freq_away']
    )
    if idle < cfg['idle_active_s']:
        hz = fa
        label = f'Active ({idle:.0f}s) -> {hz:.0f}Hz {freq_to_band(hz)}'
    elif idle < cfg['idle_micro_s']:
        hz = fm
        label = f'Micro break ({idle:.0f}s) -> {hz:.0f}Hz {freq_to_band(hz)}'
    elif idle < cfg['idle_short_s']:
        hz = fs
        label = f'Short break ({idle/60:.1f}m) -> {hz:.0f}Hz {freq_to_band(hz)}'
    elif idle < cfg['idle_long_s']:
        hz = fl
        label = f'Long break ({idle/60:.1f}m) -> {hz:.0f}Hz {freq_to_band(hz)}'
    else:
        hz = fw
        label = f'Away ({idle/60:.1f}m) -> {hz:.0f}Hz {freq_to_band(hz)}'

    # Audio override: something is playing while idle → cap at audio_idle_cap
    if has_audio and idle >= cfg['idle_active_s']:
        cap = cfg['audio_idle_cap_hz']
        if hz < cap:
            hz = cap
            label += f' +audio->{cap:.0f}Hz'

    return hz, label

# ── FreqState with asymmetric transition rates ────────────────────────────────

class FreqState:
    def __init__(self, initial: float, rate_down: float, rate_up: float):
        self._lock     = threading.Lock()
        self.current   = float(initial)
        self.target    = float(initial)
        self.rate_down = rate_down
        self.rate_up   = rate_up

    def set_target(self, hz: float):
        with self._lock:
            self.target = hz

    def step(self, dt: float) -> float:
        with self._lock:
            diff = self.target - self.current
            if diff == 0.0:
                return self.current
            rate     = self.rate_up if diff > 0 else self.rate_down
            max_step = rate * dt
            if abs(diff) <= max_step:
                self.current = self.target
            else:
                self.current += max_step * (1.0 if diff > 0 else -1.0)
            return self.current

# ── Controller thread ─────────────────────────────────────────────────────────

def write_state(path: Path, hz: float, label: str, running: bool = True):
    try:
        with open(path, 'w') as f:
            json.dump({'hz': round(hz, 2), 'label': label,
                       'running': running, 'ts': time.time()}, f)
    except Exception:
        pass


def controller(state: FreqState, cfg: dict, is_auto: bool, fixed_hz: float):
    last_label = ''
    interval   = cfg['poll_interval_s']
    state_path = Path(__file__).parent / 'state.json'
    while True:
        try:
            hz, label = smart_freq(cfg) if is_auto else (fixed_hz, 'Fixed mode')
            state.set_target(hz)
        except Exception as e:
            print(f'[{datetime.now().strftime("%H:%M:%S")}] Controller error: {e}')
            label = last_label  # keep last known label, don't update target
        write_state(state_path, state.current, label)  # always write — prevents stale
        if label != last_label:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] {state.current:.1f}Hz | {label}")
            last_label = label
        time.sleep(interval)

# ── Audio engine with device adaptation ──────────────────────────────────────

_STREAM_FALLBACK_CHUNKS = 430  # ~20s fallback reinit when pycaw unavailable

def run_audio(state: FreqState, base_freq: float, amplitude: float, sample_rate: int = 44100):
    chunk_size = 2048
    dt         = chunk_size / sample_rate
    phase_L = phase_R = 0.0
    last_device = None

    # Precompute constants (never change across stream recreations)
    t        = np.arange(chunk_size, dtype=np.float64)
    wL       = 2 * np.pi * base_freq / sample_rate
    w_per_sr = 2 * np.pi / sample_rate

    while True:
        # Fresh PortAudio init — get accurate current default device
        try:
            sd._terminate()
            sd._initialize()
        except Exception:
            pass

        _device_changed.clear()  # clear any pending event after reinit

        try:
            current_device = sd.default.device[1]  # output device index
        except Exception:
            current_device = None

        if current_device != last_device:
            if last_device is not None:
                print(f'[{datetime.now().strftime("%H:%M:%S")}] Stream -> device {current_device}')
            last_device = current_device

        try:
            with sd.OutputStream(channels=2, samplerate=sample_rate,
                                 dtype='float32', device=current_device) as stream:
                fallback_counter = 0
                while True:
                    beat = state.step(dt)
                    wR = w_per_sr * (base_freq + beat)
                    L = (amplitude * np.sin(wL * t + phase_L)).astype(np.float32)
                    R = (amplitude * np.sin(wR * t + phase_R)).astype(np.float32)
                    phase_L = (phase_L + wL * chunk_size) % (2 * np.pi)
                    phase_R = (phase_R + wR * chunk_size) % (2 * np.pi)
                    stream.write(np.column_stack([L, R]))

                    # Device change detected by background monitor (real-time)
                    if _device_changed.is_set():
                        break  # reinit PortAudio in outer loop

                    # Fallback: periodic reinit when pycaw monitor unavailable
                    if not _PYCAW:
                        fallback_counter += 1
                        if fallback_counter >= _STREAM_FALLBACK_CHUNKS:
                            break

        except sd.PortAudioError as e:
            print(f'[{datetime.now().strftime("%H:%M:%S")}] Audio error: {e}, retrying...')
            time.sleep(1)
        except Exception as e:
            print(f'[{datetime.now().strftime("%H:%M:%S")}] Unexpected error: {e}, retrying...')
            time.sleep(1)

# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    default_cfg_path = Path(__file__).parent / 'config.json'
    state_path = Path(__file__).parent / 'state.json'

    parser = argparse.ArgumentParser(description='Binaural Beat Daemon v2.1')
    parser.add_argument('--version', action='version', version=f'%(prog)s {__version__}')
    parser.add_argument('--mode',   choices=list(MODES.keys()), default=None,
                        help='Fixed mode; omit for smart auto')
    parser.add_argument('--freq',   type=float, default=None,
                        help='Custom fixed beat frequency (Hz)')
    parser.add_argument('--base',   type=float, default=None,
                        help='Carrier base frequency Hz (overrides config)')
    parser.add_argument('--volume', type=float, default=None,
                        help='Volume %% (overrides config)')
    parser.add_argument('--config', type=Path,  default=default_cfg_path,
                        help=f'Config file path (default: {default_cfg_path})')
    args = parser.parse_args()

    cfg       = load_config(args.config)
    base_freq = args.base   if args.base   is not None else cfg['base_freq']
    volume    = args.volume if args.volume is not None else cfg['volume_pct']
    amplitude = volume / 100.0
    is_auto   = (args.mode is None) and (args.freq is None)

    if args.freq is not None:
        initial_hz, label = args.freq, f'Custom {args.freq}Hz'
    elif args.mode is not None:
        initial_hz, label = MODES[args.mode], f'Fixed {args.mode.upper()}'
    else:
        initial_hz, label = smart_freq(cfg)

    state = FreqState(
        initial_hz,
        rate_down = cfg['transition_down_hz_s'],
        rate_up   = cfg['transition_up_hz_s'],
    )

    dn = cfg['transition_down_hz_s']
    up = cfg['transition_up_hz_s']
    print(f'[Binaural v2.1] Base={base_freq:.0f}Hz | Vol={volume:.1f}% | Auto={"ON" if is_auto else "OFF"}')
    print(f'[Binaural v2.1] Transition down:{dn} Hz/s (slow)  up:{up} Hz/s (fast)')
    print(f'[Binaural v2.1] Audio detect: {"ON (pycaw)" if _PYCAW else "OFF — pip install pycaw"}')
    print(f'[Binaural v2.1] Device monitor: {"ON (2s poll)" if _PYCAW else "fallback 20s reinit"}')
    print(f'[Binaural v2.1] Start -> {initial_hz:.1f}Hz | {label}')
    print('Ctrl+C to stop.\n')

    # Register cleanup on exit
    def cleanup():
        write_state(state_path, 0, 'Stopped', running=False)
    atexit.register(cleanup)

    ctrl = threading.Thread(
        target=controller, args=(state, cfg, is_auto, initial_hz), daemon=True
    )
    ctrl.start()

    if _PYCAW:
        monitor = threading.Thread(target=_device_monitor, daemon=True)
        monitor.start()

    try:
        run_audio(state, base_freq=base_freq, amplitude=amplitude)
    except KeyboardInterrupt:
        print('\n[Binaural] Stopped.')
    except sd.PortAudioError as e:
        print(f'[Binaural] Audio error: {e}', file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
