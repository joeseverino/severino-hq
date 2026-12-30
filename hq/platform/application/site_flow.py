"""A site's way from the press to the name that leads to it, declared as a
sequence: its line saved to git, loaded by its server and answering, then its
name. The first three are one action of the controller's, each step as its
lease says it while it runs and as its report says it once it ended
(``CaddyPublishStatus``), so the one under way is the first it has not said.
A server brought to what git holds goes through the same, with nothing to save."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import cached_property
from itertools import takewhile
from typing import TYPE_CHECKING, Any

from django.utils.text import get_text_list

from hq.domains.control_plane.models import OperationRequest
from hq.domains.control_plane.observations.caddy import CaddySite
from hq.domains.control_plane.observations.host import PROVIDER as HOST
from hq.domains.control_plane.provider_adapters.caddy import (
    CaddyAnswered,
    CaddyApplied,
    CaddyPublishStatus,
    CaddySiteAnswer,
    publish_title,
)
from hq.domains.control_plane.provider_adapters.contracts import GitMerge

from .action_links import ActionLink, Press
from .asks import DONE, FAILED, IDLE, QUEUED, RUNNING, Standing
from .automation_heads import HEAD, HeadWay, setup_of
from .caddy_files import contents
from .change_flow import UNDO, Landed, approval, merged_said, never_started, undone
from .findings.model import Finding, FindingEstate, FindingRule, Level
from .findings.steps import ByHand, Do, Yours
from .labels import capfirst, dotted, say
from .moments import moment
from .quoted import Quoted
from .references import Kind
from .sequence_steps import PERSON, Step
from .sequences import Example, HeldBack, Read, SequenceSpec, StepSpec, Then
from .setup_sites import SITES
from .site_loads import APPROVE, LET_AT, WITHIN, letting, waiting, waits_of
from .site_publish import AGAIN, CHANGE, PUBLISH, REMOVE, RETRY, REVIEW, WORKFLOW, settled_by, site_answers
from .site_servers import (
    GITHUB,
    NEEDS_COMMIT,
    Behind,
    Reason,
    folder_of,
    git_host,
    leads_to,
    line_url,
    loads,
    pull_url,
    rejected,
    resolves,
    served_by,
    server_of,
    site_servers,
    status_of,
)
from .tone import Phrase, Tone
from .ui import counted
from .work_runs import ACTION_NEEDED, sites_answered
lazy from .instance_rows import THEN, carried, handed, ref, refusal
lazy from .work_runs import standing

if TYPE_CHECKING:
    from hq.domains.control_plane.models import WorkflowInstance

type Said = GitMerge | CaddyApplied | CaddyAnswered

# What the controller's action goes through, in order, by its status.
_MERGED, _APPLIED, _ANSWERED = ORDER = ("merged", "applied", "answered")


@dataclass(frozen=True)
class Publishing(Landed):
    """One change of one site, or a server brought to what git holds, as the
    work filed in its instance says it."""

    @property
    def loads(self) -> bool:
        """Whether it brings a server to what git holds and changes nothing there."""

        return loads(self.names)

    @property
    def about(self) -> str:
        names = self.names
        moved = next(iter(carried(self.filed.row).moves), None) if self.filed.row is not None else None
        # A name alone may be what goes, where no line of the server's holds it.
        was = (moved.before if moved is not None else "") or names.get("name")
        return publish_title(
            names.get("server", ""),
            names.get("hostname", ""),
            was=was,
            now=moved.after if moved is not None else "",
            renames=names.get("renames", ""),
        )

    @cached_property
    def publishes(self) -> tuple[OperationRequest, ...]:
        """Each time the controller was asked for it, newest first, but one
        called off before it began, which leaves it as the one before did: a server's
        load is of whatever git held as it was asked, so the one before tells nothing of it."""

        asked = [run for run in self.filed.runs if run.action == OperationRequest.Action.PUBLISH and run != self.undo]
        asks = tuple(run for run in asked if self.loads or not never_started(run)) or tuple(asked)
        return asks[1:] if _tells_nothing_yet(*asks[:2]) else asks

    @property
    def work(self) -> OperationRequest | None:
        return next(iter(self.publishes), None)

    @cached_property
    def told(self) -> tuple[OperationRequest, ...]:
        """``publishes``, after the load that took up what the newest left waiting, whoever asked that."""

        by = settled_by(self.work, self.undo) if self.work is not None else None
        return self.publishes if by is None or by == self.work else (by, *self.publishes)

    @cached_property
    def status(self) -> CaddyPublishStatus:
        return status_of(next(iter(self.told), None))

    @property
    def waits_for(self) -> str:
        """What the server waits to have approved, by its name; "" for none, or once it was taken back."""

        return self.status.waits_for if self.undo is None else ""

    @cached_property
    def held_back(self) -> HeldBack | None:
        """While its server's Caddy files wait for approval, or a worker has yet to load the one approved with it."""

        queued = self.work if self.work is not None and self.work.state == OperationRequest.State.QUEUED else None
        saved = next(iter(self.publishes[1:] if queued else self.publishes), None)
        waits = status_of(settled_by(saved)).waits_for if saved is not None else ""
        if saved is None or self.undo is not None or self.loads or not waits:
            return None
        # One approval loads every change that waits for it.
        loading = list(letting(self.names["server"], waits))
        return HeldBack(saved, queued) if loading == ([queued] if queued else []) else None

    @cached_property
    def never_applied(self) -> bool:
        """Its server still waits for approval, and loaded nothing before it was taken back."""

        return bool(status_of(self.undo).waits_for) and not self.status.applied

    def reached(self, at: str) -> Said | None:
        """What the newest ask that got to ``at`` said of it."""

        return next((said for each in self.told if (said := getattr(status_of(each), at))), None)

    @cached_property
    def through(self) -> tuple[str, ...]:
        return ORDER[1:] if self.loads else ORDER

    @cached_property
    def stopped_at(self) -> str:
        """The step it failed at, "" while it has not."""

        if self.work is None or self.work.state != OperationRequest.State.FAILED:
            return ""
        return (
            _ANSWERED if self.status.answered else next((at for at in self.through if not self.reached(at)), _APPLIED)
        )


