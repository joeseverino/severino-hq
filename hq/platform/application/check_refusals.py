"""The refusals a failing check states in a shape HQ knows, each declared once
and read as its facts, so every page says it in HQ's words, never the check's
raw line (an image's digest, its list of ids). A refusal that waits on someone
outside (a publisher's fixed image) is nobody's to act on here."""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from django.utils.text import get_text_list

from .images import ImageRef
from .record_errors import Sentence
from .ui import counted, ended


@dataclass(frozen=True, slots=True)
class Refusal:
    """One shape a check states a refusal in: the line (``says``), whose
    group ``image`` names the image refused and ``found`` what it found; one
    entry of ``found`` (``each``, its groups ``id`` and ``part``); what one
    and many entries are called (``found_as``); HQ's sentence of it
    (``words``, formatted with ``version``, ``found`` and ``parts``); and
    what it waits for while nobody here can move it, as a sentence, None where
    a person can."""

    says: re.Pattern[str]
    each: re.Pattern[str]
    found_as: tuple[str, str]
    words: str
    waits: Sentence | None = None


@dataclass(frozen=True, slots=True)
class Refused:
    """What a check's refusals come to: each in HQ's words (``said``), the
    entries they name (``found``, each ``<id> in <part>``), how many as their
    declaration counts them, and what they wait for (None where a
    person moves them)."""

    said: str
    found: tuple[str, ...]
    counted: str
    waits: Sentence | None

    @property
    def line(self) -> str:
        """It whole, as one line: what is wrong, then what it waits for."""

        return " ".join(part for part in (self.said, self.waits or "") if part)


# An image scan that refuses a new pin bringing fixable HIGH or CRITICAL
# findings its old pin lacked: the fix is a newer image its publisher builds.
IMAGE_SCAN = Refusal(
    says=re.compile(r"^(?P<image>\S+) adds fixable HIGH or CRITICAL findings its old pin lacked: (?P<found>.+?)\.?$"),
    each=re.compile(r"^(?P<id>\S+) in (?P<part>\S+)$"),
    found_as=("fixable vulnerability", "fixable vulnerabilities"),
    words="{version} brings {found} its current version lacks ({parts})",
    waits="Waiting for a fixed image.",
)

REFUSALS = (IMAGE_SCAN,)

type _Read = tuple[Refusal, str, tuple[tuple[str, str], ...]]


def _read(line: str) -> _Read | None:
    """``line`` as the refusal it states, the version it names and each entry it found."""

    for refusal in REFUSALS:
        if (said := refusal.says.match(line.strip())) is None:
            continue
        entries = [refusal.each.match(each.strip()) for each in said["found"].split(", ")]
        if not all(entries):
            return None
        image = ImageRef.parse(said["image"])
        found = tuple((entry["id"], entry["part"]) for entry in entries if entry)
        return refusal, image.said if image else said["image"], found
    return None


def refused(lines: Iterable[str]) -> Refused | None:
    """What ``lines`` (a failing check's statements of why) come to, where
    every one is a refusal HQ knows; None where any is not, since a line HQ
    cannot read may ask something of a person."""

    read = [_read(line) for line in lines]
    known = [each for each in read if each is not None]
    if not read or len(known) != len(read):
        return None
    said = []
    for refusal, version, entries in known:
        parts = get_text_list(list(dict.fromkeys(part for _id, part in entries)), "and")
        number = counted(len(entries), *refusal.found_as)
        said.append(ended(refusal.words.format(version=version, found=number, parts=parts)))
    found = tuple(f"{id_} in {part}" for _refusal, _version, entries in known for id_, part in entries)
    waits = {refusal.waits for refusal, _version, _entries in known}
    # One a person can move makes the whole theirs.
    waited = next(iter(waits)) if len(waits) == 1 else None
    return Refused(" ".join(said), found, counted(len(found), *known[0][0].found_as), waited)
