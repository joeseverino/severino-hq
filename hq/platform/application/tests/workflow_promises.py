"""What every workflow's walk holds after each step (``test_workflows``), and how it reads a notification row."""

import json
from collections import Counter
from contextlib import suppress
from datetime import timedelta
from itertools import pairwise
from operator import attrgetter
from urllib.parse import parse_qs, urlsplit

from django.db.models import F, Q

from hq.domains.control_plane.models import (
    UNENDED,
    ApprovalRequest,
    ApprovalState,
    ManagedResource,
    OperationRequest,
    WorkflowInstance,
)
from hq.domains.control_plane.playbook_models import AdoptedCatalog
from hq.domains.control_plane.providers import PROVIDERS
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import run_ended

from ..action_links import READ_NOW_CAPABILITY
from ..automation_heads import replaced
from ..automation_runs import APPLY as APPLY_PREVIEW, NEVER_STARTED, applying, resource_key, spent
from ..automation_sources import decisions, standing
from ..automation_verdict import outdated, told
from ..controller import renew_operation
from ..dashboard import readable_notifications
from ..decisions import Doing, decision, doing
from ..firewall_change import REMOVE, SET
from ..held_answer import pending
from ..host_recap import InSync
from ..instance_rows import asker, by_id, handed, newest, rows as every_row, under_way, way
from ..instances import beside, filed_for, opened
from ..projection import projected
from ..record_errors import HostRefusal, RecordNotFound
from ..security import INTERNAL_INTERFACE, Principal
from ..sequence_reads import addressed, get_sequence, list_instances, list_sequences
from ..sequence_steps import INSTANCE, PERSON as BY_PERSON, Sequence
from ..sequences import named as named_spec, one_at_a_time
from ..site_loads import APPROVE as CADDYFILE, waiting, waits_of
from .procedures import HOST_APPLY, MACHINE
from .test_app_update_approval import APPLY
from .workflow_orders import DECISIONS, MERGED, PATH, REJECT_PREVIEW, SITE, altered, settled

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

    @staticmethod
    @projected
    def _instances() -> tuple[WorkflowInstance, ...]:
        """Every instance with its work, oldest first, in one read for every promise of a judgment."""

        return tuple(every_row())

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
        under way, for good, as its answer only where HQ refused none of
        what follows it, and as applied only once its workflow is done."""

        from hq.platform.mcp import tasks

        askers = {each.actor: each for each in (self.test.agent, self.test.other_agent)}
        for held in ApprovalRequest.objects.filter(state=ApprovalState.APPROVED):
            task, answer = tasks.state(str(held.pk), askers[held.requested_actor])
            # What HQ applies after a path is saved goes on in its head's workflow.
            work = list(self._filed().filter(approval=held, instance=held.instance))
            ended = task["status"] != "working"
            left = [each for each in work if each.completed_at is None]
            assert not (ended and left), f"the task of {held} reads {task['status']} while {left} is under way"
            assert ended or str(held.pk) not in self.answered, f"the task of {held} ended, and reads working again"
            refused = [each for each in work if refused_after(each)]
            assert not (ended and refused and isinstance(answer, dict)), (
                f"the task of {held} is answered as done, though HQ refused what follows {refused}"
            )
            goes_on = held.instance and held.instance.ended_at is None and way_of(held.instance.name, self.test.person)
            assert not (goes_on and goes_on.at and "it is applied" in task["statusMessage"]), (
                f"the task of {held} reads as applied, and its workflow stands at {goes_on.at.title}"
            )
            if ended:
                self.answered.add(str(held.pk))

    def _an_app_is_released_by_its_setup(self) -> None:
        """An update that left its release to its machine's setup reads the one
        that went on to, and is not asked for again once that setup changes nothing."""

        setups = OperationRequest.objects.filter(input__operation=HOST_APPLY.id, result__then__has_key="run")
        for row in (each for each in self._instances() if each.workflow == "app_update"):
            merge = next((run for run in row.runs if handed(run).get("setups") and run.completed_at), None)
            if merge is None or merge != row.runs[0]:
                continue
            after = setups.filter(created_at__gt=merge.created_at, input__parameters__revision=MERGED).last()
            steps = {step.title: step.standing for step in way(named_spec(row.workflow), row, self.test.person).steps}
            released = after.result["then"]["run"] if after else ""
            assert steps["Apply"].run == released, f"{row} reads {steps['Apply']}, released by {released}"
            preview = self._previews()[-1]
            settles = (
                preview.created_at > merge.created_at
                and preview.state == OperationRequest.State.SUCCEEDED
                and preview.input["parameters"]["revision"] == MERGED
                and not outdated(preview.input)
                and "heard_late" not in preview.result
                and isinstance(told(preview), InSync)
            )
            assert released or refused_after(merge) or not settles, (
                f"{row} was approved, and waits to be asked for again: {steps['Apply']}"
            )

    def _holds_are_their_askers(self, listed) -> None:
        """No workflow, by its list, its record or its row, tells an agent
        of a request another asked for, waiting or decided: neither its
        note nor how it was decided, nor who asked one nobody approved.
        Its own asker is told why it was refused."""

        other = self.test.other_agent
        notified = readable_notifications(other)
        told, hidden, own = [notified, list_sequences(principal=other)], set(), set()
        for row in filter(attrgetter("requests"), self._instances()):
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
        for item in notified:
            if (each := listed.get(item["instance"])) is None or not each.row.requests:
                continue
            first = each.row.requests[-1]
            assert (
                first.requested_actor == other.actor
                or first.state == ApprovalState.APPROVED
                or first.requested_actor not in item["asked_by"]
            ), f"{other.actor} is told who asked {first}, which nobody approved"

    @staticmethod
    def _beside(listed) -> dict[str, dict[str, None]]:
        """Each instance a step of which is work filed in another, that other, and those beside
        either: they have one row between them."""

        together: dict[str, dict[str, None]] = {}
        for name, step in beside(listed):
            every = together.get(name, {name: None}) | together.get(step.within, {step.within: None})
            together |= dict.fromkeys(every, every)
        return together

    @staticmethod
    def _told_since(work: OperationRequest, listed) -> bool:
        """Whether the instance of ``work`` ended failed, and the same was done to
        the same record after, or taken up in an instance that is ``listed``."""

        if work.instance is None or work.instance.ended_at is None:
            return False
        last = work.instance.runs[0]
        later = OperationRequest.objects.filter(action=last.action, resource=last.resource_id)
        done = Q(state="succeeded", completed_at__gt=last.completed_at)
        taken = Q(created_at__gte=last.completed_at, instance__in=[each.row.pk for each in listed.values()])
        return last.state != last.State.SUCCEEDED and later.filter(done | taken).exists()

    def _one_row_each(self, reader: Principal, notified, listed) -> set[tuple[str, str]]:
        for item in (each for each in notified if each["asked"]):
            row = ApprovalRequest.objects.get(pk=item["asked"]).instance
            others = {each.sequence.about for each in listed.values() if each.row.name == row.name and each.row != row}
            own = (way(named_spec(row.workflow), row, self.test.person) or Sequence("", "", ())).about
            assert item["title"] not in others - {own}, f"{own} is decided on a row named {item['title']}"
        waits = pending(principal=self.test.person, limit=None)
        among = {name for name, held in Counter(held.instance.name for held in waits).items() if held > 1}
        # Several requests in one instance are a row each; anything else in it is one row.
        named = [item["instance"] for item in notified if item["instance"]]
        alone = [item["instance"] for item in notified if not (item["asked"] and item["instance"] in among)]
        twice = sorted({name for name in alone if name and alone.count(name) > 1})
        assert not twice, f"{reader.actor} reads two rows of one instance: {twice}"
        pairs = [Counter(link.capability for link in pressable(item)).most_common(1) for item in notified]
        assert all(count == 1 for pair in pairs for _name, count in pair), f"a row offers one decision twice: {pairs}"
        if reader is self.test.person:
            beside = self._beside(listed)
            rowless = sorted(name for name in listed if not {name, *beside.get(name, ())} & set(named))
            assert not rowless, f"an instance with no row in Notifications: {rowless}"
            left = (work for work in self._asked_work() if not self._listed(work, listed))
            unlisted = sorted(str(work.pk) for work in left if not self._told_since(work, listed))
            assert not unlisted, f"work asked with no instance in Notifications: {unlisted}"
            split = self._filed().exclude(approval=None).exclude(instance=F("approval__instance"))
            # What a path's approval applies is filed on its head.
            split = split.exclude(action="run", approval__instance__workflow="firewall")
            assert not split, f"work filed in another workflow than the request that asked it: {split}"
        asked = sorted(item["asked"] for item in notified if item["asked"])
        waiting = sorted(str(held.pk) for held in pending(principal=reader, limit=None))
        if reader is self.test.person:
            assert asked == waiting, f"{reader.actor} reads held requests {asked}, of {waiting} waiting"
        else:
            assert len(asked) == len(set(asked)), f"{reader.actor} reads a held request twice: {asked}"
        return {(link.capability, link.url) for item in notified for link in pressable(item)}

    def _one_next_action(self, reader: Principal, notified) -> None:
        for item in notified:
            usable = pressable(item)
            presses = {link.capability for link in usable if link.capability not in (*DECISIONS, REJECT_PREVIEW)}
            assert len(presses) <= 1, f"{item['key']} offers {reader.actor} {sorted(presses)}"
            assert not (presses and item["asked"]), f"{item['key']} offers a press beside the request that asks it"
            if usable:
                group = doing(item)
                assert group in (Doing.DO, Doing.APPROVE), (
                    f"{item['key']} offers {reader.actor} {[link.capability for link in usable]} under {group}"
                )

    def _a_commit_is_approved_once(self, offered) -> None:
        """No Caddyfile is a press of its own beside the setup its commit brings,
        nor once that was approved, unless its server refused it or someone cancelled its load."""

        presses = [self.calls[url][1] for capability, url in offered if capability == CADDYFILE]
        assert not presses or APPLY_PREVIEW not in {capability for capability, _url in offered}, (
            f"a Caddyfile asks to be approved apart from the setup its commit brings: {presses}"
        )
        loads = OperationRequest.objects.filter(action="publish")
        stopped = loads.filter(Q(state="cancelled") | Q(result__status__has_key="refused"))
        for run in self._setups().filter(Q(completed_at=None) | Q(state="succeeded")):
            for server, caddyfile in map(str.split, handed(run).get("caddyfiles", ())):
                if not stopped.filter(input__server=server, created_at__gt=run.created_at).exists():
                    asks = {each for call in presses for each in waits_of(waiting(call["repository"]))}
                    named = f"{server} {caddyfile}"
                    assert named not in asks, f"{named} was approved with {run}, and waits"

    def _presses_open_their_instance(self, reader: Principal, notified) -> None:
        for item in notified:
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
                    *((each, call, name) for each in self._other_commands(reader, notified, name)),
                    *((link.capability, call, each) for each in self._other_instances(notified, link)),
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
        asked on every machine it names, by whichever command, nor is one apply
        of a preview queued over another."""

        waiting = pending(principal=self.test.person, limit=None)
        applies = [held for held in waiting if held.resource_key == resource_key(HOST_APPLY.id)]
        for held in applies:
            assert held.instance is not None, f"{held} is a step of no head"
            assert held.instance.workflow == "head_apply", f"{held} is filed on {held.instance}"
            since = held.instance.operations.filter(created_at__gte=held.created_at).exclude(input__has_key="check")
            asks = held.payload.get("operation_id")
            hosts = OperationRequest.objects.get(pk=asks).input["hosts"] if asks else held.payload["hosts"]
            # One on some of its machines leaves the rest to be applied.
            whole = [run for run in since if set(hosts) <= set(run.input["hosts"])]
            assert not whole, f"{held} waits though {whole} was asked to apply its head"
        for release in OperationRequest.objects.filter(instance__workflow="head_apply", input__operation=APPLY):
            setup = release.instance.operations.filter(input__operation=HOST_APPLY.id).exclude(input__has_key="check")
            assert setup.filter(state=OperationRequest.State.SUCCEEDED).exists(), f"{release} follows no setup"
        for preview in self._previews():
            ran = preview.instance.operations.filter(created_at__gt=preview.created_at, input__operation=HOST_APPLY.id)
            ran = ran.exclude(NEVER_STARTED).exclude(input__has_key="check")
            # One on some of its machines leaves the rest to be applied.
            before = ran.filter(input__hosts=preview.input["hosts"])
            for apply in ran.filter(idempotency_key=applying(preview)):
                # One that failed leaves its head to be applied again, whatever ran before it.
                last = before.filter(created_at__lt=apply.created_at).order_by("-created_at").first()
                over = last is not None and not spent(last)
                assert not over, f"{preview} was applied over {last}, which applied its head"

    def _applied_alone_as_pressed(self, run: OperationRequest, at: str) -> None:
        """What HQ applies by itself is one path's change, as a person pressed
        or approved it over the list the machine has, and nothing more; once
        for each save, never once a preview of it was turned down, and never
        over another run that changes the machine."""

        git, machine = self.git, self.git.files(self.machine)
        moved = {path for path, named in git.files(at).items() if machine[path] != named}
        saves = OperationRequest.objects.filter(action="save", state="succeeded").order_by("-created_at")
        saved = {save: save.result["status"]["commit"] for save in saves}
        pressed = [
            save
            for save, commit in saved.items()
            if commit in git.holding(at)
            and git.paths(self.saw[save.pk]) == git.paths(self.machine)
            and git.changed(self.saw[save.pk], save.input) == git.paths(at)
        ]
        assert pressed, f"HQ applied {git.paths(at)} on {git.paths(self.machine)}, which nobody pressed"
        assert len(moved) == 1, f"HQ applied {moved} for a path alone"
        save = pressed[0]
        back = [
            each
            for each in OperationRequest.objects.filter(action="save")
            if handed(each).get("takes_back") == str(save.pk)
        ]
        assert not back, f"HQ applied {save}, which {back} had taken back"
        asked = (run.requested_actor, run.requested_interface, run.approval_id)
        assert asked == (save.requested_actor, save.requested_interface, save.approval_id), f"{run} is not {save}'s"
        assert save.approval_id is None or save.approval.state == ApprovalState.APPROVED, f"nobody approved {save}"
        holding = {"input__parameters__revision__in": git.after(saved[save])}
        runs = OperationRequest.objects.filter(created_at__gt=save.created_at, **holding)
        twice = self._setups_here().filter(pk__in=runs).exclude(pk=run.pk)
        assert not twice, f"{run} applies {save} again, after {list(twice)}"
        rejected = ApprovalRequest.objects.filter(capability=APPLY_PREVIEW, state=ApprovalState.REJECTED)
        no = rejected.filter(payload__operation_id__in=[str(pk) for pk in runs.values_list("pk", flat=True)])
        assert not no, f"{run} applies {save}, which {list(no)} turned down"
        others = self._setups().filter(completed_at=None).exclude(pk=run.pk)
        assert not others, f"{run} was queued over {list(others)}"

    def _a_record_made_for_work_goes_with_it(self) -> None:
        """A record HQ declares only for work to act on stands while some waits or is under way, whatever ended the rest."""

        made = ManagedResource.objects.filter(kind__in=[kind for kind, each in PROVIDERS.items() if each.ends_with])
        assert not (left := made.exclude(operations__state__in=UNENDED)), f"{left} stand with no work left"

    def _a_path_is_never_left_locked(self) -> None:
        """A path is free to change while its last save, and what applies or
        previews it, is over or stands still, unless its preview waits for a
        person; and a request asked before that save waits for nobody."""

        save = OperationRequest.objects.filter(action="save").order_by("-created_at").first()
        asked = ApprovalRequest.objects.filter(capability__in=(SET, REMOVE), state=ApprovalState.PENDING)
        assert save is None or not asked.filter(created_at__lt=save.created_at).exists(), "overtaken, and still asked"
        runs = OperationRequest.objects.filter(input__operation=HOST_APPLY.id)
        if save is None or save.completed_at is None or runs.filter(completed_at=None).exists():
            return
        saved = self.git.after(save.result["status"]["commit"]) if save.state == "succeeded" else ()
        since = runs.filter(created_at__gt=save.created_at, input__parameters__revision__in=saved)
        since = since.filter(hosts__host=MACHINE)
        if saved and not since.exclude(input__has_key="check").exists():
            waits = [item["instance"] or "" for item in readable_notifications(self.test.person) if pressable(item)]
            if any(name.startswith("head_apply:") for name in waits):
                return
            # A preview that has yet to come, or that nobody can apply, is waited for no longer than this.
            last = since.order_by("-created_at").first()
            comes = last is None or outdated(last.input) or replaced(last)
            if comes and self.clock.at - (last or save).completed_at < timedelta(hours=2):
                return
        one_at_a_time("firewall", f"{MACHINE}/{PATH}")

    def _a_path_is_applied_by_its_own_machine(self) -> None:
        """A path says a run applied it exactly where one set its machine up at a commit that holds it."""

        spec = named_spec("firewall")
        for row in (each for each in self._instances() if each.workflow == spec.name and each.runs):
            save = next((run for run in row.runs if run.state == OperationRequest.State.SUCCEEDED), None)
            steps = way(spec, row, self.test.person).steps
            done = [step for step in steps if step.title.startswith("Apply on ") and step.standing.state == "done"]
            if save is not None:
                holding = {"input__parameters__revision__in": self.git.after(save.result["status"]["commit"])}
                took = self._setups_here().filter(state="succeeded", created_at__gt=save.created_at, **holding)
                reads = any(step.standing.url for step in done)
                assert reads == took.exists(), f"{row} reads as applied: {reads}, and {list(took)} applied it"

    def _a_form_lands_only_what_passed(self) -> None:
        """A form's merge is asked only of a commit whose checks HQ read passed, and an agent's starts once approved."""

        work = OperationRequest.objects.filter(instance__workflow="form")
        merged = set(work.filter(action="merge").values_list("input__head_sha", flat=True))
        assert merged <= self.passed, f"{merged - self.passed} is merged unchecked"
        agents = work.filter(requested_actor__in=(self.test.agent.actor, self.test.other_agent.actor))
        alone = agents.exclude(approval__state=ApprovalState.APPROVED)
        assert not alone, f"{list(alone)} started with nobody's approval"

    def _a_name_is_a_served_sites(self) -> None:
        """The site has the name HQ writes exactly while its server serves it, as HQ was last told."""

        if self.serving is None:
            return
        named = ManagedResource.objects.filter(kind="adguard.rewrite", spec__domain=SITE)
        kept = named.exclude(operations__in=OperationRequest.objects.filter(action="delete", completed_at=None))
        assert kept.exists() == self.serving, f"served: {self.serving}, and its name is {list(named)}"

    def _a_site_is_never_left_locked(self) -> None:
        """A site is free to change once its last work ended, unless its page takes that back, or HQ
        has yet to start what follows; and one said never to have been applied never was. Work that
        waits its turn on its server is work the controller can take."""

        queued = OperationRequest.objects.filter(action="publish", state=OperationRequest.State.QUEUED)
        assert not queued.filter(resource=None).exists(), "a server's work waits with nothing to act on"
        spec = named_spec("site")
        for row in (each for each in self._instances() if each.name == f"{spec.name}:{SITE}" and each.runs):
            undone = [step for step in way(spec, row, self.test.person).steps if step.standing.note == "Never applied"]
            now, over = row.runs[-1].input["now"], row.ended_at or self.clock.at
            # The same port may be served again once it was taken back, by a later change.
            served = [at for port, at in self.served if now and port == now["upstream"] and row.opened_at < at <= over]
            assert not (undone and served), f"{row} was applied at {served}"
            if row.ended_at is not None or any(run.completed_at is None for run in row.runs):
                continue
            if any(held.state == ApprovalState.PENDING for held in row.requests):
                continue
            back = spec.takes_back(row) if spec.takes_back else None
            if self.clock.at - row.runs[0].completed_at < timedelta(hours=1):
                assert back is None or spec.once_ended(row) is not None, f"{row} offers no Undo"
                continue
            if back is None:
                one_at_a_time(spec.name, SITE)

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
            offers = [link for item in readable_notifications(self.test.person) for link in pressable(item)]
            again = [link for link in offers if link.capability == APPLY_PREVIEW and instance_named(link.url) == name]
            assert not again, f"Notifications offers to apply {name}, which {no} turned down"

    def _only_a_person_previews_a_strangers_head(self) -> None:
        """HQ starts no preview of a commit no person it knows merged, but where a person ran one there before."""

        first = {each.input["parameters"]["revision"]: each for each in reversed(self._previews())}
        own = {commit for commit, each in first.items() if each.requested_interface == "internal"}
        assert not own & self.strangers, f"HQ previewed {own & self.strangers} by itself"

    def _a_head_names_each_server_that_loaded(self) -> None:
        """Once the loads a head's approval let through ended, its step names each server that loaded, and no other."""

        for row in (each for each in self._instances() if each.workflow == "head_apply"):
            steps = way(named_spec(row.workflow), row, self.test.person).steps
            for step in (each for each in steps if each.title == "Caddy files" and each.standing.state == "done"):
                loaded = {each.title for each in step.parts if each.standing.state != "failed"}
                named = {each.title for each in step.parts if each.title in step.standing.note}
                assert named == loaded, f"{row} says {step.standing.note!r} of the servers {loaded}"

    def _one_head_waits_for_each_playbook(self) -> None:
        """Of a playbook's heads only the newest previewed is open, but one
        already applied, and each replaced names the head that took its place."""

        open_heads: dict[str, list[WorkflowInstance]] = {}
        for row in (each for each in self._instances() if each.workflow == "head_apply"):
            playbook = row.key.rpartition("@")[0]
            if row.ended_at is None and any("check" in run.input for run in row.runs):
                open_heads.setdefault(playbook, []).append(row)
            elif "/workflows/" in (last := row.steps[-1] if row.steps else {}).get("url", ""):
                assert row.ended_as == "superseded", f"{row} was replaced and ended {row.ended_as}"
                # Its page's address is the instance's own once it is open, else its key.
                at = by_id(last["url"].rstrip("/").rpartition("/")[2])
                assert playbook in (at.key if at else last["url"]), f"{row} was replaced by {last['url']}"
                assert row.key not in last["url"], f"{row} was replaced by itself"
        for rows in open_heads.values():
            for left in rows[:-1]:
                assert any("check" not in run.input for run in left.runs), (
                    f"{left} waits though {rows[-1]} was previewed after it"
                )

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
            # A person may look at one again.
            asked = again.requested_interface != INTERNAL_INTERFACE
            if asked or before.input["parameters"] != again.input["parameters"]:
                continue
            applied = before.instance.operations.filter(
                resource=before.resource, state="succeeded", claimed_at__lt=again.created_at
            ).exclude(input__has_key="check")
            assert not applied, f"{again} previews a head {list(applied)} applied"

    def _no_failure_outlives_its_work_done_again(self) -> None:
        """What stands failed is open only while someone may try it again:
        never a run nobody presses again, nor a head whose playbook ended
        well at a later one, or is gone."""

        for row in self._instances():
            if row.ended_at or not row.runs or row.runs[0].state != OperationRequest.State.FAILED:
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
    def _other_commands(reader: Principal, notified, name: str) -> set[str]:
        """The commands the rows offer that ``name`` does not."""

        offered = {(link.capability, instance_named(link.url)) for item in notified for link in pressable(item)}
        here = {capability for capability, instance in offered if instance == name}
        return {capability for capability, instance in offered if instance} - here

    @staticmethod
    def _other_instances(notified, link) -> set[str]:
        """The instances the rows offer another press of ``link``'s command, or another command, on."""

        offered = {
            (instance_named(each.url), each.capability, each.target) for item in notified for each in pressable(item)
        }
        same = {name for name, *press in offered if press == [link.capability, link.target]}
        return {name for name, *_press in offered if name} - same

    def _each_says_what_it_waits_on(self, listed, notified) -> None:
        for run in list_instances(principal=self.test.person)["items"]:
            twice = run["asked_by"] and run["asked_by"] in run["said"]
            assert not twice, f"Runs names {run['asked_by']} twice: {run['said']}"
        rows = {item["instance"]: item for item in notified if item["instance"]}
        for name, item in rows.items():
            # The page names who started it, whoever pressed since; a held request's own row, who asks that.
            started = asker(listed[name].row, self.test.person) if name in listed and not item["held"] else ""
            assert not (item["asked_by"] and started) or item["asked_by"] == started, (
                f"{name} was started by {started}, and its row names {item['asked_by']}"
            )
            if started:
                assert started not in item["gist"], f"{name} names {started} twice: {item['gist']}"
            workflow, _, key = name.partition(":")
            if (spec := named_spec(workflow)) is None:
                # Named by its id: it ended, and another was opened under its name.
                assert listed[name].row.ended_at, f"{name} is open, and its row names it by its id"
                continue
            if item["asked"] or item["rule"] not in {each.name for each in spec.rules()} or not spec.offered(key):
                continue
            # A row that offers the press says what its reader weighs before it, on its line or in its open row.
            weighed = spec.carried_now(spec.subject_of(key)[1])
            told = " ".join((item["gist"], *(fact["label"] for fact in item["evidence"])))
            unsaid = [each.label for each in weighed.weighed if each.label not in told] if weighed else []
            assert not unsaid, f"{name} offers its press on a row that leaves out {unsaid}"
        for name in listed.keys() | rows.keys():
            sequence = listed[name].sequence if name in listed else way_of(name, self.test.person)
            if sequence is None or settled(sequence):
                continue
            at = sequence.at
            shared = (name, *self._beside(listed).get(name, ()))
            item = next((rows[each] for each in shared if each in rows), {})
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
            assert says, f"{name} stands at {at.said}, {at.standing.sentence} with a row that says it waits on nothing"
        # An instance a person pressed or asked in is listed while its
        # subject stands and it has a step left, else until its outcome
        # has been shown, whichever finding its row is. One that stands on a
        # reading out of date waits on HQ's next read alone. Another opened
        # under its name since is not it, nor one HQ alone asked in, listed while a press of it waits.
        # What an instance's earlier work came to leaves as any outcome does while a
        # request made in it since waits: that has a row of its own, where it is decided.
        decided = {item["asked"] for item in notified if {link.capability for link in pressable(item)} & {*DECISIONS}}
        gone = self.listed - {each.row.pk for each in listed.values()}
        for row in (each for each in self._instances() if each.pk in gone and each.asked_by):
            left = way(named_spec(row.workflow), row, self.test.person)
            assert left is None or left.unread or settled(left) or left.at.held in decided - {""}, (
                f"{row.name} left Notifications with a step left: {left.at}"
            )
