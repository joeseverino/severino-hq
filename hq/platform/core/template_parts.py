"""A shared part a template writes as a tag, declared once as a ``Part``,
and the one call that registers it (``slotted``)."""

import inspect
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import cache, wraps
from pathlib import Path
from types import ModuleType
from typing import Annotated, Any, Literal, cast, get_args, get_origin, get_type_hints, override

from django import template
from django.template.base import FilterExpression, Parser, Token, token_kwargs
from django.template.context import Context
from django.utils.html import conditional_escape
from django.utils.safestring import SafeData, SafeString, mark_safe

from hq.platform.application.describe import Describe
from hq.platform.core.template_classes import CLASSES, class_words
from hq.platform.core.template_literals import Reader, choices_of, literal, one_of, read, reader_of, reading

_TEMPLATES = Path(__file__).resolve().parents[3] / "templates"


class SlotsNode(template.Node):
    """A block tag drawn by its partial, each part it encloses handed over as
    the variable it is named for (``slotted``)."""

    def __init__(self, part: Part, parts: dict[str, template.NodeList], options: dict[str, FilterExpression]) -> None:
        # Built as the template compiles, so what its shape refuses of the
        # options together is refused there too when each is a literal.
        written = part.compiled(options)
        if part.shape and len(written) == len(options):
            part.values(written)
        self.part = part
        self.options = options
        self.child_nodelists = tuple(f"nodelist_{name}" for name in parts)
        for name, nodelist in parts.items():
            setattr(self, f"nodelist_{name}", nodelist)

    @override
    def render(self, context: Context) -> str:
        values = self.part.values({name: value.resolve(context) for name, value in self.options.items()})
        for attribute in self.child_nodelists:
            # Rendered by the page's own template, so escaped already. A part
            # left empty leaves an option of its name as it is.
            drawn = mark_safe(getattr(self, attribute).render(context).strip())  # noqa: S308 - the template's own escaped output
            name = attribute.removeprefix("nodelist_")
            if drawn or name not in values:
                values[name] = drawn
        assert context.template is not None  # noqa: S101 - a node draws only inside its template
        return context.template.engine.get_template(self.part.partial).render(context.new(values)).strip()


@dataclass(frozen=True, kw_only=True)
class Option:
    """One option a part takes: the value it has when a page gives none, the
    values it may be given (any, when there are no ``choices``), and what it
    does. A ``required`` one has no default and is always written."""

    default: object = ""
    choices: tuple[object, ...] = ()
    about: str = ""
    required: bool = False
    # How what a page writes is read (``template_literals``): its choices
    # held, when it has them and no reader of its own.
    reads: Reader | None = None

    def __post_init__(self) -> None:
        if self.choices and not self.required and self.default not in self.choices:
            raise ValueError(f"An option's default {self.default!r} is one of its choices.")
        if self.choices and self.reads is None:
            object.__setattr__(self, "reads", one_of(self.choices))


def about_of(annotation: Any) -> str:
    """What an ``Annotated`` type's ``Describe`` says it is; else nothing."""

    if get_origin(annotation) is not Annotated:
        return ""
    return next((marker.text for marker in get_args(annotation)[1:] if isinstance(marker, Describe)), "")


def _read_options(function: Callable[..., object]) -> tuple[dict[str, Option], dict[str, Option]]:
    """A function tag's options, read from its signature: each parameter
    with no default, in order, then the rest by name (``*name`` and
    ``**name`` for what it gathers), each with its default, the choices its
    type names and what its ``Describe`` says. The context and the enclosed
    content are the tag's to hand over, never a page's to give."""

    hints = get_type_hints(function, include_extras=True)
    ordered: dict[str, Option] = {}
    options: dict[str, Option] = {}
    for index, parameter in enumerate(inspect.signature(function).parameters.values()):
        if index == 0 and parameter.name in ("context", "content"):
            continue
        hint = hints.get(parameter.name)
        about, choices = about_of(hint), choices_of(hint)
        required = parameter.default is inspect.Parameter.empty
        default = "" if required else parameter.default
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            ordered[f"*{parameter.name}"] = Option(about=about)
        elif parameter.kind is inspect.Parameter.VAR_KEYWORD:
            options[f"**{parameter.name}"] = Option(about=about)
        elif required and parameter.kind is not inspect.Parameter.KEYWORD_ONLY:
            ordered[parameter.name] = Option(choices=choices, about=about, required=True, reads=reader_of(hint))
        else:
            options[parameter.name] = Option(
                default=default, choices=choices, about=about, required=required, reads=reader_of(hint)
            )
    return ordered, options