def _tells_nothing_yet(newest: OperationRequest | None = None, before: OperationRequest | None = None) -> bool:
    """Whether ``newest`` leaves the server's wait as ``before`` left it: HQ asked for the same again
    without the approval that waits for, and it has yet to load it, wait or be refused."""

    if newest is None or newest.completed_at is not None or not (waits := status_of(before).waits_for):
        return False
    said = status_of(newest)
    return (newest.input or {}).get("approved") != waits and not (said.applied or said.waits_for or said.refused)


def _reads(at: str, tells: Callable[[Publishing, Any], Read]) -> Callable[[Publishing], Read | None]:
    """The reader of the controller's step ``at``: as its status ``tells``
    it, else under way where it is the first not said, else waiting."""

    def read(publishing: Publishing) -> Read | None:
        work, said = publishing.work, publishing.reached(at)
        if work is not None and publishing.stopped_at == at:
            refused = publishing.status.refused
            told = capfirst(refused["said"] if refused else str((work.result or {}).get("message") or ""))
            parts = tells(publishing, said).parts if said else ()
            over = moment(said.at) if said else work.completed_at
            names = publishing.names
            url = line_url(names["repository"], names["server"], refused) if refused else ""
            if rejected(work) and publishing.status.put_back is None:
                told = str(dotted(NEEDS_COMMIT, told))
                url = pull_url(names["repository"], names["server"], refused) or url
            return Read(Standing(FAILED, told, since=_began(publishing, at), ended=over, url=url, own=True), parts)
        if said:
            return _timed(tells(publishing, said), _began(publishing, at))
        if work is None or publishing.waits_for:
            return Read(Standing(IDLE))
        if work.completed_at is not None:
            return None
        if at != next(each for each in publishing.through if not publishing.reached(each)):
            return Read(Standing(IDLE))
        ends = (moment(done.at) for each in publishing.through if (done := publishing.reached(each)))
        since = max(filter(None, (work.claimed_at, *ends)), default=None)
        if work.lease is None:
            # Why its turn has not come, on its own page, which cancels it: a release of the server's apps has it to itself.
            return Read(replace(standing(work), state=QUEUED, since=since))
        return Read(Standing(RUNNING, since=since, own=True))

    return read


