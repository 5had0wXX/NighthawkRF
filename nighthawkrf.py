import argparse
import ctypes
import ctypes.util
import gzip
import json
import math
import os
import queue
import re
import struct
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

import numpy as np

BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.json"

DEFAULT_CHANNELS = [
    {"name": "DAB Tower 7L/25R", "frequency_mhz": 120.700, "group": "TOWER"},
    {"name": "DAB Tower 7R/25L", "frequency_mhz": 118.100, "group": "TOWER"},
    {"name": "DAB Ground", "frequency_mhz": 121.900, "group": "GROUND"},
    {"name": "DAB Clearance", "frequency_mhz": 119.300, "group": "CLEARANCE"},
    {"name": "DAB ATIS", "frequency_mhz": 132.875, "group": "ATIS"},
    {"name": "DAB Approach N low", "frequency_mhz": 125.800, "group": "APPROACH"},
    {"name": "DAB Approach N high", "frequency_mhz": 118.850, "group": "APPROACH"},
    {"name": "DAB Approach S low", "frequency_mhz": 125.350, "group": "APPROACH"},
    {"name": "DAB Approach S high", "frequency_mhz": 127.075, "group": "APPROACH"},
    {"name": "DAB Approach 8-11K", "frequency_mhz": 125.725, "group": "APPROACH"},
]

DEFAULT_CONFIG = {
    "app_name": "NighthawkRF",
    "config_version": 3,
    "startup_mode": "airband",
    "adsb_provider": "auto",
    "adsb_lol_base_url": "https://api.adsb.lol",
    "adsb_exchange_base_url": "https://gateway.adsbexchange.com/api/aircraft/v2",
    "adsb_exchange_api_key": "",
    "network_adsb_radius_nm": 100,
    "network_adsb_poll_seconds": 3.0,
    "network_adsb_timeout_seconds": 10.0,
    "network_adsb_stale_seconds": 30.0,
    "adsb_frequency_hz": 1_090_000_000,
    "tuner_frequency_hz": 1_091_000_000,
    "sample_rate_hz": 4_000_000,
    "baseband_filter_hz": 3_500_000,
    "lna_gain_db": 40,
    "vga_gain_db": 32,
    "rf_amp": False,
    "airband_sample_rate_hz": 2_000_000,
    "airband_audio_rate_hz": 50_000,
    "airband_tuner_offset_hz": 250_000,
    "airband_baseband_filter_hz": 1_750_000,
    "airband_lna_gain_db": 32,
    "airband_vga_gain_db": 28,
    "airband_rf_amp": False,
    "airband_squelch_db": 5.5,
    "airband_rf_boxcar": 128,
    "airband_audio_boxcar": 10,
    "airband_scan_dwell_seconds": 0.9,
    "airband_scan_hang_seconds": 2.0,
    "airband_presets": DEFAULT_CHANNELS,
    "min_messages": 1,
    "stale_seconds": 180,
    "open_browser": True,
    "http_port": 8090,
    "no_data_timeout_seconds": 4,
    "position_pair_max_age_seconds": 10,
    "receiver_lat": None,
    "receiver_lon": None,
    "map_center_lat": 29.20,
    "map_center_lon": -81.05,
    "map_zoom": 8,
    "track_history_points": 32,
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise RuntimeError("config.json must contain a JSON object")
        cfg.update(loaded)
    return cfg


CFG = load_config()


def valid_airband_hz(hz):
    hz = int(hz)
    return 108_000_000 <= hz <= 137_000_000 or 225_000_000 <= hz <= 400_000_000


def channel_id(name, frequency_hz):
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")[:32] or "channel"
    return f"{slug}-{int(frequency_hz)}"


def normalize_channels(channels):
    result = []
    used = set()
    for raw in channels or []:
        try:
            hz = int(raw.get("frequency_hz") or round(float(raw["frequency_mhz"]) * 1_000_000))
        except (KeyError, TypeError, ValueError):
            continue
        if not valid_airband_hz(hz):
            continue
        name = str(raw.get("name") or f"{hz / 1e6:.3f} MHz").strip()[:80]
        cid = str(raw.get("id") or channel_id(name, hz))
        if cid in used:
            cid = f"{cid}-{len(result) + 1}"
        used.add(cid)
        result.append({
            "id": cid,
            "name": name,
            "frequency_hz": hz,
            "frequency_mhz": round(hz / 1_000_000, 6),
            "group": str(raw.get("group") or "CUSTOM").strip().upper()[:24],
        })
    return result


AIRBAND_PRESETS = normalize_channels(CFG.get("airband_presets", DEFAULT_CHANNELS))
CFG["airband_presets"] = AIRBAND_PRESETS

DEFAULT_AIRBAND_HZ = int(AIRBAND_PRESETS[0]["frequency_hz"]) if AIRBAND_PRESETS else 120_700_000

# Network aircraft data and HackRF airband now run simultaneously. Older v2
# configs may still say "adsb"; migrate them to the only RF mission in v2.1.
startup_mode = "airband"
CFG["startup_mode"] = startup_mode

ADSB_PROVIDERS = ("auto", "adsb_lol", "adsb_exchange")
configured_adsb_provider = str(CFG.get("adsb_provider", "auto")).strip().lower()
if configured_adsb_provider not in ADSB_PROVIDERS:
    configured_adsb_provider = "auto"

control = {
    "mode": startup_mode,
    "active_mode": None,
    "transition": "starting",
    "generation": 0,
    "tune_revision": 0,
    "settings_revision": 0,
    "airband_frequency_hz": DEFAULT_AIRBAND_HZ,
    "squelch_db": float(CFG.get("airband_squelch_db", 5.5)),
    "monitor_open": False,
    "scan_enabled": False,
    "scan_index": 0,
    "scan_last_tune": 0.0,
    "scan_last_signal": 0.0,
    "airband_lna_gain_db": int(CFG.get("airband_lna_gain_db", 32)),
    "airband_vga_gain_db": int(CFG.get("airband_vga_gain_db", 28)),
    "airband_rf_amp": bool(CFG.get("airband_rf_amp", False)),
    "adsb_provider": configured_adsb_provider,
}

airband_state = {
    "frequency_hz": DEFAULT_AIRBAND_HZ,
    "signal_dbfs": None,
    "snr_db": None,
    "squelch_open": False,
    "spectrum_db": [],
    "waveform": [],
    "audio_rate_hz": int(CFG.get("airband_audio_rate_hz", 50000)),
    "last_audio_at": 0.0,
    "last_update": 0.0,
    "channel_id": AIRBAND_PRESETS[0]["id"] if AIRBAND_PRESETS else None,
}

event_log = deque(maxlen=80)

def log_event(kind, text):
    with state_lock:
        event_log.appendleft({"time": time.time(), "kind": str(kind), "text": str(text)})


class AudioHub:
    def __init__(self, max_chunks=180):
        self.cv = threading.Condition()
        self.chunks = deque(maxlen=max_chunks)
        self.seq = 0
        self.clients = 0

    def publish(self, pcm_bytes):
        if not pcm_bytes:
            return
        with self.cv:
            self.seq += 1
            self.chunks.append((self.seq, bytes(pcm_bytes)))
            self.cv.notify_all()

    def wait_after(self, seq, timeout=1.0):
        with self.cv:
            if not any(i > seq for i, _ in self.chunks):
                self.cv.wait(timeout)
            return [(i, b) for i, b in self.chunks if i > seq]


audio_hub = AudioHub()

AIS_CHARSET = "?ABCDEFGHIJKLMNOPQRSTUVWXYZ????? ???????????????0123456789??????"
CRC_POLY = 0x1FFF409
FT_PER_M = 3.280839895013123

state_lock = threading.RLock()
stop_event = threading.Event()
aircraft = {}
message_times = deque()
preamble_windows = deque()

status = {
    "receiver": "starting",
    "last_error": "",
    "valid_messages": 0,
    "preamble_candidates": 0,
    "preambles_per_second": 0.0,
    "usb_chunks": 0,
    "usb_mib": 0.0,
    "rf_dbfs": None,
    "clip_percent": 0.0,
    "started": time.time(),
    "adsb_frequency_hz": CFG["adsb_frequency_hz"],
    "tuner_frequency_hz": CFG["tuner_frequency_hz"],
    "sample_rate_hz": CFG["sample_rate_hz"],
    "baseband_filter_hz": CFG["baseband_filter_hz"],
    "lna_gain_db": CFG["lna_gain_db"],
    "vga_gain_db": CFG["vga_gain_db"],
    "rf_amp": bool(CFG["rf_amp"]),
}

status.update({
    "mission": startup_mode,
    "target_mission": startup_mode,
    "transition": "starting",
    "tuned_frequency_hz": int(CFG["tuner_frequency_hz"]),
    "airband_audio_clients": 0,
    "hardware": "searching",
    "libhackrf_path": "",
    "last_switch_ms": None,
    "dropped_usb_chunks": 0,
})

network_adsb_state = {
    "requested_provider": configured_adsb_provider,
    "active_provider": None,
    "state": "starting",
    "last_error": "",
    "last_success_at": 0.0,
    "last_attempt_at": 0.0,
    "last_latency_ms": None,
    "aircraft_received": 0,
    "center_lat": None,
    "center_lon": None,
    "radius_nm": float(CFG.get("network_adsb_radius_nm", 100)),
}
network_adsb_wake = threading.Event()


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------

def clamp(v, lo, hi):
    return max(lo, min(hi, v))


def save_config():
    """Persist user-facing settings without risking a half-written config."""
    CFG["startup_mode"] = control["mode"]
    CFG["airband_squelch_db"] = control["squelch_db"]
    CFG["airband_lna_gain_db"] = control["airband_lna_gain_db"]
    CFG["airband_vga_gain_db"] = control["airband_vga_gain_db"]
    CFG["airband_rf_amp"] = control["airband_rf_amp"]
    CFG["adsb_provider"] = control["adsb_provider"]
    CFG["airband_presets"] = [dict(ch) for ch in AIRBAND_PRESETS]
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(CFG, indent=2) + "\n", encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def current_channel():
    hz = int(control["airband_frequency_hz"])
    return next((ch for ch in AIRBAND_PRESETS if int(ch["frequency_hz"]) == hz), None)


def select_channel_locked(index, reason="TUNE"):
    if not AIRBAND_PRESETS:
        return False
    index %= len(AIRBAND_PRESETS)
    ch = AIRBAND_PRESETS[index]
    control["scan_index"] = index
    control["airband_frequency_hz"] = int(ch["frequency_hz"])
    control["tune_revision"] += 1
    control["scan_last_tune"] = time.time()
    control["scan_last_signal"] = 0.0
    airband_state["channel_id"] = ch["id"]
    log_event(reason, f"{ch['name']} · {ch['frequency_mhz']:.3f} MHz")
    return True


def scanner_tick(now, signal_open):
    with state_lock:
        if not control["scan_enabled"] or control["mode"] != "airband" or not AIRBAND_PRESETS:
            return
        if signal_open:
            control["scan_last_signal"] = now
        dwell = max(0.2, float(CFG.get("airband_scan_dwell_seconds", 0.9)))
        hang = max(0.0, float(CFG.get("airband_scan_hang_seconds", 2.0)))
        if now - control["scan_last_tune"] < dwell:
            return
        if control["scan_last_signal"] and now - control["scan_last_signal"] < hang:
            return
        select_channel_locked(control["scan_index"] + 1, "SCAN")


def haversine_nm(lat1, lon1, lat2, lon2):
    r_nm = 3440.065
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r_nm * math.asin(min(1.0, math.sqrt(a)))


def receiver_reference():
    lat = CFG.get("receiver_lat")
    lon = CFG.get("receiver_lon")
    if lat is None or lon is None:
        return None
    try:
        lat = float(lat)
        lon = float(lon)
    except (TypeError, ValueError):
        return None
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return None


def network_map_reference():
    """Return the network query center, falling back to the configured map center."""
    reference = receiver_reference()
    if reference is not None:
        return reference
    try:
        lat = float(CFG.get("map_center_lat", 29.2))
        lon = float(CFG.get("map_center_lon", -81.05))
    except (TypeError, ValueError):
        return 29.2, -81.05
    if -90 <= lat <= 90 and -180 <= lon <= 180:
        return lat, lon
    return 29.2, -81.05


# ---------------------------------------------------------------------------
# Direct libhackrf binding
# ---------------------------------------------------------------------------

class HackRFTransfer(ctypes.Structure):
    _fields_ = [
        ("device", ctypes.c_void_p),
        ("buffer", ctypes.POINTER(ctypes.c_uint8)),
        ("buffer_length", ctypes.c_int),
        ("valid_length", ctypes.c_int),
        ("rx_ctx", ctypes.c_void_p),
        ("tx_ctx", ctypes.c_void_p),
    ]


RX_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.POINTER(HackRFTransfer))


