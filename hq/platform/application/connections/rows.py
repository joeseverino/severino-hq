"""Every connection the controllers reported, as stored, read once per projection."""

from hq.domains.control_plane.models import ProviderConnection

from ..projection import projected


@projected
def connection_rows() -> tuple:
    """Every reported connection row, read once per projection and shared."""

    return tuple(ProviderConnection.objects.all())