type Shape = Callable[[str, dict[str, Any]], dict[str, Any]]
# A tag's compile function, as Django's ``Library.tag`` registers it.
type Compiler = Callable[[Parser, Token], Any]


class Purpose(StrEnum):
    """What a part does for a reader: the Design page and docs/Shared-UI.md
    group the parts by it, in this order."""

    FRAME = "Page frame"
    VALUES = "Values and words"
    RECORDS = "Lists and tables"
    FIGURES = "Figures and calendars"
    CONTROLS = "Controls and asks"
    FORMS = "Forms"
    PROBLEMS = "Problems and steps"


@dataclass(frozen=True)
class Example:
    """A part as a template writes it, with what it is given: one state the component catalog draws.

    With no ``name`` and no ``template`` it is the part's include. ``context``
    may be a function, for values a module cannot build as it loads;
    ``premise`` probes what the example must draw to stand for its state.
    ``heads_the_page``, ``frame``, ``address`` and ``settings`` say where it is
    drawn: a page's head, base.html's main, an address, a deployment's settings.
    """

    template: str = ""
    context: Mapping[str, Any] | Callable[[], Mapping[str, Any]] = field(default_factory=dict)
    premise: tuple[str, Any] | None = None
    heads_the_page: bool = False
    frame: Literal["", "before", "after", "main"] = ""
    address: str = ""
    settings: Mapping[str, Any] = field(default_factory=dict)

    def given(self) -> dict[str, Any]:
        """What the template is drawn with."""

        return dict(self.context() if callable(self.context) else self.context)


