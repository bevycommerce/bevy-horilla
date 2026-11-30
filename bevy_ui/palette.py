"""
Bevy People Operations colours, and the map from Horilla's orange theme to them.

Horilla's own palette (horilla_theme/models.py, the default "orange" theme) is
written directly into many templates and stylesheets. The Bevy theme swaps each
of those colours for its Bevy equivalent at runtime (HTML) and at build time
(CSS, see `manage.py bevy_ui_build`), so Horilla's files stay untouched.
"""

import colorsys
import re
from functools import lru_cache

TOKENS = {
    "green": "#17654E",
    "dark": "#103E32",
    "mint": "#EAF3ED",
    "ink": "#18332A",
    "muted": "#66776E",
    "border": "#DDE6E0",
    "canvas": "#F5F7F3",
}

# Horilla orange family -> Bevy green family (lower-case keys, no '#').
HEX_MAP = {
    "e54f38": "17654E",  # primary 600
    "e34e38": "17654E",
    "ce4732": "14594A",  # primary 700
    "ac3b2a": "103E32",  # primary 800
    "672419": "0B2E25",  # primary 900
    "f7c8c1": "B9D6C6",  # primary 500
    "fbe5e1": "DDEBE2",  # primary 400
    "fcedeb": "E3EFE7",  # primary 300
    "fef6f5": "F2F7F3",  # primary 200
    "fff5f1": "EAF3ED",  # primary 100
}

RGB_MAP = {
    (229, 79, 56): (23, 101, 78),
    (227, 78, 56): (23, 101, 78),
    (206, 71, 50): (20, 89, 74),
}

_HEX_RE = re.compile(r"#([0-9a-fA-F]{6})(?![0-9a-fA-F])")
_RGB_RE = re.compile(r"rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*([,)])")

# Horilla's orange shades sit at hue 6.5-13.5 degrees. Pure reds (danger, below 6.5)
# and amber/orange warnings (above 13) are left alone.
_HUE_MIN, _HUE_MAX = 6.5 / 360, 13.5 / 360
_GREEN_HUE = 160 / 360


@lru_cache(maxsize=4096)
def map_rgb(r, g, b):
    """Return the Bevy colour for one Horilla orange shade, or None to keep it."""
    key = "%02x%02x%02x" % (r, g, b)
    if key in HEX_MAP:
        v = HEX_MAP[key]
        return int(v[0:2], 16), int(v[2:4], 16), int(v[4:6], 16)
    if (r, g, b) in RGB_MAP:
        return RGB_MAP[(r, g, b)]
    h, light, sat = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
    if not (_HUE_MIN <= h <= _HUE_MAX) or sat < 0.45 or light < 0.04:
        return None
    if light >= 0.8:  # tints and backgrounds keep their lightness
        new_l, new_s = light, min(sat, 0.32)
    else:  # solid shades become a deep green
        new_l, new_s = max(0.08, light * 0.55), 0.6
    nr, ng, nb = colorsys.hls_to_rgb(_GREEN_HUE, new_l, new_s)
    return round(nr * 255), round(ng * 255), round(nb * 255)


def _hex(match):
    raw = match.group(1)
    new = map_rgb(int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16))
    if new is None:
        return match.group(0)
    return "#%02X%02X%02X" % new


def _rgb(match):
    vals = tuple(int(match.group(i)) for i in (1, 2, 3))
    if max(vals) > 255:
        return match.group(0)
    new = map_rgb(*vals)
    if new is None:
        return match.group(0)
    prefix = match.group(0).split("(")[0]
    return f"{prefix}({new[0]}, {new[1]}, {new[2]}{match.group(4)}"


def recolor(text):
    """Swap Horilla's orange colours for Bevy green in any HTML/CSS text."""
    return _RGB_RE.sub(_rgb, _HEX_RE.sub(_hex, text))
