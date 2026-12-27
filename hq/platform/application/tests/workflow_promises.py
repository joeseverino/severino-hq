"""What every workflow's walk holds after each step (``test_workflows``), and how it reads a queue row."""

import json
from collections import Counter
from contextlib import suppress
from itertools import pairwise
from urllib.parse import parse_qs, urlsplit

from django.db.models import F

from hq.domains.control_plane.models import (
    ApprovalRequest,
    ApprovalState,
    OperationRequest,
    WorkflowInstance,
)
from hq.domains.control_plane.playbook_models import AdoptedCatalog
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import run_ended

from ..action_links import READ_NOW_CAPABILITY
from ..automation_runs import APPLY as APPLY_PREVIEW, NEVER_STARTED, applying, resource_key
from ..automation_sources import decisions, standing
from ..controller import renew_operation
from ..dashboard import readable_queue
from ..decisions import Doing, decision, doing
from ..held_answer import pending
from ..instance_rows import asker, by_id, handed, newest, rows as every_row, under_way, way
from ..instances import filed_for, opened
from ..record_errors import HostRefusal, RecordNotFound
from ..security import INTERNAL_INTERFACE, Principal
from ..sequence_reads import addressed, get_sequence, list_instances, list_sequences
from ..sequence_steps import INSTANCE, PERSON as BY_PERSON, Sequence
from ..sequences import named as named_spec
from .procedures import HOST_APPLY
from .test_app_update_approval import APPLY
from .workflow_orders import DECISIONS, REJECT_PREVIEW, altered, settled

WORKER = "worker-example"


def refused_after(work: OperationRequest) -> str:
    """Why HQ queued nothing after ``work``, as its row holds it, "" where it did."""

    return ((work.result or {}).get("then") or {}).get("refused", "")


def pressable(item):
    """Each command a row offers its reader to run now."""

    return [link for link in decision(item)["actions"] if link.capability and not link.refusal]


def instance_named(url: str) -> str:
    """The instance a press's address names, "" for none."""

    return next(iter(parse_qs(urlsplit(url).query).get(INSTANCE, ())), "")


def way_of(name: str, reader: Principal) -> Sequence | None:
    """The way of the instance ``name`` as ``reader`` may read it, or of its subject while no work is filed in it."""

    try:
        return addressed(name, reader).way
    except RecordNotFound:
        return None


