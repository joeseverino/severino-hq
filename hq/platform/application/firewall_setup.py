"""How a firewall path saved to git reaches its machine: the preview and the
apply, of the playbook that sets the machine up at each head, that hold its
commit; and whether that preview says this change and no other, so HQ applies
it as whoever changed the path, or leaves it to a person (``waits_because``)."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from django.db import transaction

from hq.domains.control_plane.models import UNENDED, OperationHost, OperationRequest
from hq.domains.control_plane.provider_adapters.github import GitHubFirewallPathStatus

from .firewall_change import SAW, WORKFLOW, list_file, undone
from .host_recap import HostSaid, InSync, hosts_said, states_all
from .labels import say
from .quoted import Quoted
from .record_errors import HostRefusal
from .security import INTERACTIVE_INTERFACES
lazy from .app_release_runs import release_of
lazy from .app_releases import UNKNOWN
lazy from .automation_adoption import adopting, operation_registry, scanned_files
lazy from .automation_heads import Rejection, rejection, replaced
lazy from .automation_manifest import REVISION_INPUT as REVISION, selects
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import apply_for, manifest_of, resource_key
lazy from .automation_sources import commits_between, holds
lazy from .automation_verdict import changes_its_machines, outdated, told
lazy from .instance_rows import LEFT, handed, named_by, open_rows
lazy from .locate import machines_index
lazy from .run_evidence import CHECK

# What a recap says alone changed a machine that is to load other rules and nothing else.
FIREWALL = "Firewall"


def status_of(work: OperationRequest | None) -> GitHubFirewallPathStatus:
    """What ``work``, a save, said of what it did."""

    return GitHubFirewallPathStatus.model_validate(((work.result or {}).get("status") if work else None) or {})


@dataclass(frozen=True)
class Saved:
    """A path as git holds it since ``work`` merged it, at ``commit``."""

    work: OperationRequest
    names: Mapping[str, str]
    commit: str

    @classmethod
    def of(cls, work: OperationRequest | None) -> Saved | None:
        if work is None or work.state != OperationRequest.State.SUCCEEDED or not (at := status_of(work).commit):
            return None
        return cls(work, named_by(work), at)

    @property
    def file(self) -> str:
        return list_file(self.names["server"])

    @property
    def change(self) -> str:
        """What becomes of the path, as a recap names it."""

        asked = self.work.input or {}
        return "added" if not asked.get("was") else "changed" if asked.get("now") else "removed"

    @property
    def undone(self) -> bool:
        """Whether git holds the path no more as its save left it."""

        asked = self.work.input or {}
        return undone(self.names["machine"], asked.get("was"), asked.get("now"))

    @property
    def alone(self) -> bool:
        """Whether HQ applied it as the save's own next step (``automation_runs.apply_for``),
        which keeps who asked, who approved and why; a person's own press has its preview's reason."""

        apply = self.runs[1]
        kept = ("requested_actor", "requested_interface", "approval_id", "reason")
        return apply is not None and all(getattr(apply, each) == getattr(self.work, each) for each in kept)

    @cached_property
    def runs(self) -> tuple[OperationRequest | None, OperationRequest | None, Rejection | None]:
        """The run that applied it on its machine, one that succeeded first, the
        preview that run followed, else the newest, and who turned one down while none applied it.
        A run that did not play its machine's firewall (``_played``) is none of them."""

        found = [
            run
            for run in OperationRequest.objects.filter(
                resource__key__in=[resource_key(each.id) for each in _setups(self.file)],
                action=OperationRequest.Action.RUN,
                created_at__gte=self.work.created_at,
            )
            .select_related("instance", "approval", "resource")
            .order_by("-created_at")
            if holds(_revision(run), self.commit) and _played(run, self.names["machine"])
        ]
        acted = [run for run in found if CHECK not in (run.input or {})]
        applied = next((run for run in acted if run.state == OperationRequest.State.SUCCEEDED), next(iter(acted), None))
        previews = [run for run in found if run not in acted]
        if applied is None:
            return next(iter(previews), None), None, next(filter(None, map(rejection, previews)), None)
        return next((run for run in previews if run.created_at < applied.created_at), None), applied, None


def _revision(run: OperationRequest) -> str:
    return str(((run.input or {}).get("parameters") or {}).get(REVISION, ""))


def _setups(file: str) -> Iterator[AdoptedProcedure]:
    """The playbooks HQ previews at each head that changes ``file``."""

    return (each for each in operation_registry().values() if each.previews_head and selects(each.paths, file))