def _in_git(read: Callable[[Publishing], Read | None]) -> Callable[[Publishing], Read | None]:
    """The reader of a step the host of the server's repository takes, by its name."""

    def by_host(publishing: Publishing) -> Read | None:
        found = read(publishing)
        return replace(found, by=git_host(publishing.names["repository"]).provider) if found is not None else None

    return by_host


def _timed(read: Read, began: datetime | None) -> Read:
    return replace(read, standing=replace(read.standing, since=began))


def _began(publishing: Publishing, at: str) -> datetime | None:
    """When the step ``at`` began: as the one before it ended in the same ask, else as that was taken up."""

    ask = next((each for each in publishing.told if getattr(status_of(each), at)), None)
    if ask is None:
        return None
    before = (getattr(status_of(ask), each) for each in takewhile(lambda each: each != at, ORDER))
    return max(filter(None, (ask.claimed_at, *(moment(said.at) for said in before if said))), default=None)


def _done(said: Said, note: str = "", url: str = "", parts: tuple[Step, ...] = (), word: str = "") -> Read:
    return Read(Standing(DONE, note, ended=moment(said.at), word=word, url=url, own=True), parts)


def _pull_request(said: GitMerge) -> Read:
    return _done(said, merged_said(said), said.url)


def _answer(site: CaddySiteAnswer) -> Standing:
    if site.untrusted:
        return Standing(IDLE, word=Phrase("Certificate not trusted", Tone.ATTENTION))
    return Standing(DONE if site.answers else FAILED)


def _sites(said: CaddyAnswered) -> Read:
    parts = tuple(Step(each.name, _answer(each), by=HOST) for each in said.sites)
    if doubted := [each.name for each in said.sites if each.untrusted]:
        note = f"Give its server a certificate it trusts for {get_text_list(doubted, 'and')}"
        return _done(said, note, parts=parts, word=ACTION_NEEDED)
    return _done(said, sites_answered([each.answers for each in said.sites]), parts=parts)


def _with_setup(setup: HeadWay) -> Read:
    """It is approved with the setup its commit brings, whose row has the one press."""

    if (row := setup.row) is None:
        return Read(Standing(IDLE, word="Waiting for preview"), by=HOST)
    said = f"Approved with {HEAD.about(setup)}"
    return Read(Standing(IDLE, said, url=HEAD.url(row)), by=HOST, within=row.name)


def _caddyfile(publishing: Publishing) -> Read | None:
    if publishing.waits_for:
        if (setup := setup_of(publishing.names["repository"])) is not None:
            return _with_setup(setup)
        if (let := letting(publishing.names["server"], publishing.waits_for).first()) is not None:
            return replace(Read.approved(let), within=ref(let.instance) if let.instance else "")
        # One approval of a repository's Caddy files lets through all that waits for them.
        repository = publishing.names["repository"]
        *others, asked = waiting(repository) or (publishing,)
        if (row := asked.filed.row) is not None and asked.filed.key != publishing.filed.key:
            return Read(Standing(IDLE, f"Approved with {asked.about}", url=SITE.url(row)), within=ref(row))
        press = _press(publishing)
        url = press.reach[0] if press is not None else ""
        servers = get_text_list(sorted(each.names["server"] for each in (*others, asked)), "and")
        said = f"{f'{servers}: ' if others else ''}Caddy files changed in {repository}"
        return Read(Standing(IDLE, said, url=url), yours=True)
    let = next((each for each in publishing.told if (each.input or {}).get("approved")), None)
    if let is None:
        return None
    # One HQ asked for again still rests on whoever approved it, whom its own asker no longer names.
    by = "" if let.approval_id else let.requested_actor
    read, given = Read.approved(let, by), handed(let)
    if at := moment(given.get(LET_AT)):
        read = replace(read, standing=replace(read.standing, since=at, ended=at))
    # A site has its name to settle still, on a row of its own.
    return replace(read, within=str(given.get(WITHIN, "")) if publishing.loads else "")


