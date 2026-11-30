"""
Adds the Bevy theme to every HTML page without editing Horilla's templates:
- swaps Horilla's orange colours for Bevy green (bevy_ui.palette.recolor),
- loads bevy.css and bevy.js at the end of <head>.
Partial HTML responses (HTMX) are recoloured too. JSON, files and streamed
responses are left alone. Turned off with BEVY_UI_ENABLED=False.
"""

from django.conf import settings
from django.templatetags.static import static

from bevy_ui.palette import recolor

VERSION = "9"


def _head_tags():
    css = static("bevy_ui/bevy.css") + "?v=" + VERSION
    js = static("bevy_ui/bevy.js") + "?v=" + VERSION
    return (
        f'<link rel="stylesheet" href="{css}" data-bevy-ui>'
        f'<script src="{js}" defer data-bevy-ui></script>'
    )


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
        text = recolor(text)
        if "</head>" in text and "data-bevy-ui" not in text:
            text = text.replace("</head>", _head_tags() + "</head>", 1)
            text = text.replace("<body", '<body data-bevy-theme="1"', 1) if "data-bevy-theme" not in text else text
        response.content = text.encode(charset)
        if response.has_header("Content-Length"):
            response["Content-Length"] = str(len(response.content))
        return response
