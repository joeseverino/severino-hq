"""Which raised findings give way to another, so one problem reaches a person once.

A finding that follows from another that stands, as its rule declares
(``Follows``), is kept beneath it, as one of its ``consequences``: the cause is
the one item, at the worst severity of them all, and nothing that follows from
it stands beside it. Where the cause leaves (held back, dismissed, or withheld
from its reader), what follows from it stands by itself again (``released``).
One rule saying the same of several things of one kind, settled by one step,
is one cause, said once for them all with each beneath it (``one_per_cause``).
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import cast

from ..action_links import Press
from ..entity_links import NODE_KINDS, EntityLink
from ..labels import capfirst, say
from ..references import Reference
from ..tone import Phrase
from ..ui import counted, unended
from .model import Cause, Fact, Finding, FindingRule, Joined, matter_key
from .steps import Plays, Step
lazy from ..display_words import Code
lazy from ..finding_flow import FINDING_RUN, at_work

# How each consequence is said beneath its cause, and its reason beside it.
CAUSES = "Causes"
WHY = "Reason"


def finding_key(finding: Finding) -> str:
    """What a finding is about, as its item in Notifications is keyed."""

    about = finding.subject or finding.scope or (str(finding.about) if finding.about else "")
    return matter_key(finding.rule, about, finding.part)


def finding_scopes(finding: Finding) -> tuple[str, ...]:
    return ((finding.scope,) if finding.scope else ()) + finding.affected_scopes


def speaking(findings: Iterable[Finding]) -> Mapping[tuple[str, str], tuple[str, ...]]:
    """The findings that speak for a whole kind, by their rule and that kind, each by its key."""

    found: dict[tuple[str, str], tuple[str, ...]] = {}
    for finding in findings:
        for scope in finding_scopes(finding):
            found[finding.rule, scope] = (*found.get((finding.rule, scope), ()), finding_key(finding))
    return found


def joined(
    finding: Finding, declared: FindingRule, kind: str, speak: Mapping[tuple[str, str], tuple[str, ...]]
) -> Finding:
    """``finding``, about a record of ``kind``, with each cause ``declared``
    joins it to by what the two are about (``Joined``), beside those its rule
    named by a function as it ran (``FindingRule.caused``)."""

    causes = list(finding.follows)
    for each in declared.follows:
        if each.joined is Joined.ITS_KIND:
            keys = speak.get((each.cause, finding.scope or kind), ())
        elif each.joined is Joined.SAME_RECORD and finding.subject:
            keys = tuple(matter_key(each.cause, finding.subject, part) for part in dict.fromkeys((finding.part, "")))
        else:
            continue
        causes += [Cause(key, each.quiet) for key in keys]
    return replace(finding, follows=tuple(causes))


def beneath_causes(findings: Iterable[Finding]) -> tuple[Finding, ...]:
    """``findings`` with each one a standing finding ``follows`` from said
    beneath the cause it leads back to, in their order."""

    keyed = [(finding_key(finding), finding) for finding in findings]
    found: dict[str, Finding] = {}
    for key, finding in keyed:
        found.setdefault(key, finding)
    order = {key: index for index, key in enumerate(found)}
    beneath: dict[str, list[Finding]] = {}
    standing = []
    for key, finding in keyed:
        cause = _root(key, found, order)
        if cause == key:
            standing.append(replace(finding, quiet=False))
        else:
            quiet = next(each.quiet for each in finding.follows if each.key in found)
            beneath.setdefault(cause, []).append(replace(finding, quiet=quiet))
    return tuple(_with(finding, beneath.get(finding_key(finding), ())) for finding in standing)


def _root(key: str, found: Mapping[str, Finding], order: Mapping[str, int]) -> str:
    """The key of the finding ``key`` leads back to through each first
    standing cause; in a loop of causes, the loop's first finding in ``order``."""

    chain = [key]
    while (cause := next((each.key for each in found[chain[-1]].follows if each.key in found), None)) is not None:
        if cause in chain:
            return min(chain[chain.index(cause) :], key=order.__getitem__)
        chain.append(cause)
    return chain[-1]


def _with(cause: Finding, consequences: Iterable[Finding]) -> Finding:
    """The cause with what follows from it said as its evidence and kept as its consequences."""

    beneath = tuple(consequences)
    if not beneath:
        return cause
    return replace(
        cause,
        evidence=(*cause.evidence, *(fact for consequence in beneath for fact in said_beneath(consequence, cause))),
        consequences=(*cause.consequences, *beneath),
    )


def released(cause: Finding, gone: Callable[[Finding], bool]) -> tuple[Finding, ...]:
    """``cause``, or, where it is ``gone``, what follows from it, each beneath the next cause that stands."""

    if not gone(cause):
        return (cause,)
    return tuple(found for each in beneath_causes(cause.consequences) for found in released(each, gone))


