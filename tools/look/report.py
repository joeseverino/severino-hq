"""What dev:look says once it has looked: its findings page by page, the
verdict, and how they are matched against a base's, so a finding is new for
what a change drew and never for which run drew it. A finding of a report
(`Check.role`) is listed and fails nothing."""

import json
import math
import re
from collections import Counter
from collections.abc import Callable
from itertools import groupby, zip_longest

from hq.platform.core.verdicts import verdicts
lazy from tools.browser.survey import declared, finding, reports

# What a look found, by page and width, each finding a line.
type Found = dict[tuple[str, int], list[str]]
# What a look measured, by page and width: `columns` and `eval`, as printed.
type Measured = dict[tuple[str, int], dict[str, str]]


def block(name: str, found: dict[int, list[str]], rule: str) -> str:
    """One page's findings, under its name, width by width."""

    lines = [name]
    for width, said in found.items():
        verdict = f"{len(said)} found" if said else "holds" if rule else "looked at"
        lines.append(f"  {width}: {verdict}")
        lines.extend(f"    {line}" for line in said)
    return "\n".join(lines)


def grouped(found: Found, rule: str) -> str:
    """Findings page by page, in the order they were looked at."""

    return "\n".join(
        block(name, {width: said for (_, width), said in entries}, rule)
        for name, entries in groupby(found.items(), key=lambda entry: entry[0][0])
    )


def failed_pages(found: Found) -> list[str]:
    return list(dict.fromkeys(name for (name, _), said in found.items() if said))


def gating(rule: str, said: list[str]) -> list[str]:
    """What of one page's findings fails: every line but a report's; a rule
    that says its findings in JSON, by check, fails whole where one of its
    checks is a gate's."""

    whole = _json(said)
    if isinstance(whole, dict):
        return said if not all(map(reports, whole)) else []
    return [line for line in said if not reports(_check_of(rule, line))]


def failing(rule: str, found: Found) -> Found:
    """What fails of what a look found, page by page (``gating``)."""

    return {key: gating(rule, said) for key, said in found.items()}


def reported(rule: str, found: Found) -> list[tuple[str, int, str]]:
    """Each report a look found, failing nothing, by its page and width."""

    listed = []
    for (name, width), said in found.items():
        # A finding said in JSON is said under its check here, as a survey's line is.
        whole = isinstance(_json(said), dict | list)
        pairs = _by_check(rule, said)
        listed += [(name, width, f"{check}: {line}" if whole else line) for check, line in pairs if reports(check)]
    return listed


def _counted_reports(rule: str, found: Found) -> str:
    listed = len(reported(rule, found))
    return f"; {listed} report{'s' * (listed != 1)} listed" if listed else ""


def verdict_line(rule: str, found: Found) -> str:
    """What a run of ``rule`` came to, with how many pages and widths it
    judged and how many reports it listed."""

    pages = list(dict.fromkeys(name for name, _ in found))
    widths = list(dict.fromkeys(width for _, width in found))
    at = f"{len(widths)} width{'s' * (len(widths) != 1)} ({', '.join(map(str, widths))})"
    failed = failed_pages(failing(rule, found))
    listed = _counted_reports(rule, found)
    if not failed:
        return f"{rule} holds on all {len(pages)} page{'s' * (len(pages) != 1)} at {at}{listed}"
    return f"{rule} fails on {len(failed)} of {len(pages)} pages at {at}: {', '.join(failed)}{listed}"


def found_lines(found: Found, report: Callable[[str, int], str] | None = None) -> list[str]:
    """A line for each page and width that has a finding: the first, which a
    survey's check begins with its name, so a failure reads without opening a
    file, then how many and the file ``report`` names that holds them all."""

    return [
        f"{name} at {width}: {said[0]} ({len(said)} found{f', in {report(name, width)}' if report else ''})"
        for (name, width), said in found.items()
        if said
    ]


