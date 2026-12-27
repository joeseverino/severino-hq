"""How a firewall path saved to git reaches its machine: the preview and the
apply, of the playbook that sets the machine up at each head, that hold its
commit; and whether that preview says this change and no other, so HQ applies
it as whoever changed the path, or leaves it to a person (``waits_because``)."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.provider_adapters.github import GitHubFirewallPathStatus

from .firewall_change import WORKFLOW, list_file
from .host_recap import HostSaid, InSync, hosts_said
from .labels import say
from .quoted import Quoted
from .record_errors import HostRefusal
from .security import INTERACTIVE_INTERFACES
lazy from .app_release_runs import release_of
lazy from .app_releases import UNDOES, UNKNOWN
lazy from .automation_adoption import adopting, operation_registry, scanned_files
lazy from .automation_heads import replaced
lazy from .automation_manifest import REVISION_INPUT as REVISION, selects
lazy from .automation_procedures import AdoptedProcedure
lazy from .automation_runs import CHECK, apply_for, manifest_of, may_follow, resource_key
lazy from .automation_sources import commits_between
lazy from .automation_verdict import outdated, told
lazy from .github_estate import repositories
lazy from .instance_rows import named_by, open_rows
lazy from .locate import machines_index

# What a recap says alone changed a machine that is to load other rules and nothing else.
FIREWALL = "Firewall"


def status_of(work: OperationRequest | None) -> GitHubFirewallPathStatus:
    """What ``work``, a save, said of what it did."""

    return GitHubFirewallPathStatus.model_validate(((work.result or {}).get("status") if work else None) or {})


@dataclass(frozen=True, slots=True)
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

    def within(self, revision: str) -> bool | None:
        """Whether ``revision`` holds its commit; None where HQ did not read as far back."""

        if revision == self.commit:
            return True
        found = commits_between((self.commit,), revision).keys()
        return None if UNKNOWN in found else UNDOES not in found

    def stands_at(self, revision: str) -> bool:
        """Whether ``revision`` holds the list as its merge left it: one changed since says more than this change."""

        left, now = (scanned_files(each) or {} for each in (self.commit, revision))
        return self.file in left and left[self.file] == now.get(self.file)

    @property
    def runs(self) -> tuple[OperationRequest | None, OperationRequest | None]:
        """The preview of its machine's setup that holds it, and the run that
        applied it there: each the newest, one that succeeded first."""

        found = [
            run
            for run in OperationRequest.objects.filter(
                resource__key__in=[resource_key(each.id) for each in _setups(self.file)],
                action=OperationRequest.Action.RUN,
                created_at__gte=self.work.created_at,
            )
            .select_related("instance", "approval", "resource")
            .order_by("-created_at")
            if self.within(_revision(run))
        ]
        acted = [run for run in found if CHECK not in (run.input or {})]
        applied = next((run for run in acted if run.state == OperationRequest.State.SUCCEEDED), None)
        return next((run for run in found if CHECK in (run.input or {})), None), applied or next(iter(acted), None)


def _revision(run: OperationRequest) -> str:
    return str(((run.input or {}).get("parameters") or {}).get(REVISION, ""))


def _setups(file: str) -> Iterator[AdoptedProcedure]:
    """The playbooks HQ previews at each head that changes ``file``."""

    return (each for each in operation_registry().values() if each.previews_head and selects(each.paths, file))


def _moved(manifest: AdoptedProcedure, since: str, revision: str) -> set[str] | None:
    """Each file ``manifest`` reads that differs between two commits; None where HQ did not scan both."""

    before, after = scanned_files(since) if since else None, scanned_files(revision)
    if before is None or after is None:
        return None
    changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
    return {path for path in changed if selects(manifest.paths, path)}


def waits_because(preview: OperationRequest, saved: Saved) -> str:
    """Why the apply of ``preview``, which passed with something to change, is
    a person's to ask for; "" where everything it would do is ``saved``.

    Decided on what the run stated and on what git holds, and each question
    HQ cannot answer waits. A person pressed the change or approved it, which
    is done only at a person's own interfaces. Every
    machine whose list the repository keeps is told of. One alone changes, by
    its firewall alone, and there by that path and no other. The list is the
    one file the playbook reads that differs from the commit the machines
    have, which lacks the change, and it reads as the change left it. Nothing
    is adopted or released with it, and that person may still run the playbook."""

    if saved.work.approval_id is None and saved.work.requested_interface not in INTERACTIVE_INTERFACES:
        return "No one approved it in HQ"
    called = machines_index().named
    said = {called(host) or host: each for host, each in hosts_said(preview).items()}
    its, name = saved.names["machine"], saved.names["name"]
    held = repositories().get(saved.names["repository"])
    lists = (held.record.firewalls or ()) if held is not None else ()
    must = {*(preview.input or {}).get("hosts", ()), *(called(each["server"]) or each["server"] for each in lists), its}
    if untold := sorted(host for host in must | said.keys() if not _tells(said.get(host))):
        return say(t"What changes on {Quoted(untold[0])} is not told")
    if others := sorted(host for host, each in said.items() if each.changed and host != its):
        return say(t"{Quoted(others[0])} changes too")
    if said[its].only != FIREWALL or said[its].named != {name: saved.change}:
        return "More changes than this path"
    manifest, revision = manifest_of(preview.input), _revision(preview)
    since = {each.revision for each in said.values()}
    if manifest is None or len(since) != 1 or (moved := _moved(manifest, had := next(iter(since)), revision)) is None:
        return "The commit the machines have is not known"
    if moved != {saved.file}:
        return "Its commits change more than this list"
    if saved.within(had) is not False or not saved.stands_at(revision):
        return "The list changed in git since"
    adoption = adopting(revision)
    if adoption is not None or release_of(manifest, revision, adoption):
        return "It adopts a playbook or releases an app too"
    try:
        may_follow(manifest, saved.work)
    except HostRefusal:
        return "Whoever pressed or approved it may no longer apply it"
    return ""


def _tells(said: HostSaid | None) -> bool:
    return said is not None and said.changed is not None and said.named is not None


def applied_alone(preview: OperationRequest) -> dict[str, Any]:
    """Once a preview of a head ended, queue its apply as whoever changed the
    one firewall path it changes, where it waits for no one (``waits_because``)."""

    if preview.state != OperationRequest.State.SUCCEEDED or outdated(preview.input or {}) or replaced(preview):
        return {}
    if isinstance(told(preview), InSync):
        return {}
    for row in open_rows().get(WORKFLOW, {}).values():
        saved = Saved.of(next((run for run in row.runs if run.action == OperationRequest.Action.SAVE), None))
        if saved is not None and saved.within(_revision(preview)) and not waits_because(preview, saved):
            return {"applies": str(apply_for(preview, saved.work).pk)}
    return {}