def _name(publishing: Publishing) -> Read | None:
    works = [run for run in publishing.filed.runs if run.action != OperationRequest.Action.PUBLISH]
    needs = _unwritten(publishing)
    parts = tuple(Step(each.title, standing(each), by="adguard") for each in reversed(works))
    at, work = next((part.standing.state for part in parts if not part.done), DONE), publishing.work
    then = ((work.result or {}).get(THEN) or {}) if work is not None else {}
    if left := then.get("left"):
        return Read(Standing(at, f"Since moved to {left}", own=True), parts)
    if works and needs and at == DONE:
        return Read(Standing(DONE, needs, word=ACTION_NEEDED, own=True), parts)
    if len(works) == 1:
        stands = standing(works[0])
        return Read(replace(stands, note=_answers(publishing)) if at == DONE else stands)
    if works:
        note = (at == DONE and _answers(publishing)) or counted(len(parts), "name")
        return Read(Standing(at, note, own=True), parts)
    if publishing.status.applied and (refused := refusal(work)) is not None:
        return Read(refused)
    names = publishing.names
    if publishing.loads or publishing.stopped_at or publishing.undo is not None:
        return None
    called_off = work is not None and work.state == OperationRequest.State.CANCELLED
    if (names.get("name") or names.get("answer")) and "names" not in then and not called_off:
        # What its publish started, which that says as it ends; one called off starts nothing.
        return Read(Standing(IDLE, since=work.completed_at if work is not None else None))
    return Read(Standing(DONE, needs, word=ACTION_NEEDED, own=True)) if needs else None


def _answers(publishing: Publishing) -> str:
    """What a site published is done by; "" for one that did not answer, or was removed."""

    said, name = publishing.status.answered, publishing.names["hostname"]
    answers = said is not None and any(each.answers for each in said.sites if each.name == name)
    return say(t"{Quoted(name)} answers") if answers else ""


def _unwritten(publishing: Publishing) -> str:
    """Why HQ writes no name for the site it put there, once that answers; "" where it does."""

    names, work = publishing.names, publishing.work
    server = site_servers().get(names.get("server", ""))
    if server is None or work is None or not publishing.status.answered or not (work.input or {}).get("now"):
        return ""
    return resolves(names["hostname"], server).unwritten


def _undone(publishing: Publishing) -> Read | None:
    """The save that took it back, or the one that put it back once its server refused it."""

    if publishing.undo is not None:
        return undone(publishing)
    said = publishing.status.put_back
    return _timed(_pull_request(said), _began(publishing, "put_back")) if said else None


def _press(publishing: Publishing) -> Press | None:
    """The one approval of its repository's Caddy files, on the page that shows what changed in them."""

    if not publishing.waits_for or setup_of(repository := publishing.names["repository"]) is not None:
        return None
    named = {"repository": repository, "caddyfiles": contents(waits_of(waiting(repository)))}
    return Press(APPROVE, named, variant=REVIEW, at={"repository": repository}) if named["caddyfiles"] else None