class HackRF:
    def __init__(self):
        self.dll_path = self._find_dll()
        self.dll_dirs = []
        if hasattr(os, "add_dll_directory") and self.dll_path.parent.exists():
            self.dll_dirs.append(os.add_dll_directory(str(self.dll_path.parent)))
        self.lib = ctypes.CDLL(str(self.dll_path))
        self.device = ctypes.c_void_p()
        self.q = queue.Queue(maxsize=96)
        self.callback = RX_CALLBACK(self._rx_callback)
        self._configure_api()
        self.opened = False
        self.streaming = False

    def _find_dll(self):
        candidates = []
        explicit = os.environ.get("LIBHACKRF_DLL")
        if explicit:
            candidates.append(Path(explicit))

        if os.name == "nt":
            names = ("libhackrf-0.dll", "libhackrf.dll", "hackrf.dll")
            roots = [BASE, BASE / "bin"]
            for env_name in ("CONDA_PREFIX", "RADIOCONDA_ROOT"):
                if os.environ.get(env_name):
                    roots.append(Path(os.environ[env_name]) / "Library" / "bin")
            roots.extend([
                Path("C:/radioconda/Library/bin"),
                Path(os.environ.get("LOCALAPPDATA", "C:/")) / "radioconda" / "Library" / "bin",
                Path(os.environ.get("USERPROFILE", "C:/")) / "radioconda" / "Library" / "bin",
                Path("C:/Program Files/HackRF/bin"),
            ])
            for raw in os.environ.get("PATH", "").split(os.pathsep):
                if raw:
                    roots.append(Path(raw))
            for root in roots:
                for name in names:
                    candidates.append(root / name)
        else:
            found = ctypes.util.find_library("hackrf")
            if found:
                candidates.append(Path(found))
            candidates.extend([Path("/usr/lib/libhackrf.so.0"), Path("/usr/local/lib/libhackrf.so.0")])

        for candidate in candidates:
            # Return real file paths before loading. On Python 3.8+ for Windows,
            # add_dll_directory must run in __init__ before dependent DLLs load.
            if candidate.exists():
                return candidate
            if candidate.parent == Path(".") and str(candidate):
                try:
                    ctypes.CDLL(str(candidate))
                    return candidate
                except OSError:
                    continue
        raise RuntimeError(
            "libhackrf was not found. Install HackRF Tools or Radioconda, or set LIBHACKRF_DLL."
        )

    def _configure_api(self):
        L = self.lib
        L.hackrf_init.argtypes = []
        L.hackrf_init.restype = ctypes.c_int
        L.hackrf_exit.argtypes = []
        L.hackrf_exit.restype = ctypes.c_int
        L.hackrf_open.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        L.hackrf_open.restype = ctypes.c_int
        L.hackrf_close.argtypes = [ctypes.c_void_p]
        L.hackrf_close.restype = ctypes.c_int
        L.hackrf_set_sample_rate.argtypes = [ctypes.c_void_p, ctypes.c_double]
        L.hackrf_set_sample_rate.restype = ctypes.c_int
        L.hackrf_set_freq.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        L.hackrf_set_freq.restype = ctypes.c_int
        L.hackrf_set_amp_enable.argtypes = [ctypes.c_void_p, ctypes.c_uint8]
        L.hackrf_set_amp_enable.restype = ctypes.c_int
        L.hackrf_set_lna_gain.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        L.hackrf_set_lna_gain.restype = ctypes.c_int
        L.hackrf_set_vga_gain.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        L.hackrf_set_vga_gain.restype = ctypes.c_int
        if hasattr(L, "hackrf_set_baseband_filter_bandwidth"):
            L.hackrf_set_baseband_filter_bandwidth.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            L.hackrf_set_baseband_filter_bandwidth.restype = ctypes.c_int
        L.hackrf_start_rx.argtypes = [ctypes.c_void_p, RX_CALLBACK, ctypes.c_void_p]
        L.hackrf_start_rx.restype = ctypes.c_int
        L.hackrf_stop_rx.argtypes = [ctypes.c_void_p]
        L.hackrf_stop_rx.restype = ctypes.c_int
        L.hackrf_is_streaming.argtypes = [ctypes.c_void_p]
        L.hackrf_is_streaming.restype = ctypes.c_int
        if hasattr(L, "hackrf_error_name"):
            L.hackrf_error_name.argtypes = [ctypes.c_int]
            L.hackrf_error_name.restype = ctypes.c_char_p

    def errname(self, code):
        try:
            p = self.lib.hackrf_error_name(int(code))
            if p:
                return p.decode(errors="replace")
        except Exception:
            pass
        return f"error {code}"

    def check(self, code, what):
        if code != 0:
            raise RuntimeError(f"{what} failed: {self.errname(code)} ({code})")

    def connect(self):
        if self.opened:
            return
        self.check(self.lib.hackrf_init(), "hackrf_init")
        try:
            self.check(self.lib.hackrf_open(ctypes.byref(self.device)), "hackrf_open")
            self.opened = True
        except Exception:
            try:
                self.lib.hackrf_exit()
            except Exception:
                pass
            raise

    def configure(self, sample_rate_hz=None, frequency_hz=None, baseband_filter_hz=None,
                  lna_gain_db=None, vga_gain_db=None, rf_amp=None):
        if not self.opened:
            raise RuntimeError("HackRF is not connected")
        if self.streaming:
            raise RuntimeError("Stop HackRF streaming before changing sample rate")
        sample_rate_hz = float(sample_rate_hz if sample_rate_hz is not None else CFG["sample_rate_hz"])
        frequency_hz = int(frequency_hz if frequency_hz is not None else CFG["tuner_frequency_hz"])
        baseband_filter_hz = int(baseband_filter_hz if baseband_filter_hz is not None else CFG["baseband_filter_hz"])
        lna_gain_db = int(lna_gain_db if lna_gain_db is not None else CFG["lna_gain_db"])
        vga_gain_db = int(vga_gain_db if vga_gain_db is not None else CFG["vga_gain_db"])
        rf_amp = bool(CFG.get("rf_amp") if rf_amp is None else rf_amp)

        self.check(self.lib.hackrf_set_sample_rate(self.device, sample_rate_hz), "hackrf_set_sample_rate")
        self.check(self.lib.hackrf_set_freq(self.device, frequency_hz), "hackrf_set_freq")
        if hasattr(self.lib, "hackrf_set_baseband_filter_bandwidth"):
            self.check(
                self.lib.hackrf_set_baseband_filter_bandwidth(self.device, baseband_filter_hz),
                "hackrf_set_baseband_filter_bandwidth",
            )
        self.set_gains(lna_gain_db, vga_gain_db, rf_amp)
        self.drain_queue()

    def open(self, **kwargs):
        """Compatibility helper used by tests/older callers."""
        self.connect()
        self.configure(**kwargs)

    def set_freq(self, frequency_hz):
        self.check(self.lib.hackrf_set_freq(self.device, int(frequency_hz)), "hackrf_set_freq")
        self.drain_queue()

    def set_gains(self, lna_gain_db, vga_gain_db, rf_amp):
        self.check(self.lib.hackrf_set_amp_enable(self.device, 1 if rf_amp else 0), "hackrf_set_amp_enable")
        self.check(self.lib.hackrf_set_lna_gain(self.device, int(lna_gain_db)), "hackrf_set_lna_gain")
        self.check(self.lib.hackrf_set_vga_gain(self.device, int(vga_gain_db)), "hackrf_set_vga_gain")

    def drain_queue(self):
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                return

    def start(self):
        if self.streaming:
            return
        self.check(self.lib.hackrf_start_rx(self.device, self.callback, None), "hackrf_start_rx")
        self.streaming = True

    def stop(self):
        if not self.streaming:
            return
        self.check(self.lib.hackrf_stop_rx(self.device), "hackrf_stop_rx")
        self.streaming = False
        self.drain_queue()

    def _rx_callback(self, transfer_ptr):
        try:
            t = transfer_ptr.contents
            n = int(t.valid_length)
            if n <= 0:
                return 0
            data = ctypes.string_at(t.buffer, n)
            try:
                self.q.put_nowait(data)
            except queue.Full:
                with state_lock:
                    status["dropped_usb_chunks"] += 1
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.q.put_nowait(data)
                except queue.Full:
                    pass
            with state_lock:
                status["usb_chunks"] += 1
                status["usb_mib"] += n / (1024 * 1024)
            return 0
        except Exception:
            return 0

    def close(self):
        try:
            if self.streaming and self.opened:
                self.stop()
        except Exception:
            pass
        self.streaming = False
        try:
            if self.opened:
                self.lib.hackrf_close(self.device)
        except Exception:
            pass
        self.opened = False
        try:
            self.lib.hackrf_exit()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Mode S / ADS-B decode
# ---------------------------------------------------------------------------

def modes_crc_ok(msg: bytes) -> bool:
    x = int.from_bytes(msg, "big")
    nbits = len(msg) * 8
    for pos in range(nbits - 1, 23, -1):
        if x & (1 << pos):
            x ^= CRC_POLY << (pos - 24)
    return (x & 0xFFFFFF) == 0


