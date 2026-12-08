"""
Adds the Bevy theme to every HTML page without editing Horilla's templates:
- swaps Horilla's orange colours for Bevy green in styles, scripts and colour
  attributes (bevy_ui.palette.recolor_html); page text and form values stay
  as they are,
- loads bevy.css, bevy-phone.css and bevy.js at the end of <head>,
- shows "Bevy" instead of the default name "Horilla" in the browser tab
  (page title and the timer title) and uses the Bevy tab icon, unless a
  company name or icon is set (white labelling),
- shows the work timer in the browser tab only to someone who signed in
  today (or is still signed in from yesterday); everyone else sees just the
  name,
- says "Get started with Bevy HR" on the dashboard setup banner, and "Bevy HR"
  in the version label and settings, with a Bevy example email on login.
Partial HTML responses (HTMX) are recoloured too. JSON, files and streamed
responses are left alone. Turned off with BEVY_UI_ENABLED=False.
"""

import re
from datetime import timedelta

from django.apps import apps
from django.conf import settings
from django.db.models import Q
from django.templatetags.static import static
from django.utils import timezone

from bevy_ui.palette import recolor_html

VERSION = "15"

_DEFAULT_NAME = "Horilla"
_BRAND_NAME = "Bevy"
_TITLE_RE = re.compile(r"(<title\b[^>]*>)(.*?)(</title>)", re.S | re.I)
_COMPANY_DATA = 'id="whiteLabelCompany" data-company="%s"'
_ICONS = {
    "favicons/favicon-32x32.png": "bevy_ui/favicons/favicon-32x32.png",
    "favicons/favicon-16x16.png": "bevy_ui/favicons/favicon-16x16.png",
    "favicons/apple-touch-icon.png": "bevy_ui/favicons/apple-touch-icon.png",
}
_BANNER_OLD = 'class="hcl-title">Get started with Horilla HR<'
_BANNER_NEW = 'class="hcl-title">Get started with Bevy HR<'
# Other fixed Horilla texts shown on screen (exact text, so people's own data is never changed)
_TEXTS = {
    "e.g. adam.luis@horilla.com": "e.g. name@bevycommerce.com",
    'title="Horilla HR version ': 'title="Bevy HR version ',
}
# "Horilla HR 2.3.0" in Settings > System preferences > About
# Logo files that now hold the Bevy logo under Horilla's old names. Static files
# are cached for a year (browsers and Cloudflare), so the link gets a version,
# or people who saw the old logo keep seeing it.
_LOGOS = (
    "horilla_theme/assets/img/logo.svg",
    "horilla_theme/assets/img/horilla-logo.png",
    "images/ui/auth-logo.png",
    "images/ui/horilla-logo.png",
    "images/ui/horilla-sticker-round.png",
)
_LOGO_RE = re.compile(r"(/static/(?:%s))(['\"])" % "|".join(re.escape(p) for p in _LOGOS))
_ABOUT_RE = re.compile(r'>(\s*)Horilla HR(\s*<span class="font-semibold select-text">)')
# Horilla's timer script fills only a <title> that has the time-runner class.
_TIMER_TITLE = '<title class="time-runner stop-runner">'


def _head_tags():
    css = static("bevy_ui/bevy.css") + "?v=" + VERSION
    phone_css = static("bevy_ui/bevy-phone.css") + "?v=" + VERSION
    js = static("bevy_ui/bevy.js") + "?v=" + VERSION
    return (
        f'<link rel="stylesheet" href="{css}" data-bevy-ui>'
        f'<link rel="stylesheet" href="{phone_css}" data-bevy-ui>'
        f'<script src="{js}" defer data-bevy-ui></script>'
    )


def brand_html(text):
    """Bevy name and icon in the browser tab, only where Horilla's defaults are shown."""
    # With white labelling on, the title and the timer name hold the company's own
    # name (for example "Horilla Logistics"), which is kept as it is.
    if not getattr(settings, "WHITE_LABELLING", False):
        text = _TITLE_RE.sub(
            lambda m: m.group(1) + re.sub(r"\b%s\b" % _DEFAULT_NAME, _BRAND_NAME, m.group(2)) + m.group(3),
            text,
            count=1,
        )
        # the timer script (timeRunner.js) writes this name into the tab title
        text = text.replace(_COMPANY_DATA % _DEFAULT_NAME, _COMPANY_DATA % _BRAND_NAME)
    for old, new in _ICONS.items():
        text = text.replace('href="%s"' % static(old), 'href="%s?v=%s"' % (static(new), VERSION))
    for old, new in _TEXTS.items():
        text = text.replace(old, new)
    text = _LOGO_RE.sub(r"\1?v=" + VERSION + r"\2", text)
    text = _ABOUT_RE.sub(r">\1Bevy HR\2", text)
    return text.replace(_BANNER_OLD, _BANNER_NEW)


def signed_in_today(user):
    """True if the person signed in today, or is still signed in from yesterday (night shift)."""
    if not apps.is_installed("attendance"):
        return True
    employee = getattr(user, "employee_get", None)
    if employee is None:
        return False
    today = timezone.localdate()
    return employee.employee_attendance_activities.filter(
        Q(attendance_date=today)
        | Q(attendance_date=today - timedelta(days=1), clock_out__isnull=True)
    ).exists()


def timer_title(text, request):
    """Keep only the name in the tab (no 00:00:00 or yesterday's time) until the person signs in today."""
    if _TIMER_TITLE not in text or signed_in_today(getattr(request, "user", None)):
        return text
    return text.replace(_TIMER_TITLE, "<title>", 1)


class BevyThemeMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if not getattr(settings, "BEVY_UI_ENABLED", True):
            return response
        if getattr(response, "streaming", False) or response.get("Content-Encoding"):
            return response
        if "text/html" not in response.get("Content-Type", ""):
            return response
        charset = getattr(response, "charset", None) or "utf-8"
        try:
            text = response.content.decode(charset)
        except (UnicodeDecodeError, AttributeError):
            return response
        text = timer_title(brand_html(recolor_html(text)), request)
        head_end = text.find("</head>")
        if head_end != -1 and static("bevy_ui/bevy.css") not in text[:head_end]:
            text = text[:head_end] + _head_tags() + text[head_end:]
            text = re.sub(r"<body\b(?![^>]*data-bevy-theme)", '<body data-bevy-theme="1"', text, count=1)
        response.content = text.encode(charset)
        if response.has_header("Content-Length"):
            response["Content-Length"] = str(len(response.content))
        return response
