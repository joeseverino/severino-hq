"""What the gates answer the browser with: the origin, the static files and the face they are drawn in."""

import mimetypes
import re
from functools import cache
from pathlib import Path

from django.contrib.staticfiles import finders

# Secure, as HQ is only ever served: a page in a secure context prefetches a
# link on press, and one over plain http is refused it.
ORIGIN = "https://hq.example.test"

# The nonce a page a test puts together carries on its script tags, and the
# policy it is answered with names (gate.policy): HQ's script-src admits only
# a script whose tag carries the response's nonce.
NONCE = "hq-browser-gate"

# A face the stylesheet lets the browser skip when it is late (`font-display:
# optional`). A late face is drawn in the fallback for the page's whole life,
# so on a loaded machine a wrapping check would read one page in either face
# from run to run. The gate's copy waits for its face instead, and every
# measure waits for the fonts (`FONTS_READY`): each page is read in the face
# a reader whose font arrived in time sees.
_LATE_FACE = re.compile(rb"font-display:\s*optional")


@cache
def static_file(name):
    """A static file's type and body, read once a process: routing a request
    turns the browser's own cache off, so every load asks for each again."""

    asset = finders.find(name)
    if not asset:
        return None
    content_type = mimetypes.guess_type(asset)[0] or "application/octet-stream"
    body = Path(asset).read_bytes()
    if content_type == "text/css":
        body = _LATE_FACE.sub(b"font-display: block", body)
    return content_type, body
