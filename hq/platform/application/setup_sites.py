"""The Caddyfiles that go with a setup of the machines (``SITES``, a
``WithSetup``). A commit applies as one: while the setup it brings waits to be
applied (``automation_heads.setup_of``), the one approval of that is also of
each Caddyfile that waits then, by the git blob that was read, and each server
loads its own once the setup is done and the release of the apps after it."""

from collections.abc import Iterable
from contextlib import suppress

from django.db import transaction

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.caddy import SERVER_KIND

from .automation_heads import setup_of
from .record_errors import HostRefusal
from .sequences import WithSetup
from .site_publish import APPROVE, files_moved, load_approved, waiting
from .site_servers import site_servers
lazy from .approval_review import compare


def _waits(preview: OperationRequest) -> list[str]:
    """Each server whose Caddyfile applying ``preview`` lets through: none
    while a newer head is still to be previewed, which what waits may be of."""

    found = []
    for name, server in sorted(site_servers().items()):
        setup = setup_of(server.repository)
        its = setup is not None and setup.row is not None and setup.asked[0] == preview
        if its and (asked := waiting(name)) is not None:
            found.append(f"{name} {asked.waits_for}")
    return found


def _starts(run: OperationRequest, named: Iterable[str]) -> list[str]:
    """Have each server load the Caddyfile the approval of ``run`` ``named``.
    One HQ may not ask for now is left waiting, to be approved by itself."""

    began, within = [], run.instance.name if run.instance is not None else ""
    for each in named:
        name, _, caddyfile = each.partition(" ")
        if (server := site_servers().get(name)) is not None:
            with suppress(HostRefusal), transaction.atomic():
                began.append(str(load_approved(server, caddyfile, asked=run, within=within).pk))
    return began


def _shows(named: str) -> list[tuple[str, str]]:
    """Each file of the server that moves with the Caddyfile ``named``, and how."""

    name, _, caddyfile = named.partition(" ")
    asked = OperationRequest.objects.filter(
        action=OperationRequest.Action.PUBLISH, hosts__host=name, result__status__waits_for=caddyfile
    )
    if (work := asked.order_by("completed_at").last()) is None:
        return []
    before, after = files_moved(work)
    moved = ((file, compare({file: before[file]}, {file: after[file]}, label=file).lines) for file in after)
    return [(file, "\n".join(lines)) for file, lines in moved if lines]


SITES = WithSetup(waits=_waits, starts=_starts, shows=_shows, approved_by=APPROVE, reads=(SERVER_KIND,))
