"""Live sensor sampling: CPU, RAM, disks, network, GPU (NVML), temps.

All reads are non-blocking; rates are derived between samples and smoothed
with an EMA so the panel shows stable, readable numbers.
"""

from __future__ import annotations

import time
import threading
from pathlib import Path

import psutil

from .media import MediaMonitor

try:
    import pynvml
    _NVML = True
except Exception:
    _NVML = False


def _ema(prev: float | None, new: float, alpha: float = 0.35) -> float:
    return new if prev is None else prev + alpha * (new - prev)


def _fmt_rate(bps: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(bps) < 1000 or unit == "GB":
            return f"{bps:,.0f} {unit}/s" if unit == "B" else f"{bps:,.1f} {unit}/s"
        bps /= 1000
    return f"{bps:,.1f} GB/s"


def _decode(v) -> str:
    return v.decode(errors="replace") if isinstance(v, bytes) else str(v)


# ---------------------------------------------------------------------------
# GPU inventory (NVML) — the panel can watch ANY installed card, not just 0

_GPU_NAME_DROP = {"nvidia", "geforce", "rtx", "gtx", "titan", "quadro",
                  "tesla", "amd", "radeon"}

#: line keys that take a GPU index (`gpu_temp:1`), and their friendly suffix
GPU_KEYS = ("gpu_load", "gpu_temp", "gpu_power", "gpu_vram", "gpu_fan", "vram")
GPU_ROW_SUFFIX = {"gpu_load": "load", "gpu_temp": "", "gpu_power": "pwr",
                  "gpu_vram": "vram", "gpu_fan": "fan", "vram": "vram"}

_gpu_inventory: list[dict] | None = None


def gpu_short_name(name: str) -> str:
    """`NVIDIA GeForce RTX 4060 Ti` -> `4060 Ti` — a name that fits a card.

    Marketing prefixes dropped, model number + suffix (Ti/Super/X) kept.
    Anything unrecognized falls back to the original name.
    """
    parts = (name or "").split()
    keep = [p for p in parts if p.lower() not in _GPU_NAME_DROP]
    return " ".join(keep) if keep else (name or "").strip()


def gpu_devices() -> list[dict]:
    """Installed GPUs: [{'index', 'name', 'short'}] — cached, [] without NVML."""
    global _gpu_inventory
    if _gpu_inventory is not None:
        return _gpu_inventory
    out: list[dict] = []
    if _NVML:
        try:
            pynvml.nvmlInit()          # refcounted; idempotent next to a hub
            for i in range(pynvml.nvmlDeviceGetCount()):
                h = pynvml.nvmlDeviceGetHandleByIndex(i)
                nm = _decode(pynvml.nvmlDeviceGetName(h))
                out.append({"index": i, "name": nm, "short": gpu_short_name(nm)})
        except Exception:
            out = []
    _gpu_inventory = out
    return out


def split_gpu_key(key) -> tuple[str, int | None]:
    """`gpu_temp:1` -> ('gpu_temp', 1). Plain keys pass through (e.g. disk:/X)."""
    if isinstance(key, str) and ":" in key:
        base, _, tail = key.partition(":")
        if base in GPU_KEYS and tail.isdigit():
            return base, int(tail)
    return key, None


def _entry_gpu(entry, default: int | None = None) -> int | None:
    """GPU index a line watches: `gpu` field, `key:N` suffix, else `default`."""
    if isinstance(entry, dict) and entry.get("gpu") is not None:
        try:
            return int(entry["gpu"])
        except (TypeError, ValueError):
            return default
    _base, idx = split_gpu_key(_entry_key(entry))
    return default if idx is None else idx


def widget_gpu(widget, default: int = 0) -> int:
    """Which installed card a widget watches (`gpu = N`, default `default`)."""
    try:
        return max(0, int(widget.get("gpu", default)))
    except (TypeError, ValueError):
        return default


def gpu_get(s: dict, idx: int | None = 0) -> dict | None:
    """Per-GPU sample for `idx`, or None when that card has no data.

    Falls back to the legacy flat `gpu_*` keys (always index 0) for callers
    that hand in a hand-made sample dict with no `gpus` list.
    """
    try:
        idx = 0 if idx is None else int(idx)
    except (TypeError, ValueError):
        idx = 0
    gpus = s.get("gpus") or []
    for g in gpus:
        if g.get("index") == idx:
            return g
    if idx == 0 and any(k.startswith("gpu_") for k in s):
        nm = s.get("gpu_name", "")
        return {"index": 0, "name": nm, "short": gpu_short_name(nm),
                "load": s.get("gpu_load"), "temp": s.get("gpu_temp"),
                "power": s.get("gpu_power"), "fan": s.get("gpu_fan"),
                "vram_used": s.get("gpu_vram_used"),
                "vram_total": s.get("gpu_vram_total")}
    return None


def gauge_metrics(s: dict, sensor: str, gpu: int | None = 0):
    """(ring %, center value, center unit) for a gauge on `sensor`."""
    if sensor == "gpu":
        g = gpu_get(s, gpu) or {}
        return g.get("load"), g.get("temp"), "°C"
    if sensor == "ram":
        pct = s.get("ram_pct")
        return pct, pct, "%"
    return s.get(f"{sensor}_load"), s.get(f"{sensor}_temp"), "°C"


def _cpu_temp() -> float | None:
    try:
        temps = psutil.sensors_temperatures()
    except Exception:
        return None
    for src in ("k10temp", "zenpower", "coretemp", "cpu_thermal", "acpitz"):
        if src in temps:
            entries = temps[src]
            if entries:
                # prefer Tctl / Package / hottest
                best = max(entries, key=lambda e: e.current or 0)
                if best.current:
                    return float(best.current)
    return None


class SensorHub:
    def __init__(self) -> None:
        self._last_t: float | None = None
        self._net_last: tuple[float, float] | None = None
        self._io_last: tuple[float, float] | None = None
        self._smooth: dict[str, float] = {}
        self.media = MediaMonitor()      # threads start lazily via start_media()
        self.weather = None              # WeatherMonitor, via start_weather()
        self._temp_cache: float | None = None
        self._gpu_caches: dict[int, dict] = {}
        self._gpu_handles: dict[int, object] = {}
        self._gpu_names: dict[int, str] = {}
        self._vols_cache: dict = {}
        threading.Thread(target=self._slow_loop, daemon=True).start()
        psutil.cpu_percent(interval=None, percpu=True)  # prime
        self._gpu_ok = False
        if _NVML:
            try:
                pynvml.nvmlInit()
                for i in range(pynvml.nvmlDeviceGetCount()):
                    handle = pynvml.nvmlDeviceGetHandleByIndex(i)
                    self._gpu_handles[i] = handle
                    self._gpu_names[i] = _decode(pynvml.nvmlDeviceGetName(handle))
            except Exception:
                self._gpu_handles = {}
            self._gpu_ok = bool(self._gpu_handles)

    def close(self) -> None:
        if _NVML and self._gpu_ok:
            try:
                pynvml.nvmlShutdown()
            except Exception:
                pass

    # ---- sample ----------------------------------------------------------

    def start_media(self) -> None:
        """Start MPRIS + spectrum capture (call only when a media widget exists)."""
        self.media.start()

    def start_weather(self, lat=None, lon=None) -> None:
        """Start the weather poller (call only when the clock shows weather)."""
        from aio.weather import WeatherMonitor
        if self.weather is None:
            self.weather = WeatherMonitor(lat, lon)
        self.weather.start()

    @staticmethod
    def _read_gpu(handle) -> dict:
        """One raw NVML read of a single card (runs in the slow thread)."""
        util = pynvml.nvmlDeviceGetUtilizationRates(handle)
        mem = pynvml.nvmlDeviceGetMemoryInfo(handle)
        temp = pynvml.nvmlDeviceGetTemperature(handle, pynvml.NVML_TEMPERATURE_GPU)
        g = {"util": float(util.gpu), "temp": float(temp),
             "used": mem.used, "total": mem.total}
        try:
            g["power"] = pynvml.nvmlDeviceGetPowerUsage(handle) / 1000
        except Exception:
            pass
        try:
            g["fan"] = float(pynvml.nvmlDeviceGetFanSpeed(handle))
        except Exception:
            pass
        return g

    def _slow_loop(self) -> None:
        """Background refresh for sensors that can block (hwmon scans, NVML,
        USB volume stats). sample() only reads the caches — a stalled read
        here must never stall the render loop (a 1.2 s hwmon spike was
        killing the VU refresh rate)."""
        last_t = 0.0
        last_g = 0.0
        last_v = 0.0
        while True:
            now = time.monotonic()
            try:
                if now - last_t >= 1.0:
                    last_t = now
                    self._temp_cache = _cpu_temp()
            except Exception:
                pass
            try:
                if self._gpu_ok and now - last_g >= 0.5:
                    last_g = now
                    for i, handle in self._gpu_handles.items():
                        try:
                            self._gpu_caches[i] = self._read_gpu(handle)
                        except Exception:
                            continue      # a dead card must not kill the others
            except Exception:
                pass
            try:
                if now - last_v >= 2.0:
                    last_v = now
                    vols = {}
                    for mp in mounted_volumes():
                        try:
                            u = psutil.disk_usage(mp)
                        except Exception:
                            continue
                        vols[mp] = (u.used, u.total, u.percent)
                    self._vols_cache = vols
            except Exception:
                pass
            time.sleep(0.2)

    def sample(self) -> dict:
        now = time.monotonic()
        dt = (now - self._last_t) if self._last_t else 0.0
        self._last_t = now
        s: dict = {}

        # mounted volumes (/Volumes/* …) — cached by the slow thread
        s["volumes"] = self._vols_cache
        s["media"] = self.media.snapshot()
        s["weather"] = self.weather.snapshot() if self.weather else {}

        # CPU
        percpu = psutil.cpu_percent(interval=None, percpu=True)
        s["cpu_load"] = _ema(self._smooth.get("cpu_load"), sum(percpu) / len(percpu))
        self._smooth["cpu_load"] = s["cpu_load"]
        freq = psutil.cpu_freq()
        s["cpu_freq"] = (freq.current / 1000) if freq else None  # GHz
        t = self._temp_cache
        if t is not None:
            s["cpu_temp"] = _ema(self._smooth.get("cpu_temp"), t)
            self._smooth["cpu_temp"] = s["cpu_temp"]
        else:
            s["cpu_temp"] = self._smooth.get("cpu_temp")
        s["load1"] = psutil.getloadavg()[0]
        s["uptime"] = int(time.time() - psutil.boot_time())

        # RAM
        vm = psutil.virtual_memory()
        s["ram_used"] = vm.used
        s["ram_total"] = vm.total
        s["ram_pct"] = vm.percent

        # Network rates (all physical-ish interfaces, skip lo)
        counters = psutil.net_io_counters(pernic=True)
        sent = sum(n.bytes_sent for name, n in counters.items() if name != "lo")
        recv = sum(n.bytes_recv for name, n in counters.items() if name != "lo")
        if self._net_last and dt > 0:
            up = _ema(self._smooth.get("net_up"), max(0.0, (sent - self._net_last[0]) / dt))
            down = _ema(self._smooth.get("net_down"), max(0.0, (recv - self._net_last[1]) / dt))
            s["net_up_bps"], s["net_down_bps"] = up, down
            self._smooth["net_up"], self._smooth["net_down"] = up, down
        self._net_last = (sent, recv)

        # Disk I/O rates + root usage
        try:
            io = psutil.disk_io_counters()
            if io and self._io_last and dt > 0:
                r = _ema(self._smooth.get("io_r"), max(0.0, (io.read_bytes - self._io_last[0]) / dt))
                w = _ema(self._smooth.get("io_w"), max(0.0, (io.write_bytes - self._io_last[1]) / dt))
                s["io_read_bps"], s["io_write_bps"] = r, w
                self._smooth["io_r"], self._smooth["io_w"] = r, w
            if io:
                self._io_last = (io.read_bytes, io.write_bytes)
        except Exception:
            pass
        try:
            du = psutil.disk_usage("/")
            s["disk_root_used"], s["disk_root_total"], s["disk_root_pct"] = du.used, du.total, du.percent
        except Exception:
            pass

        # GPUs (NVML) — one entry per installed card, cached by the slow
        # thread (0.5 s cadence). Widgets pick a card by index.
        gpus: list[dict] = []
        for i in sorted(self._gpu_handles):
            g = self._gpu_caches.get(i)
            if not g:
                continue
            name = self._gpu_names.get(i, "")
            e = {"index": i, "name": name, "short": gpu_short_name(name)}
            for out, raw, smooth in (("load", "util", True), ("temp", "temp", True),
                                     ("power", "power", True), ("fan", "fan", False)):
                if raw not in g:
                    e[out] = None
                    continue
                if smooth:
                    k = f"gpu{i}_{out}"
                    e[out] = val = _ema(self._smooth.get(k), g[raw])
                    self._smooth[k] = val
                else:
                    e[out] = g[raw]
            e["vram_used"], e["vram_total"] = g["used"], g["total"]
            e["vram_pct"] = g["used"] / g["total"] * 100 if g["total"] else None
            gpus.append(e)
        s["gpus"] = gpus
        if gpus:
            # legacy flat keys = the lowest index (pre multi-GPU configs)
            g0 = gpus[0]
            s["gpu_load"], s["gpu_temp"] = g0["load"], g0["temp"]
            s["gpu_power"], s["gpu_fan"] = g0["power"], g0["fan"]
            s["gpu_vram_used"], s["gpu_vram_total"] = g0["vram_used"], g0["vram_total"]
            s["gpu_vram_pct"] = g0["vram_pct"]
            s["gpu_name"] = g0["name"]

        return s


# ---- row formatting for the stats widget ------------------------------

DATA_LABELS = {
    "cpu_temp": "CPU", "cpu_load": "CPU LOAD", "gpu_temp": "GPU",
    "gpu_load": "GPU LOAD", "gpu_power": "GPU POWER", "gpu_vram": "VRAM",
    "gpu_fan": "GPU FAN", "ram": "RAM",
    "net": "NET", "net_up": "NET ↑", "net_down": "NET ↓",
    "disk_io": "DISK I/O", "disk_root": "DISK", "uptime": "UPTIME",
    "load1": "LOAD",
}


_REAL_FSTYPES = {"ntfs3", "ntfs-3g", "fuseblk", "ext4", "btrfs", "xfs", "zfs",
                 "exfat", "vfat", "f2fs"}


def mounted_volumes() -> list[str]:
    """User-facing mounted partitions (/Volumes/*, /run/media/*); root excluded."""
    try:
        parts = psutil.disk_partitions(all=False)
    except Exception:
        return []
    out = []
    for p in parts:
        mp = p.mountpoint
        if mp == "/" or not mp.startswith(("/Volumes/", "/run/media/")):
            continue
        if p.fstype and p.fstype not in _REAL_FSTYPES:
            continue
        out.append(mp)
    return sorted(out)


def volume_label(mp: str) -> str:
    return (mp.rstrip("/").rsplit("/", 1)[-1] or mp).upper()


def _entry_key(entry):
    return entry.get("key") if isinstance(entry, dict) else entry


def _entry_label(entry) -> str:
    return (entry.get("label") or "").strip() if isinstance(entry, dict) else ""


def format_row(entry, s: dict, gpu: int | None = None) -> tuple[str, str] | None:
    """(label, value) for a line entry — str preset or {key, label} — or None.

    `gpu` is the default card a GPU line watches (the widget's own index);
    an entry overrides it with a `gpu = N` field or a `key:N` suffix.
    """
    key = _entry_key(entry)
    key, idx = split_gpu_key(key)
    custom = _entry_label(entry)
    row = _format_key(key, s, _entry_gpu(entry, gpu) if idx is None else idx)
    if row and custom:
        row = (custom, row[1])
    return row


def _gpu_label(g: dict | None, key: str, fallback: str) -> str:
    """Row label for a GPU line: the card's short name when known ('3090 temp')."""
    short = (g or {}).get("short") or ""
    if not short:
        return fallback
    return f"{short} {GPU_ROW_SUFFIX.get(key, '')}".strip().upper()


def _gpu_row(key: str, s: dict, gpu: int | None) -> tuple[str, str] | None:
    """One GPU stats line for card `gpu` (None when that card has no data)."""
    g = gpu_get(s, gpu) or {}
    if key == "gpu_temp":
        v = g.get("temp")
        return (_gpu_label(g, key, DATA_LABELS["gpu_temp"]),
                f"{v:.0f}°C" if v is not None else "—")
    if key == "gpu_load":
        v = g.get("load")
        return (_gpu_label(g, key, DATA_LABELS["gpu_load"]),
                f"{v:.0f}%" if v is not None else "—")
    if key == "gpu_power":
        v = g.get("power")
        return (_gpu_label(g, key, DATA_LABELS["gpu_power"]),
                f"{v:.0f} W" if v is not None else "—")
    if key == "gpu_fan":
        v = g.get("fan")
        return (_gpu_label(g, key, DATA_LABELS["gpu_fan"]),
                f"{v:.0f}%" if v is not None else "—")
    if key in ("gpu_vram", "vram"):
        total = g.get("vram_total")
        if not total:
            return None
        return (_gpu_label(g, key, DATA_LABELS["gpu_vram"]),
                f"{g['vram_used'] / 2**30:.1f} / {total / 2**30:.0f} GB")
    return None


def _format_key(key: str, s: dict, gpu: int | None = 0) -> tuple[str, str] | None:
    if key == "cpu_temp":
        return ("CPU", f"{s['cpu_temp']:.0f}°C" if s.get("cpu_temp") else "—")
    if key == "cpu_load":
        return ("CPU load", f"{s.get('cpu_load', 0):.0f}%")
    if key in GPU_KEYS:
        return _gpu_row(key, s, gpu)
    if key == "ram":
        return ("RAM", f"{s['ram_used']/2**30:.1f} / {s['ram_total']/2**30:.0f} GB  ({s['ram_pct']:.0f}%)")
    if key == "net":
        up = _fmt_rate(s.get("net_up_bps", 0))
        down = _fmt_rate(s.get("net_down_bps", 0))
        return ("NET", f"↑{up}  ↓{down}")
    if key == "net_up":
        return ("NET ↑", _fmt_rate(s.get("net_up_bps", 0)))
    if key == "net_down":
        return ("NET ↓", _fmt_rate(s.get("net_down_bps", 0)))
    if key == "disk_root":
        if s.get("disk_root_total"):
            return ("DISK", f"{s['disk_root_used']/2**30:.0f}/{s['disk_root_total']/2**30:.0f} GB ({s['disk_root_pct']:.0f}%)")
        return None
    if key == "disk_io":
        return ("DISK I/O", f"↑{_fmt_rate(s.get('io_write_bps', 0))}  ↓{_fmt_rate(s.get('io_read_bps', 0))}")
    if key == "uptime":
        m, sec = divmod(s.get("uptime", 0), 60)
        h, m = divmod(m, 60)
        return ("UPTIME", f"{h}h {m:02d}m")
    if key == "load1":
        return ("LOAD", f"{s.get('load1', 0):.2f}")
    if key in ("empty", "sep", "---"):
        return None
    if key.startswith("disk:"):
        vol = (s.get("volumes") or {}).get(key[5:])
        if vol:
            used, total, pct = vol
            return (volume_label(key[5:]),
                    f"{used/2**30:.0f}/{total/2**30:.0f} GB ({pct:.0f}%)")
        return None
    return None
