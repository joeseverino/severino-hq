"""What a playbook's command page and a held run's card say of it, from its
terms: the facts its page states, its runs waiting for approval and
its latest runs, and what approving a held run applies."""

from collections.abc import Mapping
from datetime import timedelta
from typing import Any, Final

from django.utils.text import get_text_list

from hq.platform.application.url_query import with_query
lazy from hq.domains.control_plane.models import ApprovalRequest, OperationRequest

from .automation_manifest import REVISION_INPUT, ProcedureTerms
from .automation_procedures import AdoptedProcedure
from .automation_runs import (
    CHECK,
    MACHINES,
    PREVIEW,
    PREVIEWED,
    capability_name,
    manifest_of,
    resource_key,
    run_title,
)
from .contracts import Effect
from .integration_specs import CommandAbout
from .labels import Linked, Listed, dotted, prose, say, short_commit
from .quoted import Quoted
from .security import Principal
from .tables import Fact
from .tone import Phrase, Tone
lazy from . import automation_adoption, held_answer
lazy from .absence import Unreadable
lazy from .app_releases import CARRIED
lazy from .app_update_approval import applies_said, reach_fact
lazy from .approval_review import ChangePreview, compare
lazy from .approval_subjects import COMPARED
lazy from .automation_verdict import preview_of, told
lazy from .doors import NOBODY
lazy from .entity_links import entity_link
lazy from .findings.rules import rule_for
lazy from .history import asked_by
lazy from .host_recap import RECAP, Changes, NotTold, changed_on, hosts_said
lazy from .json_schemas import json_schema
lazy from .moments import Span, when
lazy from .page_body import Section, listed
lazy from .payload_words import changed_words, field_words
lazy from .playbook_reach import known_machines, reachable
lazy from .routes import reverse
lazy from .run_readings import wording
lazy from .service_context import machines_cell, recent_work
lazy from .tables import Cell
lazy from .ui import counted, ended
lazy from .work_runs import recent_runs, run_url

# What a manifest's ``retry`` lets a run that stopped without a known
# outcome do, in every page's words.
RETRY_WORDS = {
    "never": "No",
    "observe_first": "After checking the machines",
    "safe": "Yes",
}


def timeout_words(timeout_seconds: object) -> str:
    """How long a run of a playbook has, in every page's words: "10 minutes"."""

    try:
        return Span(timedelta(seconds=float(str(timeout_seconds))))
    except ValueError:
        return Unreadable("not a length of time").words


def access_words(privilege: str | None) -> str:
    """What a run may do on a machine beyond its login, in every page's words:
    sudo as the profile ``privilege`` names, or none."""

    return f"sudo ({privilege})" if privilege else "No sudo"


def reading_words(kind: str) -> str:
    """A kind of reading as every page names it: the label HQ declares for it (``run_readings.wording``), else its kind."""

    declared = wording(kind)
    return declared.label if declared is not None else kind


def terms(playbook: ProcedureTerms | Mapping[str, Any]) -> dict[str, Any]:
    """What a playbook may do and how a run of it goes, each term by its name
    in the words every page says it with: of one as adopted, or of what a
    record or a held run keeps of one (``pinned``). A term that says several
    things is a list of them."""

    held = dict(playbook)
    effect, retry = held.get("effect", ""), str(held.get("retry", ""))
    return {
        "effect": Effect(effect).label if effect in Effect else str(effect),
        "access": access_words(held.get("privilege")),
        "timeout": timeout_words(held.get("timeout_seconds")),
        **{name: list(held.get(name, ())) for name in ("preconditions", "verification", "recovery")},
        "retry": RETRY_WORDS.get(retry, retry),
        **{
            name: [found.title if (found := rule_for(rule)) else rule for rule in held.get(name, ())]
            for name in ("fixes", "investigates")
        },
        "readings": [reading_words(kind) for kind in held.get("readings", ())],
    }


