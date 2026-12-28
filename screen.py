"""Render and drive the USB35INCHIPSV2 landscape display. Design rules: DESIGN.md."""
import argparse
import json
import logging
import math
import os
import struct
import subprocess
import time
from datetime import datetime
from functools import lru_cache
from http.client import HTTPException
from pathlib import Path
from urllib.request import urlopen
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFilter, ImageFont

WIDTH, HEIGHT = 480, 320
LONDON = ZoneInfo("Europe/London")
FONT = os.environ.get("SATURN_FONT", "InterVariable.ttf")
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=53.50&longitude=-2.38"
    "&current=temperature_2m,weather_code,is_day&daily=temperature_2m_max,temperature_2m_min"
    "&timezone=Europe%2FLondon&forecast_days=1"
)
NEWS_URL = "https://feeds.bbci.co.uk/news/rss.xml"
PAGES = ("clock", "system", "zfs", "news")
PRIMARY, SECONDARY = "#f7f9ff", "#d0dced"
NORMAL, WARNING, CRITICAL = "#8abfff", "#ffd58a", "#ffb3ae"
TRACK, HAIRLINE = "#192237", "#54637b"
PANEL_RADIUS = 24
PANEL_BOTTOM = 294


def weather():
    with urlopen(WEATHER_URL, timeout=8) as response:
        data = json.load(response)
    current, daily = data["current"], data["daily"]
    return (round(current["temperature_2m"]), current["weather_code"],
            bool(current["is_day"]), round(daily["temperature_2m_max"][0]),
            round(daily["temperature_2m_min"][0]))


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
    except (OSError, HTTPException, ElementTree.ParseError,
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


@lru_cache(maxsize=1)
def background():
    image = Image.new("RGB", (WIDTH, HEIGHT))
    pixels = image.load()
    for y in range(HEIGHT):
        for x in range(WIDTH):
            glow = math.exp(-((x - 370) ** 2 + (y - 25) ** 2) / 38000)
            blue = math.exp(-((x - 40) ** 2 + (y - 310) ** 2) / 45000)
            pixels[x, y] = (int(9 + 25 * glow + 5 * blue),
                            int(15 + 20 * glow + 24 * blue),
                            int(28 + 43 * glow + 53 * blue))
    return image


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
    draw.text(position, value, font=font, fill=colour, anchor=anchor)


def header(draw, title, now, updated=None):
    text(draw, (24, 18), title, 25, PRIMARY, 650)
    stamp = now.strftime("%H:%M") if updated is None else updated.strftime("Updated %H:%M")
    text(draw, (456, 21), stamp, 19, SECONDARY, 500, "ra")


def page_indicator(draw, page):
    """Show carousel position through shape and brightness, without interactive controls."""
    widths = [16 if name == page else 6 for name in PAGES]
    left = (WIDTH - sum(widths) - 8 * (len(widths) - 1)) // 2
    for name, width in zip(PAGES, widths):
        draw.rounded_rectangle((left, 307, left + width, 312), radius=3,
                               fill=PRIMARY if name == page else HAIRLINE)
        left += width + 8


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


def gauge(draw, box, used):
    if used is None:
        return
    left, top, right, bottom = box
    height = bottom - top
    draw.rounded_rectangle(box, radius=height // 2, fill=TRACK)
    filled = round((right - left) * used / 100)
    if filled:
        draw.rounded_rectangle((left, top, left + filled, bottom),
                               radius=min(height // 2, filled // 2), fill=usage_colour(used))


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


def render_news(now, headlines=None, updated=None):
    """Draw the headlines. Pass `updated`, when they were fetched, only if they are out of date."""
    image, draw = canvas((18, 56, 462, PANEL_BOTTOM))
    header(draw, "BBC News", now, updated)
    page_indicator(draw, "news")
    if not headlines:
        text(draw, (38, 76), "Headlines unavailable", 19, SECONDARY)
        return image.convert("RGB")
    for row, headline in enumerate(headlines):
        top = 56 + row * 79
        if row:
            draw.line((38, top, 442, top), fill=HAIRLINE)
        lines = wrap(headline, 20, 550, 404, 3)
        for index, line in enumerate(lines):
            middle = top + 40 + round((index - (len(lines) - 1) / 2) * 24)
            text(draw, (38, middle), line, 20, weight=550, anchor="lm", width=404)
    return image.convert("RGB")


def render_clock(now, forecast=None, updated=None):
    """Draw the clock. Pass `updated`, when the weather was fetched, only if it is out of date."""
    image, draw = canvas((18, 174, 462, PANEL_BOTTOM))
    page_indicator(draw, "clock")

    def label(position, value, size, colour=PRIMARY, weight=400, anchor="la"):
        text(draw, position, value, size, colour, weight, anchor)

    label((24, 18), now.strftime("%A, %d %B").replace(" 0", " "), 22, SECONDARY, 550)
    label((240, 105), now.strftime("%H:%M"), 112, weight=550, anchor="mm")
    label((38, 188), "Worsley", 26, weight=650)
    label((38, 217), "Manchester", 18, SECONDARY)
    if forecast is None:
        label((38, 263), "Weather unavailable", 19, SECONDARY)
        label((442, 220), "—°", 52, anchor="ra")
    else:
        temp, code, day, high, low = forecast
        label((442, 187), f"{temp}°", 56, weight=450, anchor="ra")
        label((38, 244), condition(code), 20, weight=550)
        label((442, 258), f"H {high}°   L {low}°", 18, SECONDARY, anchor="ra")
        if updated:
            label((38, 268), updated.strftime("Updated %H:%M"), 18, SECONDARY)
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


def run(args):
    import serial

    forecast = weather_updated = None
    next_weather = 0
    stale = False
    headlines = news_updated = None
    next_news = 0
    news_stale = False
    cpu_before = cpu_times()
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
        while True:
            if time.monotonic() >= next_weather:
                latest = attempt("Weather", weather)
                stale = latest is None
                if latest:
                    forecast, weather_updated = latest, datetime.now(LONDON)
                next_weather = time.monotonic() + (60 if stale else 600)
            if time.monotonic() >= next_news:
                latest = attempt("News", news)
                news_stale = latest is None
                if latest:
                    headlines, news_updated = latest, datetime.now(LONDON)
                next_news = time.monotonic() + (60 if news_stale else 900)
            now = datetime.now(LONDON)
            page = PAGES[int(now.timestamp() // args.rotate) % len(PAGES)]
            cpu_after = cpu_times()
            if page == "system":
                frame = render_system(now, cpu_percent(cpu_before, cpu_after), memory_percent(),
                                      cpu_temperature(), p100_temperature())
            elif page == "zfs":
                frame = render_zfs(now, zpools())
            elif page == "news":
                frame = render_news(now, headlines, news_updated if news_stale else None)
            else:
                frame = render_clock(now, forecast, weather_updated if stale else None)
            # CPU load is averaged from the previous frame to this one.
            cpu_before = cpu_after
            pixels = rgb565(frame)
            port.write(packet(197, right=WIDTH - 1, bottom=HEIGHT - 1))
            for offset in range(0, len(pixels), WIDTH * 8):
                port.write(pixels[offset:offset + WIDTH * 8])
            port.flush()
            logging.info("Sent %s page for %s", page, now.strftime("%H:%M"))
            # Wake just after the next page change or minute, so the time is never stale.
            drawn = now.timestamp()
            due = drawn + min(args.rotate - drawn % args.rotate, 60 - drawn % 60) + 0.05
            time.sleep(max(0, due - time.time()))


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="/dev/saturn-screen")
    parser.add_argument("--brightness", type=int, choices=range(101), default=75)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--preview", help="Render a sample PNG without hardware or network")
    parser.add_argument("--page", choices=PAGES, default="clock", help="Page to preview")
    parser.add_argument("--rotate", type=int, choices=range(5, 3601), default=15,
                        metavar="SECONDS", help="Time each page is shown, 5 to 3600 (default: 15)")
    args = parser.parse_args()
    if args.preview:
        now = datetime.now(LONDON)
        if args.page == "system":
            frame = render_system(now, 23, 41, 45, 68)
        elif args.page == "zfs":
            frame = render_zfs(now, [("saturn", "ONLINE", 23), ("titan", "ONLINE", 32),
                                     ("iapetus", "ONLINE", 37), ("rhea", "ONLINE", 99)])
        elif args.page == "news":
            frame = render_news(now, [
                "Sample headline that fits on one line",
                "A longer sample headline that needs a second line to fit on the display",
                "A sample headline as long as the longest ones in the feed, which runs on to a third line of text"])
        else:
            frame = render_clock(now, (8, 2, True, 10, 4))
        frame.save(args.preview)
    else:
        run(args)


if __name__ == "__main__":
    main()
