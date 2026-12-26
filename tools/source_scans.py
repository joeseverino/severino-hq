"""`mise run lint:source-scans [files]`: no tracked text file names a reachable endpoint.

This repository is public, so an address, a host key or a deployment's own name
committed here is published whether or not anything treats it as a secret; what
stays here is the shape. One can sit in a file of any language, so this is a
text scan rather than an ast-grep rule, which parses one language a file.
"""

import re
import subprocess
import sys
from contextlib import suppress
from functools import cache
from ipaddress import AddressValueError, IPv6Address
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[1]

# Documentation, private, multicast and reserved ranges are examples or
# classes, not places. 192.168.0.0/16 is the exception: a host from it is
# somebody's actual machine, so only the range's base passes, as half of a
# CIDR. A fixture wanting a private address uses 10.0.0.0/8.
RESERVED = re.compile(
    r"^(?:127\.|10\.|192\.168\.0\.0$|169\.254\.|0\.|255\.|22[4-9]\.|2[3-5][0-9]\.|"
    r"172\.(?:1[6-9]|2[0-9]|3[01])\.|"
    r"100\.(?:6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.|"
    r"203\.0\.113\.|198\.51\.100\.|192\.0\.2\.|192\.0\.0\.|"
    r"1\.1\.1\.1|8\.8\.8\.8)"
)
ADDRESS = re.compile(r"\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b")
# A public IPv6 address, less the range set aside for documentation.
ADDRESS_V6 = re.compile(
    r"(?<![\w:.])(?!2001:0?db8:)[23][0-9a-f]{3}:[0-9a-f:]*:[0-9a-f]*(?![\w:])",
    re.IGNORECASE,
)
# Long enough to be key material: a real ed25519 public key is 68 base64
# characters, and a fixture's short stand-in passes.
HOST_KEY = re.compile(r"ssh-(?:ed25519|rsa) AAAA[A-Za-z0-9+/]{32,}")
# A hostname under a deployment's own private zone, which names one
# installation's topology. `example` and `invalid` are for writing about hostnames.
PRIVATE_HOST = re.compile(
    r"\b[a-z0-9-]+\.(?!example\b|invalid\b|test\b|localhost\b)"
    r"(?:homelab|lan|internal|local)\b(?!\.(?:example\.)?toml\b)"
)


@cache
def deployment_terms() -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The addresses the deployment publishes on purpose, and the terms no file may name.

    Names a checkout's own deployment goes by, one per line, kept in
    .git/info where nothing is tracked or pushed. A line starting with `!` is
    an address the deployment publishes on purpose (a public demo), which a
    file may name although a term covers it.
    """

    where = subprocess.run(
        ["git", "rev-parse", "--git-path", "info/deployment-terms"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    lines: list[str] = []
    with suppress(OSError):
        lines = [
            line.strip().lower()
            for line in (ROOT / where.stdout.strip()).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
    published = tuple(line[1:] for line in lines if line.startswith("!"))
    return published, tuple(line for line in lines if not line.startswith("!"))


def is_ipv6(text: str) -> bool:
    try:
        IPv6Address(text)
    except AddressValueError:
        return False
    return True


def endpoint_findings(text: str) -> list[tuple[int, str]]:
    """(line, what) for each reachable endpoint ``text`` names: an address, a host key, a private host or a term."""

    def at(start: int) -> int:
        return text.count("\n", 0, start) + 1

    # A dotted number over 255 is a version, and one after `section-` a specification's section.
    found = [
        (at(match.start()), match.group())
        for match in ADDRESS.finditer(text)
        if all(int(part) <= 255 for part in match.group().split("."))
        and text[max(0, match.start() - 8) : match.start()] != "section-"
        and not RESERVED.match(match.group())
    ]
    found += [(at(match.start()), match.group()) for match in ADDRESS_V6.finditer(text) if is_ipv6(match.group())]
    found += [(at(match.start()), "ssh host key") for match in HOST_KEY.finditer(text)]
    found += [(at(match.start()), match.group()) for match in PRIVATE_HOST.finditer(text)]
    published, terms = deployment_terms()
    lowered = text.lower()
    for address in published:
        lowered = lowered.replace(address, " " * len(address))
    found += [
        (at(lowered.index(term)), f"deployment term #{index + 1}")
        for index, term in enumerate(terms)
        if term in lowered
    ]
    return found


# Globs of the files the scan skips, each with why.
EXEMPT = (
    # The scan's cases, which spell each refused form.
    "tools/tests/test_source_scans.py",
    # Lockfiles and pinned action SHAs are hashes, not hosts; vendored
    # bundles carry upstream examples, pinned by their UPSTREAM.
    "**/package-lock.json",
    "**/uv.lock",
    ".github/**",
    "controller/api/vendor/**",
    "static/vendor/**",
)
FIX = (
    "these name a reachable endpoint, a deployment fact this public repository would publish: keep it in "
    "1Password, which reaches the controller through the connection registry's env. A dotted number that is "
    "no address passes as section-3.1.3.7, and a fixture's host key written under 32 base64 characters after AAAA"
)


def tracked_texts(named: list[str] | None = None) -> list[tuple[str, str]]:
    """Each of ``named`` (by default every file git tracks) that reads as text, by path."""

    if not named:
        command = ["git", "ls-files", "-z", "--", ":(glob)**/*"]
        listed = subprocess.run(command, cwd=ROOT, check=True, capture_output=True, text=True)
        named = listed.stdout.split("\0")
    texts = []
    for name in filter(None, named):
        path = ROOT / name
        with suppress(UnicodeDecodeError):
            if path.is_file() and not path.is_symlink():
                texts.append((name, path.read_text()))
    return texts


def main(named: list[str]) -> int:
    """Print each endpoint named in ``named``, or in every tracked file, under the fix."""

    found = [
        f"{path}:{line}: {code}"
        for path, text in tracked_texts(named)
        if not any(map(PurePosixPath(path).full_match, EXEMPT))
        for line, code in endpoint_findings(text)
    ]
    if found:
        print(f"{FIX}:", *found, sep="\n", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