def _said(run: OperationRequest) -> dict[str, HostSaid]:
    """What ``run`` said of each machine its recap tells of, by the name HQ calls it."""

    called = machines_index().named
    return {called(host) or host: each for host, each in hosts_said(run).items()}


def _played(run: OperationRequest, machine: str) -> bool:
    """Whether ``run`` played the firewall of ``machine``, as far as its recap
    tells: one that states no machine, or no parts of this one, may have."""

    if (said := _said(run).get(machine)) is None:
        return not states_all(run)
    return said.plays is None or FIREWALL in said.plays


def waits_because(preview: OperationRequest, saved: Saved) -> str:
    """Why the apply of ``preview``, which passed with something to change, is
    a person's to ask for; "" where everything it would do is ``saved``.

    Decided on what the run stated and on what git holds, and each question
    HQ cannot answer waits. A person pressed the change or approved it, which
    is done only at a person's own interfaces. Its
    machine is told of, and every other the preview played: one its recap does
    not name was not played (``states_all``). One alone changes, by
    its firewall alone, and there by that path and no other. The list is the
    one file the playbook reads that differs from the commit the machines
    have: there it is the one that person saw, and here as the change left it. Nothing
    is adopted or released with it, and no other run changes the machines first."""

    if saved.work.approval_id is None and saved.work.requested_interface not in INTERACTIVE_INTERFACES:
        return "Not approved in HQ"
    said, its, name = _said(preview), saved.names["machine"], saved.names["name"]
    if not states_all(preview):
        return "Part of what its preview said is missing"
    missed = () if _played(preview, its) else (its,)
    if untold := sorted({*missed, *(host for host, each in said.items() if not _tells(each))}):
        return say(t"Can't tell what changes on {Quoted(untold[0])}")
    if others := sorted(host for host, each in said.items() if each.changed and host != its):
        return say(t"Also changes {Quoted(others[0])}")
    manifest, revision, file = manifest_of(preview.input), _revision(preview), saved.file
    # A host that holds no commit, as the one the playbook runs from may not, names none.
    since = {said[its].revision, *(each.revision for each in said.values() if each.revision)}
    had, left, now = (
        scanned_files(each) or {} for each in (min(since) if len(since) == 1 else "", saved.commit, revision)
    )
    if manifest is None or not had:
        return "Deployed commit unknown"
    if had.get(file) != handed(saved.work).get(SAW):
        return "The machine's firewall list is out of date"
    if said[its].only != FIREWALL or said[its].named != {name: saved.change}:
        return "Includes other changes"
    if not left or left.get(file) != now.get(file):
        return "Firewall list changed since"
    if any(selects(manifest.paths, path) for path, _object in had.items() ^ now.items() if path != file):
        return "Includes other commits"
    if UNKNOWN in commits_between((revision,), revision):
        return "Commit history not read"
    adoption = adopting(revision)
    if adoption is not None or release_of(manifest, revision, adoption):
        return "Also approves a playbook or releases an app"
    # Whoever asked one meanwhile, such as a rollback, saw no apply of this.
    machines = OperationHost.objects.filter(operation=preview).values("host")
    asked = OperationRequest.objects.filter(changes_its_machines(), state__in=UNENDED, hosts__host__in=machines)
    return "Another run is in progress" if asked.exists() else ""


def _tells(said: HostSaid) -> bool:
    return said.changed is not None and said.named is not None


def applied_alone(preview: OperationRequest) -> dict[str, Any]:
    """Once a preview of a head ended, queue its apply as whoever changed the
    one firewall path it changes, once for each save and never where someone
    turned a preview of it down; and say why each other path it holds is left as it is."""

    if preview.state != OperationRequest.State.SUCCEEDED or outdated(preview.input or {}) or replaced(preview):
        return {}
    in_sync, said, left = isinstance(told(preview), InSync), dict[str, Any](), dict[str, str]()
    for row in open_rows().get(WORKFLOW, {}).values():
        saved = Saved.of(next((run for run in row.runs if run.action == OperationRequest.Action.SAVE), None))
        if saved is None or not holds(_revision(preview), saved.commit) or saved.runs[1:] != (None, None):
            continue
        if in_sync:
            why = "Reverted" if saved.undone else ""
        elif not (why := waits_because(preview, saved)):
            try:
                with transaction.atomic():
                    said["applies"] = str(apply_for(preview, saved.work).pk)
            except HostRefusal as refused:
                why = str(refused)
        left |= {str(saved.work.pk): why} if why else {}
    return said | ({LEFT: left} if left else {})