def in_line(said: str | list[str]) -> str:
    """A term as one text: its author's statements as sentences, still theirs, and any other list by semicolons."""

    if isinstance(said, str):
        return said
    if said and all(isinstance(each, Quoted) for each in said):
        return Quoted(prose(*map(ended, said)))
    return "; ".join(said)


def _held_runs(manifest: AdoptedProcedure, principal: Principal) -> Section | None:
    """The runs of ``manifest`` waiting for a person's approval that
    ``principal`` may read, each linked to the request it is decided on; None
    when none waits."""

    waiting = held_answer.pending(principal=principal, capability=capability_name(manifest.id))
    who = asked_by(ApprovalRequest, waiting)
    records = tuple(
        (
            machines_cell([str(host) for host in held.baseline.get("hosts") or ()]),
            Cell.toned(
                "Needs approval",
                Tone.ATTENTION,
                held_answer.request_url(held.id),
            ),
            Cell(when(held.created_at), muted=True),
            Cell(who.get(str(held.pk), NOBODY).words),
        )
        for held in waiting
    )
    if not records:
        return None
    return Section("Needs approval", listed(("Machines", "Status", "Requested", "By"), records))


def machines_set_up(playbook: AdoptedProcedure) -> tuple[str, ...]:
    """The machines ``playbook`` acts on: those the recap of its latest run
    that succeeded tells of, which a run on one machine may play others
    from, else those it can be asked on."""

    if RECAP in playbook.readings:
        ran = OperationRequest.objects.filter(
            resource__key=resource_key(playbook.id),
            action=OperationRequest.Action.RUN,
            state=OperationRequest.State.SUCCEEDED,
        ).order_by("-created_at")
        if (last := ran.first()) and (played := known_machines(hosts_said(last))):
            return played
    return reachable(playbook)


def about(manifest: AdoptedProcedure, principal: Principal) -> CommandAbout:
    """What a procedure's command page says of it to ``principal``: what its
    adopted catalog declares, its runs waiting for approval, and how its
    latest runs went, with their evidence where they may read Runs. Its
    inputs are the form's own fields."""

    asked, acts = reachable(manifest), machines_set_up(manifest)
    facts = (
        # The machines a run of it can be asked on now.
        Fact("Runs on", Listed(*(entity_link("machine", host) for host in asked))),
        Fact("Sets up", Listed(*(entity_link("machine", host) for host in acts)) if set(acts) - {*asked} else None),
        *(Fact(field_words(name), in_line(said)) for name, said in terms(manifest).items()),
        Fact("Previews", "Every new commit" if manifest.previews_head else None),
        Fact("Adopted commit", short_commit(manifest.revision)),
        Fact("Playbook file", Quoted(manifest.playbook)),
    )
    every = with_query(reverse("jobs:list"), {"kind": capability_name(manifest.id), "everything": "true"})
    sections = (
        _held_runs(manifest, principal),
        recent_work(recent_runs(manifest.id), by_machine=False, more_url=every, principal=principal),
    )
    return CommandAbout(label="Playbook", facts=facts, sections=tuple(section for section in sections if section))


# The most changes a card draws of those its preview names, before it counts the rest, which its workflow's page lists.
_CHANGES_SHOWN: Final = 8


def change_facts(run: OperationRequest) -> tuple[Fact, ...]:
    """What ``run`` changes, as every page says it: a line for each change
    its playbook names and for each verb of the rest, under its machine where it changes several."""

    told = changed_on(run)
    return tuple(
        Fact(host if len(told) > 1 else "Changes", None, tuple(_line(*line) for line in lines))
        for host, lines in told.items()
    )


def _line(lead: str, said: str, host: str = "") -> Cell:
    follows = Listed(Cell(said) if said else None, join="spaced")
    return Cell(say(t"{Quoted(host)}: {Phrase(lead)}") if host else lead, name=bool(said), parts=follows)


