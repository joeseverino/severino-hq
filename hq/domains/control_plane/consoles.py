"""Provider console pages, built from ids a record already stores.

Nothing here reads a secret or calls a provider. A record that lacks the id a
page needs gets no link, and its name renders without one.
"""

import ipaddress
from collections.abc import Iterable
from urllib.parse import quote

CLOUDFLARE_DASHBOARD = "https://dash.cloudflare.com"
CLOUDFLARE_ZERO_TRUST = "https://one.dash.cloudflare.com"
TAILSCALE_ADMIN = "https://login.tailscale.com/admin"


def _path(*parts: str) -> str:
    return "/".join(quote(part, safe="") for part in parts)


def _account_page(base: str, account: str, *path: str) -> str:
    if not account or not all(path):
        return ""
    return f"{base}/{_path(account, *path)}"


def cloudflare_dashboard(account: str, *path: str) -> str:
    """A page under a Cloudflare account, or "" without its account id."""

    return _account_page(CLOUDFLARE_DASHBOARD, account, *path)


def cloudflare_zero_trust(account: str, *path: str) -> str:
    """A Zero Trust page for the account, or "" without its account id."""

    return _account_page(CLOUDFLARE_ZERO_TRUST, account, *path)


def cloudflare_zone(zone: str, *path: str) -> str:
    """A page of the domain ``zone`` on Cloudflare's dashboard, which asks the
    reader for its account where the record holds no account id."""

    return f"{CLOUDFLARE_DASHBOARD}/?to=/:account/{_path(zone, *path)}"


def tailscale_machine(addresses: Iterable[str]) -> str:
    """The admin console page for a device, addressed by its tailnet IPv4 address."""

    for value in addresses:
        try:
            address = ipaddress.ip_address(str(value))
        except ValueError:  # noqa: S112 - a value that is no address names no device page
            continue
        if address.version == 4:
            return f"{TAILSCALE_ADMIN}/machines/{address}"
    return ""