class Promises:
    """The promises of the walk ``Workflows``, asked of what it reads of HQ."""

    def _runs_are_their_claimants(self) -> None:
        """A run is renewed and reported by the worker that claimed it, until it says how it ended, and nobody else."""

        for run in OperationRequest.objects.filter(action=OperationRequest.Action.RUN):
            claimed = run.claim_attempt != ""
            if (run.pk, run.state, claimed) in self.tried:
                continue
            self.tried.add((run.pk, run.state, claimed))
            for worker in {"worker-other", run.claimed_by or WORKER} - ({run.claimed_by} if claimed else set()):
                with suppress(ValueError):
                    going = renew_operation(str(run.pk), controller_id=worker)["continue"]
                    assert not going, f"{worker} renewed a run it holds no claim to, {run.state}"
                with suppress(ValueError):
                    run_ended(str(run.pk), worker)
                    raise AssertionError(f"{worker} reported a run it holds no claim to, {run.state}")

    def _calls_are_answered_once_their_work_ended(self) -> None:
        """A task reads as ended only once no work its call started is
        under way, for good, and as its answer only where HQ refused none
        of what follows it."""

        from hq.platform.mcp import tasks

        askers = {each.actor: each for each in (self.test.agent, self.test.other_agent)}
        for held in ApprovalRequest.objects.filter(state=ApprovalState.APPROVED):
            task, answer = tasks.state(str(held.pk), askers[held.requested_actor])
            work = list(self._filed().filter(approval=held))
            ended = task["status"] != "working"
            left = [each for each in work if each.completed_at is None]
            assert not (ended and left), f"the task of {held} reads {task['status']} while {left} is under way"
            assert ended or str(held.pk) not in self.answered, f"the task of {held} ended, and reads working again"
            refused = [each for each in work if refused_after(each)]
            assert not (ended and refused and isinstance(answer, dict)), (
                f"the task of {held} is answered as done, though HQ refused what follows {refused}"
            )
            if ended:
                self.answered.add(str(held.pk))

    def _holds_are_their_askers(self, listed) -> None:
        """No workflow, by its list, its record or its row, tells an agent
        of a request another asked for, waiting or decided: neither its
        note nor how it was decided, nor who asked one nobody approved.
        Its own asker is told why it was refused."""

        other = self.test.other_agent
        queue = readable_queue(other)
        told, hidden, own = [queue, list_sequences(principal=other)], set(), set()
        for row in every_row().filter(approvals__isnull=False).distinct():
            asked = [held for held in row.requests if held.requested_actor == other.actor]
            own |= {held.decision_note for held in asked}
            theirs = [held for held in row.requests if held not in asked]
            # Why a preview was turned down is said of the preview, which everyone reads.
            public = {held.decision_note for held in row.requests if held.requested_interface == INTERNAL_INTERFACE}
            # Once it has a run, a change's own workflow is every reader's, and is named by its request.
            pages = {f"/approvals/{held.pk}" if row.runs else str(held.pk) for held in theirs}
            hidden |= pages | ({held.decision_note for held in theirs} - public)
            if not asked and not row.runs:
                hidden.add(str(row.pk))
            # The steps that stand as a request does, which its reader alone is told.
            whole = way(named_spec(row.workflow), row, self.test.person)
            as_asked = {step.title for step in whole.steps if step.held in {str(held.pk) for held in theirs}}
            # Its name reads its newest time through, whose steps are another's once it has gone through again.
            again = newest(row.workflow, row.key) != row
            for address in (str(row.pk), row.name):
                with suppress(RecordNotFound):
                    told.append(read := get_sequence(address, principal=other))
                    named = {step["request"] for step in read["steps"]} & {str(held.pk) for held in theirs}
                    assert not named, f"{other.actor} is named {named}, which it did not ask for"
                    if again and address == row.name:
                        continue
                    words = {step["standing"]["label"] for step in read["steps"] if step["title"] in as_asked}
                    assert not words & set(ApprovalState.labels), f"{other.actor} is told {words}"
            if row.ended_at and not row.runs and (held := row.requests[0]) in theirs:
                read = get_sequence(str(row.pk), principal=self.test.agent)
                assert any(held.decision_note in step["standing"]["note"] for step in read["steps"]), (
                    f"{held.requested_actor} is not told why {held} was refused"
                )
        said = json.dumps(told, default=str, ensure_ascii=False)
        leaked = [each for each in hidden - own - {""} if each in said]
        assert not leaked, f"{other.actor} is told {leaked} of requests it did not ask for"
        for item in queue:
            if (each := listed.get(item["instance"])) is None or not each.row.requests:
                continue
            first = each.row.requests[-1]
            assert (
                first.requested_actor == other.actor
                or first.state == ApprovalState.APPROVED
                or first.requested_actor not in item["asked_by"]
            ), f"{other.actor} is told who asked {first}, which nobody approved"

    def _one_row_each(self, reader: Principal, queue, listed) -> set[tuple[str, str]]:
        waits = pending(principal=self.test.person, limit=None)
        among = {name for name, held in Counter(held.instance.name for held in waits).items() if held > 1}
        # Several requests in one instance are a row each; anything else in it is one row.
        named = [item["instance"] for item in queue if item["instance"]]
        alone = [item["instance"] for item in queue if not (item["asked"] and item["instance"] in among)]
        twice = sorted({name for name in alone if name and alone.count(name) > 1})
        assert not twice, f"{reader.actor} reads two rows of one instance: {twice}"
        pairs = [Counter(link.capability for link in pressable(item)).most_common(1) for item in queue]
        assert all(count == 1 for pair in pairs for _name, count in pair), f"a row offers one decision twice: {pairs}"
        if reader is self.test.person:
            rowless = sorted(set(listed) - set(named))
            assert not rowless, f"an instance with no row on Needs you: {rowless}"
            unlisted = sorted(str(work.pk) for work in self._asked_work() if not self._listed(work, listed))
            assert not unlisted, f"work asked with no instance on Needs you: {unlisted}"
            split = self._filed().exclude(approval=None).exclude(instance=F("approval__instance"))
            assert not split, f"work filed in another workflow than the request that asked it: {split}"
        asked = sorted(item["asked"] for item in queue if item["asked"])
        waiting = sorted(str(held.pk) for held in pending(principal=reader, limit=None))
        if reader is self.test.person:
            assert asked == waiting, f"{reader.actor} reads held requests {asked}, of {waiting} waiting"
        else:
            assert len(asked) == len(set(asked)), f"{reader.actor} reads a held request twice: {asked}"
        return {(link.capability, link.url) for item in queue for link in pressable(item)}

    def _one_next_action(self, reader: Principal, queue) -> None:
        for item in queue:
            usable = pressable(item)
            presses = {link.capability for link in usable if link.capability not in (*DECISIONS, REJECT_PREVIEW)}
            assert len(presses) <= 1, f"{item['key']} offers {reader.actor} {sorted(presses)}"
            assert not (presses and item["asked"]), f"{item['key']} offers a press beside the request that asks it"
            if usable:
                group = doing(item)
                assert group in (Doing.RUN, Doing.APPROVE), (
                    f"{item['key']} offers {reader.actor} {[link.capability for link in usable]} under {group}"
                )

    def _presses_open_their_instance(self, reader: Principal, queue) -> None:
        for item in queue:
            for link in pressable(item):
                # A read asked for starts no work to file (``derived._filed``).
                if link.capability in (*DECISIONS, REJECT_PREVIEW, READ_NOW_CAPABILITY):
                    continue
                name = instance_named(link.url)
                assert name, f"{item['key']} offers {link.capability} with no instance"
                assert name == item["instance"] or not item["instance"], (
                    f"{item['key']} of {item['instance']} offers a press of {name}"
                )
                held = opened(name, link.capability, reader)
                if reader is self.test.person:
                    self.calls[link.url] = (link.target, held)
                call = link.target or held
                assert filed_for(link.capability, call, reader, name), f"{link.capability} is no press of {name}"
                # A key no subject has now is one forged, or one whose subject is gone.
                forged = [
                    (link.capability, call, f"{name.partition(':')[0]}:example-forged"),
                    *((link.capability, each, name) for each in altered(call)),
                    *((each, call, name) for each in self._other_commands(reader, queue, name)),
                    *((link.capability, call, each) for each in self._other_instances(queue, link)),
                ]
                for capability, named, instance in forged:
                    try:
                        filed_for(capability, named, reader, instance)
                    except HostRefusal:
                        continue
                    raise AssertionError(
                        f"{capability} on {named} is filed under {instance}, which offers no such press"
                    )

    def _a_head_is_applied_once(self) -> None:
        """No request to apply a head waits once that head's apply was
        asked, by whichever command, nor is one apply of a preview queued over another."""

        waiting = pending(principal=self.test.person, limit=None)
        applies = [held for held in waiting if held.resource_key == resource_key(HOST_APPLY.id)]
        for held in applies:
            assert held.instance is not None, f"{held} is a step of no head"
            assert held.instance.workflow == "head_apply", f"{held} is filed on {held.instance}"
            since = held.instance.operations.filter(created_at__gte=held.created_at).exclude(input__has_key="check")
            assert not since, f"{held} waits though its head's apply was asked"
        for release in OperationRequest.objects.filter(instance__workflow="head_apply", input__operation=APPLY):
            setup = release.instance.operations.filter(input__operation=HOST_APPLY.id).exclude(input__has_key="check")
            assert setup.filter(state=OperationRequest.State.SUCCEEDED).exists(), f"{release} follows no setup"
        for preview in self._previews():
            since = preview.instance.operations.filter(created_at__gt=preview.created_at).exclude(NEVER_STARTED)
            acted = since.exclude(input__has_key="check").order_by("created_at")
            assert not acted.filter(idempotency_key=applying(preview))[:1] or acted[0].idempotency_key == applying(
                preview
            ), f"{preview} was applied over a run that applied its head"

    def _a_rejected_head_waits_on_nobody(self) -> None:
        """Once a head's preview was turned down, by whoever and however,
        nothing asks to apply it, nor does a preview of it apply."""

        rejected = ApprovalRequest.objects.filter(capability=APPLY_PREVIEW, state=ApprovalState.REJECTED)
        for no in rejected.exclude(instance=None):
            asked = ApprovalRequest.objects.filter(capability=APPLY_PREVIEW, instance__key=no.instance.key)
            left = {str(held.pk) for held in asked} & {
                str(held.pk) for held in pending(principal=self.test.person, limit=None)
            }
            assert not left, f"{left} waits to apply the head {no} turned down"
            for preview in (each for each in self._previews() if each.instance.key == no.instance.key):
                applies = OperationRequest.objects.filter(
                    idempotency_key=applying(preview), created_at__gt=no.decided_at
                )
                assert not applies, f"{preview} was applied after {no} turned it down"
                assert not self._drawn_applies(preview), f"the page of {preview} offers to apply it"
            name = f"{no.instance.workflow}:{no.instance.key}"
            offers = [link for item in readable_queue(self.test.person) for link in pressable(item)]
            again = [link for link in offers if link.capability == APPLY_PREVIEW and instance_named(link.url) == name]
            assert not again, f"Needs you offers to apply {name}, which {no} turned down"

    def _one_head_waits_for_each_playbook(self) -> None:
        """Of a playbook's heads only the newest previewed is open, but one
        already applied, and each replaced names the head that took its place."""

        open_heads: dict[str, list[WorkflowInstance]] = {}
        for row in WorkflowInstance.objects.filter(workflow="head_apply").order_by("opened_at"):
            playbook = row.key.rpartition("@")[0]
            if row.ended_at is None and row.operations.filter(input__has_key="check").exists():
                open_heads.setdefault(playbook, []).append(row)
            elif "/workflows/" in (last := row.steps[-1] if row.steps else {}).get("url", ""):
                assert row.ended_as == "superseded", f"{row} was replaced and ended {row.ended_as}"
                # Its page's address is the instance's own once it is open, else its key.
                at = by_id(last["url"].rstrip("/").rpartition("/")[2])
                assert playbook in (at.key if at else last["url"]), f"{row} was replaced by {last['url']}"
                assert row.key not in last["url"], f"{row} was replaced by itself"
        for rows in open_heads.values():
            for left in rows[:-1]:
                acted = left.operations.exclude(input__has_key="check")
                assert acted.exists(), f"{left} waits though {rows[-1]} was previewed after it"

    def _a_person_decides_what_is_adopted(self) -> None:
        """Each scan adopted was one a person pressed Adopt on, or one the
        approval of an apply that succeeded named, as the catalog it named;
        and such an apply adopts what its approval named, or says why not,
        its release queued ahead of what the adoption has read again."""

        applies = {
            (hands["proposal"], hands["digest"]): run
            for run in OperationRequest.objects.filter(input__operation=HOST_APPLY.id, state="succeeded")
            if "digest" in (hands := handed(run))
        }
        adopted = AdoptedCatalog.objects.exclude(proposal=None)
        catalogs = {(str(each.proposal_id), each.digest) for each in adopted}
        for proposal, digest in catalogs - applies.keys():
            assert int(proposal) in self.pressed, f"scan {proposal} was adopted as {digest}, which nobody decided"
        for named, run in applies.items():
            by_person = run.requested_actor == self.test.person.actor
            assert by_person or run.approval.state == ApprovalState.APPROVED, f"{run} adopts, and nobody approved it"
            assert named in catalogs or refused_after(run), f"{run} succeeded, and says nothing of what it was to adopt"
            release = (run.result.get("then") or {}).get("run")
            reads = OperationRequest.objects.filter(idempotency_key__endswith=named[1]) if release else ()
            asked = [release, *(str(each.pk) for each in reads)]
            queued = AuditLog.objects.filter(action=AuditLog.Action.CREATED, object_id__in=asked).order_by("pk")
            assert not release or queued[0].object_id == release, f"{release} waits behind what adopting {named} reads"

    def _the_playbooks_page_adopts_what_waits(self) -> None:
        """Whatever its head's way stands at, a change that waits is adopted from the Playbooks page."""

        pressed = decisions(standing().pending, self.test.person, diff=False)
        refused = [f"{action.label}: {action.refusal}" for action in pressed if action.refusal]
        assert not refused, f"the Playbooks page draws {refused}"

    def _an_applied_head_is_previewed_no_more(self) -> None:
        """HQ previews a head again only while nothing applied it, whatever its playbook becomes."""

        previews = self._previews()
        for before, again in pairwise(previews):
            if before.input["parameters"] != again.input["parameters"]:
                continue
            applied = before.instance.operations.filter(
                resource=before.resource, state="succeeded", claimed_at__lt=again.created_at
            ).exclude(input__has_key="check")
            assert not applied, f"{again} previews a head {list(applied)} applied"

    def _no_failure_outlives_its_work_done_again(self) -> None:
        """What stands failed is open only while someone may try it again:
        never a run nobody presses again, nor a head whose playbook ended
        well at a later one, or is gone."""

        for row in every_row().filter(ended_at=None):
            if not row.runs or row.runs[0].state != OperationRequest.State.FAILED:
                continue
            run = row.runs[0]
            assert row.workflow != "change", f"{row} failed for good and is open"
            if row.workflow == "head_apply" and "check" not in run.input:
                later = every_row().filter(workflow="head_apply", opened_at__gt=row.opened_at, ended_as="done")
                past = later.filter(operations__resource=run.resource, operations__state="succeeded")
                assert not past, f"{row} is open though {list(past)} got past it"

    def _presses_wait_their_turn(self) -> None:
        """A press a row once offered opens only while its instance waits on the person, whatever moved it since."""

        for capability, url in self._stale():
            spec = named_spec(instance_named(url).partition(":")[0])
            if spec.offering is not None:
                # A finding or a machine offers its own.
                continue
            sequence = way_of(instance_named(url), self.test.person)
            if sequence is None or sequence.yours is None:
                with suppress(HostRefusal):
                    opened(instance_named(url), capability, self.test.person)
                    raise AssertionError(f"{capability} opens on {instance_named(url)}, which waits on nobody")

    @staticmethod
    def _other_commands(reader: Principal, queue, name: str) -> set[str]:
        """The commands the rows offer that ``name`` does not."""

        offered = {(link.capability, instance_named(link.url)) for item in queue for link in pressable(item)}
        here = {capability for capability, instance in offered if instance == name}
        return {capability for capability, instance in offered if instance} - here

    @staticmethod
    def _other_instances(queue, link) -> set[str]:
        """The instances the rows offer another press of ``link``'s command, or another command, on."""

        offered = {
            (instance_named(each.url), each.capability, each.target) for item in queue for each in pressable(item)
        }
        same = {name for name, *press in offered if press == [link.capability, link.target]}
        return {name for name, *_press in offered if name} - same

    def _each_says_what_it_waits_on(self, listed, queue) -> None:
        for run in list_instances(principal=self.test.person)["items"]:
            twice = run["asked_by"] and run["asked_by"] in run["said"]
            assert not twice, f"Runs names {run['asked_by']} twice: {run['said']}"
        rows = {item["instance"]: item for item in queue if item["instance"]}
        for name, item in rows.items():
            # The page names who started it, whoever pressed since; a held request's own row, who asks that.
            started = asker(listed[name].row, self.test.person) if name in listed and not item["held"] else ""
            assert not (item["asked_by"] and started) or item["asked_by"] == started, (
                f"{name} was started by {started}, and its row names {item['asked_by']}"
            )
            if started:
                assert started not in item["gist"], f"{name} names {started} twice: {item['gist']}"
            workflow, _, key = name.partition(":")
            spec = named_spec(workflow)
            if item["asked"] or item["rule"] not in {each.name for each in spec.rules()} or not spec.offered(key):
                continue
            # A row that offers the press says what its reader weighs before it.
            weighed = spec.carried_now(spec.subject_of(key)[1])
            unsaid = [each.label for each in weighed.weighed if each.label not in item["gist"]] if weighed else []
            assert not unsaid, f"{name} offers its press on a row that leaves out {unsaid}"
        for name in listed.keys() | rows.keys():
            sequence = listed[name].sequence if name in listed else way_of(name, self.test.person)
            if sequence is None or settled(sequence):
                continue
            at, item = sequence.at, rows.get(name, {})
            # While its work moves the step it stands at, only its row's own words say so.
            moving = name in listed and sequence.under_way and under_way(listed[name].row)
            says = (
                item.get("under_way")
                or item.get("until")
                or item.get("asked")
                or item.get("held")
                or (item and any(link.capability for link in decision(item)["actions"]))
                or (not moving and (at.by != BY_PERSON or at.until))
            )
            assert says, f"{name} stands at {at.title} with a row that says it waits on nothing"
        # An instance a person pressed or asked in is listed while its
        # subject stands and it has a step left, else until its outcome
        # has been shown, whichever finding its row is. One that stands on a
        # reading out of date waits on HQ's next read alone. Another opened
        # under its name since is not it.
        for row in every_row().filter(pk__in=self.listed - {each.row.pk for each in listed.values()}):
            left = way(named_spec(row.workflow), row, self.test.person)
            assert left is None or left.unread or settled(left), (
                f"{row.name} left Needs you with a step left: {left.at}"
            )
