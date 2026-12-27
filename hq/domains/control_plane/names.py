"""How HQ spells and compares DNS names. No Django, no registry: every layer imports it."""

import ipaddress
import re
from collections.abc import Container
from typing import Any

# One DNS name as a command may send it: 1 to 63 letters, digits and inner
# hyphens per label, any case, a trailing dot, no wildcard, no metadata label.
# ``normalized_hostname`` gives its one spelling. An IPv4 address fits it too;
# ``is_hostname`` tells the two apart.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOSTNAME_PATTERN = rf"^{_LABEL}(?:\.{_LABEL})*\.?$"
# One a site is served at, a lone label of the home's own among them: no
# address, since its last label begins with a letter.
SITE_NAME_PATTERN = rf"^(?:{_LABEL}\.)*[A-Za-z](?:[A-Za-z0-9-]{{0,61}}[A-Za-z0-9])?\.?$"
HOSTNAME_LENGTH = 253
# Where something answers: a DNS name or an address, an IPv6 one bare or in brackets.
HOST_PATTERN = rf"^(?:{HOSTNAME_PATTERN[1:-1]}|[0-9A-Fa-f]*:[0-9A-Fa-f:.]+|\[[0-9A-Fa-f]*:[0-9A-Fa-f:.]+\])$"
_HOSTNAME = re.compile(HOSTNAME_PATTERN)


# Between a name and where it leads, in a record's name: "app.example.com at
# 192.0.2.10". A word, since a name is read aloud and copied into text.
LEADS_TO = " at "


def normalized_hostname(name: Any) -> str:
    """One spelling of a DNS name: lowercase, trimmed, no trailing dot.

    A name is the join between every surface HQ has, so every comparison of
    names goes through this.
    """

    return str(name or "").strip().lower().rstrip(".")


def in_zone(name: Any, zone: Any) -> bool:
    """Whether a name, wildcard or not, is the zone or under it, on label boundaries."""

    bare = normalized_hostname(name).removeprefix("*.")
    wanted = normalized_hostname(zone)
    return bool(wanted) and (bare == wanted or bare.endswith(f".{wanted}"))


def is_hostname(name: Any) -> bool:
    """Whether a name, once normalized, is one host something could answer at.

    An address is not a name: ``192.0.2.10`` fits the label grammar, and a
    request that used one never asked DNS anything.
    """

    text = normalized_hostname(name)
    if len(text) > HOSTNAME_LENGTH or not _HOSTNAME.fullmatch(text):
        return False
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return True
    return False


def certificate_covers(domain: str, names: Container[str]) -> bool:
    """Whether a certificate's names, wildcards included, answers for one name.

    One implementation of TLS wildcard matching: a wildcard covers one label.
    """

    normalized = normalized_hostname(domain)
    if normalized in names:
        return True
    _, separator, parent = normalized.partition(".")
    return bool(separator and f"*.{parent}" in names)


def access_covers(pattern: str, name: str) -> bool:
    """Whether a Cloudflare Access hostname covers every name ``name`` stands for.

    Access matches label by label: a ``*`` matches any text within its one
    label, never the parent or the apex, and a label holds at most one
    (developers.cloudflare.com/cloudflare-one/policies/access/app-paths/#wildcards).
    A ``*`` in ``name`` stands for any text there too, as a Worker's Preview
    URLs are ``<version or alias>-<worker>.<subdomain>.workers.dev``.
    """

    wanted, given = normalized_hostname(pattern).split("."), normalized_hostname(name).split(".")
    return len(wanted) == len(given) and all(map(_label_covers, wanted, given, strict=True))


def _label_covers(pattern: str, label: str) -> bool:
    head, star, tail = pattern.partition("*")
    if not star:
        return pattern == label
    if "*" in label:
        before, _, after = label.partition("*")
        return before.startswith(head) and after.endswith(tail)
    return len(label) >= len(head) + len(tail) and label.startswith(head) and label.endswith(tail)


def names_a_host(name: str) -> bool:
    """Whether a DNS name could ever be something that answers.

    A label beginning with an underscore is reserved by RFC 8552 for metadata about
    a domain (``_dmarc``, ``_domainkey``, ``_acme-challenge``), so nothing is ever
    served there. The record type cannot tell: ``sig1._domainkey`` is a DKIM
    delegation published as a CNAME.
    """

    return not any(label.startswith("_") for label in str(name).split("."))


# A company's legal suffix, which says nothing about who it is.
_LEGAL_SUFFIX = re.compile(
    r"[,\s]+(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|co|gmbh|ag|sa|bv|plc|pty)\.?$",
    re.IGNORECASE,
)


def organization_name(name: str) -> str:
    """How a person says a registry's organization: "Example Registrar, Inc." is
    Example Registrar. Only a trailing legal suffix goes; the name itself is kept."""

    text = " ".join(str(name or "").split())
    trimmed = _LEGAL_SUFFIX.sub("", text).rstrip(" ,")
    return trimmed or text