@dataclass(frozen=True, kw_only=True)
class Part:
    """A shared part, declared once: its contract, its docs/Shared-UI.md row and the check of a page's use read it.

    ``public`` tags are an extension's to write too. ``example`` and each of
    ``states`` are its catalog entries, so a new option or state is an example
    on its declaration. ``rules``, in Markdown, is what docs/Shared-UI.md
    states under its name. A Python ``function``'s tag takes the options its
    signature declares; a part with no ``name`` is included by path.
    """

    name: str
    about: str
    purpose: Purpose
    rules: str = ""
    partial: str = ""
    function: Callable[..., object] | None = None
    parts: tuple[str, ...] = ("content",)
    ordered: Mapping[str, Option] = field(default_factory=dict)
    options: Mapping[str, Option] = field(default_factory=dict)
    data: bool = False
    # The option that, given, makes the tag stand alone, enclosing nothing.
    bare_with: str = ""
    public: bool = False
    example: Example | str = ""
    states: Mapping[str, Example] = field(default_factory=dict)
    shape: Shape | None = None
    # The module that writes classes on what its function draws, beside its
    # templates (a table's rows, marked by ``table_layout``).
    marked_in: ModuleType | None = None
    # The classes of its own that code writes on what it draws, its partial's
    # read from the partial (``owned``), and those any template, an
    # extension's too, may write beside it.
    classes: tuple[str, ...] = ()
    public_classes: tuple[str, ...] = ()
    # The parts whose look the partial draws too, writing their classes.
    draws: tuple[Part, ...] = ()
    # The templates the partial includes that draw a piece of it alone, which
    # write its classes too and are drawn wherever it is.
    pieces: tuple[str, ...] = ()
    # The one page whose own drawing this part is, a job no other page has
    # (the topology page's map): its rules stand only while that page is the
    # one place that draws it (test_part_sheets.py).
    drawing_of: str = ""
    # A function part's rules over a pairing of its options, each reading
    # them by name and refusing one it cannot draw; its function holds them
    # as it draws, and its tag as it compiles where the options a rule reads
    # are written as literals or left out.
    refuses: tuple[Callable[..., None], ...] = ()
    # A function part's option a use writes only as one value with its first
    # word (``_paired``), and the refusal that names the one way to give it.
    paired: tuple[str, str] | tuple[()] = ()

    def __post_init__(self) -> None:
        if not (self.name or self.partial):
            raise ValueError("A part with no tag names the partial a template includes.")
        if not self.about:
            raise ValueError(f"The part {self.name or self.partial} says what it is.")
        if not self.default().template:
            raise ValueError(f"The part {self.name} shows itself written, as its default entry draws it.")
        if unwritten := [state for state, each in self.states.items() if not (state and each.template)]:
            raise ValueError(f"Each state of the part {self.name or self.partial} is named and written: {unwritten}")
        if self.function is not None:
            if self.ordered or self.options or self.data or self.shape:
                raise ValueError(f"The tag {self.name} takes what its function's signature declares.")
            ordered, options = _read_options(self.function)
            object.__setattr__(self, "ordered", ordered)
            object.__setattr__(self, "options", options)
            object.__setattr__(self, "__signature__", inspect.signature(self.function))
            return
        keyword, positional = inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD

        def parameter(name: str, option: Option, kind: inspect._ParameterKind) -> inspect.Parameter:
            default = inspect.Parameter.empty if option.required else option.default
            return inspect.Parameter(name, kind, default=default)

        # What the template contract records as the tag's parameters.
        signature = inspect.Signature(
            [
                inspect.Parameter("content", positional),
                *(parameter(name, option, positional) for name, option in self.ordered.items()),
                *(parameter(name, self.options[name], keyword) for name in sorted(self.options)),
                *([inspect.Parameter("data", inspect.Parameter.VAR_KEYWORD)] if self.data else []),
            ]
        )
        object.__setattr__(self, "__signature__", signature)

    def default(self) -> Example:
        """How a page writes it, with what it is given: its ``example``, a
        part with no tag its include where the example writes nothing."""

        example = self.example if isinstance(self.example, Example) else Example(self.example)
        if self.name or example.template:
            return example
        return replace(example, template=f'{{% include "{self.partial}" %}}')

    def files(self) -> tuple[str, ...]:
        """The templates that draw it: its partial's file, then its pieces."""

        return (self.partial.partition("#")[0], *self.pieces) if self.partial else ()

    def owned(self) -> frozenset[str]:
        """The classes that are this part's alone: those its templates write,
        less any template's and those of the parts it draws, and those it
        declares. A partial inside another part's file is that part's."""

        files = () if "#" in self.partial else self.files()
        written = frozenset[str]().union(*map(_written_in, files))
        drawn = (part.owned() for part in self.draws)
        return written.difference(CLASSES, *drawn).union(self.classes, self.public_classes)

    def written(self) -> frozenset[str]:
        """The classes its partial may write: its own, and those of each part
        it draws."""

        return self.owned().union(*(part.owned() for part in self.draws))

    def __call__(self, *args: object, **kwargs: object) -> None:
        raise TypeError(f"{self.name} is a template tag, drawn by {self.partial}")

    def admits(self, names: set[str]) -> bool:
        return all(name in self.options or (self.data and name.startswith("data_")) for name in names)

    def refused(self) -> str:
        """Why a page's options are not this tag's, as the template compiles."""

        rest = ", data_*" if self.data else ""
        return f"{self.name} takes {', '.join(sorted(self.options))}{rest} as name=value"

    def missing(self, names: set[str]) -> list[str]:
        """The required options a page did not write."""

        return sorted(name for name, option in self.options.items() if option.required and name not in names)

    def held(self, values: Mapping[str, object]) -> dict[str, object]:
        """``values``, each read as its option reads it (``Option.reads``):
        the one reading of an option, for every part."""

        every = {**self.ordered, **self.options}
        return {
            name: read(option.reads, value, f"{self.name} {name}=")
            if (option := every.get(name)) and option.reads and value != option.default
            else value
            for name, value in values.items()
        }

    def compiled(self, given: Mapping[str, Any]) -> dict[str, object]:
        """What a use writes as literals of the options ``given`` as its
        template compiles them, each read as its option reads it: the one
        place a tag reads a literal (``template_literals``)."""

        return self.held({name: said for name, value in given.items() for known, said in [literal(value)] if known})

    def ruled(self, written: Mapping[str, object], given: set[str]) -> None:
        """Refuse what a rule (``refuses``) refuses of a use's options, when
        each it reads is ``written`` as a literal or left out (at its default)."""

        every = {**self.ordered, **self.options}
        for rule in self.refuses:
            names = inspect.signature(rule).parameters
            if any(name in given and name not in written for name in names):
                continue
            try:
                rule(**{name: written[name] if name in written else every[name].default for name in names})
            except (ValueError, template.TemplateSyntaxError) as error:
                raise template.TemplateSyntaxError(str(error)) from None

    def values(self, given: Mapping[str, object]) -> dict[str, Any]:
        """What a page gave, each option it left out at its default and each
        one with choices held to them, as the partial's variables."""

        values = self.held(
            {**{name: option.default for name, option in {**self.ordered, **self.options}.items()}, **given}
        )
        return self.shape(self.name, values) if self.shape else values


