"""Validate the self-contained HTML accepted by the mini app runtime."""

import re
from html.parser import HTMLParser

from .sources import SOURCE_IDS

APP_HTML_LIMIT = 512 * 1024
NETWORK_URL = re.compile(r"(?:\b(?:https?|wss?|ftp)\s*:|(?:^|[\s(,\"'])//(?=[a-z0-9.-]))", re.IGNORECASE)
SECRET_FIELD = re.compile(r"""\btype\b["']?\s*[=:,]\s*["'`]?password\b|\b(?:one-time-code|(?:current|new)-password|cc-(?:number|csc|exp))\b""", re.IGNORECASE)
URL_ATTRIBUTES = {"action", "background", "cite", "data", "formaction", "href", "ping", "poster",
                  "src", "srcset", "xlink:href"}


class BundleParser(HTMLParser):
    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag in {"base", "iframe", "frame", "object", "embed", "link"}:
            raise ValueError(f"<{tag}> is unavailable in a mini app")
        if tag == "meta" and "http-equiv" in attributes:
            raise ValueError("Mini apps cannot provide HTTP-equivalent metadata")
        if tag == "script" and "src" in attributes:
            raise ValueError("Mini app scripts must be inline")
        for name, value in attrs:
            if name in URL_ATTRIBUTES and value and not value.strip().lower().startswith(("#", "data:image/")):
                raise ValueError("Mini app URLs must be fragment links or inline data images")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def validate_app_html(html):
    try:
        size = len(html.encode("utf-8"))
    except UnicodeError as exc:
        raise ValueError("Mini app HTML must be valid UTF-8") from exc
    if not html.strip() or size > APP_HTML_LIMIT:
        raise ValueError("Mini app HTML must contain between 1 byte and 512 KiB")
    if NETWORK_URL.search(html):
        raise ValueError("Network URLs are unavailable in mini apps. Use a granted source instead.")
    if SECRET_FIELD.search(html):
        raise ValueError("A mini app may not ask for a password, a code or a card: the agent would read what is typed. Ask for a secret in the chat with Hermes")
    BundleParser().feed(html)
    return html


def validate_grants(grants):
    if len(set(grants)) != len(grants) or not set(grants) <= SOURCE_IDS:
        raise ValueError("grants must contain distinct allowed OyMessage source IDs")
    return grants
