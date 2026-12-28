"""The bridge's bounds and how a peer on its socket is named, read the same way by HQ's server and the worker's client."""

import socket
import struct
import sys
from typing import Any

# The most bytes one bridge request or answer may be.
MAX_BODY_BYTES = 64 * 1024 * 1024
# What a run's report calls a part of its readings it leaves out, by which HQ knows they are not all there.
STATED_PART = "of what the playbook stated"

# <sys/un.h> on macOS, which the socket module does not export.
_DARWIN_SOL_LOCAL = 0
_DARWIN_LOCAL_PEERCRED = 1
# struct xucred: version, uid, then the group list.
_DARWIN_XUCRED = struct.Struct("IIh2x16I")
# struct ucred: pid, uid, gid.
_LINUX_UCRED = struct.Struct("3i")


def peer_uid(connection: Any) -> int | None:
    """The uid of the process on the other end, as the kernel recorded it at connect.

    None when it cannot be read, which a caller treats as a stranger.
    """

    # One branch per platform, so the type checker reads the one it runs on.
    if sys.platform == "linux":
        level, option, credentials = socket.SOL_SOCKET, socket.SO_PEERCRED, _LINUX_UCRED
    elif sys.platform == "darwin":
        level, option, credentials = _DARWIN_SOL_LOCAL, _DARWIN_LOCAL_PEERCRED, _DARWIN_XUCRED
    else:
        return None
    try:
        return int(credentials.unpack(connection.getsockopt(level, option, credentials.size))[1])
    except OSError, struct.error:
        return None
