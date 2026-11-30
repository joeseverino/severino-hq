"""Whether each login a claim names lets this worker in: its key offered alone, then the connection closed.

The worker tries them because it alone holds their keys: no controller pass is
lent a runner transport's identity (``Pass.lends`` in
controller/host/controller.go), so this never moves into the controller.

OpenSSH is asked for no session (``-N``), so no command, shell or escalation
runs on the machine. At verbose level it says when the server accepts the key
(``sshconnect2.c``: ``Authenticated to %s ([%s]:%d) using "%s".``), and the
process is ended there; a refusal is its own last words (``%s@%s: Permission
denied (%s).``). Each login is tried once a claim, and HQ asks on the
reading's own clock, so a refused key never trips a host's ban.
"""

import re
import subprocess
import threading
from collections.abc import Callable, Collection, Iterable
from typing import Any

from .ansible import ssh_options
from .claim import Claimed, Reach, Refused
from .connections import ConnectionsError, Target
from .events import MESSAGE_LIMIT, strike

REACHED = "reached"
REFUSED = "refused"
UNANSWERED = "unanswered"
# What OpenSSH says, at verbose level, once the server accepted the key.
_ACCEPTED = "Authenticated to "
# What it says when the server refused every key offered.
_KEY_REFUSED = ": Permission denied ("
# Longest a login is given from start to answer: the connect, the key
# exchange and the one key offered.
TIMEOUT_SECONDS = 30
_MACHINE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,252}$")
# A public key as authorized_keys takes it, its comment left off.
_PUBLIC_KEY = re.compile(r"^[a-z0-9@.-]{1,64} [A-Za-z0-9+/]{1,2048}={0,3}$")

# Starts OpenSSH as ``argv``, its standard error read as lines.
Spawn = Callable[[list[str]], subprocess.Popen[str]]


def _spawn(argv: list[str]) -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603 argv is OpenSSH and the fixed options this module builds
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
    )


def argv(target: Target) -> list[str]:
    """The ssh command that offers ``target``'s key and asks for no session."""

    options = ("LogLevel=VERBOSE", f"ConnectTimeout={TIMEOUT_SECONDS}", "PreferredAuthentications=publickey")
    return [
        "ssh",
        "-F",
        "/dev/null",
        "-N",
        *(part for option in (*ssh_options(target), *options) for part in ("-o", option)),
        "-i",
        str(target.identity),
        "-p",
        str(target.port),
        "-l",
        target.user,
        "--",
        target.host,
    ]


def attempt(target: Target, spawn: Spawn = _spawn) -> tuple[str, str]:
    """What ``target``'s machine did with its key, and OpenSSH's last words where it was not let in."""

    process = spawn(argv(target))
    timer = threading.Timer(TIMEOUT_SECONDS, process.kill)
    timer.start()
    said = ""
    try:
        for line in process.stderr or ():
            if line.startswith(_ACCEPTED):
                return REACHED, ""
            if line.strip():
                said = line.strip()
        return (REFUSED if _KEY_REFUSED in said else UNANSWERED), said
    finally:
        timer.cancel()
        process.kill()
        process.wait()


def _public_key(target: Target) -> str:
    """The login's public key beside its identity, its type and base64 alone; "" where none is there."""

    try:
        words = target.identity.with_name(target.identity.name + ".pub").read_text(encoding="ascii").split()
    except OSError, UnicodeDecodeError:
        return ""
    key = " ".join(words[:2])
    return key if _PUBLIC_KEY.fullmatch(key) else ""


def machines(claim: Claimed) -> tuple[str, ...]:
    """The machines a claim asks this worker to try its login to, by the names its logins name them."""

    hosts = (claim.pending.get("input") or {}).get("hosts")
    if not isinstance(hosts, list) or not all(isinstance(host, str) and _MACHINE.fullmatch(host) for host in hosts):
        raise Refused("Unrunnable", "The claim names no machine to try a login to.")
    return tuple(dict.fromkeys(hosts))


def tried(
    hosts: Iterable[str], profile: str, reach: Reach, secrets: Collection[str] = (), spawn: Spawn = _spawn
) -> list[dict[str, Any]]:
    """Each of ``hosts`` as this worker's ``profile`` login found it (``AutomationLoginRecord``);
    a machine it holds no login to is left out, since nothing is tried there."""

    found = []
    for host in hosts:
        try:
            target = reach(host, profile)
        except ConnectionsError as exc:
            raise Refused("NoConnection", f"The worker's connections could not be read: {exc}.") from exc
        if target is None:
            continue
        outcome, said = attempt(target, spawn)
        found.append(
            {
                "connection_ref": target.ref,
                "machine": host,
                "profile": profile,
                "outcome": outcome,
                "user": target.user,
                "key": _public_key(target),
                "said": strike(said, secrets)[:MESSAGE_LIMIT],
            }
        )
    return found