def _given(part: Part, node: Any) -> dict[str, object]:
    """What a function tag's use gives, by the parameter each fills."""

    assert part.function is not None  # noqa: S101 - only a function part reaches here
    names = list(inspect.signature(part.function).parameters)[int(node.takes_context) :]
    return {**dict(zip(names, node.args, strict=False)), **node.kwargs}


def _paired(words: Any, said: Any) -> bool:
    """Whether ``said`` is written as one value with ``words``: a literal
    beside literal words, or read off the value the words are read from
    (``x.label`` beside ``x.tone``, or ``x|filter`` beside ``x.label``)."""

    if literal(said)[0] or literal(words)[0]:
        return literal(said)[0] and literal(words)[0]
    lookups = tuple(getattr(said.var, "lookups", None) or ())
    owner = lookups if said.filters else lookups[:-1]
    return bool(owner) and tuple(getattr(words.var, "lookups", None) or ())[: len(owner)] == owner


def _placed(compile_: Compiler, part: Part) -> Compiler:
    """A function tag's ``compile_``: each literal its use writes read as it
    compiles (``template_literals``), and its failure as it draws noted with
    the tag as its template writes it, since the value it was handed no
    longer says which variable it was read from."""

    def compiled(parser: Parser, token: Token) -> Any:
        node = compile_(parser, token)
        if part.paired:
            option, refusal = part.paired
            if option in node.kwargs and not (node.args and _paired(node.args[0], node.kwargs[option])):
                raise template.TemplateSyntaxError(refusal)
        given = _given(part, node)
        part.ruled(part.compiled(given), set(given))
        render: Callable[[Context], str] = node.render

        def rendered(context: Context) -> str:
            try:
                return render(context)
            except Exception as error:
                error.add_note(f"drawing {{% {token.contents} %}} in {parser.origin}")
                raise

        node.render = rendered
        return node

    return compiled


