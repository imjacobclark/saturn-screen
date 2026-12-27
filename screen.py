"""Render and drive the USB35INCHIPSV2 landscape display."""
import argparse
import json
import logging
import math
import os
import struct
import time
from datetime import datetime
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 480, 320
LONDON = ZoneInfo("Europe/London")
FONT = os.environ.get("SATURN_FONT", "InterVariable.ttf")
WEATHER_URL = (
    "https://api.open-meteo.com/v1/forecast?latitude=53.50&longitude=-2.38"
    "&current=temperature_2m,weather_code,is_day&daily=temperature_2m_max,temperature_2m_min"
    "&timezone=Europe%2FLondon&forecast_days=1"
)


def weather():
    with urlopen(WEATHER_URL, timeout=8) as response:
        data = json.load(response)
    current, daily = data["current"], data["daily"]
    return (round(current["temperature_2m"]), current["weather_code"],
            bool(current["is_day"]), round(daily["temperature_2m_max"][0]),
            round(daily["temperature_2m_min"][0]))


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


def background():
    image = Image.new("RGB", (WIDTH, HEIGHT))
    pixels = image.load()
    for y in range(HEIGHT):
        for x in range(WIDTH):
            glow = math.exp(-((x - 370) ** 2 + (y - 25) ** 2) / 38000)
            blue = math.exp(-((x - 40) ** 2 + (y - 310) ** 2) / 45000)
            pixels[x, y] = (int(13 + 46 * glow + 5 * blue),
                            int(22 + 37 * glow + 32 * blue),
                            int(40 + 65 * glow + 70 * blue))
    return image


def render(now, forecast=None, stale=False):
    image = background().convert("RGBA")
    overlay = Image.new("RGBA", image.size)
    panel = ImageDraw.Draw(overlay)
    panel.rounded_rectangle((18, 174, 462, 302), radius=25,
                            fill=(255, 255, 255, 27), outline=(255, 255, 255, 65), width=1)
    image = Image.alpha_composite(image, overlay)
    draw = ImageDraw.Draw(image)

    def label(position, value, size, colour="#ffffff", weight=400, anchor="la"):
        font = ImageFont.truetype(FONT, size)
        font.set_variation_by_axes([min(32, max(14, size)), weight])
        draw.text(position, value, font=font, fill=colour, anchor=anchor)

    label((24, 20), now.strftime("%A, %d %B").replace(" 0", " "), 21, "#c8d8ed", 500)
    label((240, 104), now.strftime("%H:%M"), 104, weight=500, anchor="mm")
    label((38, 188), "Worsley", 26, weight=650)
    label((38, 219), "Manchester", 16, "#c5d5e9")
    if forecast is None:
        label((38, 263), "Weather unavailable", 19, "#c5d5e9")
        label((439, 220), "—°", 52, anchor="ra")
    else:
        temp, code, day, high, low = forecast
        label((439, 187), f"{temp}°", 56, weight=450, anchor="ra")
        label((38, 250), condition(code), 20, weight=550)
        label((439, 264), f"H {high}°   L {low}°", 17, "#c5d5e9", anchor="ra")
        if stale:
            label((38, 278), "Last available weather", 12, "#c5d5e9")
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
                draw.ellipse((213, 210, 240, 237), fill="#ffda82")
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

    forecast = None
    next_weather = 0
    stale = False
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
                try:
                    forecast = weather()
                    stale = False
                except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
                    logging.warning("Weather update failed: %s", error)
                    stale = True
                next_weather = time.monotonic() + (60 if stale else 600)
            now = datetime.now(LONDON)
            pixels = rgb565(render(now, forecast, stale))
            port.write(packet(197, right=WIDTH - 1, bottom=HEIGHT - 1))
            for offset in range(0, len(pixels), WIDTH * 8):
                port.write(pixels[offset:offset + WIDTH * 8])
            port.flush()
            logging.info("Sent %dx%d frame for %s", WIDTH, HEIGHT, now.strftime("%H:%M"))
            time.sleep(max(0.1, 60 - datetime.now(LONDON).second))


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", default="/dev/saturn-screen")
    parser.add_argument("--brightness", type=int, choices=range(101), default=75)
    parser.add_argument("--reverse", action="store_true")
    parser.add_argument("--preview", help="Render a sample PNG without hardware or network")
    args = parser.parse_args()
    if args.preview:
        render(datetime.now(LONDON), (8, 2, True, 10, 4)).save(args.preview)
    else:
        run(args)


if __name__ == "__main__":
    main()