def defects(found: Found, rule: str, looked: Callable[[str, int], tuple[str, str]]) -> list[str]:
    """What fails of what a look found as one verdict per defect
    (`verdicts`), each with every place it was found at and the look that
    finds it again on one page at one width, as ``looked`` words them; a
    survey's finding opens with its check's name."""

    every = [
        finding(check, line, place, again=again, page=name)
        for (name, width), said in failing(rule, found).items()
        for place, again in [looked(name, width)]
        for check, line in _by_check(rule, said)
    ]
    return [str(verdict) for verdict in verdicts(every) if not verdict.report]


def _json(said: list[str]) -> object:
    try:
        return json.loads("\n".join(said))
    except ValueError:
        return None


def _check_of(rule: str, line: str) -> str:
    """The check a survey's finding is said under, after the state it was
    found in (``with every fold open: ``); any other rule's own name."""

    if rule != "survey":
        return rule
    said = line.split(": ")
    return next((part for part in said if declared(part) is not None), said[0])


def _by_check(rule: str, said: list[str]) -> list[tuple[str, str]]:
    """Each finding a look said with its check: a rule that fails as findings
    do says them in JSON, by check or as its own list."""

    found = _json(said)
    if isinstance(found, list):
        found = {rule: found}
    if isinstance(found, dict):
        return [
            (check, line if isinstance(line, str) else json.dumps(line, sort_keys=True))
            for check, lines in found.items()
            for line in lines
        ]
    return [(_check_of(rule, line), line) for line in said]


# What a finding names that is drawn anew on every run, so no fact of the
# layout: an origin panel's element id (its origin's key slugged, often with a
# record's id in it), a UUID or the start of one (a finding cuts its text
# short), and a word of hex holding a digit.
_DRAWN_ANEW = (
    (re.compile(r"#origin-[\w-]+"), "#origin-…"),
    (re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{1,12}){1,4}", re.IGNORECASE), "…"),
)
_HEX = re.compile(r"\b[0-9a-f]*\d[0-9a-f]*\b", re.IGNORECASE)
# The words a finding ends on after its measure: the record whose row the box
# is in, which is which row has the fault rather than the fault.
_RECORD = re.compile(r"(\d(?:\.\d+)?px): .*$")
# A size or a ratio is kept to its power of four, so a box 412px wide is
# a box 430px wide, and one 900px past its cell is not one 2px past. Any other
# number (a row's place, a count) is taken out.
_MEASURE = re.compile(r"(\d+(?:\.\d+)?)(px|:1)")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
# Under this a measure is a pixel's jitter, or a ratio short of any bar.
_SMALL = 4


def magnitude(measure: re.Match) -> str:
    """A measure as its power of four, spelled in letters so the numbers
    taken out after it leave it be."""

    value = float(measure.group(1))
    order = "small" if value < _SMALL else "four to the " + "i" * math.floor(math.log(value, 4))
    return f"~{order}{measure.group(2)}"


def finding_key(line: str) -> str:
    """A finding as it is matched with the base's: what is drawn anew on every
    run taken out, each size and ratio kept to its order of magnitude, and
    every other number taken out, and the record named after a measure. A
    finding whose row moved, whose overflow grew by a few pixels, or that
    names another record is the same finding; one whose overflow grew many
    times over is not."""

    for drawn, mark in _DRAWN_ANEW:
        line = drawn.sub(mark, line)
    line = _RECORD.sub(r"\1", line)
    line = _MEASURE.sub(magnitude, line)
    line = _HEX.sub("#", line)
    return _NUMBER.sub("#", line)


def unmatched(lines: list[str], against: list[str]) -> list[str]:
    """The lines with no counterpart in ``against``, matched by their keys as
    a multiset: one counterpart each, so two alike findings against one leave
    one unmatched."""

    left = Counter(map(finding_key, against))
    unmatched = []
    for line in lines:
        key = finding_key(line)
        if left[key]:
            left[key] -= 1
        else:
            unmatched.append(line)
    return unmatched


