"""The development servers' Uvicorn, listening on both loopback stacks when its host is loopback.

A browser asks `localhost` for ::1 as readily as 127.0.0.1, and Uvicorn's
command line binds one host (Kludex/uvicorn#1528), so this binds both and hands
the sockets to Uvicorn's server and reloader. The bound port goes in
`UVICORN_PORT`, which the sign-in link names.
"""

import argparse
import contextlib
import errno
import os
import socket
import sys

from uvicorn import Config, Server
from uvicorn.config import LOGGING_CONFIG
from uvicorn.supervisors import ChangeReload

from hq.config.networks import is_loopback
from hq.config.serve import GRACEFUL_SHUTDOWN_SECONDS

APPLICATION = "hq.config.dev_asgi:migrated_application"
LOOPBACK = ("127.0.0.1", "::1")
# The steps of its own start and stop go unsaid; a reload and a failure do not.
QUIET = LOGGING_CONFIG | {"loggers": LOGGING_CONFIG["loggers"] | {"uvicorn.error": {"level": "WARNING"}}}


def listeners(host: str, port: int) -> list[socket.socket]:
    """Sockets bound on one port: both loopback stacks for a loopback host, else ``host`` alone."""

    bound = []
    for each in LOOPBACK if is_loopback(host) else (host,):
        family = socket.AF_INET6 if ":" in each else socket.AF_INET
        # TCP named, as Uvicorn's own bind does, so asyncio turns Nagle off on each connection it accepts.
        sock = socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        sock.bind((each, port))
        # Port 0 is chosen by the first bind, and the next takes the same one.
        port = sock.getsockname()[1]
        sock.set_inheritable(True)
        bound.append(sock)
    return bound


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--reload", action="store_true")
    parser.add_argument("--reload-dir", action="append", default=[])
    asked = parser.parse_args()

    # No proxy headers, as the image's: the application reads its proxy's
    # forwarded headers itself, after recording the peer they replace.
    config = Config(
        APPLICATION,
        factory=True,
        log_config=QUIET,
        proxy_headers=False,
        reload=asked.reload,
        # A template edit restarts it too: with DEBUG off, as `dev:live` runs,
        # templates are cached until the server restarts.
        reload_includes=["*.html"] if asked.reload else None,
        reload_dirs=asked.reload_dir or None,
        # The server never imports a test.
        reload_excludes=["test_*.py"] if asked.reload else None,
        # A reload stops the server as a deploy stops the image's.
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
    )
    try:
        sockets = listeners(asked.host, asked.port)
    except OSError as refused:
        if refused.errno != errno.EADDRINUSE:
            raise
        another = "; --port 0 takes any free one" if os.environ.get("HQ_DEV_PROFILE") == "scratch" else ""
        sys.exit(f"Port {asked.port} on this computer is taken{another}.")
    port = sockets[0].getsockname()[1]
    os.environ["UVICORN_PORT"] = str(port)
    hosts = (
        f"[{sock.getsockname()[0]}]" if sock.family == socket.AF_INET6 else sock.getsockname()[0] for sock in sockets
    )
    addresses = " and ".join(f"http://{host}:{port}" for host in hosts)
    print(f"Serving on {addresses}. Ctrl-C stops it.", file=sys.stderr, flush=True)

    server = Server(config)
    # Ctrl-C ends the server as uvicorn's own command does, without a traceback.
    with contextlib.suppress(KeyboardInterrupt):
        if config.should_reload:
            ChangeReload(config, target=server.run, sockets=sockets).run()
        else:
            server.run(sockets=sockets)


if __name__ == "__main__":
    main()