def _previewed(preview: OperationRequest) -> Fact:
    """What the preview a held run was asked from found: each change on its
    machines, then its page, which holds the diff."""

    found, told_on, url = told(preview), changed_on(preview), run_url(str(preview.pk))
    several = len(told_on) > 1
    lines = [_line(*line, host if several else "") for host, each in told_on.items() for line in each]
    rest = len(lines) - _CHANGES_SHOWN
    more = Linked(counted(rest, "more change", "more changes") if rest > 0 else "Diff", url)
    said = found.said if isinstance(found, NotTold) or (isinstance(found, Changes) and not lines) else None
    return Fact("Preview", said, (*lines[:_CHANGES_SHOWN], more))


def run_preview(held: ApprovalRequest) -> ChangePreview:
    """What a held run would do, as its card shows it: its machines and its
    inputs, each by its form's label, then what it does, its access and the
    commit adopted, under the commits it applies, the apps released after it
    and what the preview it was asked from found. Read from what the run was measured against
    (``running``), so it shows what approving it applies; only the inputs'
    labels come from the catalog adopted now."""

    manifest, pinned = manifest_of(held.baseline), held.baseline.get("spec") or {}
    said = terms(pinned)
    hosts = get_text_list([str(host) for host in held.baseline.get("hosts") or ()], "and")
    adopted, parameters = pinned.get("revision"), dict(held.baseline.get("parameters") or {})
    if revision := parameters.get(REVISION_INPUT):
        # A run of the commit adopted says it once, as the input it was asked with.
        adopted = None if revision == adopted else adopted
        parameters[REVISION_INPUT] = short_commit(revision)
    # Its title names the playbook and its machines, so its notification row says the inputs.
    leads = (
        *changed_words({}, {str(PREVIEW.title): held.baseline.get(CHECK) or None}),
        *changed_words({}, parameters, schema=json_schema(manifest.input_type) if manifest else None),
    )
    pins = {
        "effect": said["effect"],
        "access": said["access"],
        "adopted_commit": short_commit(adopted),
        "correlation": str(held.payload.get("correlation") or ""),
    }
    rows = (
        *changed_words({}, {"playbook": held_title(held), str(MACHINES.title): hosts}),
        *leads,
        *changed_words({}, pins),
    )
    loads = [pair.partition(" ")[0] for pair in held.baseline.get("caddyfiles") or ()]
    commits, release, adopts = (held.baseline.get(each) or {} for each in ("commits", "release", "adopts"))
    weighed = applies_said(commits, release, adopts, loads)
    facts = tuple(reach_fact(*said) for said in weighed)
    if (previewed := preview_of({"operation_id": held.baseline.get(PREVIEWED)})) is not None:
        facts = (_previewed(previewed), *facts)
    beside = str(dotted(*(answer.beside(label) for label, answer in weighed if label not in CARRIED.values())))
    lines = compare(**moved).lines if (moved := held.baseline.get(COMPARED)) else ()
    return ChangePreview(label="Inputs", rows=rows, lines=lines, leads=leads, facts=facts, beside=beside)


def held_title(held: ApprovalRequest) -> str:
    """The playbook a held run is of, by its own title."""

    return run_title(str(held.baseline.get("operation", "")), automation_adoption.playbook_titles())


def run_said(held: ApprovalRequest) -> str:
    """What a held run wants done, after "wants to": its playbook by its own
    title, the machines it is bound to and the commit it applies, where it
    takes one, read from what the run was measured against (``running``)."""

    hosts = get_text_list([str(host) for host in held.baseline.get("hosts") or ()], "and")
    revision = str(dict(held.baseline.get("parameters") or {}).get(REVISION_INPUT) or "")
    verb = "preview" if held.baseline.get(CHECK) else "run"
    return "".join(
        (
            f"{verb} “{held_title(held)}”",
            f" on {hosts}" if hosts else "",
            f" at {short_commit(revision)}" if revision else "",
        )
    )