def said_beneath(consequence: Finding, cause: Finding) -> tuple[Fact, ...]:
    """A consequence as its cause's evidence says it: what it is, linked to
    the page that offers its own remedy, and why; nothing for one that only
    says its cause again (``Follows.quiet``). One of the things a cause is
    said of (``one_per_cause``) is named under its kind, with what was
    read of it where that is its own."""

    if consequence.quiet:
        return ()
    page = consequence.primary or consequence.subject_link
    url = page.url if page else ""
    if (kind := _kind(consequence)) and (consequence.rule, consequence.claim) == (cause.rule, cause.claim):
        own = consequence.gist and consequence.gist != cause.gist
        return (
            (
                capfirst(NODE_KINDS[kind].noun),
                EntityLink(
                    say(t"{Code(_name(consequence))}: {cast(Phrase, consequence.gist)}") if own else _name(consequence),
                    url,
                ),
            ),
        )
    read = ((WHY, consequence.gist),) if consequence.gist else ()
    return ((CAUSES, EntityLink(consequence.said, url)), *read)


def _name(finding: Finding) -> str:
    return finding.subject_link.label if finding.subject_link else finding.subject


def one_per_cause(findings: Iterable[Finding]) -> tuple[Finding, ...]:
    """``findings`` with those one rule says alike of several things of one
    kind as one finding, where the first stood: one release or one setting is
    one item naming how many it reaches, each beneath it as it says itself.

    Alike is the same claim at the same tone, told to the same readers and
    settled by one step for them all (``_settled``): a claim never names its
    subject, so the same words of two are one fact."""

    alike: dict[object, list[Finding]] = {}
    for place, finding in enumerate(findings):
        alike.setdefault(_cause(finding) or place, []).append(finding)
    return tuple(as_one(members) for members in alike.values())


def _kind(finding: Finding) -> str:
    """The kind of thing ``finding`` is about, where it is one the estate
    names (a machine, a domain); "" for any other."""

    reference = Reference.parse(finding.subject)
    return reference.kind if reference is not None and reference.kind in NODE_KINDS else ""


def _cause(finding: Finding) -> tuple[object, ...] | None:
    """What ``finding`` is alike with others in, None where it stands alone:
    about one part of its subject, a cause already said to have others, or
    the row of a workflow instance, whose step is its own, unless one run settles it with others."""

    settled = _settled(finding)
    own = finding.part or (finding.instance and not isinstance(settled, str))
    if own or not _kind(finding) or not all(each.quiet for each in finding.consequences):
        return None
    return (
        finding.rule,
        finding.claim,
        finding.tone,
        finding.notice,
        finding.read_capabilities,
        _kind(finding),
        settled,
    )


def _settled(finding: Finding) -> str | tuple[Step | Press, ...]:
    """The one step that settles ``finding`` and every other it is alike
    with: the command of the playbook its rule names, one run of which takes
    every machine, or the instance of that run while it is at work, else its
    own steps, word for word. Two settled by steps of their own are two items, each asking its own."""

    if isinstance(finding.remedy, Plays) and (run := at_work(finding)) is not None:
        return str(run.pk)
    runs = {press.capability for press in finding.presses if press.refused is None}
    if isinstance(finding.remedy, Plays) and finding.one_press and len(runs) == 1 and _hosts(finding):
        return runs.pop()
    return finding.steps


def _hosts(finding: Finding) -> tuple[str, ...]:
    """The machines its presses run on."""

    return tuple(host for press in finding.presses if press.refused is None for host in press.given.get("hosts", ()))


def as_one(members: list[Finding]) -> Finding:
    """``members``, alike (``_cause``), as the one finding that says them all."""

    first = members[0]
    if len(members) == 1:
        return first
    named = NODE_KINDS[_kind(first)]
    gists = {member.gist for member in members}
    seen = [member.observed_at for member in members if member.observed_at is not None]
    since = [member.since for member in members if member.since is not None]
    cause = Finding(
        rule=first.rule,
        scope=_kind(first),
        # What it is said of, which a run started from it settles however each is worded since (``matters_of``).
        part=",".join(sorted(member.subject.partition(":")[2] for member in members)),
        part_label=counted(len(members), named.noun, named.plural),
        claim=first.claim,
        crossed=first.crossed,
        # What was read of each: the one gist they share, else the first's and how many more.
        gist=first.gist
        if len(gists) == 1
        else say(t"{Code(_name(first))}: {cast(Phrase, unended(first.gist))}, and {len(members) - 1} more.")
        if first.gist
        else "",
        count=len(members),
        grouped=True,
        remedy=first.remedy,
        steps=first.steps,
        # The page they all lead with, where it is one.
        primary=first.primary if all(member.primary == first.primary for member in members) else None,
        since=min(since) if since else None,
        observed_at=min(seen) if seen else None,
        reads=first.reads,
        notice=first.notice,
        read_capabilities=first.read_capabilities,
    )
    if isinstance(command := _settled(first), str) and at_work(first) is not None:
        cause = replace(cause, steps=())
    elif isinstance(command, str):
        hosts = tuple(dict.fromkeys(host for each in members for host in _hosts(each)))
        press = Press(command, given={"hosts": hosts, **FINDING_RUN.naming(finding_key(cause))}).asked()
        cause = replace(cause, steps=(press,))
    return _with(cause, members)