def gray_to_int(value: int) -> int:
    value ^= value >> 8
    value ^= value >> 4
    value ^= value >> 2
    value ^= value >> 1
    return value


def decode_baro_altitude_12(ac12: int):
    """Decode the 12-bit ADS-B barometric altitude field to feet.

    Q=1 uses 25-ft increments. Q=0 uses Gillham/Gray code in 100-ft steps.
    A zero field means altitude unavailable.
    """
    ac12 &= 0x0FFF
    if ac12 == 0:
        return None

    q = (ac12 >> 4) & 1
    if q:
        n = ((ac12 & 0x0FE0) >> 1) | (ac12 & 0x000F)
        return n * 25 - 1000

    # ADS-B 12-bit field layout, MSB -> LSB:
    # C1 A1 C2 A2 C4 A4 B1 Q B2 D2 B4 D4
    def bit(lsb_index):
        return (ac12 >> lsb_index) & 1

    c1, a1, c2, a2 = bit(11), bit(10), bit(9), bit(8)
    c4, a4, b1 = bit(7), bit(6), bit(5)
    b2, d2, b4, d4 = bit(3), bit(2), bit(1), bit(0)

    gc500 = (
        (d2 << 7)
        | (d4 << 6)
        | (a1 << 5)
        | (a2 << 4)
        | (a4 << 3)
        | (b1 << 2)
        | (b2 << 1)
        | b4
    )
    gc100 = (c1 << 2) | (c2 << 1) | c4

    n500 = gray_to_int(gc500)
    n100 = gray_to_int(gc100)
    if n100 in (0, 5, 6):
        return None
    if n100 == 7:
        n100 = 5
    if n500 & 1:
        n100 = 6 - n100
    return n500 * 500 + n100 * 100 - 1300


def extract_alt12(msg: bytes) -> int:
    return (msg[5] << 4) | (msg[6] >> 4)


def cpr_nl(lat):
    lat = abs(float(lat))
    if lat < 1e-9:
        return 59
    if lat >= 87.0:
        return 1
    a = 1.0 - math.cos(math.pi / 30.0)
    b = math.cos(math.radians(lat)) ** 2
    x = clamp(1.0 - a / b, -1.0, 1.0)
    return int(math.floor(2.0 * math.pi / math.acos(x)))


def decode_global_cpr(even, odd):
    lat0, lon0, t0 = even
    lat1, lon1, t1 = odd
    yz0 = lat0 / 131072.0
    yz1 = lat1 / 131072.0
    j = math.floor(59.0 * yz0 - 60.0 * yz1 + 0.5)

    rlat0 = 6.0 * ((j % 60) + yz0)
    rlat1 = (360.0 / 59.0) * ((j % 59) + yz1)
    if rlat0 >= 270.0:
        rlat0 -= 360.0
    if rlat1 >= 270.0:
        rlat1 -= 360.0
    if not (-90 <= rlat0 <= 90 and -90 <= rlat1 <= 90):
        return None
    if cpr_nl(rlat0) != cpr_nl(rlat1):
        return None

    use_odd = t1 > t0
    lat = rlat1 if use_odd else rlat0
    nl = cpr_nl(lat)
    m = math.floor(
        lon0 * (nl - 1) / 131072.0 - lon1 * nl / 131072.0 + 0.5
    )
    ni = max(nl - 1, 1) if use_odd else max(nl, 1)
    lonfrac = lon1 / 131072.0 if use_odd else lon0 / 131072.0
    lon = (360.0 / ni) * ((m % ni) + lonfrac)
    if lon > 180.0:
        lon -= 360.0
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def decode_local_airborne_cpr(raw_lat, raw_lon, odd, ref_lat, ref_lon):
    """Decode one airborne CPR frame using a nearby reference (within ~180 NM)."""
    i = 1 if odd else 0
    cprlat = raw_lat / 131072.0
    cprlon = raw_lon / 131072.0
    dlat = 360.0 / (59 if i else 60)

    j = math.floor(ref_lat / dlat) + math.floor(
        0.5 + ((ref_lat % dlat) / dlat) - cprlat
    )
    lat = dlat * (j + cprlat)
    if lat >= 270:
        lat -= 360
    if not -90 <= lat <= 90:
        return None

    ni = max(cpr_nl(lat) - i, 1)
    dlon = 360.0 / ni
    m = math.floor(ref_lon / dlon) + math.floor(
        0.5 + ((ref_lon % dlon) / dlon) - cprlon
    )
    lon = dlon * (m + cprlon)
    if lon > 180:
        lon -= 360
    if lon < -180:
        lon += 360
    if haversine_nm(ref_lat, ref_lon, lat, lon) > 180.0:
        return None
    return lat, lon


def get_aircraft(icao):
    now = time.time()
    a = aircraft.get(icao)
    if a is None:
        a = {
            "hex": icao,
            "flight": "",
            "altitude_ft": None,
            "altitude_source": None,
            "baro_altitude_ft": None,
            "gnss_altitude_ft": None,
            "speed": None,
            "speed_type": None,
            "track": None,
            "track_source": None,
            "vert_rate": None,
            "vert_rate_source": None,
            "lat": None,
            "lon": None,
            "position_source": None,
            "messages": 0,
            "seen": now,
            "_baro_seen": 0.0,
            "_gnss_seen": 0.0,
            "_even": None,
            "_odd": None,
            "_trail": deque(maxlen=max(2, int(CFG.get("track_history_points", 24)))),
        }
        aircraft[icao] = a
    a["seen"] = now
    a["messages"] += 1
    return a


def refresh_primary_altitude(a, now):
    # Barometric altitude is the standard ATC/flight-level quantity and is
    # preferred when fresh. GNSS height remains visible separately.
    if a["baro_altitude_ft"] is not None and now - a["_baro_seen"] <= 30:
        a["altitude_ft"] = a["baro_altitude_ft"]
        a["altitude_source"] = "BARO"
    elif a["gnss_altitude_ft"] is not None and now - a["_gnss_seen"] <= 30:
        a["altitude_ft"] = a["gnss_altitude_ft"]
        a["altitude_source"] = "GNSS"


def record_position(a, pos, source):
    if not pos:
        return
    lat, lon = pos
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return

    # Reject impossible teleport jumps when a previous fix exists.
    if a["lat"] is not None and a["lon"] is not None:
        age = max(0.1, time.time() - a.get("_last_pos_time", time.time()))
        dist = haversine_nm(a["lat"], a["lon"], lat, lon)
        # 1200 kt + slack. This is deliberately generous, only killing obvious CPR ghosts.
        if dist > (1200.0 * age / 3600.0 + 8.0):
            return

    a["lat"], a["lon"] = round(lat, 6), round(lon, 6)
    a["position_source"] = source
    a["_last_pos_time"] = time.time()
    trail = a["_trail"]
    if not trail or haversine_nm(trail[-1][0], trail[-1][1], lat, lon) > 0.02:
        trail.append((round(lat, 6), round(lon, 6)))


def update_df17(msg):
    icao = msg[1:4].hex().upper()
    tc = msg[4] >> 3
    now = time.time()

    with state_lock:
        a = get_aircraft(icao)

        if 1 <= tc <= 4:
            idx = [
                msg[5] >> 2,
                ((msg[5] & 0x03) << 4) | (msg[6] >> 4),
                ((msg[6] & 0x0F) << 2) | (msg[7] >> 6),
                msg[7] & 0x3F,
                msg[8] >> 2,
                ((msg[8] & 0x03) << 4) | (msg[9] >> 4),
                ((msg[9] & 0x0F) << 2) | (msg[10] >> 6),
                msg[10] & 0x3F,
            ]
            flight = "".join(AIS_CHARSET[i] if i < len(AIS_CHARSET) else "?" for i in idx)
            flight = flight.replace("?", "").strip()
            if flight:
                a["flight"] = flight

        elif 9 <= tc <= 18 or 20 <= tc <= 22:
            ac12 = extract_alt12(msg)
            if 9 <= tc <= 18:
                alt = decode_baro_altitude_12(ac12)
                if alt is not None:
                    a["baro_altitude_ft"] = int(alt)
                    a["_baro_seen"] = now
            else:
                if ac12 != 0:
                    a["gnss_altitude_ft"] = int(round(ac12 * FT_PER_M))
                    a["_gnss_seen"] = now
            refresh_primary_altitude(a, now)

            odd = bool(msg[6] & 0x04)
            raw_lat = ((msg[6] & 0x03) << 15) | (msg[7] << 7) | (msg[8] >> 1)
            raw_lon = ((msg[8] & 0x01) << 16) | (msg[9] << 8) | msg[10]
            entry = (raw_lat, raw_lon, now)
            a["_odd" if odd else "_even"] = entry

            max_pair_age = float(CFG.get("position_pair_max_age_seconds", 10))
            pos = None
            if a["_even"] and a["_odd"]:
                if abs(a["_even"][2] - a["_odd"][2]) <= max_pair_age:
                    pos = decode_global_cpr(a["_even"], a["_odd"])
                    if pos:
                        record_position(a, pos, "GLOBAL_CPR")

            # Once we have any nearby reference, a single frame can update the
            # position between global even/odd pairs.
            ref = None
            if a["lat"] is not None and a["lon"] is not None:
                ref = (a["lat"], a["lon"])
            else:
                ref = receiver_reference()
            if ref:
                local = decode_local_airborne_cpr(raw_lat, raw_lon, odd, ref[0], ref[1])
                if local:
                    record_position(a, local, "LOCAL_CPR")

        elif tc == 19:
            subtype = msg[4] & 0x07
            factor = 4 if subtype in (2, 4) else 1

            if subtype in (1, 2):
                ew_raw = ((msg[5] & 0x03) << 8) | msg[6]
                ns_raw = ((msg[7] & 0x7F) << 3) | ((msg[8] & 0xE0) >> 5)
                if ew_raw and ns_raw:
                    ew = (ew_raw - 1) * factor
                    ns = (ns_raw - 1) * factor
                    if msg[5] & 0x04:
                        ew = -ew
                    if msg[7] & 0x80:
                        ns = -ns
                    a["speed"] = int(round(math.hypot(ew, ns)))
                    a["speed_type"] = "GS"
                    a["track"] = round((math.degrees(math.atan2(ew, ns)) + 360.0) % 360.0, 1)
                    a["track_source"] = "TRUE_TRACK"

            elif subtype in (3, 4):
                heading_valid = bool(msg[5] & 0x04)
                heading_raw = ((msg[5] & 0x03) << 8) | msg[6]
                airspeed_type = "TAS" if (msg[7] & 0x80) else "IAS"
                as_raw = ((msg[7] & 0x7F) << 3) | ((msg[8] & 0xE0) >> 5)
                if heading_valid:
                    a["track"] = round(heading_raw * 360.0 / 1024.0, 1)
                    a["track_source"] = "MAG_HEADING"
                if as_raw:
                    a["speed"] = int((as_raw - 1) * factor)
                    a["speed_type"] = airspeed_type

            # Vertical rate is common to all velocity subtypes.
            vr_source_baro = bool(msg[8] & 0x10)
            vr_raw = ((msg[8] & 0x07) << 6) | ((msg[9] & 0xFC) >> 2)
            if vr_raw:
                vr = (vr_raw - 1) * 64
                if msg[8] & 0x08:
                    vr = -vr
                a["vert_rate"] = int(vr)
                a["vert_rate_source"] = "BARO" if vr_source_baro else "GNSS"


