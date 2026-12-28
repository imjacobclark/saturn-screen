"""Render and drive the USB35INCHIPSV2 landscape display. Design rules: DESIGN.md."""
import argparse
import fcntl
import json
import logging
import math
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFilter, ImageFont

WIDTH, HEIGHT = 480, 320
LONDON = ZoneInfo("Europe/London")
FONT = os.environ.get("SATURN_FONT", "InterVariable.ttf")
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=53.50&longitude=-2.38"
    "&current=temperature_2m,weather_code,is_day&daily=temperature_2m_max,temperature_2m_min,uv_index_max,sunrise,sunset"
    "&timezone=Europe%2FLondon&forecast_days=1"
)
AQI_URL = (
    "https://air-quality-api.open-meteo.com/v1/air-quality?latitude=53.50&longitude=-2.38"
    "&current=european_aqi&timezone=Europe%2FLondon"
)
NEWS_URL = "https://feeds.bbci.co.uk/news/rss.xml"
DEFAULT_PAGES = ("clock", "system", "history", "hardware", "zfs", "storage", "markets", "network", "rebuild", "voxloom", "gpu", "backups", "services", "news")
# Mutated at startup from SATURN_PAGES; page_indicator and previews follow this binding.
PAGES = list(DEFAULT_PAGES)
PRIMARY, SECONDARY = "#f7f9ff", "#d0dced"
NORMAL, WARNING, CRITICAL = "#8abfff", "#ffd58a", "#ffb3ae"
TRACK, HAIRLINE = "#192237", "#54637b"
PANEL_RADIUS = 24
PANEL_BOTTOM = 294
CONTRAST_MIN = 4.5
HISTORY_SAMPLES = 240  # about an hour of frames at the default rotation
# Palettes shift only the gradient mood; semantic colours stay fixed by meaning.
# Each entry is (base, upper glow, lower glow) RGB increments over black-free floors.
THEMES = {
    "midnight": ((9, 15, 28), (25, 20, 43), (5, 24, 53)),
    "ember": ((14, 10, 9), (38, 18, 8), (10, 16, 30)),
    "moss": ((8, 14, 10), (14, 30, 16), (6, 20, 34)),
}
THEME = THEMES["midnight"]
# Set only while auditing: record every text run's box and colour, and skip drawing
# glyphs so backgrounds can be measured beneath them.
RECORD_TEXT = False
SUPPRESS_TEXT = False
TEXT_RUNS = []


def weather():
    """Current conditions plus daily context; air quality fails soft on its own."""
    with urlopen(WEATHER_URL, timeout=8) as response:
        data = json.load(response)
    current, daily = data["current"], data["daily"]
    forecast = {"temp": round(current["temperature_2m"]), "code": current["weather_code"],
                "day": bool(current["is_day"]), "high": round(daily["temperature_2m_max"][0]),
                "low": round(daily["temperature_2m_min"][0]),
                "uv": (daily.get("uv_index_max") or [None])[0],
                "sunrise": daily["sunrise"][0][-5:] if daily.get("sunrise") else None,
                "sunset": daily["sunset"][0][-5:] if daily.get("sunset") else None,
                "aqi": None, "moon": moon_phase(datetime.now(LONDON).date())}
    try:
        with urlopen(AQI_URL, timeout=8) as response:
            forecast["aqi"] = json.load(response)["current"].get("european_aqi")
    except (OSError, HTTPException, KeyError, ValueError, TypeError):
        logging.warning("Air quality unavailable")
    return forecast


def parse_headlines(feed):
    """Return the first three titles of an RSS feed, which the BBC lists in front-page order."""
    titles = (item.findtext("title", "").strip()
              for item in ElementTree.fromstring(feed).iterfind("channel/item"))
    headlines = [title for title in titles if title][:3]
    if not headlines:
        raise ValueError("the feed contains no headlines")
    return headlines


def news():
    with urlopen(NEWS_URL, timeout=8) as response:
        return parse_headlines(response.read())


def attempt(name, fetch):
    """Return the fetched data, or None if the source is unavailable or malformed."""
    try:
        return fetch()
    except (OSError, HTTPException, ElementTree.ParseError, subprocess.SubprocessError,
            ValueError, KeyError, TypeError, IndexError) as error:
        logging.warning("%s update failed: %s", name, error)
        return None


def condition(code):
    if code == 0:
        return "Clear"
    if code in (1, 2):
        return "Partly cloudy"
    if code == 3:
        return "Overcast"
    if code in (45, 48):
        return "Fog"
    if code in (71, 73, 75, 77, 85, 86):
        return "Snow"
    if code >= 95:
        return "Thunderstorms"
    return "Rain"


MOON_NAMES = ("New", "Waxing crescent", "First quarter", "Waxing gibbous",
              "Full", "Waning gibbous", "Last quarter", "Waning crescent")
NEW_MOON_EPOCH = 2451550.1  # Julian date of the January 2000 new moon
SYNODIC_MONTH = 29.530588853


def moon_phase(day):
    """Name the lunar phase for a date from the mean synodic month; no API needed."""
    julian = datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo("UTC")).timestamp() / 86400 + 2440587.5
    age = (julian - NEW_MOON_EPOCH) % SYNODIC_MONTH
    return MOON_NAMES[round(age / SYNODIC_MONTH * 8) % 8]


def cpu_times():
    """Return cumulative (busy, total) CPU ticks since boot."""
    with open("/proc/stat") as file:
        # Guest time (fields 9 and 10) is already included in user time.
        ticks = [int(value) for value in file.readline().split()[1:9]]
    total = sum(ticks)
    return total - ticks[3] - ticks[4], total


def cpu_percent(before, after):
    elapsed = after[1] - before[1]
    if elapsed <= 0:
        return None
    return min(100, max(0, round(100 * (after[0] - before[0]) / elapsed)))


def memory_percent():
    with open("/proc/meminfo") as file:
        info = {key: int(value.split()[0]) * 1024
                for key, value in (line.split(":", 1) for line in file)}
    available = info["MemAvailable"]
    # Linux counts the ZFS cache as used, although ZFS gives it back on demand.
    try:
        with open("/proc/spl/kstat/zfs/arcstats") as file:
            arc = {fields[0]: fields[2] for fields in map(str.split, file) if len(fields) == 3}
        available += max(0, int(arc["size"]) - int(arc["c_min"]))
    except (OSError, KeyError, ValueError):
        pass
    return min(100, max(0, round(100 * (1 - available / info["MemTotal"]))))


def cpu_temperature(hwmon_root=Path("/sys/class/hwmon")):
    """CPU package/die temperature from the kernel's CPU-specific sensors."""
    temperatures = {}
    for device in sorted(hwmon_root.glob("hwmon*")):
        try:
            driver = (device / "name").read_text().strip()
            if driver not in ("k10temp", "zenpower", "coretemp"):
                continue
            for reading in sorted(device.glob("temp*_input")):
                label = reading.with_name(reading.name.replace("_input", "_label"))
                name = label.read_text().strip() if label.exists() else ""
                if name in ("Tdie", "Tctl") or name.startswith("Package id "):
                    temperatures.setdefault(name, []).append(round(int(reading.read_text()) / 1000))
        except (OSError, ValueError):
            continue
    for name in ("Tdie", "Tctl"):
        if name in temperatures:
            return max(temperatures[name])
    return max((value for name, values in temperatures.items()
                if name.startswith("Package id ") for value in values), default=None)


def parse_p100_temperature(output):
    """Select the P100 by model name, independent of CUDA device order."""
    temperatures = []
    for line in output.splitlines():
        if "," not in line:
            continue
        name, value = line.rsplit(",", 1)
        if "P100" in name.replace("-", " ").split():
            try:
                temperatures.append(round(float(value.strip())))
            except (ValueError, OverflowError):
                continue
    return max(temperatures, default=None)


def p100_temperature():
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=name,temperature.gpu", "--format=csv,noheader,nounits"],
                                capture_output=True, text=True, timeout=5, check=True)
        return parse_p100_temperature(result.stdout)
    except (OSError, subprocess.SubprocessError) as error:
        logging.warning("P100 temperature query failed: %s", error)
        return None


def parse_pools(output):
    """Return (name, health, percent free) per pool, those needing attention first."""
    pools = []
    for line in output.splitlines():
        name, size, free, health = line.split("\t")
        # A faulted pool reports "-" instead of its sizes.
        percent = math.floor(100 * int(free) / int(size)) if size.isdigit() and free.isdigit() else None
        pools.append((name, health, percent))
    return sorted(pools, key=lambda pool: (pool[1] == "ONLINE", -1 if pool[2] is None else pool[2]))


