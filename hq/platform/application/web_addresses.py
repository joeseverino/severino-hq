"""What an address HQ did not write may be as a link: an http(s) URL a reader
can follow, or nothing."""

from typing import Any
from urllib.parse import urlsplit


def web_url(value: Any) -> str:
    """``value`` when it is an http(s) URL naming a host, else "".

    What an href may be when someone else wrote it: a reading, an attestation,
    a manifest, a form on the public site. A ``javascript:`` or ``data:`` link
    on an operator's page is a phishing line at best, so it is not one.
    """

    text = _as_read(value)
    try:
        parts = urlsplit(text)
    except ValueError:  # a bracketed host that is no IPv6 address
        return ""
    return text if parts.scheme in ("http", "https") and parts.hostname else ""


def https_url(value: Any) -> str:
    """``value`` when it is an https URL naming a host, else "": a ``web_url``
    HQ may also send a request to, or a credential over."""

    text = web_url(value)
    return text if urlsplit(text).scheme == "https" else ""


def commit_page(repository: str, commit: str, *, since: str = "") -> str:
    """The page of ``commit`` on the git host whose page of its repository is
    ``repository``, or, given an earlier commit ``since``, of all that changed from there to it."""

    return web_url(f"{repository}/compare/{since}...{commit}" if since else f"{repository}/commit/{commit}")


def link_url(value: Any) -> str:
    """``value`` when it is a page in HQ (a path) or a ``web_url``, else ""."""

    text = _as_read(value)
    # A path that starts with two slashes, as a browser reads it, names
    # another host.
    if text.startswith("/") and not text.startswith("//"):
        return text
    return web_url(text)


def _as_read(value: Any) -> str:
    """``value`` as a browser reads it in an href, or "" when the two would differ."""

    text = str(value or "").strip()
    # A browser drops control characters Python's parser keeps, so the two
    # would disagree about what the link names.
    if any(ord(character) < 0x20 or ord(character) == 0x7F for character in text):
        return ""
    # A browser reads a backslash in an http(s) address as a slash, so the
    # href is written as the browser reads it, never as a second spelling.
    return text.replace("\\", "/")
