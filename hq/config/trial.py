"""A throwaway HQ: a key made for the run, a named data set, and a link that signs in once.

The image runs it as ``hq-trial``, which serves the example homelab from the
container's own disk to the computer that runs it (docs/Security.md, The
trial). ``dev:scratch`` makes its database with the same ``make``.

    hq-trial
    python -m hq.config.trial make var/dev/scratch showcase --owner operator
"""

import argparse
import contextlib
import logging
import os
import secrets
import socket
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

lazy from django.conf import settings
lazy from starlette.responses import PlainTextResponse

from hq.config.imports import lazily
from hq.config.networks import is_loopback
lazy from hq.config import serve
lazy from hq.config.dev_asgi import migrated_application
lazy from hq.platform.core.network import strict_host

MANAGE = Path(__file__).resolve().parents[2] / "manage.py"
OWNER = "operator"
PORT = 8000

# The settings the image itself carries (Dockerfile), None where the build
# decides the value. Any other says the container is meant to be an install.
IMAGE: Mapping[str, str | None] = {
    "DJANGO_SETTINGS_MODULE": "hq.config.settings",
    "DJANGO_STATIC_ROOT": "/static",
    "SEVERINO_DATABASE_PATH": "/data/severino.sqlite3",
    "SEVERINO_MEDIA_ROOT": "/media",
    "SEVERINO_EXPORTS_ROOT": "/exports",
    "SEVERINO_DESIGN_GALLERY": "/usr/local/share/hq/design-gallery.json",
    "SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION": "1",
    "SEVERINO_HQ_PLUGIN_LOCK": "/opt/severino/plugin-lock.json",
    "SEVERINO_HQ_SOURCE": None,
    "SEVERINO_HQ_REVISION": None,
}
SETTINGS = ("DJANGO_", "SEVERINO_")
# Where an install mounts its data and its sockets.
MOUNTS = ("/data/", "/media/", "/exports/", "/spool/", "/run/hq-")

# Where a browser opens it. HQ's cookies follow from it: over plain HTTP none
# is Secure, since Safari would keep none that was.
ADDRESS = f"http://localhost:{PORT}"
# Who a request to a published port comes from: the container runtime's
# gateway, at an address each runtime chooses (Docker Engine's is not Docker
# Desktop's) in a private range. ``Door`` keeps out the rest of such a range.
CALLERS = ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")


def refusal(environ: Mapping[str, str], mountinfo: str) -> str:
    """Why this container is no trial, in one sentence; "" for one that is."""

    for line in mountinfo.splitlines():
        mounted = line.split()[4]
        if f"{mounted}/".startswith(MOUNTS):
            return f"A trial keeps nothing, so it refuses the mount at {mounted}."
    for name, held in sorted(environ.items()):
        if name.startswith(SETTINGS) and (name not in IMAGE or IMAGE[name] not in (None, held)):
            return f"A trial takes no settings, so it refuses {name}."
    return ""


class Door:
    """The one way in: a request that names localhost, as a browser on this computer does.

    A browser anywhere else names this computer's address or name, so a trial
    published to every address refuses it here, static files included.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "lifespan":
            host = strict_host(dict(scope["headers"]).get(b"host", b"").decode("latin-1"))
            peer = (scope.get("client") or ("",))[0]
            # The image's health check names 127.0.0.1, from inside the container.
            if host != "localhost" and not (is_loopback(peer) and is_loopback(host)):
                said = f"This trial of HQ answers only at {ADDRESS} on the computer that runs it."
                return await PlainTextResponse(said, 403)(scope, receive, send)
        return await self.app(scope, receive, send)


def _keep(path: Path, text: str) -> None:
    """``text`` in a new file only this account reads."""

    path.touch(0o600)
    path.write_text(text)


def _settings(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


def make(state: Path, seed: str, owner: str, password: str = "") -> None:
    """A new database, where the environment names it, holding ``seed``.

    ``state`` keeps what its server runs under: the key in ``secret.env``, and
    the set's name and settings in ``seed.env``. An owner given no
    ``password`` signs in by the link alone.
    """

    key = secrets.token_hex(32)
    _keep(state / "secret.env", f"DJANGO_SECRET_KEY={key}\n")
    given = {"DJANGO_SUPERUSER_PASSWORD": password} if password else {}
    # A process of its own, so the server holds none of the memory seeding took.
    seeded = subprocess.run(  # noqa: S603 - this interpreter, on HQ's own manage.py
        [sys.executable, MANAGE, "seed", seed, "--owner", owner, "--env-file", state / "seed.env", "--verbosity", "0"],
        env={**os.environ, "DJANGO_SECRET_KEY": key, **given},
        check=False,
    )
    if seeded.returncode:
        # It said why.
        sys.exit(seeded.returncode)
    with (state / "seed.env").open("a") as shown_under:
        shown_under.write(f"HQ_DEV_SEED={seed}\n")


def show(state: Path) -> None:
    """Serve a new example homelab kept in ``state`` until stopped."""

    print(
        "Making an HQ with an example homelab. Ctrl-C ends it, and nothing in it is kept.", file=sys.stderr, flush=True
    )
    os.environ.update(
        SEVERINO_ADDRESS=ADDRESS,
        SEVERINO_DATABASE_PATH=str(state / "db.sqlite3"),
        SEVERINO_MEDIA_ROOT=str(state / "media"),
        SEVERINO_EXPORTS_ROOT=str(state / "exports"),
        SEVERINO_TRUSTED_NETWORKS=",".join(CALLERS),
        SEVERINO_CLIENT_KEY="file",
        SEVERINO_LOG_LEVEL="WARNING",
    )
    make(state, "showcase", OWNER)
    os.environ.update(_settings(state / "secret.env") | _settings(state / "seed.env"))
    serve.serves_at("127.0.0.1", PORT)
    # In code, never from the environment, so no install can be given the link.
    settings.SEVERINO_SCRATCH_ACCOUNT = OWNER
    settings.SEVERINO_SCRATCH_CALLERS = CALLERS
    # Every address of the container, since its runtime forwards a published port to no loopback.
    listener = socket.create_server(("", PORT))
    server = serve.Server(serve.config(Door(migrated_application())))
    # The link stays the last line said, unless something goes wrong.
    for said in ("uvicorn.error", "uvicorn.access", "severino.host"):
        logging.getLogger(said).setLevel(logging.WARNING)
    server.run(sockets=[listener])


def main() -> None:
    parser = argparse.ArgumentParser(prog="hq-trial", description=__doc__.splitlines()[0])
    making = parser.add_subparsers(dest="asked").add_parser("make", help="Make the database and its settings alone")
    making.add_argument("state", type=Path)
    making.add_argument("seed")
    making.add_argument("--owner", required=True)
    asked = parser.parse_args()
    if asked.asked:
        password = secrets.token_hex(12)
        make(asked.state, asked.seed, asked.owner, password)
        # For a second browser, since the link signs in once.
        _keep(asked.state / "login", f"{asked.owner} {password}\n")
        return
    if refused := refusal(os.environ, Path("/proc/self/mountinfo").read_text()):
        sys.exit(refused)
    with contextlib.suppress(KeyboardInterrupt), tempfile.TemporaryDirectory(prefix="hq-trial-") as state:
        show(Path(state))


if __name__ == "__main__":
    lazily()
    main()