def update_rf_metrics(vals):
    if vals.size < 2:
        return
    sample = vals[: min(vals.size, 65536)]
    p = sample.astype(np.float64) ** 2
    mean_p = float(np.mean(p))
    dbfs = 10.0 * math.log10(max(mean_p, 1e-12) / (127.0 * 127.0))
    clip = float(np.mean(np.abs(sample) >= 124) * 100.0)
    with state_lock:
        status["rf_dbfs"] = round(dbfs, 1)
        status["clip_percent"] = round(clip, 2)


def decode_candidate_4msps(mag, j):
    need = 32 + 112 * 4
    for offset in (-2, -1, 0, 1, 2):
        jj = int(j) + offset
        if jj < 0 or jj + need >= len(mag):
            continue
        data = mag[jj + 32 : jj + 32 + 112 * 4]
        if len(data) != 112 * 4:
            continue
        sym = data.reshape(112, 4)
        first = sym[:, :2].sum(axis=1)
        second = sym[:, 2:].sum(axis=1)
        bits = (first > second).astype(np.uint8)
        msg = np.packbits(bits, bitorder="big").tobytes()
        if (msg[0] >> 3) == 17 and modes_crc_ok(msg):
            return msg
    return None


def find_messages_4msps(raw):
    iq = np.frombuffer(raw, dtype=np.int8)
    if iq.size < 1000:
        return []
    if iq.size & 1:
        iq = iq[:-1]

    vals16 = iq.astype(np.int16, copy=False)
    update_rf_metrics(vals16)
    i = vals16[0::2].astype(np.int32, copy=False)
    q = vals16[1::2].astype(np.int32, copy=False)
    mag = i * i + q * q

    needed = 32 + 112 * 4
    n = len(mag) - needed - 2
    if n <= 0:
        return []

    low_offsets = (
        2, 3, 6, 7, 8, 9, 10, 11, 12, 13, 16, 17,
        20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31,
    )
    low_sum = np.zeros(n, dtype=np.int64)
    for o in low_offsets:
        low_sum += mag[o : n + o]
    low_mean = low_sum / float(len(low_offsets))
    pair_noise = low_mean * 2.0

    p0 = mag[0:n] + mag[1 : n + 1]
    p1 = mag[4 : n + 4] + mag[5 : n + 5]
    p2 = mag[14 : n + 14] + mag[15 : n + 15]
    p3 = mag[18 : n + 18] + mag[19 : n + 19]
    cond = (
        (p0 > pair_noise * 1.85)
        & (p1 > pair_noise * 1.85)
        & (p2 > pair_noise * 1.85)
        & (p3 > pair_noise * 1.85)
    )

    candidates = np.flatnonzero(cond)
    now = time.time()
    with state_lock:
        status["preamble_candidates"] += int(candidates.size)
        preamble_windows.append((now, int(candidates.size)))
        while preamble_windows and preamble_windows[0][0] < now - 5:
            preamble_windows.popleft()
        total = sum(x[1] for x in preamble_windows)
        if preamble_windows:
            span = max(now - preamble_windows[0][0], 1.0)
            status["preambles_per_second"] = round(total / span, 1)

    out = []
    skip_until = -1
    for j in candidates:
        j = int(j)
        if j < skip_until:
            continue
        msg = decode_candidate_4msps(mag, j)
        if msg:
            out.append(msg)
            skip_until = j + needed
    return out


def clean_aircraft():
    now = time.time()
    local_stale = float(CFG.get("stale_seconds", 90))
    network_stale = float(CFG.get("network_adsb_stale_seconds", 30.0))
    for k in [
        k for k, v in aircraft.items()
        if now - float(v.get("seen", 0.0)) > (network_stale if v.get("data_provider") else local_stale)
    ]:
        aircraft.pop(k, None)


# ---------------------------------------------------------------------------
# Network ADS-B providers
# ---------------------------------------------------------------------------

class NetworkADSBError(RuntimeError):
    pass


