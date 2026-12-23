"""Every shared part as the host's templates and tags declare it: what a
template may draw."""

import inspect
from collections.abc import Iterable
from pathlib import Path
from typing import Any

lazy from django.template import engines

lazy from hq.platform.core.included_parts import PARTS
lazy from hq.platform.core.template_parts import Part, Purpose

ROOT = Path(__file__).resolve().parents[3]


def _engine() -> Any:
    return engines["django"].engine  # type: ignore[attr-defined]  # the Django backend's own engine


def _part(compile_function: Any) -> Part | None:
    target = getattr(compile_function, "__wrapped__", None)
    return target if isinstance(target, Part) else None


def undeclared(engine: Any, every: Iterable[Part]) -> list[str]:
    """Each host tag that is no part and answers no value (``answers``), and
    each of the host's partials no part draws: a piece of markup drawn by
    neither is one no rule, option or example holds."""

    tags = (
        f"{{% {name} %}}"
        for path, library in zip(engine.builtins, engine.template_builtins, strict=True)
        if path.startswith("hq.")
        for name, compile_function in library.tags.items()
        if not (_part(compile_function) or getattr(compile_function, "answers", False))
    )
    files = {name for part in every for name in part.files()}
    partials = (
        name
        for path in sorted((ROOT / "templates" / "partials").glob("*.html"))
        if (name := f"partials/{path.name}") not in files
    )
    return [*tags, *partials]


def parts() -> tuple[Part, ...]:
    """Every shared part: each tag's, read from what it wraps, and each a
    template includes by path. A class or a piece is one part's own, so two
    declaring it is refused here, where every reader of a part's classes reads
    them, as is a host tag or partial that is no part's (``undeclared``)."""

    engine = _engine()
    tags = {name: tag for library in engine.template_builtins for name, tag in library.tags.items()}
    found = (*(part for tag in tags.values() if (part := _part(tag))), *PARTS)
    every = tuple({id(part): part for part in found}.values())
    if missing := undeclared(engine, every):
        raise ValueError(f"Every host tag and partial is a part's, or a tag `answers` a value: {', '.join(missing)}.")
    owners: dict[str, list[str]] = {}
    for part in every:
        for word in (*part.owned(), *part.pieces):
            owners.setdefault(word, []).append(part.name or part.partial)
    if shared := sorted(f"{word} ({', '.join(names)})" for word, names in owners.items() if len(names) > 1):
        raise ValueError(f"A class or a piece is one part's own, but parts share: {'; '.join(shared)}.")
    return every


def rules() -> str:
    """Each part's rules, in Markdown, under the name a page writes it by, its tag or its partial, by its purpose."""

    ruled = {part.name or part.partial: part for part in parts() if part.rules}
    lines = ["## Each part's rules"]
    for purpose in Purpose:
        lines += ["", f"### {purpose}"]
        for name, part in sorted(ruled.items()):
            if part.purpose is purpose:
                lines += ["", f"#### {name}", "", inspect.cleandoc(part.rules)]
    return "\n".join(lines) + "\n"
