"""Every connection the controllers reported, as stored, read once per projection."""

from hq.domains.control_plane.models import ProviderConnection

from ..projection import read_once


def connection_rows() -> tuple:
    """Every reported connection row, read once per projection and shared."""

    return read_once("connections.rows", lambda: tuple(ProviderConnection.objects.all()))