def slotted(part: Part, *, library: template.Library) -> None:
    """Register the part as its tag in ``library``. A function part is
    Django's simple tag, or with a partial its inclusion tag, taking the
    context when its function's first parameter is ``context``. Any other is
    ``{% name option=value %}first{% second %}...{% endname %}``: markup a
    page would otherwise write by hand, drawn by the part's partial with each
    part as the variable it is named for. The later parts may be left out,
    and come in their declared order; given its ``bare_with`` option, it
    encloses nothing and has no end."""

    if part.function is not None:
        takes_context = _takes_context(part.function)
        drawn = reading(part.function)
        if part.partial:
            library.inclusion_tag(part.partial, takes_context=takes_context, name=part.name)(drawn)
        else:
            library.simple_tag(drawn, takes_context=takes_context, name=part.name)
        library.tags[part.name] = _placed(library.tags[part.name], part)
        # The template contract reads a tag's declaration from what it wraps.
        library.tags[part.name].__wrapped__ = part  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare
        return

    end = f"end{part.name}"

    def compile_(parser: Parser, token: Token) -> SlotsNode:
        bits = token.split_contents()
        given = token_kwargs(bits[1:], parser)
        if len(given) != len(bits) - 1 or not part.admits(set(given)):
            raise template.TemplateSyntaxError(part.refused())
        if missing := part.missing(set(given)):
            raise template.TemplateSyntaxError(f"{part.name} is given {'=, '.join(missing)}=")
        if part.bare_with in given:
            return SlotsNode(part, {}, given)
        found = {name: template.NodeList() for name in part.parts}
        ahead = list(part.parts)
        while True:
            found[ahead.pop(0)] = parser.parse((*ahead, end))
            marker = parser.next_token().contents
            if marker == end:
                return SlotsNode(part, found, given)
            ahead = ahead[ahead.index(marker) :]

    # The template contract reads a tag's declaration from what it wraps.
    compile_.__wrapped__ = part  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare
    library.tag(part.name, compile_)


def enclosed(part: Part, content: str, **given: Any) -> SafeString:
    """``part`` drawn from Python around markup drawn already, as its tag
    draws what it encloses (``SlotsNode``)."""

    values = part.values(given) | {"content": mark_safe(content.strip())}  # noqa: S308 - escaped by what drew it
    drawn = template.Engine.get_default().get_template(part.partial).render(template.Context(values))
    return mark_safe(drawn.strip())  # noqa: S308 - the part's own escaped output


def _takes_context(function: Callable[..., object]) -> bool:
    return next(iter(inspect.signature(function).parameters), "") == "context"


def placed(part: Part, context: Context, *args: Any, content: str = "", **given: Any) -> SafeString:
    """``part`` drawn from Python where ``context`` stands, as its tag draws it there."""

    if part.function is not None:
        first = (context,) if _takes_context(part.function) else ()
        values = cast(dict[str, Any], part.function(*first, *args, **given))
    else:
        options = {name: value for name, value in given.items() if name not in part.parts}
        held = {name: conditional_escape(given[name]) for name in part.parts if name in given}
        values = part.values(options) | held | {"content": mark_safe(content.strip())}  # noqa: S308 - escaped by what drew it
    inside = context.new(values)
    if (token := context.get("csrf_token")) is not None:
        inside["csrf_token"] = token
    assert context.template is not None  # noqa: S101 - a part draws only inside its page's template
    drawn = context.template.engine.get_template(part.partial).render(inside)
    return mark_safe(drawn.strip())  # noqa: S308 - the part's own escaped output


def answers[F: Callable[..., object]](library: template.Library, *, takes_context: bool = False) -> Callable[[F], F]:
    """Register the function as a tag that answers a value (a word, a record, a
    choice), written `as` a name or drawn as text, never markup: a piece of
    markup is a Part's, and a tag that answers some is refused as it draws.
    Every host tag is a Part or one of these (``template_contract.parts``)."""

    def register(function: F) -> F:
        @wraps(function)
        def answered(*args: object, **kwargs: object) -> object:
            value = function(*args, **kwargs)
            if isinstance(value, SafeData):
                raise TypeError(f"The tag {function.__name__} answers a value; markup is drawn by a Part.")
            return value

        library.simple_tag(answered, takes_context=takes_context, name=function.__name__)
        library.tags[function.__name__].answers = True  # type: ignore[attr-defined]  # a function's attribute, which typeshed does not declare
        return function

    return register


@cache
def _written_in(name: str) -> frozenset[str]:
    """The classes one of the host's templates writes."""

    text = (_TEMPLATES / name).read_text(encoding="utf-8")
    return frozenset(word for _, word in class_words(text))


def included(partial: str, about: str, **declared: Any) -> Part:
    """A part with no tag, which a template includes as ``partials/_<partial>.html``."""

    return Part(name="", partial=f"partials/_{partial}.html", about=about, **declared)
