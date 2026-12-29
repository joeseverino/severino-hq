"""The Caddyfiles that go with a setup of the machines. A commit applies as one:
while the setup it brings waits to be applied (``automation_heads.setup_of``),
the one approval of that is also of each Caddyfile that waits then, by the git
blob that was read, and each server loads its own once the setup is done and
the release of the apps after it."""

from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from typing import NamedTuple

from django.db import transaction

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.caddy import SERVER_KIND

lazy from .action_links import Press
lazy from .approval_review import compare
lazy from .approval_subjects import Change
lazy from .automation_heads import setup_of
lazy from .automation_runs import APPLY
lazy from .cadence import ask
lazy from .capabilities import command_spec
lazy from .capability_policy import permit
lazy from .instance_rows import handed
lazy from .page_body import Section, changed
lazy from .record_errors import HostRefusal, RecordConflict
lazy from .resource_operations import acting_for
lazy from .security import Principal, held_now
lazy from .site_publish import APPROVE, files_moved, load_approved, waiting
lazy from .site_servers import site_servers, status_of


def covered(preview: OperationRequest) -> dict[str, OperationRequest]:
    """The load that waits for its Caddyfile on each server applying
    ``preview`` lets through, by the server's name: none while a newer head is
    still to be previewed, which what waits may be of."""

    found = {}
    for name, server in sorted(site_servers().items()):
        setup = setup_of(server.repository)
        if setup is None or setup.row is None or setup.asked[0] != preview:
            continue
        if (asked := waiting(name)) is not None:
            found[name] = asked.work
    return found


def _blobs(waits: Mapping[str, OperationRequest]) -> dict[str, str]:
    """The Caddyfile each server of ``waits`` waits for, by its git blob."""

    return {name: status_of(work).waits_for for name, work in waits.items()}


def _named(waits: Mapping[str, OperationRequest]) -> str:
    return " ".join(sorted({*_blobs(waits).values()}))


def applies_all(preview: OperationRequest) -> Press:
    """The press that applies ``preview``, naming each Caddyfile its page shows."""

    named, waits = {"operation_id": str(preview.pk)}, _named(covered(preview))
    return Press(APPLY, named, sends={**named, **({"caddyfiles": waits} if waits else {})})


class _Moves(NamedTuple):
    """What letting the Caddyfiles that wait through changes: each server's
    files as they stand and as they would, and what to know of that."""

    before: dict[str, str]
    after: dict[str, str]
    warnings: tuple[str, ...]

    @property
    def label(self) -> str:
        """The one file that moves, else what they are."""

        moved = [name for name, text in self.after.items() if self.before[name] != text]
        return moved[0] if len(moved) == 1 else "Caddyfiles"


def _moves(waits: Mapping[str, OperationRequest]) -> _Moves:
    before, after, said = dict[str, str](), dict[str, str](), dict[str, None]()
    for name, work in waits.items():
        was, now, unknown = files_moved(work)
        before |= {f"{name} {file}": text for file, text in was.items()}
        after |= {f"{name} {file}": text for file, text in now.items()}
        said |= dict.fromkeys(unknown)
    return _Moves(before, after, tuple(said))


def approving(change: Change, preview: OperationRequest, read: str) -> Change:
    """``change``, which applies ``preview``, with each Caddyfile it lets
    through, refused unless ``read`` names exactly those that wait."""

    waits = covered(preview)
    if read != (named := _named(waits)):
        raise RecordConflict(
            "Changed Caddyfiles wait to be approved with this. Read them, then send their blobs in `caddyfiles`."
            if named
            else "No Caddyfile waits for this now. Read the preview again.",
            details={"caddyfiles": named.split(), "servers": [*waits]},
        )
    if not waits:
        return change
    moves = _moves(waits)
    return replace(
        change,
        read={**change.read, "caddyfiles": [f"{name} {blob}" for name, blob in _blobs(waits).items()]},
        before=moves.before,
        after=moves.after,
        label=moves.label,
        warnings=(*change.warnings, *moves.warnings),
    )


def caddyfiles(run: OperationRequest) -> tuple[Section, ...]:
    """What applying ``run``, a preview, lets through, for its page."""

    if not (waits := covered(run)):
        return ()
    moves = _moves(waits)
    return (replace(changed(compare(*moves[:2], label=moves.label)), lede=" ".join(moves.warnings)),)


def may_load(principal: Principal) -> None:
    """Refuse one who may not approve a Caddyfile by itself."""

    permit(command_spec(APPROVE), principal)


def load_let_through(run: OperationRequest) -> None:
    """Have each server load the Caddyfile the approval of ``run`` named. One
    HQ may not ask for now is left waiting, to be approved by itself."""

    for pair in handed(run).get("caddyfiles", ()):
        name, _, caddyfile = pair.partition(" ")
        if (server := site_servers().get(name)) is None:
            continue
        with suppress(HostRefusal), transaction.atomic():
            may_load(held_now(acting_for(run)))
            load_approved(server, caddyfile, asked=run)


def settled() -> None:
    """Have the servers read again as a setup may no longer wait, so sites
    that waited for it load then (``site_publish.folders_moved``)."""

    ask(reads=(SERVER_KIND,))