def compare(base: Found, branch: Found) -> tuple[Found, Found]:
    """What the branch finds that the base does not, and what the base found
    on a page the branch looked at too that the branch no longer does."""

    new = {key: unmatched(said, base.get(key, [])) for key, said in branch.items()}
    fixed = {key: unmatched(base[key], said) for key, said in branch.items() if key in base}
    return {key: said for key, said in new.items() if said}, {key: said for key, said in fixed.items() if said}


def drawn_only_here(base: Found, branch: Found) -> list[str]:
    """The pages the branch looked at that the base drew at no width: new here,
    or ones the base's own code cannot draw, so each finding on them is new."""

    at_base = {name for name, _ in base}
    return list(dict.fromkeys(name for name, _ in branch if name not in at_base))


def against(ref: str, rule: str, base: Found, branch: Found) -> tuple[str, list[str], bool]:
    """A look against a base: the whole report, new and fixed findings page by
    page and then all this checkout found; what is printed, a line for each new finding and the verdict last;
    and whether it found anything new."""

    new, fixed = compare(base, branch)
    parts = []
    if new:
        parts.append(f"New against {ref}:\n{grouped(new, rule)}")
    if fixed:
        parts.append(f"Fixed against {ref}:\n{grouped(fixed, rule)}")
    parts.append(f"All found here:\n{grouped(branch, rule)}")
    fails = failing(rule, new)
    count = sum(map(len, fails.values()))
    fixes = f"; {sum(map(len, fixed.values()))} fixed" if fixed else ""
    listed = _counted_reports(rule, new).replace("listed", "new")
    if count:
        verdict = f"{rule} against {ref}: {count} new on {', '.join(failed_pages(fails))}{fixes}{listed}"
    else:
        pages = len(dict.fromkeys(n for n, _ in branch))
        verdict = f"{rule} against {ref}: nothing new fails on {pages} pages{fixes}{listed}"
    printed = [f"new: {name} at {width}: {line}" for (name, width), said in new.items() for line in said]
    return "\n".join([*parts, verdict]), [*printed, verdict], bool(count)


def closing(rule: str, found: Found, base: Found | None, ref: str) -> tuple[str, list[str], bool]:
    """How a run with a rule closes: the report kept in ``REPORT``, every
    finding page by page; what it prints, a line for each new finding against
    ``base`` and the verdict last; and whether it failed. Without a base,
    every finding is in the report and only the verdict is printed."""

    if base is not None:
        return against(ref, rule, base, found)
    verdict = verdict_line(rule, found)
    return f"{grouped(found, rule)}\n{verdict}", [verdict], bool(failed_pages(failing(rule, found)))


def beside(ref: str, ours: str, theirs: str | None) -> str:
    """What this checkout measured, each line followed by the one the base
    measured in its place when the two differ, marked with ``ref``."""

    if theirs is None:
        return f"{ours}\n{ref}: (not measured)"
    lines = []
    for here, there in zip_longest(ours.splitlines(), theirs.splitlines()):
        if here is not None:
            lines.append(here)
        if there != here:
            lines.append(f"{ref}: {'(no such line)' if there is None else there.strip()}")
    return "\n".join(lines)


def looked(shots: list[tuple[str, str]], said: list[str], rule: str, report: str, errors: list[str]) -> list[str]:
    """What one page at one width came to, under the line that began it: each
    shot taken, by its path and what it shows; what ``rule`` found there, by
    how many and where they are kept, or without a rule what kept it from
    being looked at; and each console error, uncaught error and policy
    refusal the page had."""

    lines = [f"  shot {path}{f', {shows}' if shows else ''}" for path, shows in shots]
    if rule:
        lines.append(f"  {rule}: {said[0]} ({len(said)} found, in {report})" if said else f"  {rule} holds")
    else:
        lines += [f"  {line}" for line in said]
    return lines + ([f"  error: {line}" for line in errors] or ["  no console error, uncaught error or policy refusal"])