def _once_ended(row: WorkflowInstance) -> Press | None:
    """What is pressed once it is over: Undo while the site stands as this
    left it, which is pressed before anything applies it too; for one put back, the form holding what was asked, or a removal
    again; and for one that failed with nothing to put back, the same again."""

    publishing = Publishing.of(row)
    names, work = publishing.names, publishing.work
    server = site_servers().get(names.get("server", ""))
    if work is None or server is None or publishing.undo is not None:
        return None
    done = work.state == OperationRequest.State.SUCCEEDED or publishing.held_back is not None
    if publishing.loads:
        # HQ has it load again by itself, or its finding says what settles it.
        return None
    was, now = ((work.input or {}).get(at) for at in ("was", "now"))
    held = server.site(row.key) or (server.site(was["name"]) if was else None)
    if held not in (was, now):
        return None
    if done:
        moved = was != now or (names["answer"] and names["led"])
        return putting(row.key, server.name, was, UNDO, undoes=str(work.pk)) if held == now and moved else None
    stands = held["name"] if held else row.key
    return putting(stands, server.name, now, RETRY if now and publishing.status.put_back else AGAIN)


def putting(name: str, server: str, site: CaddySite | None, variant: str = "", undoes: str = "") -> Press:
    """The press that leaves ``name`` as ``site`` has it, under its name
    too, or serves it no more, on the page that shows what changes; one tried
    again opens the form, holding that."""

    named = {"hostname": name, "server": server} | ({"undoes": undoes} if undoes else {})
    if site is None:
        return Press(REMOVE, given=named, variant=variant)
    lines = {"hostname": site["name"], "upstream": site["upstream"], "snippet": site["snippet"], "note": site["note"]}
    renames = {"renames": name} if site["name"] != name else {}
    return Press(PUBLISH, given=named | lines | renames, variant=variant)


def site_presses(name: str) -> tuple[Press, ...]:
    """What may be asked of ``name``: its site's change and removal, or the
    removal of a DNS record that leads to a server that does not serve it."""

    if (server := server_of(name)) is not None:
        change = Press(PUBLISH, given={"hostname": name, "renames": name}, variant=CHANGE)
        return change, putting(name, server.name, None)
    server = leads_to(name)
    unserved = server is not None and served_by(name, but=server) is None
    return (putting(name, server.name, None),) if server is not None and unserved else ()


APPROVAL: StepSpec[Publishing] = StepSpec(
    "Change approval",
    # Its server's Caddy files are approved on a later one of its runs.
    lambda publishing: approval(next(reversed(publishing.filed.runs), None), publishing.filed.held),
    PERSON,
)
SAVED = StepSpec(
    "Commit",
    _in_git(_reads(_MERGED, lambda _publishing, said: _pull_request(said))),
    GITHUB.provider,
    applies=lambda publishing: not publishing.loads,
    asked=PERSON,
    then=Then(OperationRequest.Action.PUBLISH, site_answers),
)
CADDYFILE = StepSpec("Apply approval", _caddyfile, PERSON, takes=APPROVE)
SERVED = StepSpec(
    "Apply",
    _reads(_APPLIED, lambda _publishing, said: _done(said)),
    HOST,
    asked=SAVED,
    on=lambda publishing: publishing.names["server"],
)
ANSWERS = StepSpec("Health check", _reads(_ANSWERED, lambda _publishing, said: _sites(said)), HOST, asked=SERVED)
UNDONE = StepSpec("Undone", _in_git(_undone), GITHUB.provider, asked=ANSWERS)
NAMED = StepSpec("DNS name", _name, "adguard", asked=ANSWERS, stalls_after=timedelta(hours=1))

# The example estate's site and its server (``example_estate.site_steps``).
_MONITOR, _EDGE = "monitor.example.com", folder_of("edge-01")