def zpools():
    """Return the pools, or None if ZFS cannot be queried."""
    try:
        result = subprocess.run(["zpool", "list", "-Hp", "-o", "name,size,free,health"],
                                capture_output=True, text=True, timeout=5, check=True)
        return parse_pools(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        logging.warning("ZFS pool query failed: %s", error)
        return None


def local_json(base, path):
    with urlopen(base.rstrip("/") + path, timeout=3) as response:
        return json.load(response)


def parse_generation_progress(value):
    """Percent, finished count and total from strings like '45% 450/1000'."""
    if not value:
        return None, None, None
    percent_match = re.search(r"(\d+(?:\.\d+)?)%", value)
    count_match = re.search(r"(\d+)\s*/\s*(\d+)", value)
    percent = min(100, round(float(percent_match[1]))) if percent_match else None
    done, total = (int(count_match[1]), int(count_match[2])) if count_match else (None, None)
    return percent, done, total


def eta_text(samples):
    """Estimate remaining minutes from percentage samples spread over time; None when unsure."""
    recent = [(moment, percent) for moment, percent in samples if percent is not None]
    if len(recent) < 2:
        return None
    (first_moment, first_percent), (last_moment, last_percent) = recent[0], recent[-1]
    minutes = (last_moment - first_moment) / 60
    if minutes < 0.1 or last_percent >= 100 or last_percent <= first_percent:
        return None
    remaining = (100 - last_percent) / ((last_percent - first_percent) / minutes)
    if remaining > 7 * 24 * 60:
        return None
    return f"{math.ceil(remaining)}m" if remaining < 60 else f"{int(remaining // 60)}h{round(remaining % 60):02d}m"


_voxloom_lock = threading.Lock()
_voxloom_samples = {}  # job id -> bounded [(monotonic, percent)] window


def attach_generation_estimates(active):
    """Annotate active jobs with bar percentages and ETAs derived from observed rates."""
    with _voxloom_lock:
        seen = set()
        for job in active:
            identifier = job.get("id")
            percent, _, _ = parse_generation_progress(job.get("generation_progress"))
            samples = _voxloom_samples.setdefault(identifier, [])
            samples.append((time.monotonic(), percent))
            del samples[:-8]
            seen.add(identifier)
            stages = job.get("completed_stages")
            job["bar_percent"] = percent if percent is not None else (
                round(100 * len(stages) / 4) if stages is not None else None)
            job["eta"] = eta_text(samples) if percent is not None else None
        for finished in set(_voxloom_samples) - seen:
            del _voxloom_samples[finished]


def voxloom_status(base):
    jobs = []
    while True:
        page = local_json(base, f"/jobs?limit=500&offset={len(jobs)}")
        jobs.extend(page)
        if len(page) < 500:
            break
    counts = {state: sum(job["state"] == state for job in jobs)
              for state in ("queued", "completed", "failed")}
    active = [job for job in jobs if job["state"] in ("extracting", "generating", "validating", "publishing")]
    for job in active[:2]:
        book = local_json(base, "/books/" + job["book_id"])
        job["title"] = book["title"]
    attach_generation_estimates(active)
    return counts, active


def run_command(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=5, check=True).stdout


def parse_token_totals(body):
    """Sum every token-counting series Ollama's Prometheus endpoint exposes."""
    total = 0.0
    for line in body.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        head, _, _ = line.rpartition(" ")
        name = head.split("{", 1)[0].strip()
        if "token" not in name or not (name.endswith("_total") or name.endswith("_count")):
            continue
        try:
            total += float(line.rsplit(" ", 1)[1])
        except (IndexError, ValueError):
            continue
    return total


_gpu_lock = threading.Lock()
_gpu_rate_state = {"at": 0.0, "total": None}


def token_rate(ollama_url):
    """Average generation tokens per second since the previous reading, when exposed."""
    body = attempt("Ollama metrics", lambda: urlopen(ollama_url.rstrip("/") + "/metrics", timeout=3).read().decode())
    if body is None:
        return None
    total = parse_token_totals(body)
    with _gpu_lock:
        previous_at, previous_total = _gpu_rate_state["at"], _gpu_rate_state["total"]
        moment = time.monotonic()
        _gpu_rate_state.update(at=moment, total=total)
        if previous_total is None or moment - previous_at < 5 or total < previous_total:
            return None
        return round((total - previous_total) / (moment - previous_at), 1)


def gpu_status(ollama_url):
    output = run_command("nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                         "--format=csv,noheader,nounits")
    gpus = []
    for line in output.splitlines():
        name, load, used, total, temp = (value.strip() for value in line.split(","))
        values = [int(value) if value.isdigit() else None for value in (load, used, total, temp)]
        gpus.append((name, *values))
    models = attempt("Ollama models", lambda: local_json(ollama_url, "/api/ps")["models"])
    return gpus, models


def unit_status(units):
    if not units:
        return {}
    output = run_command("systemctl", "show", "--property=Id,LoadState,ActiveState,Result,ExecMainStatus,InvocationID,NRestarts,ExecMainStartTimestampMonotonic", *units)
    return {item["Id"]: item for block in output.strip().split("\n\n")
            if (item := dict(line.split("=", 1) for line in block.splitlines() if "=" in line)).get("Id")}


def format_uptick(seconds):
    """Human uptime for a detail line: days and hours, then hours and minutes."""
    minutes = max(0, round(seconds / 60))
    days, hours = divmod(minutes, 1440)
    hours, minutes = divmod(hours, 60)
    if days:
        return f"up {days}d {hours}h"
    if hours:
        return f"up {hours}h {minutes}m"
    return f"up {minutes}m"


def uptime_streak(info):
    """Time since the unit's main process started, from its boot-relative timestamp."""
    try:
        started = int(info.get("ExecMainStartTimestampMonotonic", 0)) / 1e6
    except (TypeError, ValueError):
        return None
    if started <= 0:
        return None
    return format_uptick(max(0.0, time.clock_gettime(time.CLOCK_BOOTTIME) - started))


def normalize_backups(raw):
    """Accept plain unit strings or structured {unit, staleAfterHours} entries."""
    normalized = {}
    for label, value in raw.items():
        if isinstance(value, str):
            normalized[label] = {"unit": value, "stale_after_hours": None}
        elif isinstance(value, dict) and isinstance(value.get("unit"), str):
            threshold = value.get("staleAfterHours")
            valid = isinstance(threshold, (int, float)) and not isinstance(threshold, bool) and threshold > 0
            normalized[label] = {"unit": value["unit"],
                                 "stale_after_hours": float(threshold) if valid else None}
        else:
            logging.warning("Ignoring malformed backup entry %s", label)
    return normalized


def is_stale(last, hours, now):
    """True when the last recorded success is older than the opted-in threshold."""
    if hours is None or last is None:
        return False
    return (now - last).total_seconds() > hours * 3600


def http_health(url):
    try:
        with urlopen(url, timeout=3) as response:
            return "Healthy" if 200 <= response.status < 300 else f"HTTP {response.status}"
    except HTTPError as error:
        return f"HTTP {error.code}"
    except (OSError, HTTPException):
        return "Unreachable"


def service_status(services, health_urls):
    units = unit_status(services.values())
    if not services:
        return units
    errors = attempt("Service errors", lambda: run_command("journalctl", "--since=-24h", "--priority=err", "--output=json", "--no-pager", "--lines=100", *(f"--unit={unit}" for unit in services.values())))
    if errors:
        for line in errors.splitlines():
            entry = json.loads(line)
            unit = entry.get("_SYSTEMD_UNIT") or entry.get("UNIT")
            if unit in units and "__REALTIME_TIMESTAMP" in entry:
                units[unit]["LastError"] = datetime.fromtimestamp(int(entry["__REALTIME_TIMESTAMP"]) / 1e6, LONDON).strftime("%H:%M")
    probes = [(services[label], url) for label, url in health_urls.items()
              if label in services and services[label] in units]
    with ThreadPoolExecutor(max_workers=6) as pool:
        for (unit, _), health in zip(probes, pool.map(http_health, (url for _, url in probes))):
            units[unit]["HTTPHealth"] = health
    return units


def scrub_status():
    pools = []
    for block in run_command("zpool", "status").split("  pool: ")[1:]:
        name = block.splitlines()[0].strip()
        scan = next((line.strip()[6:] for line in block.splitlines() if line.strip().startswith("scan: ")), "")
        if "scrub in progress" in scan:
            percent = re.search(r"([\d.]+)% done", block)
            pools.append((name, f"Scrubbing {percent[1]}%" if percent else "Scrubbing", True))
        elif "scrub repaired" in scan:
            date = re.search(r" on (.+)$", scan)
            errors = re.search(r"with (\d+) errors", scan)
            label = datetime.strptime(date[1], "%a %b %d %H:%M:%S %Y").strftime("%d %b") if date else "Complete"
            pools.append((name, f"{label} · {errors[1]} errors" if errors else label, False))
    return sorted(pools, key=lambda pool: not pool[2])


def backup_status(backups):
    units = unit_status(tuple(entry["unit"] for entry in backups.values()))
    rows = []
    now = datetime.now(LONDON)
    for label, entry in backups.items():
        unit = entry["unit"]
        info = units.get(unit, {})
        state = info.get("ActiveState", "unknown")
        marker = Path("/var/lib") / unit.removesuffix(".service") / "last-success"
        try:
            last = datetime.fromtimestamp(marker.stat().st_mtime, LONDON)
        except OSError:
            last = None
            # Before the first persistent marker is written, the last invocation
            # is usable only when both its completion message and exit result agree.
            invocation = info.get("InvocationID")
            if state == "inactive" and info.get("Result") == "success" and invocation and invocation != "0" * 32:
                log = attempt("Backup history", lambda: run_command("journalctl", f"_SYSTEMD_INVOCATION_ID={invocation}", "--grep=^Backup complete$", "--lines=1", "--output=json", "--no-pager"))
                if log and log.strip():
                    record = json.loads(log.splitlines()[-1])
                    last = datetime.fromtimestamp(int(record["__REALTIME_TIMESTAMP"]) / 1e6, LONDON)
        rows.append((label, state, last, is_stale(last, entry["stale_after_hours"], now),
                     info.get("NRestarts", "0")))
    return rows, attempt("ZFS scrub", scrub_status)


def config_freshness():
    """Activation age and boot drift for the running NixOS configuration."""
    current = os.readlink("/run/current-system")
    booted = os.readlink("/run/booted-system")
    swapped = datetime.fromtimestamp(os.lstat("/run/current-system").st_ctime, LONDON)
    days = max(0, (datetime.now(LONDON) - swapped).days)
    modules = Path(current) / "kernel-modules"
    kernel_pending = modules.is_dir() and os.uname().release not in {path.name for path in modules.iterdir()}
    return {"days": days, "swapped": swapped, "kernel_pending": kernel_pending,
            "drift": current != booted}


DEFAULT_NETWORK_TARGETS = (("1.1.1.1", 443), ("feeds.bbci.co.uk", 443))


def tcp_latency(host, port, timeout=3):
    """Milliseconds to establish a TCP connection, or None when unreachable."""
    started = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            pass
    except OSError:
        return None
    return round((time.monotonic() - started) * 1000)


def dns_latency(host, timeout=3):
    """Milliseconds to resolve a name, or None when resolution fails."""
    started = time.monotonic()
    try:
        socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return None
    return round((time.monotonic() - started) * 1000)


def local_links():
    """Up to three non-loopback interfaces with their state and IPv4 address."""
    links = []
    try:
        names = sorted(os.listdir("/sys/class/net"))
    except OSError:
        return links
    for name in names:
        if name == "lo":
            continue
        try:
            state = Path(f"/sys/class/net/{name}/operstate").read_text().strip()
        except OSError:
            state = "unknown"
        address = None
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                packed = fcntl.ioctl(probe.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))
            address = socket.inet_ntoa(packed[20:24])
        except (OSError, ValueError):
            pass
        links.append((name, state, address))
    return links[:3]


def network_targets():
    raw = os.environ.get("SATURN_NETWORK_TARGETS", "")
    if not raw:
        return DEFAULT_NETWORK_TARGETS
    try:
        targets = [(entry["host"], int(entry["port"])) for entry in json.loads(raw)]
    except (ValueError, KeyError, TypeError):
        logging.warning("Invalid SATURN_NETWORK_TARGETS; using defaults")
        return DEFAULT_NETWORK_TARGETS
    return targets or DEFAULT_NETWORK_TARGETS


def network_status():
    """Reachability readings: per-target latency, the best round trip, DNS and links."""
    latencies = [tcp_latency(host, port) for host, port in network_targets()]
    return {"latencies": latencies,
            "rtt": min((value for value in latencies if value is not None), default=None),
            "dns": dns_latency("api.open-meteo.com"),
            "links": local_links()}


def hardware_sensors(hwmon_root=Path("/sys/class/hwmon"), block_root=Path("/sys/block")):
    """Labelled temperatures, fan speeds and drive models readable without privileges."""
    temperatures, fans = {}, []
    for device in sorted(hwmon_root.glob("hwmon*")):
        try:
            driver = (device / "name").read_text().strip()
        except OSError:
            continue
        for reading in sorted(device.glob("temp*_input")):
            try:
                label = reading.with_name(reading.name[: -len("_input")] + "_label")
                name = label.read_text().strip() or driver
                value = round(int(reading.read_text()) / 1000)
            except (OSError, ValueError):
                continue
            if -20 <= value <= 150:
                temperatures[name] = max(value, temperatures.get(name, value))
        for fan in sorted(device.glob("fan*_input")):
            try:
                rpm = int(fan.read_text())
            except (OSError, ValueError):
                continue
            if rpm > 0:
                fans.append((driver, rpm))
    ranked_temps = sorted(temperatures.items(), key=lambda item: -item[1])[:3]
    ranked_fans = sorted(fans, key=lambda fan: -fan[1])[:3]
    drives = []
    try:
        for block in sorted(block_root.iterdir()):
            try:
                model = (block / "device" / "model").read_text().strip()
            except OSError:
                continue
            if model:
                drives.append((block.name, model))
    except OSError:
        pass
    return ranked_temps, ranked_fans, drives[:2]


class CachedCollector:
    """Fetch on a cooldown so slow probes never repeat within one rotation."""

    def __init__(self, name, fetch, ttl, clock=time.monotonic):
        self.name, self.fetch, self.ttl, self.clock = name, fetch, ttl, clock
        self.value, self.fetched_at, self.lock = None, 0.0, threading.Lock()

    def get(self):
        with self.lock:
            if self.value is not None and self.clock() - self.fetched_at < self.ttl:
                return self.value
            result = attempt(self.name, self.fetch)
            self.fetched_at = self.clock()
            if result is not None:
                self.value = result
            return self.value


def parse_iostat(output):
    """Read/write operations per second per pool from the final sample block."""
    rates = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 7 and fields[3].isdigit() and fields[4].isdigit():
            rates[fields[0]] = (int(fields[3]), int(fields[4]))
    return rates


def arc_stats_file(path=Path("/proc/spl/kstat/zfs/arcstats")):
    with open(path) as file:
        return {fields[0]: int(fields[2]) for fields in map(str.split, file)
                if len(fields) == 3 and fields[2].isdigit()}


def arc_hit_share(path=Path("/proc/spl/kstat/zfs/arcstats")):
    """Share of ARC requests served from cache since boot, disk misses excluded nowhere."""
    try:
        stats = arc_stats_file(path)
    except (OSError, ValueError):
        return None
    hits = stats.get("hits", 0) + stats.get("iohits", 0)
    total = hits + stats.get("misses", 0)
    if not total:
        return None
    return min(100, max(0, round(100 * hits / total)))


def parse_zfs_errors(output):
    """Pool error words from zpool status, pools with problems listed first."""
    errors = []
    for block in output.split("  pool: ")[1:]:
        name = block.splitlines()[0].strip()
        match = re.search(r"errors:\s*(.+)", block)
        errors.append((name, match[1].strip() if match else "Unknown"))
    return sorted(errors, key=lambda item: (item[1].startswith("No known"), item[0]))


def parse_snapshot_lines(stdout, pool_names):
    """First-seen creation epoch per pool; zfs list output arrives oldest first."""
    oldest = {}
    for line in stdout.splitlines():
        name, _, creation = line.partition("\t")
        dataset = name.split("@", 1)[0]
        for pool in pool_names:
            if pool not in oldest and dataset.startswith(pool + "/") and creation.isdigit():
                oldest[pool] = int(creation)
        if len(oldest) == len(pool_names):
            break
    return oldest


def oldest_snapshot_ages(pool_names):
    if not pool_names:
        return {}
    try:
        result = subprocess.run(["zfs", "list", "-t", "snapshot", "-Hpo", "name,creation", "-s", "creation"],
                                capture_output=True, text=True, timeout=8, check=True)
    except (OSError, subprocess.SubprocessError) as error:
        logging.warning("Snapshot age query failed: %s", error)
        return {}
    return parse_snapshot_lines(result.stdout, pool_names)


def snapshot_age(epoch, now):
    """Human age of a snapshot epoch, at hours granularity under a day."""
    days, hours = divmod(max(0, int(now.timestamp() - epoch)) // 3600, 24)
    return f"{days}d {hours}h" if days else f"{hours}h"


def zfs_depth_stats():
    """Combine pool I/O rates, ARC hit share, error words and snapshot ages."""
    names = [name for name, _, _ in (zpools() or [])]
    try:
        iostat = subprocess.run(["zpool", "iostat", "1", "2"], capture_output=True, text=True,
                                timeout=8, check=True).stdout
        rates = parse_iostat(iostat)
    except (OSError, subprocess.SubprocessError) as error:
        logging.warning("Pool I/O query failed: %s", error)
        rates = {}
    try:
        errors = parse_zfs_errors(run_command("zpool", "status"))
    except (OSError, subprocess.SubprocessError) as error:
        logging.warning("Pool errors query failed: %s", error)
        errors = []
    return {"rates": rates, "arc": arc_hit_share(), "errors": errors,
            "oldest": oldest_snapshot_ages(names)}


_storage_depth = CachedCollector("Storage depth", zfs_depth_stats, 300)


MARKET_INSTRUMENTS = (("SPY", "SPY", 2), ("FTSE 100", "^FTSE", 2), ("GBP/USD", "GBPUSD=X", 4))
MARKET_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{}?range=1mo&interval=1d"


def parse_market_close(payload):
    """Latest close, day-over-close change percent and the month of closes."""
    result = payload["chart"]["result"][0]
    closes = [value for value in result["indicators"]["quote"][0]["close"] if value is not None]
    if not closes:
        raise ValueError("no closes in response")
    change = None if len(closes) < 2 else round(100 * (closes[-1] - closes[-2]) / closes[-2], 2)
    return closes[-1], change, closes


def market_quote(symbol):
    # Yahoo's chart endpoint rejects the default python agent; identify courteously.
    # Symbols are percent-encoded: '^' and '=' are not safe in the path segment.
    request = Request(MARKET_URL.format(quote(symbol, safe="")),
                      headers={"User-Agent": "saturn-screen desk display"})
    with urlopen(request, timeout=8) as response:
        payload = json.load(response)
    value, change, series = parse_market_close(payload)
    return {"value": value, "change": change, "series": series}


def market_quotes():
    """One entry per instrument; a failed symbol leaves its row dashed without sinking others."""
    quotes = [attempt(f"Market {symbol}", lambda symbol=symbol: market_quote(symbol))
              for _label, symbol, _decimals in MARKET_INSTRUMENTS]
    return {"quotes": quotes, "fetched": datetime.now(LONDON).isoformat(timespec="seconds")}


_markets = CachedCollector("Markets", market_quotes, 900)


def net_bytes(path=Path("/proc/net/dev")):
    """Cumulative receive and transmit bytes across non-loopback interfaces."""
    totals = [0, 0]
    try:
        with open(path) as file:
            for line in file.readlines()[2:]:
                name, _, rest = line.partition(":")
                if name.strip() == "lo":
                    continue
                values = rest.split()
                if len(values) >= 16:
                    totals[0] += int(values[0])
                    totals[1] += int(values[8])
    except (OSError, ValueError):
        return None
    return tuple(totals)


def rate_kb(previous, current, elapsed):
    """Total kilobytes per second between two cumulative byte-counter pairs."""
    if previous is None or current is None or elapsed <= 0:
        return None
    received, transmitted = current[0] - previous[0], current[1] - previous[1]
    return max(0, round((received + transmitted) / 1024 / elapsed))


@lru_cache(maxsize=1)
def background():
    image = Image.new("RGB", (WIDTH, HEIGHT))
    pixels = image.load()
    base, upper_glow, lower_glow = THEME
    for y in range(HEIGHT):
        for x in range(WIDTH):
            upper = math.exp(-((x - 370) ** 2 + (y - 25) ** 2) / 38000)
            lower = math.exp(-((x - 40) ** 2 + (y - 310) ** 2) / 45000)
            pixels[x, y] = tuple(int(min(255, channel + upper * top + lower * edge))
                                 for channel, top, edge in zip(base, upper_glow, lower_glow))
    return image


def set_theme(name):
    """Bind a named palette and invalidate the cached gradient."""
    global THEME
    THEME = THEMES[name]
    background.cache_clear()


def resolve_theme():
    name = os.environ.get("SATURN_THEME", "midnight")
    if name not in THEMES:
        logging.warning("Unknown SATURN_THEME %s; using midnight", name)
        return "midnight"
    return name


def canvas(*panels):
    """Return the shared background with translucent panels, and its drawing context."""
    shadow = Image.new("RGBA", (WIDTH, HEIGHT))
    shade = ImageDraw.Draw(shadow)
    overlay = Image.new("RGBA", (WIDTH, HEIGHT))
    draw = ImageDraw.Draw(overlay)
    for box in panels:
        left, top, right, bottom = box
        shade.rounded_rectangle((left, top + 3, right, bottom + 3), radius=PANEL_RADIUS,
                                fill=(0, 0, 0, 65))
        draw.rounded_rectangle(box, radius=PANEL_RADIUS, fill=(224, 235, 255, 22),
                               outline=(224, 235, 255, 38), width=1)
    image = Image.alpha_composite(background().convert("RGBA"), shadow.filter(ImageFilter.GaussianBlur(6)))
    image = Image.alpha_composite(image, overlay)
    return image, ImageDraw.Draw(image)


def typeface(size, weight):
    font = ImageFont.truetype(FONT, size)
    font.set_variation_by_axes([min(32, max(14, size)), weight])
    return font


def text(draw, position, value, size, colour=PRIMARY, weight=400, anchor="la", width=None):
    font = typeface(size, weight)
    if width and font.getlength(value) > width:
        while value and font.getlength(value + "…") > width:
            value = value[:-1]
        value += "…"
    if RECORD_TEXT:
        TEXT_RUNS.append((draw.textbbox(position, value, font=font, anchor=anchor), colour))
    if not SUPPRESS_TEXT:
        draw.text(position, value, font=font, fill=colour, anchor=anchor)


def header(draw, title, now, updated=None):
    text(draw, (24, 18), title, 25, PRIMARY, 650)
    stamp = now.strftime("%H:%M") if updated is None else updated.strftime("Updated %H:%M")
    text(draw, (456, 21), stamp, 19, SECONDARY, 500, "ra")


def indicator_layout(count):
    """Inactive-mark width and gap fitting any number of pages inside the margins."""
    usable, active, width, gap = WIDTH - 48, 16, 6, 8
    if count > 1:
        rest = usable - active - gap * (count - 1)
        if rest < width * (count - 1):
            # Compress the inactive marks first, then the gaps, until the strip fits.
            scale = max(0, rest) / max(1, width * (count - 1))
            width = max(3, round(width * scale))
            rest = usable - active - gap * (count - 1)
            if rest < width * (count - 1):
                gap = max(2, min(gap, rest // (count - 1) - width))
    return width, gap


def page_indicator(draw, page):
    """Show carousel position through shape and brightness, without interactive controls."""
    width, gap = indicator_layout(len(PAGES))
    index = PAGES.index(page) if page in PAGES else -1
    widths = [16 if i == index else width for i in range(len(PAGES))]
    total = sum(widths) + gap * (len(widths) - 1)
    left = max(0, (WIDTH - total) // 2)
    for name, mark in zip(PAGES, widths):
        draw.rounded_rectangle((left, 307, left + mark, 312), radius=3,
                               fill=PRIMARY if name == page else HAIRLINE)
        left += mark + gap


def wrap(value, size, weight, width, limit):
    """Split text into at most `limit` lines; the last keeps any excess for `text` to shorten."""
    font = typeface(size, weight)
    lines = [""]
    for word in value.split():
        line = f"{lines[-1]} {word}".strip()
        if lines[-1] and len(lines) < limit and font.getlength(line) > width:
            lines.append(word)
        else:
            lines[-1] = line
    return lines


def usage_colour(used):
    if used is None:
        return SECONDARY
    return CRITICAL if used >= 90 else WARNING if used >= 80 else NORMAL


def gauge(draw, box, used, colour=None):
    if used is None:
        return
    left, top, right, bottom = box
    height = bottom - top
    draw.rounded_rectangle(box, radius=height // 2, fill=TRACK)
    filled = round((right - left) * used / 100)
    if filled:
        draw.rounded_rectangle((left, top, left + filled, bottom),
                               radius=min(height // 2, filled // 2), fill=colour or usage_colour(used))


def chart_points(box, series, low, high):
    """Map one series onto a chart box: newest sample at the right edge, scaled across its own range."""
    left, top, right, bottom = box
    if not series:
        return []
    span = max(1, bottom - top - 4)
    step = (right - left) / max(1, len(series) - 1)
    reach = max(1e-9, high - low)
    return [(right - (len(series) - 1 - index) * step,
             bottom - max(1, round(span * (value - low) / reach))) for index, value in enumerate(series)]


def sparkline(draw, box, series_list, colours):
    """Static polylines over a quiet baseline; no motion, newest reading at the right."""
    values = [value for series in series_list for value in series]
    low, high = min(values, default=0), max(values, default=0)
    draw.line((box[0], box[3], box[2], box[3]), fill=HAIRLINE)
    for series, colour in zip(series_list, colours):
        points = chart_points(box, series, low, high)
        if len(points) > 1:
            draw.line(points, fill=colour, width=2, joint="curve")


def render_system(now, cpu, memory, cpu_temp, p100_temp):
    image, draw = canvas((18, 56, 462, 170), (18, 182, 462, PANEL_BOTTOM))
    header(draw, "CPU & memory", now)
    draw.line((240, 76, 240, 150), fill=HAIRLINE)
    draw.line((240, 202, 240, 274), fill=HAIRLINE)

    for left, name, used in ((38, "CPU", cpu), (260, "Memory", memory)):
        text(draw, (left, 69), name, 20, SECONDARY, 550)
        text(draw, (left, 130), "—" if used is None else f"{used}%", 45, weight=550, anchor="ls")
        gauge(draw, (left, 146, left + 182, 154), used)

    for left, name, temperature in ((38, "CPU temp", cpu_temp), (260, "P100 temp", p100_temp)):
        text(draw, (left, 198), name, 20, SECONDARY, 550)
        text(draw, (left, 265), "—" if temperature is None else f"{temperature}°C",
             45, weight=550, anchor="ls")
    page_indicator(draw, "system")
    return image.convert("RGB")


def render_zfs(now, pools):
    panels = ((18, 56, 462, 169), (18, 181, 462, PANEL_BOTTOM))
    image, draw = canvas(*(panels[:(min(4, len(pools)) + 1) // 2] if pools else ((18, 56, 462, PANEL_BOTTOM),)))
    header(draw, "ZFS pools", now)
    page_indicator(draw, "zfs")

    if not pools:
        text(draw, (38, 76), "Status unavailable" if pools is None else "No pools found", 19, SECONDARY)
        return image.convert("RGB")

    shown = pools if len(pools) <= 4 else pools[:3]
    for row, pool in enumerate(shown):
        top = 56 + (row // 2) * 125 + (row % 2) * 56
        if row % 2:
            draw.line((38, top, 442, top), fill=HAIRLINE)
        name, health, free = pool
        colour = SECONDARY if health == "ONLINE" else WARNING if health == "DEGRADED" else CRITICAL
        used = None if free is None else 100 - free
        text(draw, (38, top + 3), name, 21, weight=650, width=184)
        text(draw, (38, top + 30), health.capitalize(), 18, colour, 550, width=184)
        text(draw, (442, top + 27), "—" if free is None else f"{free}% free", 25,
             weight=550, anchor="rs", width=184)
        text(draw, (254, top + 31), "— used" if used is None else f"{used}% used", 18, SECONDARY)
        gauge(draw, (353, top + 42, 442, top + 48), used)
    if len(pools) > 4:
        draw.line((38, 237, 442, 237), fill=HAIRLINE)
        text(draw, (38, 257), f"+{len(pools) - 3} more pools", 20, SECONDARY)
    return image.convert("RGB")


def render_news(now, headlines=None, updated=None, alerts=None):
    """Draw the headlines. Pass `updated`, when they were fetched, only if they are out of date.

    Recent webhook alerts ride above the headlines as a persistent card: a passive display
    cannot dismiss a modal, so the Alerts principle is translated, not copied.
    """
    image, draw = canvas((18, 56, 462, PANEL_BOTTOM))
    header(draw, "BBC News", now, updated)
    page_indicator(draw, "news")
    top = 56
    if alerts:
        alert = alerts[0]
        try:
            received = datetime.fromisoformat(alert["received"]).astimezone(LONDON).strftime("%H:%M")
        except (KeyError, ValueError, TypeError):
            received = ""
        when = f" · {received}" if received else ""
        text(draw, (38, 62), f"Alert · {' '.join(str(alert.get('source', 'unknown')).split())[:64]}{when}",
             18, NORMAL, 600, width=404)
        for index, line in enumerate(wrap(str(alert.get("message", "")), 19, 450, 404, 2)):
            text(draw, (38, 86 + index * 24), line, 19, PRIMARY, width=404)
        draw.line((38, 134, 442, 134), fill=HAIRLINE)
        top = 142
    if not headlines:
        text(draw, (38, top + 20), "Headlines unavailable", 19, SECONDARY)
        return image.convert("RGB")
    pitch = 51 if alerts else 79
    for row, headline in enumerate(headlines):
        y = top + row * pitch
        if row and not alerts:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        lines = wrap(headline, 20, 550, 404, 2 if alerts else 3)
        for index, line in enumerate(lines):
            offset = 22 if alerts else 24
            middle = y + (26 if alerts else 40) + round((index - (len(lines) - 1) / 2) * offset)
            text(draw, (38, middle), line, 20, weight=550, anchor="lm", width=404)
    return image.convert("RGB")


def render_voxloom(now, status):
    image, draw = canvas((18, 56, 462, 122), (18, 134, 462, PANEL_BOTTOM))
    header(draw, "Voxloom", now)
    page_indicator(draw, "voxloom")
    if status is None:
        text(draw, (38, 76), "Queue unavailable", 20, SECONDARY)
        return image.convert("RGB")
    counts, active = status
    for x, state in zip((38, 187, 336), ("queued", "completed", "failed")):
        text(draw, (x, 64), state.capitalize(), 18, SECONDARY)
        text(draw, (x, 87), str(counts[state]), 26, CRITICAL if state == "failed" and counts[state] else PRIMARY, 600)
    if not active:
        text(draw, (38, 153), "No active generation", 21, SECONDARY)
    for index, job in enumerate(active[:2]):
        y = 140 + index * 77
        if index:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        kind = job["kind"].replace("_", " ").capitalize()
        retry = f" · retry {job['attempt']}/{job['max_attempts']}" if job.get("attempt") else ""
        text(draw, (38, y + 5), job.get("title", "Book"), 20, PRIMARY, 650, width=404)
        text(draw, (38, y + 31), f"{kind} · {job['state'].capitalize()}{retry}", 18, SECONDARY, width=260)
        # The determinate bar rides beside the state line, clear of every text region;
        # gauge() hides it entirely when the measurement is unavailable.
        gauge(draw, (320, y + 34, 442, y + 40), job.get("bar_percent"), NORMAL)
        percent = job.get("bar_percent")
        if percent is None:
            detail = f"{len(job.get('completed_stages', []))}/4 stages"
        else:
            estimate = job.get("eta")
            detail = f"{percent}%" + (f" · est. {estimate}" if estimate else "")
        device = job.get("generation_device") or "Device pending"
        text(draw, (38, y + 52), detail, 18, NORMAL, width=250)
        text(draw, (442, y + 52), device, 18, SECONDARY, anchor="ra", width=140)
    return image.convert("RGB")


def render_gpu(now, status, rate=None):
    image, draw = canvas((18, 56, 462, 218), (18, 230, 462, PANEL_BOTTOM))
    header(draw, "GPU & inference", now)
    page_indicator(draw, "gpu")
    if status is None:
        text(draw, (38, 76), "GPU telemetry unavailable", 19, SECONDARY)
        return image.convert("RGB")
    gpus, models = status
    for i, (name, load, used, total, temp) in enumerate(gpus[:2]):
        y = 60 + i * 79
        if i:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        text(draw, (38, y + 5), name, 20, PRIMARY, 650, width=300)
        text(draw, (442, y + 5), "—" if temp is None else f"{temp}°C", 20, PRIMARY, 550, "ra")
        text(draw, (38, y + 31), "GPU —" if load is None else f"GPU {load}%", 18, SECONDARY)
        memory = None if used is None or not total else min(100, round(100 * used / total))
        text(draw, (254, y + 31), "VRAM —" if memory is None else f"{used/1024:.1f}/{total/1024:.1f} GB", 18, SECONDARY)
        gauge(draw, (38, y + 56, 220, y + 64), load, NORMAL)
        gauge(draw, (254, y + 56, 442, y + 64), memory)
    text(draw, (38, 236), "Ollama models" if not models else f"Ollama models · {len(models)} loaded", 18, SECONDARY)
    if models:
        model = models[int(now.timestamp() // 120) % len(models)]
        expiry = ""
        expires_at = model.get("expires_at")
        if expires_at:
            try:
                until = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00")).astimezone(LONDON)
                expiry = f"until {until:%H:%M}"
            except ValueError:
                pass
        speed = "" if rate is None else f"{rate} tok/s"
        # VRAM residency keeps its story in the gauges above; the tail carries timing.
        tail = " · ".join(part for part in (expiry, speed) if part)
        text(draw, (38, 259), model["name"], 19, PRIMARY, 550, width=180)
        text(draw, (442, 259), tail, 18, SECONDARY, anchor="ra", width=230)
    else:
        text(draw, (38, 259), "Unavailable" if models is None else "None loaded", 19, PRIMARY, 550)
    return image.convert("RGB")


def render_backups(now, status):
    image, draw = canvas((18, 56, 462, 207), (18, 219, 462, PANEL_BOTTOM))
    header(draw, "Backups & scrubs", now)
    page_indicator(draw, "backups")
    if status is None:
        text(draw, (38, 76), "Backup status unavailable", 19, SECONDARY)
        return image.convert("RGB")
    rows, scrubs = status
    for i, (label, state, last, stale, restarts) in enumerate(rows[:3]):
        y = 60 + i * 48
        if i:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        text(draw, (38, y + 2), label, 18, PRIMARY, 550, width=215)
        timestamp = last.strftime("Last %d %b %H:%M") if last else "No recorded success"
        detail = "Running" if state in ("active", "activating") else "Idle" if state == "inactive" else state.capitalize()
        colour = CRITICAL if state == "failed" else NORMAL if state in ("active", "activating") else SECONDARY
        if stale:
            detail += " · STALE"
            colour = WARNING
        if restarts not in ("0", "", None):
            detail += f" · {restarts} restarts"
        text(draw, (38, y + 24), detail, 18, colour, width=205)
        text(draw, (442, y + 14), timestamp, 18, SECONDARY, anchor="ra", width=190)
    text(draw, (38, 227), "ZFS scrub", 18, SECONDARY)
    if scrubs:
        shown = [row for row in scrubs if row[2]] or scrubs
        name, detail, running = shown[int(now.timestamp() // 120) % len(shown)]
        text(draw, (38, 253), name, 20, PRIMARY, 600, width=140)
        text(draw, (442, 253), detail, 18, NORMAL if running else SECONDARY, anchor="ra", width=250)
    else:
        text(draw, (38, 253), "No scrub details", 18, SECONDARY)
    return image.convert("RGB")


def render_services(now, services, units):
    image, draw = canvas((18, 56, 462, 169), (18, 181, 462, PANEL_BOTTOM))
    header(draw, "Service health", now)
    page_indicator(draw, "services")
    for i, (label, unit) in enumerate(services.items()):
        y = 59 + (i // 3) * 125 + (i % 3) * 37
        if i % 3:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        info = (units or {}).get(unit, {})
        state = info.get("ActiveState", "unknown")
        result = info.get("Result", "")
        health = info.get("HTTPHealth")
        if state == "active":
            detail = health or uptime_streak(info) or "Running"
        else:
            detail = state.capitalize()
        if state == "failed" and result and result != "success":
            detail = f"{result} · {info.get('ExecMainStatus', '—')}"
        if info.get("LastError") and health in (None, "Healthy"):
            detail += f" · error {info['LastError']}"
        restarts = info.get("NRestarts", "0")
        if restarts not in ("0", "", None):
            detail += f" · {restarts} restarts"
        colour = NORMAL if state == "active" else CRITICAL if state == "failed" else WARNING
        if state == "active" and info.get("LastError"):
            colour = WARNING
        if state == "active" and health not in (None, "Healthy"):
            colour = CRITICAL
        text(draw, (38, y + 7), label, 19, PRIMARY, 550, width=190)
        text(draw, (442, y + 7), detail, 18, colour, anchor="ra", width=210)
    if not services:
        text(draw, (38, 76), "No services configured", 19, SECONDARY)
    return image.convert("RGB")


def render_hardware(now, sensors):
    image, draw = canvas((18, 56, 462, 170), (18, 182, 462, PANEL_BOTTOM))
    header(draw, "Hardware", now)
    page_indicator(draw, "hardware")
    if sensors is None:
        text(draw, (38, 76), "Sensor data unavailable", 19, SECONDARY)
        return image.convert("RGB")
    temps, fans, drives = sensors
    if not temps:
        text(draw, (38, 76), "No temperature sensors visible", 19, SECONDARY)
    for i, (name, value) in enumerate(temps):
        y = 60 + i * 37
        if i:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        text(draw, (38, y + 7), name, 19, PRIMARY, 550, width=240)
        colour = CRITICAL if value >= 90 else WARNING if value >= 80 else PRIMARY
        text(draw, (442, y + 5), f"{value}°C", 25, colour, 550, anchor="ra", width=150)
    text(draw, (38, 190), "Fans & drives", 18, SECONDARY)
    # Fans lead; at most two share the panel with one drive, keeping three rows.
    entries = [(f"Fan · {driver}", f"{rpm} RPM", True) for driver, rpm in fans[:2]]
    entries += [(f"{block} · {model}", "", False) for block, model in drives[:1]]
    if not entries:
        text(draw, (38, 214), "Nothing enumerated", 19, SECONDARY)
    for i, (name, value, numeric) in enumerate(entries):
        y = 212 + i * 26
        if i:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        text(draw, (38, y + 3), name, 19, PRIMARY, 550, width=250)
        if numeric:
            text(draw, (442, y + 1), value, 21, PRIMARY, 550, anchor="ra", width=150)
    return image.convert("RGB")


def render_rebuild(now, freshness):
    image, draw = canvas((18, 56, 462, PANEL_BOTTOM))
    header(draw, "Configuration", now)
    page_indicator(draw, "rebuild")
    if freshness is None:
        text(draw, (38, 76), "Configuration age unavailable", 19, SECONDARY)
        return image.convert("RGB")
    info = freshness
    text(draw, (38, 76), "Days since activation", 20, SECONDARY, 550)
    text(draw, (38, 143), str(info["days"]), 45, weight=550, anchor="ls")
    draw.line((38, 176, 442, 176), fill=HAIRLINE)
    if info["kernel_pending"]:
        word, colour = "Reboot to apply the new kernel", WARNING
    elif info["drift"]:
        word, colour = "Configuration newer than boot", SECONDARY
    else:
        word, colour = "Boot matches configuration", NORMAL
    text(draw, (38, 196), word, 21, colour, 600, width=404)
    text(draw, (38, 232), info["swapped"].strftime("Activated %d %b %H:%M"), 18, SECONDARY)
    text(draw, (442, 232), f"Kernel {os.uname().release}", 18, SECONDARY, anchor="ra", width=200)
    return image.convert("RGB")


def render_network(now, status):
    image, draw = canvas((18, 56, 462, 170), (18, 182, 462, PANEL_BOTTOM))
    header(draw, "Network", now)
    page_indicator(draw, "network")
    if status is None:
        text(draw, (38, 76), "Network readings unavailable", 19, SECONDARY)
        return image.convert("RGB")
    draw.line((240, 76, 240, 150), fill=HAIRLINE)
    readings = ((38, "Internet", status["rtt"], "Reachable" if status["rtt"] is not None else "Unreachable"),
                (260, "DNS", status["dns"], "Resolved" if status["dns"] is not None else "Failed"))
    for left, name, value, word in readings:
        text(draw, (left, 69), name, 20, SECONDARY, 550)
        text(draw, (left, 130), "—" if value is None else f"{value} ms", 45, weight=550, anchor="ls")
        text(draw, (left, 146), word, 18, NORMAL if value is not None else CRITICAL, 550)
    text(draw, (38, 190), "Interfaces", 18, SECONDARY)
    if not status["links"]:
        text(draw, (38, 214), "No interfaces visible", 19, SECONDARY)
    for i, (name, state, address) in enumerate(status["links"][:3]):
        y = 212 + i * 26
        if i:
            draw.line((38, y, 442, y), fill=HAIRLINE)
        text(draw, (38, y + 3), f"{name} · {state.capitalize()}", 19, PRIMARY, 550, width=250)
        text(draw, (442, y + 4), address or "—", 18, SECONDARY, anchor="ra", width=160)
    return image.convert("RGB")


def render_market(now, quotes):
    image, draw = canvas((18, 56, 462, PANEL_BOTTOM))
    fetched = None
    try:
        fetched = datetime.fromisoformat(quotes["fetched"]) if quotes else None
    except (KeyError, ValueError, TypeError):
        fetched = None
    # Quotes are point-in-time by nature, so the fetch time always shows.
    header(draw, "Markets", now, fetched)
    page_indicator(draw, "markets")
    entries = (quotes or {}).get("quotes") or [None] * 3
    if any(entry and entry["value"] is not None for entry in entries):
        # Beside the header stamp rather than on it: the stamp owns the corner.
        text(draw, (300, 24), "Yahoo Finance", 19, SECONDARY, 500, anchor="ra")
    for i, ((label, _symbol, decimals), entry) in enumerate(zip(MARKET_INSTRUMENTS, entries)):
        top = 56 + i * 79
        if i:
            draw.line((38, top, 442, top), fill=HAIRLINE)
        text(draw, (38, top + 6), label, 18, SECONDARY, 550)
        if entry is None or entry["value"] is None:
            text(draw, (442, top + 8), "—", 25, SECONDARY, 550, anchor="ra", width=150)
            continue
        sparkline(draw, (38, top + 26, 280, top + 66), (entry["series"],), (NORMAL,))
        text(draw, (442, top + 8), f"{entry['value']:.{decimals}f}", 25, PRIMARY, 550, anchor="ra", width=150)
        change = entry["change"]
        colour = SECONDARY if change is None else NORMAL if change > 0 else CRITICAL if change < 0 else SECONDARY
        text(draw, (442, top + 38), "—" if change is None else f"{change:+.2f}%", 18, colour, 550, anchor="ra", width=150)
    if not any(entry and entry["value"] is not None for entry in entries):
        text(draw, (38, 76), "Quotes unavailable", 19, SECONDARY)
    return image.convert("RGB")


def render_history(now, history):
    """Three quiet trend rows: label, dominant current value, static polyline."""
    image, draw = canvas((18, 56, 462, PANEL_BOTTOM))
    header(draw, "History", now)
    page_indicator(draw, "history")
    sections = (("CPU load", (history["cpu"],), "%"),
                ("Memory", (history["mem"],), "%"),
                ("Network throughput", (history["net"],), " kB/s"))
    if not any(group[0] for _, group, _ in sections):
        text(draw, (38, 76), "Collecting samples — charts appear after the first rotation", 19, SECONDARY, width=404)
        return image.convert("RGB")
    for i, (label, series_groups, unit) in enumerate(sections):
        top = 56 + i * 79
        if i:
            draw.line((38, top, 442, top), fill=HAIRLINE)
        text(draw, (38, top + 6), label, 18, SECONDARY, 550)
        latest = series_groups[0][-1] if series_groups[0] else None
        text(draw, (442, top + 4), "—" if latest is None else f"{latest}{unit}",
             25, PRIMARY, 550, anchor="ra", width=180)
        sparkline(draw, (38, top + 32, 330, top + 68), series_groups, (NORMAL,))
    return image.convert("RGB")


def render_storage(now, depth):
    image, draw = canvas((18, 56, 462, 170), (18, 182, 462, PANEL_BOTTOM))
    header(draw, "Storage detail", now)
    page_indicator(draw, "storage")
    if depth is None:
        text(draw, (38, 76), "Storage detail unavailable", 19, SECONDARY)
        return image.convert("RGB")
    text(draw, (38, 58), "Pool I/O per second", 18, SECONDARY)
    rates = sorted(depth["rates"].items())[:3]
    for i, (name, io) in enumerate(rates):
        y = 82 + i * 22
        if i:
            draw.line((38, y - 4, 442, y - 4), fill=HAIRLINE)
        text(draw, (38, y), name, 19, PRIMARY, 550, width=170)
        text(draw, (442, y), f"{io[0]} / {io[1]}", 20, PRIMARY, 550, anchor="ra", width=140)
    if len(depth["rates"]) > 3:
        text(draw, (38, 148), f"+{len(depth['rates']) - 3} more pools", 18, SECONDARY)
    epochs = depth["oldest"]
    if epochs:
        pool, epoch = min(epochs.items(), key=lambda item: item[1])
        age_text = f"{snapshot_age(epoch, now)} ({pool})"
    else:
        age_text = "—"
    errors = depth["errors"]
    healthy = all(word.startswith("No known") for _, word in errors) if errors else None
    faulty = next((word for _, word in errors if not word.startswith("No known")), None)
    arc = depth["arc"]
    rows = (("ARC hits since boot", "—" if arc is None else f"{arc}%", NORMAL if arc is not None else SECONDARY),
            ("Data errors", "—" if healthy is None else ("No known data errors" if healthy else faulty),
             SECONDARY if healthy is not False else CRITICAL),
            ("Oldest snapshot", age_text, PRIMARY))
    for i, (label, value, colour) in enumerate(rows):
        y = 194 + i * 32
        if i:
            draw.line((38, y - 8, 442, y - 8), fill=HAIRLINE)
        text(draw, (38, y), label, 18, SECONDARY, width=200)
        text(draw, (442, y - 1), value, 19, colour, 550, anchor="ra", width=220)
    return image.convert("RGB")


def render_clock(now, forecast=None, updated=None):
    """Draw the clock. Pass `updated`, when the weather was fetched, only if it is out of date."""
    image, draw = canvas((18, 174, 462, PANEL_BOTTOM))
    page_indicator(draw, "clock")

    def label(position, value, size, colour=PRIMARY, weight=400, anchor="la", width=None):
        text(draw, position, value, size, colour, weight, anchor, width)

    label((24, 18), now.strftime("%A, %d %B").replace(" 0", " "), 22, SECONDARY, 550)
    label((240, 105), now.strftime("%H:%M"), 112, weight=550, anchor="mm")
    label((38, 188), "Worsley", 26, weight=650)
    label((38, 217), "Manchester", 18, SECONDARY)
    if forecast is None:
        label((38, 263), "Weather unavailable", 19, SECONDARY)
        label((442, 220), "—°", 52, anchor="ra")
    else:
        # Third-party data earns its plain-text credit, per DESIGN.md.
        label((456, 21), "Open-Meteo", 19, SECONDARY, 500, anchor="ra")
        code, day = forecast["code"], forecast["day"]
        label((442, 187), f"{forecast['temp']}°", 56, weight=450, anchor="ra")
        label((38, 244), condition(code), 20, weight=550)
        label((442, 258), f"H {forecast['high']}°   L {forecast['low']}°", 18, SECONDARY, anchor="ra")
        surroundings = [part for part in (
            f"AQI {forecast['aqi']}" if forecast.get("aqi") is not None else None,
            f"UV {forecast['uv']}" if forecast.get("uv") is not None else None,
            f"Sets {forecast['sunset']}" if forecast.get("sunset") else None,
            forecast.get("moon")) if part]
        if updated:
            label((38, 268), updated.strftime("Updated %H:%M"), 18, SECONDARY)
        elif surroundings:
            label((38, 268), " · ".join(surroundings), 18, SECONDARY, width=404)
        # A compact, original weather glyph.
        if code == 0:
            draw.ellipse((222, 218, 251, 247), fill="#ffda82" if day else "#e2ebff")
            if day:
                for i in range(8):
                    angle = i * math.pi / 4
                    draw.line((237 + 19 * math.cos(angle), 233 + 19 * math.sin(angle),
                               237 + 24 * math.cos(angle), 233 + 24 * math.sin(angle)),
                              fill="#ffda82", width=3)
            else:
                draw.ellipse((233, 212, 257, 236), fill="#495574")
        else:
            if code in (1, 2):
                draw.ellipse((213, 210, 240, 237), fill="#ffda82" if day else "#e2ebff")
            draw.rounded_rectangle((214, 231, 260, 249), radius=9, fill="#dceaff")
            draw.ellipse((223, 216, 249, 245), fill="#dceaff")
            if code >= 51 and code not in (71, 73, 75, 77, 85, 86):
                for x in (224, 237, 250):
                    draw.line((x, 254, x - 3, 263), fill="#91c6ff", width=3)
    return image.convert("RGB")


def packet(command, x=0, y=0, right=0, bottom=0):
    coordinates = (x << 30) | (y << 20) | (right << 10) | bottom
    return coordinates.to_bytes(5, "big") + bytes([command])


def rgb565(image):
    result = bytearray(WIDTH * HEIGHT * 2)
    for offset, (r, g, b) in enumerate(image.getdata()):
        struct.pack_into("<H", result, offset * 2, (r >> 3) << 11 | (g >> 2) << 5 | b >> 3)
    return result


ALERT_LOCK = threading.Lock()
ALERTS = deque(maxlen=5)  # newest first, shared between the API thread and the renderer


def record_alert(source, message):
    """Store one sanitised webhook alert; control characters become word breaks."""
    spaced = "".join(character if character.isprintable() else " " for character in message)
    entry = {"source": " ".join(source.split())[:64],
             "message": " ".join(spaced.split())[:280],
             "received": datetime.now(LONDON).isoformat(timespec="seconds")}
    with ALERT_LOCK:
        ALERTS.appendleft(entry)
    return len(ALERTS)


def recent_alerts():
    with ALERT_LOCK:
        return list(ALERTS)


_network_cache = CachedCollector("Network status", network_status, 120)


def load_local_api():
    raw = os.environ.get("SATURN_LOCAL_API_PORT", "")
    return int(raw) if raw.isdigit() and 1 <= int(raw) <= 65535 else None


def build_snapshot(state, deep=False):
    """JSON-serialisable view of what the display knows, for loopback consumers."""
    now = datetime.now(LONDON)
    snapshot = {"generated": now.isoformat(timespec="seconds"),
                "display": {"page": state.get("current_page"), "blackout": state["blackout"]},
                "sources": {name: {"value": source["value"],
                                   "updated": source["updated"].isoformat() if source["updated"] else None,
                                   "stale": source["stale"]}
                            for name, source in state["sources"].items()},
                "history": {key: list(values)[-60:] for key, values in state["history"].items()},
                "alerts": recent_alerts()}
    if deep:
        snapshot["storage"] = _storage_depth.get()
        snapshot["network"] = _network_cache.get()
        freshness = attempt("Configuration age", config_freshness)
        snapshot["configuration"] = None if freshness is None else {
            **freshness, "swapped": freshness["swapped"].isoformat()}
    return snapshot


def start_local_api(port, state):
    """Loopback-only metrics and alert intake; request failures never touch the display loop."""

    class Handler(BaseHTTPRequestHandler):
        server_version = "SaturnScreen/1.0"

        def log_message(self, log_format, *args):
            logging.info("local-api " + log_format, *args)

        def respond(self, code, payload):
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            try:
                path, _, query = self.path.partition("?")
                if path != "/snapshot.json":
                    self.respond(404, {"error": "not found"})
                elif query == "deep=1":
                    self.respond(200, build_snapshot(state, deep=True))
                else:
                    self.respond(200, build_snapshot(state))
            except Exception as error:
                logging.warning("Snapshot failed: %s", error)
                self.respond(500, {"error": "snapshot unavailable"})

        def do_POST(self):
            try:
                if self.path.partition("?")[0] != "/alert":
                    self.respond(404, {"error": "not found"})
                    return
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= 4096:
                    self.respond(400, {"error": "body must be 1..4096 bytes"})
                    return
                payload = json.loads(self.rfile.read(length))
                source, message = payload.get("source"), payload.get("message")
                if not isinstance(source, str) or not isinstance(message, str) or not message.strip():
                    self.respond(400, {"error": "source and message are required strings"})
                    return
                self.respond(200, {"stored": record_alert(source, message)})
            except Exception as error:
                logging.warning("Alert intake failed: %s", error)
                self.respond(400, {"error": "unparsable alert"})

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, name="local-api", daemon=True).start()
    logging.info("Local API listening on 127.0.0.1:%d", port)
    return server


def send_frame(port, image):
    pixels = rgb565(image)
    port.write(packet(197, right=WIDTH - 1, bottom=HEIGHT - 1))
    for offset in range(0, len(pixels), WIDTH * 8):
        port.write(pixels[offset:offset + WIDTH * 8])
    port.flush()


def make_source(name, fetch, interval):
    """A time-scheduled fetch keeping the last good value, like weather and news always did."""
    return {"name": name, "fetch": fetch, "interval": interval,
            "value": None, "updated": None, "stale": False, "due": 0.0}


def tick_source(source, clock=time.monotonic):
    if clock() < source["due"]:
        return
    latest = attempt(source["name"], source["fetch"])
    if latest:
        source.update(value=latest, updated=datetime.now(LONDON), stale=False,
                      due=clock() + source["interval"])
    else:
        source.update(stale=True, due=clock() + 60)


def resolve_pages(raw=None):
    """Validate SATURN_PAGES, falling back to the default set when malformed."""
    if raw is None:
        raw = os.environ.get("SATURN_PAGES", "")
    if not raw:
        return DEFAULT_PAGES
    try:
        names = json.loads(raw)
    except ValueError:
        logging.warning("Invalid SATURN_PAGES; using the default page set")
        return DEFAULT_PAGES
    valid = (isinstance(names, list) and names
             and all(isinstance(name, str) and name in DEFAULT_PAGES for name in names)
             and len(set(names)) == len(names))
    if not valid:
        logging.warning("SATURN_PAGES must be a non-empty list of distinct known pages; using the default")
        return DEFAULT_PAGES
    return tuple(names)


def load_quiet_hours():
    """Parse SATURN_QUIET_HOURS, ignoring anything malformed in favour of defaults."""
    fallback = {"enable": False, "start": "23:00", "end": "05:00"}
    raw = os.environ.get("SATURN_QUIET_HOURS", "")
    if not raw:
        return fallback
    try:
        cfg = json.loads(raw)
    except ValueError:
        logging.warning("Invalid SATURN_QUIET_HOURS; using defaults")
        return fallback
    start, end = cfg.get("start", "23:00"), cfg.get("end", "05:00")
    pattern = re.compile(r"(\d{2}):(\d{2})$")
    for value in (start, end):
        match = pattern.fullmatch(value) if isinstance(value, str) else None
        if not match or not (int(match[1]) <= 23 and int(match[2]) <= 59):
            logging.warning("SATURN_QUIET_HOURS needs HH:MM times; using defaults")
            return fallback
    return {"enable": bool(cfg.get("enable", False)), "start": start, "end": end}


def minutes_of(value):
    hour, minute = value.split(":")
    return int(hour) * 60 + int(minute)


def night_active(now, quiet):
    """True inside [start, end) on local wall-clock time, across midnight when needed."""
    if not quiet["enable"]:
        return False
    start, end = minutes_of(quiet["start"]), minutes_of(quiet["end"])
    moment = now.hour * 60 + now.minute
    if start <= end:
        return start <= moment < end
    return moment >= start or moment < end


def enter_blackout(port, state):
    send_frame(port, Image.new("RGB", (WIDTH, HEIGHT)))
    port.write(packet(110, 255))
    state["blackout"] = True
    logging.info("Quiet hours: display off")


def exit_blackout(port, state, brightness):
    port.write(packet(110, round(255 * (1 - brightness / 100))))
    state["blackout"] = False
    state["force"] = True
    logging.info("Quiet hours ended: display restored")


def install_signals(state):
    def note(signum, _frame):
        state["signal"] = signum

    signal.signal(signal.SIGUSR1, note)
    signal.signal(signal.SIGUSR2, note)


def stepped(position, delta, count):
    return (position + delta) % count


def rotation_step(position, sticky, pages, target):
    """Apply one dwell boundary: an issue holds its page, otherwise rotation advances."""
    if target:
        sticky = target
    elif sticky is not None:
        sticky = None
    else:
        position = stepped(position, 1, len(pages))
    return position, sticky, sticky or pages[position % len(pages)]


def health_issue_page(pages, cfg):
    """Return the first enabled page owning a hard issue, checking only what it can show."""
    issues = []
    services = cfg["services"]
    if "services" in pages and services:
        units = attempt("Service states", lambda: unit_status(tuple(services.values()))) or {}
        if any(units.get(unit, {}).get("ActiveState") != "active" for unit in services.values()):
            issues.append("services")
    if "zfs" in pages:
        pools = attempt("Pool health", zpools)
        if pools and any(health != "ONLINE" for _, health, _ in pools):
            issues.append("zfs")
    return next((page for page in ("services", "zfs") if page in issues), None)


def frame_for(page, now, state, cfg):
    """Collect one page's data and render it, keeping the historical inline fetching."""
    if page == "system":
        return render_system(now, cpu_percent(state["cpu_before"], state["cpu_after"]),
                             memory_percent(), cpu_temperature(), p100_temperature())
    if page == "zfs":
        return render_zfs(now, zpools())
    if page == "news":
        source = state["sources"]["news"]
        return render_news(now, source["value"], source["updated"] if source["stale"] else None,
                           alerts=recent_alerts() or None)
    if page == "voxloom":
        return render_voxloom(now, attempt("Voxloom", lambda: voxloom_status(cfg["voxloom_url"])))
    if page == "gpu":
        status = attempt("GPU", lambda: gpu_status(cfg["ollama_url"]))
        return render_gpu(now, status, token_rate(cfg["ollama_url"]) if status else None)
    if page == "backups":
        return render_backups(now, attempt("Backups", lambda: backup_status(cfg["backups"])))
    if page == "services":
        return render_services(now, cfg["services"],
                               attempt("Services", lambda: service_status(cfg["services"], cfg["health_urls"])))
    if page == "hardware":
        return render_hardware(now, attempt("Hardware sensors", hardware_sensors))
    if page == "rebuild":
        return render_rebuild(now, attempt("Configuration age", config_freshness))
    if page == "network":
        return render_network(now, _network_cache.get())
    if page == "storage":
        return render_storage(now, _storage_depth.get())
    if page == "markets":
        return render_market(now, _markets.get())
    if page == "history":
        return render_history(now, state["history"])
    source = state["sources"]["weather"]
    return render_clock(now, source["value"], source["updated"] if source["stale"] else None)


def sample_frame(page, now):
    """Deterministic sample data per page, shared by previews, contact sheets and audits."""
    if page == "system":
        return render_system(now, 23, 41, 45, 68)
    if page == "zfs":
        return render_zfs(now, [("saturn", "ONLINE", 23), ("titan", "ONLINE", 32),
                                ("iapetus", "ONLINE", 37), ("rhea", "ONLINE", 99)])
    if page == "news":
        alert = {"source": "uptime-kuma", "message": "BookOrbit health check failed twice in ten minutes",
                 "received": (now - timedelta(minutes=6)).isoformat()}
        return render_news(now, [
            "Sample headline that fits on one line",
            "A longer sample headline that needs a second line to fit on the display",
            "A sample headline as long as the longest ones in the feed, which runs on to a third line of text"],
            alerts=[alert])
    if page == "voxloom":
        return render_voxloom(now, ({"queued": 31, "completed": 7, "failed": 3}, [
            {"id": "sample-audiobook", "title": "Theorem Proving in Lean 4", "kind": "audiobook",
             "state": "generating", "attempt": 0, "max_attempts": 3, "completed_stages": ["extracting"],
             "generation_progress": "45% 450/1000", "generation_device": "Tesla P100",
             "bar_percent": 45, "eta": "42m"},
            {"id": "sample-podcast", "title": "Inside the Transformer", "kind": "podcast",
             "state": "generating", "attempt": 1, "max_attempts": 3, "completed_stages": ["extracting"],
             "generation_progress": "Episode 1 of 1", "generation_device": "Auto (Notebook)",
             "bar_percent": 25, "eta": None}]))
    if page == "gpu":
        model = {"name": "qwen4:35b", "size": 22908463104, "size_vram": 22908463104,
                 "expires_at": (now + timedelta(hours=5)).isoformat()}
        return render_gpu(now, ([("Tesla P100-PCIE-16GB", 64, 11200, 16384, 68),
                                 ("Quadro P620", 32, 1200, 2048, 51)], [model]), rate=7.4)
    if page == "backups":
        return render_backups(now, ([("Saturn → Titan", "inactive", now - timedelta(hours=5), True, "0"),
                                     ("Titan → Iapetus", "activating", now, False, "2"),
                                     ("Rhea → Hyperion", "failed", None, False, "1")],
                                    [("iapetus", "Scrubbing 64.2%", True)]))
    if page == "services":
        services = {name: name for name in ("Caddy", "BookOrbit", "Voxloom", "Open Notebook", "Audiobookshelf", "Ollama")}
        units = {name: {"ActiveState": "active", "HTTPHealth": "Healthy"} for name in services}
        units["Voxloom"]["LastError"] = "12:43"
        units["Ollama"] = {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "1"}
        return render_services(now, services, units)
    if page == "hardware":
        return render_hardware(now, ([("Tdie", 52), ("NVMe", 41), ("Motherboard", 33)],
                                     [("nct6798", 1240), ("it8686", 860)],
                                     [("nvme0n1", "Samsung SSD 970 EVO Plus 1TB")]))
    if page == "rebuild":
        return render_rebuild(now, {"days": 12, "swapped": now - timedelta(days=12, hours=5),
                                    "kernel_pending": True, "drift": True})
    if page == "network":
        return render_network(now, {"latencies": [24, None], "rtt": 24, "dns": 11,
                                    "links": [("enp5s0", "up", "192.168.1.50"), ("wlan0", "down", None)]})
    if page == "history":
        def wave(base, swing, phase):
            return [round(base + swing * math.sin(i / 4 + phase) + (i * 13) % 5) for i in range(24)]
        return render_history(now, {"cpu": wave(34, 12, 0.0), "mem": wave(48, 6, 1.3),
                                    "net": wave(320, 180, 2.1)})
    if page == "storage":
        return render_storage(now, {
            "rates": {"iapetus": (0, 0), "rhea": (0, 1), "saturn": (20, 179), "titan": (79, 82)},
            "arc": 97,
            "errors": [(name, "No known data errors")
                       for name in ("iapetus", "rhea", "saturn", "titan")],
            "oldest": {"rhea": int((now - timedelta(days=78, hours=3)).timestamp()),
                       "saturn": int((now - timedelta(days=12, hours=4)).timestamp())}})
    if page == "markets":
        def market_wave(base, swing, phase):
            return [round(base + swing * math.sin(i / 3 + phase), 4) for i in range(22)]
        def market_entry(base, swing, phase):
            series = market_wave(base, swing, phase)
            return {"value": series[-1],
                    "change": round(100 * (series[-1] - series[-2]) / series[-2], 2),
                    "series": series}
        return render_market(now, {
            "quotes": [market_entry(580, 6, 0.3), market_entry(8200, 90, 1.1), market_entry(0.743, 0.012, 2.2)],
            "fetched": now.isoformat(timespec="seconds")})
    if page == "clock":
        return render_clock(now, {"temp": 8, "code": 2, "day": True, "high": 10, "low": 4,
                                  "uv": 2, "sunrise": "08:31", "sunset": "15:58",
                                  "aqi": 3, "moon": "Waxing gibbous"})
    raise ValueError(f"unknown page {page}")


def render_contact_sheet(now):
    """Combine every enabled page into one grid, four across."""
    cols = min(4, len(PAGES))
    rows = (len(PAGES) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * WIDTH, rows * HEIGHT))
    for index, page in enumerate(PAGES):
        sheet.paste(sample_frame(page, now), ((index % cols) * WIDTH, (index // cols) * HEIGHT))
    return sheet


def luminance(colour):
    def channel(value):
        scaled = value / 255
        return scaled / 12.92 if scaled <= 0.03928 else ((scaled + 0.055) / 1.055) ** 2.4
    red, green, blue = (channel(value) for value in colour)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(foreground, background):
    darker, lighter = sorted((luminance(foreground), luminance(background)))
    return (lighter + 0.05) / (darker + 0.05)


def parse_colour(value):
    return tuple(int(value[index:index + 2], 16) for index in (1, 3, 5))


def check_contrast():
    """Audit every sample page in every theme: each text run against the brightest pixels behind it.

    Pages are rendered without glyphs, so the measurement reflects the panel surface
    text would sit on, never the text measured against itself.
    """
    global RECORD_TEXT, SUPPRESS_TEXT
    now = datetime.now(LONDON)
    worst = (math.inf, "")
    RECORD_TEXT = SUPPRESS_TEXT = True
    try:
        for theme in THEMES:
            set_theme(theme)
            for page in DEFAULT_PAGES:
                TEXT_RUNS.clear()
                frame = sample_frame(page, now)
                pixels = frame.load()
                for box, colour in TEXT_RUNS:
                    left, top = max(0, box[0] - 1), max(0, box[1] - 1)
                    right, bottom = min(WIDTH, box[2] + 2), min(HEIGHT, box[3] + 2)
                    brightest = max((pixels[x, y] for x in range(left, right, 2)
                                     for y in range(top, bottom, 2)), key=luminance)
                    ratio = contrast_ratio(parse_colour(colour), brightest)
                    if ratio < worst[0]:
                        worst = (ratio, f"{theme}/{page}: {colour} on brightest panel pixel")
                    if ratio < CONTRAST_MIN:
                        print(f"FAIL contrast {theme}/{page}: {colour} measures {ratio:.2f}:1, below {CONTRAST_MIN}:1")
    finally:
        RECORD_TEXT = SUPPRESS_TEXT = False
        set_theme(resolve_theme())
    print(f"Worst text contrast: {worst[0]:.2f}:1 ({worst[1]})")
    return worst[0] >= CONTRAST_MIN


def selftest():
    """Check the scheduler, configuration and layout logic without hardware or network."""
    failures = []

    def check(name, condition):
        if not condition:
            failures.append(name)

    # Night windows, including the wrap across midnight and exact boundaries.
    overnight = {"enable": True, "start": "23:00", "end": "05:00"}
    daytime = {"enable": True, "start": "01:00", "end": "02:00"}
    at = lambda h, m: datetime(2026, 1, 1, h, m, tzinfo=LONDON)
    check("night 22:59 off", not night_active(at(22, 59), overnight))
    check("night 23:00 on", night_active(at(23, 0), overnight))
    check("night 04:59 on", night_active(at(4, 59), overnight))
    check("night 05:00 off", not night_active(at(5, 0), overnight))
    check("night 12:00 off", not night_active(at(12, 0), overnight))
    check("same-day window", night_active(at(1, 30), daytime) and not night_active(at(2, 0), daytime))
    check("disabled never", not night_active(at(23, 30), {"enable": False, "start": "23:00", "end": "05:00"}))

    # Page-set resolution falls back safely.
    check("default pages", resolve_pages("") == DEFAULT_PAGES)
    check("subset honoured", resolve_pages('["clock", "news"]') == ("clock", "news"))
    check("bad json falls back", resolve_pages("{oops") == DEFAULT_PAGES)
    check("unknown page falls back", resolve_pages('["clock", "teatime"]') == DEFAULT_PAGES)
    check("duplicate falls back", resolve_pages('["clock", "clock"]') == DEFAULT_PAGES)
    check("empty falls back", resolve_pages("[]") == DEFAULT_PAGES)

    # Quiet-hour configuration parsing.
    saved = os.environ.get("SATURN_QUIET_HOURS")
    try:
        os.environ["SATURN_QUIET_HOURS"] = '{"enable": true, "start": "22:30", "end": "06:15"}'
        check("quiet parsed", load_quiet_hours() == {"enable": True, "start": "22:30", "end": "06:15"})
        os.environ["SATURN_QUIET_HOURS"] = '{"enable": true, "start": "99:99"}'
        check("quiet bad time falls back", load_quiet_hours()["enable"] is False)
        os.environ["SATURN_QUIET_HOURS"] = "{not json"
        check("quiet bad json falls back", load_quiet_hours() == {"enable": False, "start": "23:00", "end": "05:00"})
    finally:
        if saved is None:
            os.environ.pop("SATURN_QUIET_HOURS", None)
        else:
            os.environ["SATURN_QUIET_HOURS"] = saved

    # Carousel marks fit and centre for any enabled page count.
    usable = WIDTH - 48
    for count in range(1, 25):
        width, gap = indicator_layout(count)
        check(f"layout {count} mark width", width >= 3)
        check(f"layout {count} gap", gap >= 2)
        for index in range(count):
            total = sum(width for i in range(count) if i != index) + 16 + gap * (count - 1)
            check(f"layout {count} fits at {index}", total <= usable)
            check(f"layout {count} centres at {index}", (WIDTH - total) // 2 >= 0)

    # Rotation, sticky jumps and manual stepping.
    pages = ("clock", "system", "zfs")
    check("advance", rotation_step(0, None, pages, None)[0] == 1)
    check("wrap", rotation_step(2, None, pages, None)[0] == 0)
    pos, sticky, shown = rotation_step(1, None, pages, "zfs")
    check("jump holds", (pos, sticky, shown) == (1, "zfs", "zfs"))
    pos, sticky, shown = rotation_step(pos, sticky, pages, "zfs")
    check("sticky repeats without advancing", (pos, sticky, shown) == (1, "zfs", "zfs"))
    pos, sticky, shown = rotation_step(pos, sticky, pages, None)
    check("resume clears sticky", (pos, sticky, shown) == (1, None, "system"))
    check("usr1 forward", stepped(2, 1, 3) == 0)
    check("usr2 backward", stepped(0, -1, 3) == 2)

    # Scheduled sources retry quickly when failing and settle when succeeding.
    clock = [0.0]
    def fail():
        raise OSError("down")
    source = make_source("Test", fail, 600)
    tick_source(source, lambda: clock[0])
    check("source failure marks stale", source["stale"] and source["value"] is None)
    check("source failure retries in 60s", clock[0] + 60 == source["due"])
    source = make_source("Test", lambda: ("ok",), 600)
    tick_source(source, lambda: clock[0])
    check("source success stores value", source["value"] == ("ok",) and not source["stale"])
    check("source success honours interval", source["due"] == clock[0] + 600)
    tick_source(source, lambda: clock[0] + 599)
    check("source not refetched early", source["updated"] is not None)

    # Uptime phrasing, backup truthfulness inputs and hardware parsing.
    check("uptick days", format_uptick(3 * 86400 + 2 * 3600 + 600) == "up 3d 2h")
    check("uptick hours", format_uptick(90 * 60) == "up 1h 30m")
    check("uptick minutes", format_uptick(125) == "up 2m")
    recent = int((time.clock_gettime(time.CLOCK_BOOTTIME) - 125) * 1e6)
    check("streak from monotonic", (uptime_streak({"ExecMainStartTimestampMonotonic": str(recent)}) or "").startswith("up "))
    check("streak absent when stopped", uptime_streak({"ExecMainStartTimestampMonotonic": "0"}) is None)
    now_dt = datetime(2026, 12, 28, 12, 0, tzinfo=LONDON)
    check("stale past threshold", is_stale(now_dt - timedelta(hours=4), 3, now_dt))
    check("stale within threshold", not is_stale(now_dt - timedelta(hours=2), 3, now_dt))
    check("stale needs threshold", not is_stale(now_dt - timedelta(days=9), None, now_dt))
    check("stale needs history", not is_stale(None, 3, now_dt))
    normalized = normalize_backups({"A": "u.service", "B": {"unit": "v.service", "staleAfterHours": 3},
                                    "C": {"unit": "w.service", "staleAfterHours": 0}, "D": 123})
    check("backup coercion", normalized == {"A": {"unit": "u.service", "stale_after_hours": None},
                                            "B": {"unit": "v.service", "stale_after_hours": 3.0},
                                            "C": {"unit": "w.service", "stale_after_hours": None}})
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        hwmon = root / "hwmon0"
        hwmon.mkdir()
        (hwmon / "name").write_text("testdriver")
        (hwmon / "temp1_input").write_text("52000")
        (hwmon / "temp1_label").write_text("Tdie")
        (hwmon / "temp2_input").write_text("not-a-number")
        (hwmon / "fan1_input").write_text("1240")
        block = root / "block" / "sda" / "device"
        block.mkdir(parents=True)
        (block / "model").write_text("Test Disk 1TB")
        temps, fans, drives = hardware_sensors(root, root / "block")
        check("sensor temps parsed", temps == [("Tdie", 52)])
        check("sensor fans parsed", fans == [("testdriver", 1240)])
        check("sensor drives parsed", drives == [("sda", "Test Disk 1TB")])
    check("closed port unreachable", tcp_latency("127.0.0.1", 1, timeout=0.3) is None)

    # Storage parsers against captured real-world shapes, chart maths and cache rules.
    fixture = ("iapetus     1.13T   694G      0      0    784   306K\n"
               "rhea        24.6M   318G      0      1    471  11.5K\n"
               "----------  -----  -----  -----  -----  -----  -----\n"
               "iapetus     1.13T   694G      3      7    880   310K\n"
               "rhea        24.6M   318G      1      2    475  11.6K\n")
    check("iostat last sample wins", parse_iostat(fixture) == {"iapetus": (3, 7), "rhea": (1, 2)})
    status_fixture = ("  pool: alpha\n    state: Online\nerrors: No known data errors\n"
                      "  pool: beta\n    state: Online\nerrors: Found 2 data errors\n")
    parsed_errors = parse_zfs_errors(status_fixture)
    check("error words parsed", dict(parsed_errors)["beta"] == "Found 2 data errors")
    check("problem pools first", parsed_errors[0][0] == "beta")
    snaps = "rhea/secure@a\t1791758026\nsaturn/root@b\t1800000000\nrhea/other@c\t1799000000\n"
    check("snapshot ages first-seen", parse_snapshot_lines(snaps, ["saturn", "rhea"])
          == {"rhea": 1791758026, "saturn": 1800000000})
    reference = datetime(2027, 1, 1, 12, 0, tzinfo=LONDON)
    check("snapshot age days", snapshot_age(int(reference.timestamp()) - (12 * 86400 + 4 * 3600), reference) == "12d 4h")
    check("snapshot age hours", snapshot_age(int(reference.timestamp()) - 3 * 3600, reference) == "3h")
    check("chart endpoints", chart_points((0, 0, 100, 20), [0, 10], 0, 10) == [(0, 19), (100, 4)])
    check("chart flat stays low", chart_points((0, 0, 100, 20), [5, 5], 5, 5) == [(0, 19), (100, 19)])
    check("rate kilobytes", rate_kb((0, 0), (5120, 5120), 10) == 1)
    check("rate needs history", rate_kb(None, (1, 1), 1) is None)
    with tempfile.TemporaryDirectory() as tmp:
        arc_file = Path(tmp) / "arcstats"
        arc_file.write_text("name                            type data\n"
                            "hits                            4    12710342172\n"
                            "iohits                          4    36040301\n"
                            "misses                          4    342662485\n")
        check("arc hit share", arc_hit_share(arc_file) == 97)
        dev = Path(tmp) / "netdev"
        dev.write_text("Inter-Remove|  M\n  fa  ce |bytes...\n"
                       " lo:   0 0 0 0 0 0 0 0     0 0 0 0 0 0 0 0\n"
                       " eth0: 1234 5 0 0 0 0 0 0 4321 6 0 0 0 0 0 0\n")
        check("net bytes skip loopback", net_bytes(dev) == (1234, 4321))
    calls, clock = [], [0.0]
    outcomes = [None, None, "fresh", "updated"]
    def scripted():
        calls.append(clock[0])
        return outcomes[len(calls) - 1]
    collector = CachedCollector("Probe", scripted, 300, clock=lambda: clock[0])
    check("collector miss stays none", collector.get() is None)
    clock[0] = 10.0
    check("collector retries while empty", collector.get() is None)
    clock[0] = 400.0
    check("collector stores success", collector.get() == "fresh")
    clock[0] = 500.0
    check("collector serves cached", collector.get() == "fresh" and len(calls) == 3)
    clock[0] = 800.0
    check("collector refreshes past ttl", collector.get() == "updated" and len(calls) == 4)

    # Weather context, Voxloom estimate maths and Ollama metric parsing.
    check("moon new anchor", moon_phase(datetime(2000, 1, 6).date()) == "New")
    check("moon full anchor", moon_phase(datetime(2000, 1, 21).date()) == "Full")
    check("progress parsed", parse_generation_progress("45% 450/1000") == (45, 450, 1000))
    check("progress bare percent", parse_generation_progress("12% done") == (12, None, None))
    check("progress episode unmatched", parse_generation_progress("Episode 1 of 1") == (None, None, None))
    check("eta from rate", eta_text([(0.0, 10.0), (600.0, 25.0)]) == "50m")
    check("eta needs spread", eta_text([(0.0, 10.0), (3.0, 20.0)]) is None)
    check("eta flat is unknown", eta_text([(0.0, 10.0), (600.0, 10.0)]) is None)
    check("eta far future capped", eta_text([(0.0, 10.0), (600.0, 10.001)]) is None)
    tokens_fixture = ('# HELP example\nx_tokens_total{model="a"} 100\nplain_counter 5\n'
                      'y_token_count 25\nmalformed line without value\n')
    check("token totals summed", parse_token_totals(tokens_fixture) == 125.0)

    # Loopback API parsing, alert hygiene and snapshot serialisation.
    saved_port = os.environ.get("SATURN_LOCAL_API_PORT")
    try:
        os.environ["SATURN_LOCAL_API_PORT"] = "8790"
        check("api port parsed", load_local_api() == 8790)
        os.environ["SATURN_LOCAL_API_PORT"] = "not-a-port"
        check("api port rejected", load_local_api() is None)
        os.environ.pop("SATURN_LOCAL_API_PORT")
        check("api port optional", load_local_api() is None)
    finally:
        if saved_port is None:
            os.environ.pop("SATURN_LOCAL_API_PORT", None)
        else:
            os.environ["SATURN_LOCAL_API_PORT"] = saved_port
    record_alert("  uptime   kuma ", "bad\x00 control\nchar   spaces\tend ")
    stored = recent_alerts()[0]
    check("alert sanitised", stored["message"] == "bad control char spaces end")
    check("alert source trimmed", stored["source"] == "uptime kuma")
    fake_state = {"sources": {"weather": make_source("Weather", lambda: ("v",), 600)},
                  "history": {"cpu": deque(maxlen=4)}, "blackout": False}
    tick_source(fake_state["sources"]["weather"], clock=lambda: 99.0)
    serialised = json.dumps(build_snapshot(fake_state))
    check("snapshot serialises", '"weather"' in serialised and '"history"' in serialised)
    set_theme("ember")
    check("theme switch binds", THEME is THEMES["ember"] and background() is not None)
    set_theme("midnight")

    # Market payload parsing against the Yahoo shape, nulls and short series included.
    value, change, series = parse_market_close({"chart": {"result": [{"indicators": {"quote": [{"close": [100.0, None, 102.5, 101.25]}]}}]}})
    check("market parses closes", (value, series) == (101.25, [100.0, 102.5, 101.25]))
    check("market change maths", change == -1.22)
    single = parse_market_close({"chart": {"result": [{"indicators": {"quote": [{"close": [50.0, None]}]}}]}})
    check("market single close has no change", single[1] is None)
    try:
        parse_market_close({"chart": {"result": [{"indicators": {"quote": [{"close": [None]}]}}]}})
        check("market empty raises", False)
    except ValueError:
        check("market empty raises", True)

    check("sample contrast audit", check_contrast())

    if failures:
        for name in failures:
            print(f"FAIL {name}")
        return False
    print("All self-test checks passed.")
    return True


def append_history(state):
    """Sample chart series once per drawn frame, so windows span rotations, not ticks."""
    history = state["history"]
    ticks = cpu_times()
    percent = cpu_percent(state["hist_cpu"], ticks)
    state["hist_cpu"] = ticks
    if percent is not None:
        history["cpu"].append(percent)
    memory = memory_percent()
    if memory is not None:
        history["mem"].append(memory)
    links = net_bytes()
    mono = time.monotonic()
    rate = rate_kb(state["hist_net"], links, mono - state["hist_net_at"])
    state["hist_net"], state["hist_net_at"] = links, mono
    if rate is not None:
        history["net"].append(rate)


def run(args):
    import serial

    pages = PAGES
    quiet = load_quiet_hours()
    jump_issues = os.environ.get("SATURN_JUMP_ISSUES", "1") != "0"
    cfg = {"services": json.loads(os.environ.get("SATURN_SERVICES", "{}")),
           "health_urls": json.loads(os.environ.get("SATURN_HEALTH_URLS", "{}")),
           "backups": normalize_backups(json.loads(os.environ.get("SATURN_BACKUPS", "{}"))),
           "voxloom_url": os.environ.get("SATURN_VOXLOOM_URL", "http://127.0.0.1:8788/api/v1"),
           "ollama_url": os.environ.get("SATURN_OLLAMA_URL", "http://127.0.0.1:11434")}
    ticks = cpu_times()
    state = {"sources": {"weather": make_source("Weather", weather, 600),
                         "news": make_source("News", news, 900)},
             "cpu_before": ticks, "cpu_after": ticks,
             "position": 0, "sticky": None, "due": time.monotonic(),
             "minute": None, "force": True, "signal": None, "blackout": False,
             "hist_cpu": ticks, "hist_net": None, "hist_net_at": time.monotonic(),
             "history": {"cpu": deque(maxlen=HISTORY_SAMPLES),
                         "mem": deque(maxlen=HISTORY_SAMPLES),
                         "net": deque(maxlen=HISTORY_SAMPLES)}}
    install_signals(state)
    set_theme(resolve_theme())
    api_port = load_local_api()
    if api_port:
        start_local_api(api_port, state)
    with serial.Serial(args.device, 115200, timeout=2, write_timeout=10,
                       rtscts=True, exclusive=True) as port:
        time.sleep(1)
        port.reset_input_buffer()
        port.write(bytes([69]) * 6)
        response = port.read(6)
        if not response:
            logging.warning("No HELLO reply; using the known 3.5-inch revision A protocol")
        elif response != bytes([1]) * 6:
            raise RuntimeError(f"Unexpected USB monitor identification: {response.hex()}")
        port.reset_input_buffer()
        port.write(packet(109))
        port.write(packet(110, round(255 * (1 - args.brightness / 100))))
        port.write(packet(121) + struct.pack(">BHH", 100, HEIGHT, WIDTH) + bytes(5))
        port.write(packet(102))
        orientation = 103 if args.reverse else 102
        port.write(packet(121) + struct.pack(">BHH", orientation, WIDTH, HEIGHT) + bytes(5))
        now = datetime.now(LONDON)
        if night_active(now, quiet):
            enter_blackout(port, state)
        while True:
            # A half-second tick keeps signals, jumps and the night boundary prompt.
            time.sleep(0.5)
            now = datetime.now(LONDON)
            mono = time.monotonic()
            if state["signal"] is not None:
                step = 1 if state["signal"] == signal.SIGUSR1 else -1
                state["position"] = stepped(state["position"], step, len(pages))
                state["sticky"] = None
                state["signal"] = None
                state["due"] = mono + args.rotate
                state["force"] = True
            active = night_active(now, quiet)
            if active and not state["blackout"]:
                enter_blackout(port, state)
            elif not active and state["blackout"]:
                exit_blackout(port, state, args.brightness)
            # CPU load is averaged across each tick, whatever page is showing.
            state["cpu_before"], state["cpu_after"] = state["cpu_after"], cpu_times()
            for source in state["sources"].values():
                tick_source(source)
            minute = (now.hour, now.minute)
            minute_changed = minute != state["minute"]
            state["minute"] = minute
            if state["blackout"]:
                continue
            if not (state["force"] or minute_changed or mono >= state["due"]):
                continue
            state["force"] = False
            if mono >= state["due"]:
                state["due"] = mono + args.rotate
                target = health_issue_page(pages, cfg) if jump_issues else None
                if target and state["sticky"] != target:
                    logging.info("Issue detected; holding the %s page", target)
                elif not target and state["sticky"]:
                    logging.info("Issue resolved; resuming rotation")
                state["position"], state["sticky"], page = rotation_step(
                    state["position"], state["sticky"], pages, target)
            else:
                page = state["sticky"] or pages[state["position"] % len(pages)]
            state["current_page"] = page
            send_frame(port, frame_for(page, now, state, cfg))
            logging.info("Sent %s page for %s", page, now.strftime("%H:%M"))
            append_history(state)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="/dev/saturn-screen")
    parser.add_argument("--brightness", type=int, choices=range(101), default=75)
    parser.add_argument("--reverse", action="store_true")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--preview", help="Render a sample PNG of one page without hardware or network")
    modes.add_argument("--preview-all", dest="preview_all", metavar="PNG",
                       help="Render every enabled page into one contact-sheet PNG")
    parser.add_argument("--check-contrast", action="store_true",
                        help="Measure sample-page text contrast and exit nonzero below 4.5:1")
    parser.add_argument("--selftest", action="store_true", help="Run the built-in logic checks and exit")
    parser.add_argument("--page", help="Page to preview; defaults to clock when enabled")
    parser.add_argument("--theme", choices=tuple(THEMES),
                        help="Palette for previews and audits (runtime default: SATURN_THEME)")
    parser.add_argument("--rotate", type=int, choices=range(5, 3601), default=15,
                        metavar="SECONDS", help="Time each page is shown, 5 to 3600 (default: 15)")
    args = parser.parse_args()
    if args.selftest:
        sys.exit(0 if selftest() else 1)
    set_theme(args.theme or resolve_theme())
    if args.check_contrast:
        sys.exit(0 if check_contrast() else 1)
    PAGES[:] = resolve_pages()
    if args.preview or args.preview_all:
        now = datetime.now(LONDON)
        if args.preview:
            if args.page is None:
                args.page = "clock" if "clock" in PAGES else PAGES[0]
            elif args.page not in PAGES:
                parser.error(f"--page {args.page} is not enabled; enabled pages: {', '.join(PAGES)}")
            sample_frame(args.page, now).save(args.preview)
        else:
            render_contact_sheet(now).save(args.preview_all)
    else:
        run(args)


if __name__ == "__main__":
    main()