def number_or_none(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def altitude_or_none(value):
    if isinstance(value, str) and value.strip().lower() == "ground":
        return 0
    value = number_or_none(value)
    return int(round(value)) if value is not None else None


def adsb_exchange_api_key():
    return (
        os.environ.get("ADSBX_API_KEY", "").strip()
        or os.environ.get("ADSB_EXCHANGE_API_KEY", "").strip()
        or str(CFG.get("adsb_exchange_api_key", "")).strip()
    )


def normalize_network_aircraft(raw, provider, now=None, previous=None):
    """Normalize readsb-style provider records into NighthawkRF's map schema."""
    if not isinstance(raw, dict):
        return None
    now = time.time() if now is None else float(now)
    hx = str(raw.get("hex") or raw.get("icao") or "").strip().upper()
    if not hx or len(hx) > 16:
        return None

    last_position = raw.get("lastPosition") or raw.get("last_position") or {}
    if not isinstance(last_position, dict):
        last_position = {}
    lat = number_or_none(raw.get("lat"))
    lon = number_or_none(raw.get("lon"))
    if lat is None:
        lat = number_or_none(last_position.get("lat"))
    if lon is None:
        lon = number_or_none(last_position.get("lon"))
    if lat is not None and not -90 <= lat <= 90:
        lat = None
    if lon is not None and not -180 <= lon <= 180:
        lon = None

    baro = altitude_or_none(raw.get("alt_baro"))
    geom = altitude_or_none(raw.get("alt_geom"))
    primary_alt = baro if baro is not None else geom
    speed = next((number_or_none(raw.get(k)) for k in ("gs", "tas", "ias") if number_or_none(raw.get(k)) is not None), None)
    track = next((number_or_none(raw.get(k)) for k in ("track", "true_heading", "mag_heading") if number_or_none(raw.get(k)) is not None), None)
    vert_rate = next((number_or_none(raw.get(k)) for k in ("baro_rate", "geom_rate") if number_or_none(raw.get(k)) is not None), None)
    seen_seconds = number_or_none(raw.get("seen"))
    seen_seconds = max(0.0, min(seen_seconds or 0.0, 600.0))

    source_type = str(raw.get("type") or "").strip().upper()
    if isinstance(raw.get("mlat"), list) and ("lat" in raw["mlat"] or "lon" in raw["mlat"]):
        position_source = "MLAT"
    elif isinstance(raw.get("tisb"), list) and ("lat" in raw["tisb"] or "lon" in raw["tisb"]):
        position_source = "TIS-B"
    else:
        position_source = source_type or ("ADSB.LOL" if provider == "adsb_lol" else "ADSBX")

    trail = deque(maxlen=max(2, int(CFG.get("track_history_points", 24))))
    if previous:
        trail.extend(previous.get("_trail", ()))
    if lat is not None and lon is not None:
        if not trail or haversine_nm(trail[-1][0], trail[-1][1], lat, lon) > 0.02:
            trail.append((round(lat, 6), round(lon, 6)))

    messages = raw.get("messages", 1)
    try:
        messages = max(1, int(messages))
    except (TypeError, ValueError):
        messages = 1
    flight = str(raw.get("flight") or raw.get("callsign") or "").strip()
    return {
        "hex": hx,
        "flight": flight,
        "registration": str(raw.get("r") or raw.get("registration") or "").strip(),
        "aircraft_type": str(raw.get("t") or raw.get("aircraft_type") or "").strip(),
        "squawk": str(raw.get("squawk") or "").strip(),
        "emergency": str(raw.get("emergency") or "").strip(),
        "category": str(raw.get("category") or "").strip(),
        "data_provider": provider,
        "altitude_ft": primary_alt,
        "altitude_source": "BARO" if baro is not None else ("GNSS" if geom is not None else None),
        "baro_altitude_ft": baro,
        "gnss_altitude_ft": geom,
        "speed": speed,
        "speed_type": "GS" if number_or_none(raw.get("gs")) is not None else ("TAS" if number_or_none(raw.get("tas")) is not None else "IAS"),
        "track": track,
        "track_source": "TRUE_TRACK" if number_or_none(raw.get("track")) is not None else "HEADING",
        "vert_rate": vert_rate,
        "vert_rate_source": "BARO" if number_or_none(raw.get("baro_rate")) is not None else "GEOM",
        "lat": round(lat, 6) if lat is not None else None,
        "lon": round(lon, 6) if lon is not None else None,
        "position_source": position_source,
        "messages": messages,
        "seen": now - seen_seconds,
        "_baro_seen": now if baro is not None else 0.0,
        "_gnss_seen": now if geom is not None else 0.0,
        "_even": None,
        "_odd": None,
        "_trail": trail,
    }


def build_network_adsb_request(provider, lat, lon, radius_nm):
    lat = float(lat)
    lon = float(lon)
    radius_nm = int(round(clamp(float(radius_nm), 1, 250)))
    common_headers = {
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
        "User-Agent": "NighthawkRF/2.1",
    }
    if provider == "adsb_lol":
        base = str(CFG.get("adsb_lol_base_url", "https://api.adsb.lol")).rstrip("/")
        url = f"{base}/v2/point/{lat:.5f}/{lon:.5f}/{radius_nm}"
    elif provider == "adsb_exchange":
        api_key = adsb_exchange_api_key()
        if not api_key:
            raise NetworkADSBError("ADS-B Exchange needs an API key. Set ADSBX_API_KEY or adsb_exchange_api_key in config.json.")
        base = str(CFG.get("adsb_exchange_base_url", "https://gateway.adsbexchange.com/api/aircraft/v2")).rstrip("/")
        url = f"{base}/lat/{lat:.5f}/lon/{lon:.5f}/dist/{radius_nm}"
        common_headers["x-api-key"] = api_key
    else:
        raise NetworkADSBError(f"Unknown ADS-B provider: {provider}")
    return Request(url, headers=common_headers, method="GET")


def fetch_network_adsb(provider, lat, lon, radius_nm):
    request = build_network_adsb_request(provider, lat, lon, radius_nm)
    timeout = clamp(float(CFG.get("network_adsb_timeout_seconds", 10.0)), 2.0, 30.0)
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read()
            if str(response.headers.get("Content-Encoding", "")).lower() == "gzip":
                body = gzip.decompress(body)
    except HTTPError as exc:
        if exc.code in (401, 402, 403):
            raise NetworkADSBError(f"{provider_label(provider)} rejected the API credentials (HTTP {exc.code}).") from exc
        if exc.code == 429:
            raise NetworkADSBError(f"{provider_label(provider)} rate limit reached (HTTP 429).") from exc
        raise NetworkADSBError(f"{provider_label(provider)} returned HTTP {exc.code}.") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise NetworkADSBError(f"{provider_label(provider)} connection failed: {reason}") from exc
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise NetworkADSBError(f"{provider_label(provider)} returned invalid JSON.") from exc
    records = payload.get("ac") if isinstance(payload, dict) else None
    if not isinstance(records, list):
        raise NetworkADSBError(f"{provider_label(provider)} response did not include an aircraft list.")
    return records


def provider_label(provider):
    return "ADSB.lol" if provider == "adsb_lol" else "ADS-B Exchange"


def install_network_aircraft(records, provider, now=None):
    now = time.time() if now is None else float(now)
    stale = clamp(float(CFG.get("network_adsb_stale_seconds", 30.0)), 5.0, 300.0)
    with state_lock:
        previous = dict(aircraft)
        merged = {
            hx: item for hx, item in previous.items()
            if now - float(item.get("seen", 0.0)) <= stale and item.get("data_provider") == provider
        }
        for raw in records:
            hx = str(raw.get("hex") or raw.get("icao") or "").strip().upper() if isinstance(raw, dict) else ""
            normalized = normalize_network_aircraft(raw, provider, now=now, previous=previous.get(hx))
            if normalized is not None:
                merged[normalized["hex"]] = normalized
        aircraft.clear()
        aircraft.update(merged)
        return len(merged)


def network_adsb_loop():
    last_logged_error = None
    last_logged_provider = None
    while not stop_event.is_set():
        started = time.monotonic()
        with state_lock:
            requested = control["adsb_provider"]
        lat, lon = network_map_reference()
        radius = clamp(float(CFG.get("network_adsb_radius_nm", 100)), 1.0, 250.0)
        choices = [requested]
        if requested == "auto":
            choices = ["adsb_exchange", "adsb_lol"] if adsb_exchange_api_key() else ["adsb_lol"]

        with state_lock:
            network_adsb_state.update({
                "requested_provider": requested,
                "state": "fetching",
                "last_attempt_at": time.time(),
                "center_lat": lat,
                "center_lon": lon,
                "radius_nm": radius,
            })

        errors = []
        success = False
        for provider in choices:
            try:
                records = fetch_network_adsb(provider, lat, lon, radius)
                now = time.time()
                count = install_network_aircraft(records, provider, now=now)
                latency = round((time.monotonic() - started) * 1000)
                with state_lock:
                    network_adsb_state.update({
                        "active_provider": provider,
                        "state": "live",
                        "last_error": "",
                        "last_success_at": now,
                        "last_latency_ms": latency,
                        "aircraft_received": count,
                    })
                if provider != last_logged_provider:
                    log_event("ADSB", f"{provider_label(provider)} live · {count} aircraft")
                    last_logged_provider = provider
                last_logged_error = None
                success = True
                break
            except NetworkADSBError as exc:
                errors.append(str(exc))

        if not success:
            message = " | ".join(errors) or "No network ADS-B provider is available."
            with state_lock:
                network_adsb_state.update({"state": "error", "last_error": message})
            if message != last_logged_error:
                log_event("ADSB", message)
                last_logged_error = message

        interval = clamp(float(CFG.get("network_adsb_poll_seconds", 3.0)), 1.0, 60.0)
        network_adsb_wake.wait(interval)
        network_adsb_wake.clear()


class AirbandProcessor:
    """Narrow-band AM demodulator for a selected civil or military airband channel.

    The HackRF is deliberately tuned above the selected frequency so its DC spur is
    kept away from the voice carrier. A complex mixer moves the selected channel to
    baseband, a streaming boxcar filter limits RF bandwidth, then envelope detection
    produces AM audio. No SciPy dependency is required.
    """

    def __init__(self):
        self.fs = int(CFG.get("airband_sample_rate_hz", 2_000_000))
        self.tuner_offset = int(CFG.get("airband_tuner_offset_hz", 250_000))
        self.audio_rate = int(CFG.get("airband_audio_rate_hz", 50_000))
        if self.fs % self.audio_rate != 0:
            raise RuntimeError("airband_sample_rate_hz must be an integer multiple of airband_audio_rate_hz")
        self.total_decim = self.fs // self.audio_rate
        if self.total_decim < 2:
            raise RuntimeError("airband sample rate must exceed audio rate")
        self.rf_decim = max(1, self.total_decim // 2)
        self.audio_decim = max(1, self.total_decim // self.rf_decim)
        if self.rf_decim * self.audio_decim != self.total_decim:
            self.rf_decim = self.total_decim
            self.audio_decim = 1

        self.rf_boxcar = int(CFG.get("airband_rf_boxcar", 128))
        self.audio_boxcar = int(CFG.get("airband_audio_boxcar", 10))
        self.mix_phase = 0.0
        self.rf_tail = np.zeros(max(0, self.rf_boxcar - 1), dtype=np.complex64)
        self.audio_tail = np.zeros(max(0, self.audio_boxcar - 1), dtype=np.float32)
        self.rf_decim_phase = 0
        self.audio_decim_phase = 0
        self.dc = None
        self.agc = 1.0
        self.metric_counter = 0

    @staticmethod
    def _moving_average(x, width, tail):
        if width <= 1:
            return x, tail
        ext = np.concatenate((tail, x)) if tail.size else x
        if ext.size < width:
            return np.zeros(0, dtype=x.dtype), ext
        cs = np.empty(ext.size + 1, dtype=np.complex128 if np.iscomplexobj(ext) else np.float64)
        cs[0] = 0
        np.cumsum(ext, out=cs[1:])
        y = (cs[width:] - cs[:-width]) / float(width)
        return y.astype(x.dtype, copy=False), ext[-(width - 1):].copy()

    @staticmethod
    def _decimate(x, factor, phase):
        if factor <= 1:
            return x, 0
        start = (-phase) % factor
        y = x[start::factor]
        return y, (phase + len(x)) % factor

    def process(self, raw, frequency_hz, squelch_db, monitor_open=False):
        iq = np.frombuffer(raw, dtype=np.int8)
        if iq.size < 2048:
            return None
        if iq.size & 1:
            iq = iq[:-1]
        vals = iq.astype(np.float32, copy=False)
        i = vals[0::2]
        q = vals[1::2]
        x = i + 1j * q

        # Selected carrier is tuner_offset below the HackRF center. Mix it to DC.
        step = 2.0 * math.pi * self.tuner_offset / self.fs
        n = np.arange(x.size, dtype=np.float64)
        rot = np.exp(1j * (self.mix_phase + step * n)).astype(np.complex64)
        self.mix_phase = float((self.mix_phase + step * x.size) % (2.0 * math.pi))
        mixed = x * rot

        chan, self.rf_tail = self._moving_average(mixed, self.rf_boxcar, self.rf_tail)
        chan_dec, self.rf_decim_phase = self._decimate(chan, self.rf_decim, self.rf_decim_phase)
        if chan_dec.size < 32:
            return None

        env = np.abs(chan_dec).astype(np.float32)
        mean_env = float(np.mean(env))
        if self.dc is None:
            self.dc = mean_env
        else:
            self.dc = self.dc * 0.94 + mean_env * 0.06
        audio = env - float(self.dc)
        audio, self.audio_tail = self._moving_average(audio, self.audio_boxcar, self.audio_tail)
        audio, self.audio_decim_phase = self._decimate(audio, self.audio_decim, self.audio_decim_phase)
        if audio.size == 0:
            return None

        raw_power = float(np.mean(np.abs(x) ** 2)) + 1e-9
        chan_power = float(np.mean(np.abs(chan) ** 2)) + 1e-9
        # Boxcar ENBW is approximately fs / width. This creates a useful
        # channel-to-noise estimate without a heavyweight DSP dependency.
        expected_noise = raw_power / max(float(self.rf_boxcar), 1.0)
        snr_db = 10.0 * math.log10(max(chan_power / expected_noise, 1e-12))
        signal_dbfs = 10.0 * math.log10(max(chan_power / (2.0 * 127.0 * 127.0), 1e-12))
        signal_open = bool(snr_db >= float(squelch_db))
        squelch_open = bool(monitor_open or signal_open)

        if squelch_open:
            rms = float(np.sqrt(np.mean(audio.astype(np.float64) ** 2))) + 1e-6
            target = 5500.0
            desired = clamp(target / rms, 0.2, 120.0)
            self.agc = self.agc * 0.85 + desired * 0.15
            out = np.clip(audio * self.agc, -30000, 30000).astype('<i2')
        else:
            out = np.zeros(audio.size, dtype='<i2')

        spectrum = None
        self.metric_counter += 1
        if self.metric_counter % 3 == 0 and mixed.size >= 4096:
            nfft = min(16384, 1 << int(math.floor(math.log2(mixed.size))))
            z = mixed[-nfft:].astype(np.complex128)
            z *= np.hanning(nfft)
            spec = np.fft.fftshift(np.fft.fft(z))
            pwr = 20.0 * np.log10(np.maximum(np.abs(spec) / max(nfft * 127.0, 1.0), 1e-8))
            freqs = np.fft.fftshift(np.fft.fftfreq(nfft, d=1.0 / self.fs))
            mask = (freqs >= -100_000) & (freqs <= 100_000)
            psel = pwr[mask]
            if psel.size:
                bins = 160
                idx = np.linspace(0, psel.size - 1, bins).astype(int)
                spectrum = np.round(psel[idx], 1).tolist()

        wf = out.astype(np.float32)
        if wf.size:
            stride = max(1, wf.size // 120)
            wf = wf[::stride][:120] / 30000.0
            waveform = np.clip(wf, -1.0, 1.0).round(3).tolist()
        else:
            waveform = []

        return {
            "pcm": out.tobytes(),
            "signal_dbfs": round(signal_dbfs, 1),
            "snr_db": round(snr_db, 1),
            "squelch_open": squelch_open,
            "signal_open": signal_open,
            "monitor_open": bool(monitor_open),
            "spectrum_db": spectrum,
            "waveform": waveform,
        }


def airband_tuner_frequency(selected_hz):
    return int(selected_hz) + int(CFG.get("airband_tuner_offset_hz", 250_000))


def set_control(payload):
    if not isinstance(payload, dict):
        raise ValueError("Control payload must be a JSON object")
    action = str(payload.get("action", "")).strip().lower()
    persist = False

    def request_mode_locked(mode):
        if mode != "airband":
            raise ValueError("Local 1090 MHz mode is disabled in v2.1; the map uses network ADS-B while HackRF stays on airband AM")
        if control["mode"] == mode:
            return
        control["mode"] = mode
        control["generation"] += 1
        control["transition"] = "switching"
        status["target_mission"] = mode
        status["transition"] = "switching"
        log_event("MODE", "Airband AM requested")

    with state_lock:
        if action == "set_mode":
            mode = str(payload.get("mode", "")).lower()
            if mode != "airband":
                raise ValueError("mode must be airband; network ADS-B runs continuously")
            request_mode_locked(mode)
            persist = True
        elif action == "adsb_provider":
            provider = str(payload.get("provider", "")).strip().lower()
            if provider not in ADSB_PROVIDERS:
                raise ValueError("provider must be auto, adsb_lol, or adsb_exchange")
            control["adsb_provider"] = provider
            network_adsb_state["requested_provider"] = provider
            network_adsb_state["state"] = "switching"
            network_adsb_state["last_error"] = ""
            persist = True
            network_adsb_wake.set()
            log_event("ADSB", f"Provider set to {'Automatic' if provider == 'auto' else provider_label(provider)}")
        elif action == "refresh_adsb":
            network_adsb_wake.set()
        elif action == "tune":
            hz = int(payload.get("frequency_hz", 0))
            if not valid_airband_hz(hz):
                raise ValueError("AM aviation frequency must be 108-137 or 225-400 MHz")
            request_mode_locked("airband")
            control["scan_enabled"] = False
            if control["airband_frequency_hz"] != hz:
                control["airband_frequency_hz"] = hz
                control["tune_revision"] += 1
                control["scan_last_tune"] = time.time()
                ch = current_channel()
                airband_state["channel_id"] = ch["id"] if ch else None
                log_event("TUNE", f"{hz / 1e6:.3f} MHz")
        elif action == "scan":
            enabled = bool(payload.get("enabled", False))
            if enabled and not AIRBAND_PRESETS:
                raise ValueError("Add at least one saved channel before scanning")
            request_mode_locked("airband")
            control["scan_enabled"] = enabled
            if enabled:
                current = current_channel()
                index = next((i for i, ch in enumerate(AIRBAND_PRESETS) if current and ch["id"] == current["id"]), 0)
                select_channel_locked(index, "SCAN")
                log_event("SCAN", f"Started · {len(AIRBAND_PRESETS)} channels")
            else:
                log_event("SCAN", "Stopped")
        elif action == "next_channel":
            if not AIRBAND_PRESETS:
                raise ValueError("No saved channels")
            request_mode_locked("airband")
            select_channel_locked(control["scan_index"] + 1, "TUNE")
        elif action == "squelch":
            value = float(payload.get("squelch_db"))
            control["squelch_db"] = round(clamp(value, -5.0, 30.0), 1)
            persist = True
        elif action == "monitor":
            enabled = bool(payload.get("enabled", False))
            if control["monitor_open"] != enabled:
                control["monitor_open"] = enabled
                log_event("AUDIO", "Unsquelched monitor ON" if enabled else "Unsquelched monitor OFF")
        elif action == "radio_settings":
            lna = int(round(clamp(float(payload.get("lna_gain_db", control["airband_lna_gain_db"])), 0, 40) / 8) * 8)
            vga = int(round(clamp(float(payload.get("vga_gain_db", control["airband_vga_gain_db"])), 0, 62) / 2) * 2)
            amp = bool(payload.get("rf_amp", control["airband_rf_amp"]))
            control["airband_lna_gain_db"] = lna
            control["airband_vga_gain_db"] = vga
            control["airband_rf_amp"] = amp
            control["settings_revision"] += 1
            persist = True
            log_event("GAIN", f"LNA {lna} dB · VGA {vga} dB · AMP {'ON' if amp else 'OFF'}")
        elif action == "add_channel":
            hz = int(payload.get("frequency_hz", 0))
            if not valid_airband_hz(hz):
                raise ValueError("AM aviation frequency must be 108-137 or 225-400 MHz")
            name = str(payload.get("name") or f"{hz / 1e6:.3f} MHz").strip()[:80]
            group = str(payload.get("group") or "CUSTOM").strip().upper()[:24]
            if any(ch["frequency_hz"] == hz and ch["name"].lower() == name.lower() for ch in AIRBAND_PRESETS):
                raise ValueError("That saved channel already exists")
            ch = normalize_channels([{"name": name, "frequency_hz": hz, "group": group}])[0]
            base_id = ch["id"]
            suffix = 2
            while any(existing["id"] == ch["id"] for existing in AIRBAND_PRESETS):
                ch["id"] = f"{base_id}-{suffix}"
                suffix += 1
            AIRBAND_PRESETS.append(ch)
            persist = True
            log_event("BANK", f"Added {name} · {hz / 1e6:.3f} MHz")
        elif action == "delete_channel":
            cid = str(payload.get("id", ""))
            index = next((i for i, ch in enumerate(AIRBAND_PRESETS) if ch["id"] == cid), None)
            if index is None:
                raise ValueError("Saved channel not found")
            removed = AIRBAND_PRESETS.pop(index)
            control["scan_index"] = min(control["scan_index"], max(0, len(AIRBAND_PRESETS) - 1))
            if removed["frequency_hz"] == control["airband_frequency_hz"] and AIRBAND_PRESETS:
                select_channel_locked(control["scan_index"], "TUNE")
            if not AIRBAND_PRESETS:
                control["scan_enabled"] = False
                airband_state["channel_id"] = None
            persist = True
            log_event("BANK", f"Removed {removed['name']}")
        elif action == "location":
            lat = float(payload.get("lat"))
            lon = float(payload.get("lon"))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Invalid receiver coordinates")
            CFG["receiver_lat"] = lat
            CFG["receiver_lon"] = lon
            CFG["map_center_lat"] = lat
            CFG["map_center_lon"] = lon
            persist = True
            network_adsb_wake.set()
            log_event("SITE", f"Receiver location {lat:.5f}, {lon:.5f}")
        else:
            raise ValueError("Unknown control action")
    if persist:
        save_config()
    return snapshot()


def receiver_loop():
    while not stop_event.is_set():
        radio = None
        try:
            switch_started = time.monotonic()
            with state_lock:
                status["receiver"] = "connecting"
                status["last_error"] = ""
                status["hardware"] = "opening HackRF"
                status["transition"] = "connecting"
            radio = HackRF()
            radio.connect()
            with state_lock:
                status["hardware"] = "HackRF connected"
                status["libhackrf_path"] = str(radio.dll_path)

            while not stop_event.is_set():
                with state_lock:
                    mode = control["mode"]
                    generation = control["generation"]
                    selected_hz = int(control["airband_frequency_hz"])
                    tune_revision = control["tune_revision"]
                    settings_revision = control["settings_revision"]
                    control["transition"] = "switching"
                    status["receiver"] = "switching"
                    status["target_mission"] = mode
                    status["transition"] = "switching"
                switch_started = time.monotonic()
                radio.stop()

                if mode == "adsb":
                    radio.configure(
                        sample_rate_hz=CFG["sample_rate_hz"],
                        frequency_hz=CFG["tuner_frequency_hz"],
                        baseband_filter_hz=CFG["baseband_filter_hz"],
                        lna_gain_db=CFG["lna_gain_db"],
                        vga_gain_db=CFG["vga_gain_db"],
                        rf_amp=CFG.get("rf_amp", False),
                    )
                    processor = None
                    tuner_hz = int(CFG["tuner_frequency_hz"])
                else:
                    tuner_hz = airband_tuner_frequency(selected_hz)
                    radio.configure(
                        sample_rate_hz=CFG.get("airband_sample_rate_hz", 2_000_000),
                        frequency_hz=tuner_hz,
                        baseband_filter_hz=CFG.get("airband_baseband_filter_hz", 1_750_000),
                        lna_gain_db=control["airband_lna_gain_db"],
                        vga_gain_db=control["airband_vga_gain_db"],
                        rf_amp=control["airband_rf_amp"],
                    )
                    processor = AirbandProcessor()

                radio.start()
                with state_lock:
                    control["active_mode"] = mode
                    control["transition"] = "ready"
                    status["receiver"] = "receiving"
                    status["mission"] = mode
                    status["target_mission"] = mode
                    status["transition"] = "ready"
                    status["tuned_frequency_hz"] = tuner_hz
                    status["last_switch_ms"] = round((time.monotonic() - switch_started) * 1000)
                    if mode == "airband":
                        airband_state["frequency_hz"] = selected_hz
                log_event("RX", f"{mode.upper()} live · switch {status['last_switch_ms']} ms")

                last_data = time.time()
                tail = b""
                overlap = 2048
                last_squelch = None
                recent_messages = {}

                while not stop_event.is_set():
                    with state_lock:
                        if generation != control["generation"] or mode != control["mode"]:
                            break
                        squelch_db = float(control["squelch_db"])
                        monitor_open = bool(control["monitor_open"])
                        selected_hz = int(control["airband_frequency_hz"])
                        next_tune_revision = control["tune_revision"]
                        next_settings_revision = control["settings_revision"]

                    if mode == "airband" and next_tune_revision != tune_revision:
                        tuner_hz = airband_tuner_frequency(selected_hz)
                        radio.set_freq(tuner_hz)
                        processor = AirbandProcessor()
                        tune_revision = next_tune_revision
                        last_data = time.time()
                        last_squelch = None
                        with state_lock:
                            status["tuned_frequency_hz"] = tuner_hz
                            airband_state["frequency_hz"] = selected_hz

                    if mode == "airband" and next_settings_revision != settings_revision:
                        with state_lock:
                            gains = (
                                control["airband_lna_gain_db"],
                                control["airband_vga_gain_db"],
                                control["airband_rf_amp"],
                            )
                        radio.set_gains(*gains)
                        settings_revision = next_settings_revision

                    try:
                        chunk = radio.q.get(timeout=0.5)
                        last_data = time.time()
                    except queue.Empty:
                        if time.time() - last_data > float(CFG.get("no_data_timeout_seconds", 4)):
                            raise RuntimeError("No USB IQ data. Put the PortaPack in HackRF Mode, reconnect USB, and close other SDR apps.")
                        continue

                    if mode == "adsb":
                        raw = tail + chunk
                        tail = raw[-overlap:]
                        now = time.time()
                        for msg in find_messages_4msps(raw):
                            if now - recent_messages.get(msg, 0.0) < 0.08:
                                continue
                            recent_messages[msg] = now
                            update_df17(msg)
                            with state_lock:
                                status["valid_messages"] += 1
                                message_times.append(now)
                                while message_times and message_times[0] < now - 60:
                                    message_times.popleft()
                                clean_aircraft()
                        if len(recent_messages) > 512:
                            recent_messages = {k: v for k, v in recent_messages.items() if now - v < 1.0}
                    else:
                        vals = np.frombuffer(chunk, dtype=np.int8).astype(np.int16, copy=False)
                        update_rf_metrics(vals)
                        result = processor.process(chunk, selected_hz, squelch_db, monitor_open=monitor_open)
                        if result:
                            audio_hub.publish(result["pcm"])
                            now = time.time()
                            with state_lock:
                                airband_state["frequency_hz"] = selected_hz
                                airband_state["signal_dbfs"] = result["signal_dbfs"]
                                airband_state["snr_db"] = result["snr_db"]
                                airband_state["squelch_open"] = result["squelch_open"]
                                airband_state["signal_open"] = result["signal_open"]
                                if result["spectrum_db"] is not None:
                                    airband_state["spectrum_db"] = result["spectrum_db"]
                                airband_state["waveform"] = result["waveform"]
                                airband_state["last_audio_at"] = now
                                airband_state["last_update"] = now
                            if last_squelch is None or last_squelch != result["squelch_open"]:
                                log_event("AUDIO", "Squelch OPEN" if result["squelch_open"] else "Squelch closed")
                                last_squelch = result["squelch_open"]
                            scanner_tick(now, result["signal_open"])

                    streaming = radio.lib.hackrf_is_streaming(radio.device)
                    if streaming <= 0:
                        raise RuntimeError(f"HackRF streaming stopped: {radio.errname(streaming)} ({streaming})")
        except Exception as e:
            with state_lock:
                status["receiver"] = "retrying"
                status["last_error"] = str(e)
                status["hardware"] = "disconnected"
                status["transition"] = "error"
                control["active_mode"] = None
                control["transition"] = "error"
            log_event("ERROR", str(e))
            stop_event.wait(2)
        finally:
            if radio:
                radio.close()


def snapshot():
    with state_lock:
        clean_aircraft()
        now = time.time()
        while message_times and message_times[0] < now - 60:
            message_times.popleft()

        min_messages = int(CFG.get("min_messages", 1))
        items = []
        for a in aircraft.values():
            if a["messages"] < min_messages:
                continue
            refresh_primary_altitude(a, now)
            d = {k: v for k, v in a.items() if not k.startswith("_")}
            d["trail"] = list(a["_trail"])
            d["seen"] = round(now - a["seen"], 1)
            if a["lat"] is not None and a["lon"] is not None:
                ref = receiver_reference()
                d["range_nm"] = round(haversine_nm(ref[0], ref[1], a["lat"], a["lon"]), 1) if ref else None
            else:
                d["range_nm"] = None
            items.append(d)

        items.sort(key=lambda x: (x["flight"] or x["hex"]))
        st = dict(status)
        st["messages_per_minute"] = len(message_times)
        st["aircraft_count"] = len(items)
        st["positioned_count"] = sum(1 for a in items if a["lat"] is not None and a["lon"] is not None)
        st["uptime_seconds"] = int(now - status["started"])
        st["receiver_lat"] = CFG.get("receiver_lat")
        st["receiver_lon"] = CFG.get("receiver_lon")
        st["map_center_lat"] = CFG.get("map_center_lat", 29.2)
        st["map_center_lon"] = CFG.get("map_center_lon", -81.05)
        st["map_zoom"] = CFG.get("map_zoom", 8)
        st["mission"] = control["active_mode"] or control["mode"]
        st["target_mission"] = control["mode"]
        st["transition"] = control["transition"]
        st["airband_audio_clients"] = audio_hub.clients

        ab = dict(airband_state)
        ab["frequency_hz"] = int(control["airband_frequency_hz"])
        ab["squelch_db"] = control["squelch_db"]
        ab["monitor_open"] = bool(control["monitor_open"])
        ab["mode"] = control["active_mode"] or control["mode"]
        ab["target_mode"] = control["mode"]
        ab["transition"] = control["transition"]
        ab["scan_enabled"] = bool(control["scan_enabled"])
        ab["scan_index"] = int(control["scan_index"])
        ab["scan_dwell_seconds"] = float(CFG.get("airband_scan_dwell_seconds", 0.9))
        ab["scan_hang_seconds"] = float(CFG.get("airband_scan_hang_seconds", 2.0))
        ab["lna_gain_db"] = int(control["airband_lna_gain_db"])
        ab["vga_gain_db"] = int(control["airband_vga_gain_db"])
        ab["rf_amp"] = bool(control["airband_rf_amp"])
        ab["presets"] = [dict(ch) for ch in AIRBAND_PRESETS]
        current = current_channel()
        ab["channel_id"] = current["id"] if current else None
        ab["channel_name"] = current["name"] if current else "Manual frequency"
        ab["hardware_note"] = "HackRF remains dedicated to airband AM while aircraft positions are refreshed independently from the selected network ADS-B provider."
        ab["events"] = [
            {"age": round(now - e["time"], 1), "kind": e["kind"], "text": e["text"]}
            for e in list(event_log)[:30]
        ]
        net = dict(network_adsb_state)
        net["requested_provider"] = control["adsb_provider"]
        net["requested_provider_label"] = "Automatic" if control["adsb_provider"] == "auto" else provider_label(control["adsb_provider"])
        net["active_provider_label"] = provider_label(net["active_provider"]) if net["active_provider"] else None
        net["api_key_configured"] = bool(adsb_exchange_api_key())
        net["poll_seconds"] = clamp(float(CFG.get("network_adsb_poll_seconds", 3.0)), 1.0, 60.0)
        net["last_success_age"] = round(now - net["last_success_at"], 1) if net["last_success_at"] else None
        return {"status": st, "aircraft": items, "airband": ab, "adsb": net}


def wav_stream_header(sample_rate):
    channels = 1
    bits = 16
    byte_rate = int(sample_rate) * channels * bits // 8
    block_align = channels * bits // 8
    data_size = 0x7FFF0000
    return struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + data_size, b'WAVE', b'fmt ', 16, 1, channels,
        int(sample_rate), byte_rate, block_align, bits, b'data', data_size
    )


INDEX = (BASE / "web" / "index.html").read_bytes()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def send_blob(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.send_blob(200, "text/html; charset=utf-8", INDEX)
        if path in ("/api", "/api/aircraft", "/data.json"):
            return self.send_blob(200, "application/json", json.dumps(snapshot(), separators=(",", ":")).encode())
        if path == "/api/airband/audio.wav":
            return self.stream_audio()
        if path == "/api/airband/audio.pcm":
            return self.stream_pcm()
        if path == "/healthz":
            return self.send_blob(200, "text/plain; charset=utf-8", b"ok")
        if path == "/favicon.ico":
            return self.send_blob(204, "image/x-icon", b"")
        return self.send_blob(404, "text/plain; charset=utf-8", b"Not found")

    def do_POST(self):
        path = urlparse(self.path).path
        if path != "/api/control":
            return self.send_blob(404, "application/json", b'{"error":"Not found"}')
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 16384:
                raise ValueError("Invalid request size")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            result = set_control(payload)
            body = json.dumps(result, separators=(",", ":")).encode()
            return self.send_blob(200, "application/json", body)
        except Exception as e:
            body = json.dumps({"error": str(e)}).encode()
            return self.send_blob(400, "application/json", body)

    def stream_audio(self):
        sample_rate = int(airband_state["audio_rate_hz"])
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(wav_stream_header(sample_rate))
            self.wfile.flush()
            with audio_hub.cv:
                audio_hub.clients += 1
                seq = audio_hub.seq
            silence = np.zeros(max(1, sample_rate // 10), dtype='<i2').tobytes()
            while not stop_event.is_set():
                with state_lock:
                    mode = control["mode"]
                if mode != "airband":
                    break
                chunks = audio_hub.wait_after(seq, timeout=0.75)
                if not chunks:
                    self.wfile.write(silence)
                    self.wfile.flush()
                    continue
                for seq_id, data in chunks:
                    self.wfile.write(data)
                    seq = seq_id
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with audio_hub.cv:
                audio_hub.clients = max(0, audio_hub.clients - 1)
            self.close_connection = True

    def stream_pcm(self):
        sample_rate = int(airband_state["audio_rate_hz"])
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("X-Nighthawk-Audio-Rate", str(sample_rate))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            with audio_hub.cv:
                audio_hub.clients += 1
                seq = audio_hub.seq
            silence = np.zeros(max(1, sample_rate // 20), dtype='<i2').tobytes()
            while not stop_event.is_set():
                with state_lock:
                    mode = control["mode"]
                if mode != "airband":
                    break
                chunks = audio_hub.wait_after(seq, timeout=0.35)
                if not chunks:
                    self.wfile.write(silence)
                    self.wfile.flush()
                    continue
                for seq_id, data in chunks:
                    self.wfile.write(data)
                    seq = seq_id
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with audio_hub.cv:
                audio_hub.clients = max(0, audio_hub.clients - 1)
            self.close_connection = True


def pick_server():
    start = int(CFG.get("http_port", 8090))
    for port in range(start, start + 10):
        try:
            return ThreadingHTTPServer(("127.0.0.1", port), Handler), port
        except OSError:
            pass
    raise RuntimeError(f"No free local port found from {start}-{start + 9}.")


def self_test():
    frames = [
        "8D4840D6202CC371C32CE0576098",
        "8D40621D58C382D690C8AC2863A7",
        "8D40621D58C386435CC412692AD6",
        "8D485020994409940838175B284F",
    ]
    if not all(modes_crc_ok(bytes.fromhex(x)) for x in frames):
        raise RuntimeError("Internal ADS-B CRC self-test failed.")

    # Known barometric altitude example: 38,000 ft.
    alt_msg = bytes.fromhex("8D40621D58C382D690C8AC2863A7")
    if decode_baro_altitude_12(extract_alt12(alt_msg)) != 38000:
        raise RuntimeError("Internal ADS-B altitude self-test failed.")

    pos = decode_global_cpr((93000, 51372, 1.0), (74158, 50194, 0.0))
    if not pos:
        raise RuntimeError("Internal CPR position self-test failed.")
    if abs(pos[0] - 52.2572021484) > 1e-5 or abs(pos[1] - 3.9193725586) > 1e-5:
        raise RuntimeError("Internal CPR coordinate self-test failed.")

    local = decode_local_airborne_cpr(93000, 51372, False, 52.258, 3.918)
    if not local or abs(local[0] - 52.2572021484) > 1e-4 or abs(local[1] - 3.9193725586) > 1e-4:
        raise RuntimeError("Internal local CPR self-test failed.")

    # Velocity known example: ~159 kt, 182.88 deg, -832 ft/min.
    test_state = aircraft.copy()
    aircraft.clear()
    try:
        update_df17(bytes.fromhex("8D485020994409940838175B284F"))
        a = next(iter(aircraft.values()))
        if a["speed"] != 159 or abs(a["track"] - 182.9) > 0.2 or a["vert_rate"] != -832:
            raise RuntimeError("Internal ADS-B velocity self-test failed.")
    finally:
        aircraft.clear()
        aircraft.update(test_state)

    # Synthetic 4 Msps RF-envelope test.
    msg = bytes.fromhex("8D4840D6202CC371C32CE0576098")
    bits = np.unpackbits(np.frombuffer(msg, dtype=np.uint8), bitorder="big")
    pre = np.zeros(32, dtype=np.float64)
    for start in (0, 4, 14, 18):
        pre[start : start + 2] = 1.0
    data = np.zeros(112 * 4, dtype=np.float64)
    for i, bitval in enumerate(bits):
        if bitval:
            data[i * 4 : i * 4 + 2] = 1.0
        else:
            data[i * 4 + 2 : i * 4 + 4] = 1.0
    wave = np.concatenate([pre, data])
    rng = np.random.default_rng(7)
    mag = rng.normal(10.0, 2.0, 5000) ** 2
    start = 1500
    mag[start : start + len(wave)] += wave * 5000.0

    needed = 32 + 112 * 4
    n = len(mag) - needed - 2
    low_offsets = (2, 3, 6, 7, 8, 9, 10, 11, 12, 13, 16, 17, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31)
    low_sum = np.zeros(n, dtype=np.float64)
    for o in low_offsets:
        low_sum += mag[o : n + o]
    low_mean = low_sum / len(low_offsets)
    pair_noise = low_mean * 2.0
    p0 = mag[0:n] + mag[1 : n + 1]
    p1 = mag[4 : n + 4] + mag[5 : n + 5]
    p2 = mag[14 : n + 14] + mag[15 : n + 15]
    p3 = mag[18 : n + 18] + mag[19 : n + 19]
    candidates = np.flatnonzero((p0 > pair_noise * 1.85) & (p1 > pair_noise * 1.85) & (p2 > pair_noise * 1.85) & (p3 > pair_noise * 1.85))
    found = any(decode_candidate_4msps(mag, int(j)) == msg for j in candidates)
    if not found:
        raise RuntimeError("Internal 4 Msps demodulator self-test failed.")



def airband_self_test():
    proc = AirbandProcessor()
    fs = proc.fs
    f_selected = 120_700_000
    offset = -proc.tuner_offset
    seconds = 0.12
    n = np.arange(int(fs * seconds), dtype=np.float64)
    # Synthetic AM voice-like carrier at the exact offset seen by the receiver.
    voice = 0.45 * np.sin(2 * np.pi * 1000.0 * n / fs)
    carrier = (55.0 * (1.0 + voice)) * np.exp(1j * 2 * np.pi * offset * n / fs)
    rng = np.random.default_rng(123)
    noise = rng.normal(0, 2.0, n.size) + 1j * rng.normal(0, 2.0, n.size)
    z = carrier + noise
    ii = np.clip(np.real(z), -127, 127).astype(np.int8)
    qq = np.clip(np.imag(z), -127, 127).astype(np.int8)
    raw = np.empty(ii.size * 2, dtype=np.int8)
    raw[0::2] = ii
    raw[1::2] = qq

    audio_parts = []
    result = None
    # Feed realistic-sized blocks to exercise phase/tail continuity.
    for start in range(0, raw.size, 262144):
        result = proc.process(raw[start:start + 262144].tobytes(), f_selected, 3.0)
        if result:
            audio_parts.append(np.frombuffer(result["pcm"], dtype='<i2'))
    if result is None or not result["squelch_open"]:
        raise RuntimeError("Internal airband AM/squelch self-test failed")
    if not audio_parts or sum(x.size for x in audio_parts) < 1000:
        raise RuntimeError("Internal airband audio stream self-test failed")
    audio = np.concatenate(audio_parts).astype(np.float64)
    if float(np.sqrt(np.mean(audio * audio))) < 300.0:
        raise RuntimeError("Internal airband audio level self-test failed")

    # Noise-only input should remain squelched at the default threshold.
    noise_proc = AirbandProcessor()
    noise_raw = rng.integers(-8, 9, size=262144, dtype=np.int8).tobytes()
    noise_result = noise_proc.process(noise_raw, f_selected, float(CFG.get("airband_squelch_db", 5.5)))
    if noise_result is None or noise_result["squelch_open"]:
        raise RuntimeError("Internal airband noise-squelch self-test failed")
    monitor_proc = AirbandProcessor()
    monitor_result = monitor_proc.process(noise_raw, f_selected, 30.0, monitor_open=True)
    if monitor_result is None or not monitor_result["squelch_open"]:
        raise RuntimeError("Internal airband monitor-bypass self-test failed")
    if audio.size > 2500:
        test_audio = audio[1000:] - np.mean(audio[1000:])
        spec = np.abs(np.fft.rfft(test_audio * np.hanning(test_audio.size)))
        freqs = np.fft.rfftfreq(test_audio.size, d=1.0 / proc.audio_rate)
        peak_hz = float(freqs[int(np.argmax(spec[1:]) + 1)])
        if not 900.0 <= peak_hz <= 1100.0:
            raise RuntimeError(f"Internal airband audio-frequency self-test failed: {peak_hz:.1f} Hz")
    return True


def seed_demo_aircraft():
    now = time.time()
    demo = [
        ("A1B2C3", "RIDDLE21", 29.235, -81.050, 3200, 105, 72, 0),
        ("A4D5E6", "DAL1842", 29.410, -81.240, 11600, 285, 154, -768),
        ("AC0FFE", "N527ER", 29.110, -81.015, 1800, 88, 246, 320),
        ("B00B1E", "JBU622", 29.540, -80.925, 17400, 330, 198, -1344),
        ("C0FFEE", "NIGHT6", 28.980, -81.230, 7600, 142, 18, 640),
    ]
    with state_lock:
        for hx, flight, lat, lon, alt, spd, trk, vr in demo:
            a = get_aircraft(hx)
            a["flight"] = flight
            a["baro_altitude_ft"] = alt
            a["_baro_seen"] = now
            a["altitude_ft"] = alt
            a["altitude_source"] = "BARO"
            a["speed"] = spd
            a["speed_type"] = "GS"
            a["track"] = trk
            a["track_source"] = "TRUE_TRACK"
            a["vert_rate"] = vr
            a["vert_rate_source"] = "BARO"
            a["lat"], a["lon"] = lat, lon
            a["position_source"] = "DEMO"
            a["seen"] = now
            a["messages"] = 50
            a["_trail"].append((lat - 0.025, lon - 0.02))
            a["_trail"].append((lat, lon))


def demo_loop():
    seed_demo_aircraft()
    phase = 0.0
    audio_phase = 0.0
    log_event("DEMO", "Simulated network traffic + HackRF airband active")
    with state_lock:
        network_adsb_state.update({
            "requested_provider": "auto",
            "active_provider": "adsb_lol",
            "state": "live",
            "last_error": "",
            "last_success_at": time.time(),
            "last_latency_ms": 12,
            "aircraft_received": len(aircraft),
            "center_lat": network_map_reference()[0],
            "center_lon": network_map_reference()[1],
        })
    while not stop_event.wait(0.1):
        phase += 0.05
        with state_lock:
            mode = "airband"
            control["mode"] = mode
            control["active_mode"] = mode
            control["transition"] = "ready"
            status["receiver"] = "demo"
            status["mission"] = mode
            status["target_mission"] = mode
            status["transition"] = "ready"
            status["hardware"] = "simulated HackRF"
            status["tuned_frequency_hz"] = airband_tuner_frequency(control["airband_frequency_hz"])
            status["rf_dbfs"] = -31.5 + 2.0 * math.sin(phase)
            status["clip_percent"] = 0.0
            status["usb_mib"] += 0.8
            now = time.time()
            network_adsb_state["last_success_at"] = now
            for a in aircraft.values():
                a["seen"] = now
                if a["lat"] is not None and a["track"] is not None:
                    rad = math.radians(a["track"])
                    a["lat"] += math.cos(rad) * 0.00005
                    a["lon"] += math.sin(rad) * 0.00006
            snr = 10.0 + 6.0 * math.sin(phase * 2.1)
            open_sq = bool(control["monitor_open"] or snr >= control["squelch_db"])
            airband_state["frequency_hz"] = control["airband_frequency_hz"]
            airband_state["signal_dbfs"] = round(-44 + snr, 1)
            airband_state["snr_db"] = round(snr, 1)
            airband_state["squelch_open"] = open_sq
            airband_state["spectrum_db"] = [round(-75 + 28 * math.exp(-((i - 80) / 10) ** 2) + 2 * math.sin(i * .31 + phase), 1) for i in range(160)]
            airband_state["waveform"] = [round(math.sin(i * .32 + phase) * (0.75 if open_sq else 0.05), 3) for i in range(120)]
            airband_state["last_update"] = now

        sr = int(airband_state["audio_rate_hz"])
        count = sr // 10
        x = np.arange(count, dtype=np.float64)
        tone = np.sin(audio_phase + 2 * np.pi * 900.0 * x / sr)
        audio_phase = float((audio_phase + 2 * np.pi * 900.0 * count / sr) % (2 * np.pi))
        level = 4500 if airband_state["squelch_open"] else 0
        audio_hub.publish((tone * level).astype('<i2').tobytes())
        scanner_tick(time.time(), bool(airband_state["squelch_open"] and not control["monitor_open"]))


def main():
    parser = argparse.ArgumentParser(description="NighthawkRF 2.1 network traffic + HackRF airband console")
    parser.add_argument("--demo", action="store_true", help="Run without HackRF using simulated traffic/audio")
    parser.add_argument("--self-test", action="store_true", help="Run internal tests and exit")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open the browser")
    args = parser.parse_args()

    print()
    print("=" * 72)
    print("       NIGHTHAWKRF 2.1 / NETWORK TRAFFIC + HACKRF AIRBAND")
    print("=" * 72)
    print("ADSB.lol / ADS-B Exchange map | continuous civil/military AM scanner")
    print("Receive-only.")
    print()

    self_test()
    airband_self_test()
    print("ADS-B normalization / decoder vectors + airband AM DSP tests: PASS")
    print()
    if args.self_test:
        return 0

    server, port = pick_server()
    url = f"http://127.0.0.1:{port}/"
    worker = demo_loop if args.demo else receiver_loop
    threading.Thread(target=worker, daemon=True).start()
    if not args.demo:
        threading.Thread(target=network_adsb_loop, daemon=True).start()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    print(f"Console: {url}")
    print("HackRF stays on airband AM. The aircraft map refreshes independently over the network.")
    print("Provider: Auto (ADSB.lol by default; ADS-B Exchange when a key is configured).")
    print("Leave this window open. Ctrl+C stops the console.")
    if receiver_reference() is None:
        print("Tip: set receiver_lat / receiver_lon in config.json to center the aircraft query on your location.")
    print()

    if CFG.get("open_browser", True) and not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    try:
        while not stop_event.wait(1):
            snap = snapshot()
            st = snap["status"]
            ab = snap["airband"]
            rf = "—" if st["rf_dbfs"] is None else f"{st['rf_dbfs']:.1f} dBFS"
            net = snap["adsb"]
            sig = "—" if ab["signal_dbfs"] is None else f"{ab['signal_dbfs']:.1f} dBFS"
            snr = "—" if ab["snr_db"] is None else f"{ab['snr_db']:.1f} dB"
            provider = net.get("active_provider_label") or net.get("requested_provider_label") or "network"
            line = (
                f"{st['receiver']:<10} | ATC {ab['frequency_hz']/1e6:7.3f} MHz | SIG {sig:<11} | SNR {snr:<9} | "
                f"SQ {'OPEN' if ab['squelch_open'] else 'CLOSED':<6} | {provider:<15} AC {st['aircraft_count']:<3}"
            )
            print("\r" + line[:150].ljust(150), end="", flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        print("\nStopping...")
        stop_event.set()
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