SITE = SequenceSpec(
    WORKFLOW,
    (APPROVAL, SAVED, CADDYFILE, SERVED, ANSWERS, UNDONE, NAMED),
    about=lambda publishing: publishing.about,
    subject=lambda filed: Publishing(filed) if filed.runs or filed.held else None,
    stands_on=None,
    press=_press,
    follows="run",
    once_ended=_once_ended,
    takes_back=lambda row: Publishing.of(row).held_back,
    with_setup=SITES,
    examples={
        "going": Example("site-going", _MONITOR, SERVED, RUNNING, row="waiting"),
        "waits": Example("site-waits", _MONITOR, CADDYFILE, IDLE, CADDYFILE, row="approve"),
        "taken-back": Example("site-taken-back", _MONITOR, row="yours", says="Never applied"),
        "put-back": Example("site-put-back", _MONITOR, ANSWERS, FAILED, row="yours"),
        "done": Example("site-done", _MONITOR, row="yours"),
        "moves": Example("site-moves", _MONITOR, row="yours"),
        "left": Example("site-left", _MONITOR, row="yours"),
        "unwritten": Example("site-unwritten", "monitor.example.org", row="yours"),
        "led": Example("site-led", "monitor.example.org", row="yours"),
        "untrusted": Example("site-untrusted", _MONITOR, row="yours"),
        "load-waits": Example("site-load-waits", _EDGE, CADDYFILE, IDLE, CADDYFILE, row="approve"),
        "load-again": Example("site-load-again", _EDGE, CADDYFILE, IDLE, CADDYFILE, row="approve"),
        "loads-wait": Example("site-loads-wait", _EDGE, CADDYFILE, IDLE, CADDYFILE, row="approve"),
        "load-refused": Example("site-load-refused", _EDGE, SERVED, FAILED, row="yours"),
        "load-retried": Example("site-load-retried", _EDGE, SERVED, FAILED, row="waiting"),
        # A server's changed Caddy files whose commit brings a setup, yet to be previewed, then to be approved with it.
        "with-preview": Example("site-setup-lands", _EDGE, CADDYFILE, IDLE, says="Waiting for preview"),
        "with-setup": Example("site-setup-waits", _EDGE, CADDYFILE, IDLE, says="Approved with"),
    },
)


def sequences() -> tuple[SequenceSpec[Any], ...]:
    """The workflow a published site goes through."""

    return (SITE,)


def _behind(_estate: FindingEstate) -> tuple[Finding, ...]:
    found = []
    for server in site_servers().values():
        behind = Behind.of(server)
        if behind.reason is None or (behind.reason is Reason.WAITS and setup_of(server.repository) is not None):
            continue
        # One item with the workflow the approval of every server that waits is asked in, which offers the press.
        waits = waiting(server.repository)
        if server.name in (named := [each.names["server"] for each in waits])[:-1]:
            continue
        key = waits[-1].filed.key if server.name in named else ""
        last, settles = behind.last.instance if behind.last is not None else None, behind.settles
        found.append(
            Finding(
                subject=Kind.MACHINE.of(server.name),
                claim=behind.reason.value.title,
                gist=behind.said,
                evidence=tuple(
                    ("Folder", f"{server.repository} · {folder_of(each)}")
                    for each in (sorted(named) if key else [server.name])
                ),
                primary=SITE.opens(key) if key else settles if isinstance(settles, ActionLink) else None,
                steps=(settles,) if isinstance(settles, Press | ByHand) else (),
                since=behind.since,
                # One whose Caddy files wait for approval settles by that, whatever HQ tries meanwhile.
                until=behind.again if behind.reason is Reason.FAILED and not key else None,
                decided=behind.reason is Reason.WAITS,
                instance=f"{WORKFLOW}:{key}" if key else last.name if last is not None else "",
            )
        )
    return tuple(found)


BEHIND = "server-behind-git"


# The one finding a server raises while it does not serve what git holds, or cannot be asked rightly.
RULES: tuple[FindingRule, ...] = (
    FindingRule(
        BEHIND,
        "Server out of date with git",
        (Level(Tone.ATTENTION, "a server's sites differ from its folder in git"),),
        _behind,
        remedy=Yours(Do("Fix what blocks it. HQ then loads it automatically.", label="View error")),
        clears="the server serves what its folder in git holds",
    ),
)
