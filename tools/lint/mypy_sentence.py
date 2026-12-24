"""mypy holds a ``Sentence`` to words HQ wrote, as PEP 675 holds a ``LiteralString``.

mypy reads ``LiteralString`` as ``str`` (python/mypy#12554), so this plugin
gives HQ's own ``Sentence`` that meaning. Security property: text a request,
a record or a dependency carried cannot reach a refusal's sentence, or any
parameter annotated ``Sentence``, without mypy reporting it.

An argument for a ``Sentence`` parameter is a sentence when it is a string
literal, a constant bound to one, a value already typed ``Sentence``, or an
f-string, ``+``, ``or``, conditional or case change built from those, where an
f-string may also say a number, a date or a length of time. ``Any`` is not a
sentence, so an unannotated value is refused too. A function annotated to
return one returns only one, by mypy's own ``return-value``.

A reader's sentence is said through ``labels.say``, whose t-string is written
at the call. Each value in it is words HQ wrote or a typed piece whose case and
stops are its own kind's (``PIECES``), never a plain ``str``, whose case and
stops would be a guess. Handed to a ``Sentence``, a ``say`` takes only what an
f-string there may say.

A phrase that opens on a ``Code`` or ``Quoted`` value is said through
``say`` too: an f-string or ``+`` makes it a plain ``str``, whose first letter
``capfirst`` then raises ("F0abacd to d055969").

Plain mypy, as an extension runs it, reads ``Sentence`` as the ``str`` it is.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial

from mypy.errorcodes import ErrorCode
from mypy.nodes import (
    CallExpr,
    ConditionalExpr,
    Context,
    Expression,
    ListExpr,
    MemberExpr,
    OpExpr,
    RefExpr,
    StrExpr,
    TemplateStrExpr,
    TypeInfo,
    Var,
)
from mypy.options import Options
from mypy.plugin import (
    AnalyzeTypeContext,
    ClassDefContext,
    FunctionContext,
    FunctionSigContext,
    MethodContext,
    MethodSigContext,
    Plugin,
)
from mypy.plugins.default import DefaultPlugin
from mypy.types import (
    AnyType,
    CallableType,
    Instance,
    LiteralType,
    NoneType,
    ProperType,
    Type,
    TypeOfAny,
    UnionType,
    get_proper_type,
)

SENTENCE = "hq.platform.application.record_errors.Sentence"
WRITTEN = "hq.platform.application.record_errors.Written"
REFUSAL_TEXT = ErrorCode("refusal-text", "A Sentence is built only from words HQ wrote", "General")
NOT_WRITTEN = (
    "A Sentence is built from literals, constants, Sentence values, numbers and dates. Text a request or "
    "a record carried is shown as data, in the refusal's details, never in its sentence"
)
# What an f-string may say beside words: a value HQ writes in its own form.
# A length of time or an age HQ worded (moments.Span, moments.Age) is a sentence of its own.
WORDED = ("hq.platform.application.moments.Span", "hq.platform.application.moments.Age")
FACTS = ("builtins.int", "builtins.float", "decimal.Decimal", "datetime.date", "datetime.timedelta", *WORDED)
CASE = frozenset({"lower", "capitalize"})
CHOICE_LABEL = re.compile(r"get_\w+_display")
# ``counted`` says a number with the words it is given, which a page's may be
# anyone's: in a sentence, its words are held to be sentences too.
COUNTED = "hq.platform.application.ui.counted"
# What says a count's words, or holds them for a count said later, by the
# parameters that hold them for one and for many. A rule spells many only for
# one word written at the call (``ui.counted_forms``); any other words, a
# value's above all, come with their plural, or a page that counts them raises.
COUNTING = {
    COUNTED: ("one", "many"),
    "hq.platform.application.ui.agreed": ("one", "many"),
    "hq.platform.application.card_items.Counted": ("one", "many"),
    "hq.platform.application.page_parts.SectionPart": ("noun", "nouns"),
}
# The words a rule pluralizes, declared once beside ``counted_forms``.
PLURALIZED = "hq.platform.application.ui.PLURALIZED"
UNPLURAL = ErrorCode(
    "counted-plural", "A count's words are one word written at the call, or come with their plural", "General"
)
UNPLURAL_WORDS = "Only one word written at the call is pluralized by a rule; these words come with their plural"
# The one function a reader's sentence is said through, and the typed pieces
# its t-string may say beside words HQ wrote: a value whose case and stops are
# its own kind's, never guessed from a plain str.
SAY = "hq.platform.application.labels.say"
PIECES = (
    "hq.platform.application.display_words.Code",
    "hq.platform.application.quoted.Quoted",
    "hq.platform.application.tone.Phrase",
    "hq.platform.application.tone.Toned",
    "hq.platform.application.figured.Figure",
    "hq.platform.application.moments.Fresh",
    *FACTS,
)
UNTYPED = (
    "say's t-string is written at the call, each value a typed piece (Code, Quoted, Phrase, Toned, a figure, "
    "a moment) or words HQ wrote: a plain str's case and stops would be a guess"
)
# The pieces whose case is their own kind's, which a phrase opening on one keeps only through ``say``.
OWN_CASE = ("hq.platform.application.display_words.Code", "hq.platform.application.quoted.Quoted")
OPENS_TYPED = ErrorCode("opens-typed", "A phrase that opens on a Code or Quoted value is said through say", "General")
OPENS_UNTYPED = (
    "This phrase opens on a Code or Quoted value and is made plain text, whose first letter capfirst raises: "
    "say it through labels.say, which keeps the value's case"
)
# How mypy reads a phrase built by an f-string, and by a ``+`` whose left is a piece of its own case.
JOINED = frozenset({"builtins.str.join", *(f"{base}.__add__" for base in OWN_CASE)})
REFUSAL = "hq.platform.application.record_errors.HostRefusal"
REFUSED = "hq.platform.application.record_errors.Refused"
OWN_CONSTRUCTOR = "A refusal is built from its one sentence; it takes HostRefusal's constructor, never its own"

type Signature = FunctionSigContext | MethodSigContext
type Call = FunctionContext | MethodContext


class SentencePlugin(Plugin):
    def __init__(self, options: Options) -> None:
        super().__init__(options)
        # mypy asks its own plugin last, so a hook of its for a name runs first, inside this one's.
        self._default = DefaultPlugin(options)
        # The Sentence parameters of each call whose signature was relaxed, read back once it is checked.
        self._pending: dict[int, tuple[Context, list[int]]] = {}

    def get_type_analyze_hook(self, fullname: str) -> Callable[[AnalyzeTypeContext], Type] | None:
        return _written if fullname == SENTENCE else None

    def get_base_class_hook(self, fullname: str) -> Callable[[ClassDefContext], None] | None:
        found = self.lookup_fully_qualified(fullname)
        info = found.node if found else None
        refusal = isinstance(info, TypeInfo) and (info.fullname == REFUSAL or info.has_base(REFUSAL))
        return _one_sentence if refusal else None

    def get_function_signature_hook(self, fullname: str) -> Callable[[FunctionSigContext], CallableType] | None:
        return partial(self._relaxed, self._default.get_function_signature_hook(fullname))

    def get_method_signature_hook(self, fullname: str) -> Callable[[MethodSigContext], CallableType] | None:
        return partial(self._relaxed, self._default.get_method_signature_hook(fullname))

    def get_function_hook(self, fullname: str) -> Callable[[FunctionContext], Type] | None:
        judged = partial(self._judged, self._default.get_function_hook(fullname))
        if fullname in COUNTING:
            return partial(_pluralized, COUNTING[fullname], self._pluralized_rule(), judged)
        return partial(_said, judged) if fullname == SAY else judged

    def _pluralized_rule(self) -> re.Pattern[str]:
        """The words a rule pluralizes, read from ``PLURALIZED``'s declaration."""

        found = self.lookup_fully_qualified(PLURALIZED)
        rule = found.node.final_value if found is not None and isinstance(found.node, Var) else None
        if not isinstance(rule, str):
            raise LookupError(f"{PLURALIZED} is no longer a Final text, which counted_forms pluralizes by.")
        return re.compile(rule)

    def get_method_hook(self, fullname: str) -> Callable[[MethodContext], Type] | None:
        judged = partial(self._judged, self._default.get_method_hook(fullname))
        return partial(_opened, judged) if fullname in JOINED else judged

    def _relaxed[C: Signature](self, inner: Callable[[C], CallableType] | None, ctx: C) -> CallableType:
        """The signature with each ``Sentence`` parameter taking a ``str``, which ``_judged`` then reads."""

        signature = inner(ctx) if inner else ctx.default_signature
        marked = [index for index, kind in enumerate(signature.arg_types) if _marked(kind)]
        if not marked:
            return signature
        self._pending[id(ctx.context)] = (ctx.context, marked)
        text = ctx.api.named_generic_type("builtins.str", [])
        return signature.copy_modified(
            arg_types=[
                _as_text(kind, text) if index in marked else kind for index, kind in enumerate(signature.arg_types)
            ]
        )

    def _judged[C: Call](self, inner: Callable[[C], Type] | None, ctx: C) -> Type:
        context, marked = self._pending.pop(id(ctx.context), (None, []))
        for index in marked if context is ctx.context else ():
            for expression, kind in zip(ctx.args[index], ctx.arg_kinds[index], strict=True):
                if kind.is_star() or not (_refused(expression, ctx) or _sentence(expression, ctx)):
                    ctx.api.fail(NOT_WRITTEN, expression, code=REFUSAL_TEXT)
        return inner(ctx) if inner else ctx.default_return_type


def _said(judged: Callable[[FunctionContext], Type], ctx: FunctionContext) -> Type:
    for expression in ctx.args[0] if ctx.args else ():
        for unsaid in _unsaid(expression, ctx, strict=False):
            ctx.api.fail(UNTYPED, unsaid, code=REFUSAL_TEXT)
    return judged(ctx)


def _pluralized(
    forms: tuple[str, str], word: re.Pattern[str], judged: Callable[[FunctionContext], Type], ctx: FunctionContext
) -> Type:
    """A count's words refused where nothing but a rule would spell their plural."""

    one, many = (ctx.callee_arg_names.index(name) for name in forms)
    if not any(kind.is_star() for kind in ctx.arg_kinds[one]) and not ctx.args[many]:
        for expression in ctx.args[one]:
            if not all(_word(value, word, ctx) for value in _values(expression)):
                ctx.api.fail(UNPLURAL_WORDS, expression, code=UNPLURAL)
    return judged(ctx)


def _word(expression: Expression, word: re.Pattern[str], ctx: Call) -> bool:
    if isinstance(expression, StrExpr):
        return bool(word.fullmatch(expression.value.strip()))
    kind = _type(expression, ctx)
    written = kind.value if isinstance(kind, LiteralType) else getattr(kind, "last_known_value", None)
    if isinstance(written, LiteralType):
        written = written.value
    return isinstance(written, str) and bool(word.fullmatch(written.strip()))


def _opened(judged: Callable[[MethodContext], Type], ctx: MethodContext) -> Type:
    """An f-string's or a ``+``'s phrase, refused where it opens on a value whose case is its own."""

    opener = _opener(ctx)
    if opener is not None and _own_case(_type(opener, ctx)):
        ctx.api.fail(OPENS_UNTYPED, ctx.context, code=OPENS_TYPED)
    return judged(ctx)


def _opener(ctx: MethodContext) -> Expression | None:
    """What a phrase opens on: an f-string's first value, where no literal
    comes before it, or the left of a ``+``."""

    match ctx.context:
        case OpExpr(op="+", left=left):
            return left
        case CallExpr(callee=MemberExpr(expr=StrExpr(value=""), name="join"), args=[ListExpr(items=[first, _, *_])]):
            match first:
                case CallExpr(
                    callee=MemberExpr(expr=StrExpr(value="{:{}}" | "{!s:{}}"), name="format"), args=[value, *_]
                ):
                    return value
    return None


def _own_case(kind: ProperType) -> bool:
    if isinstance(kind, UnionType):
        return any(_own_case(get_proper_type(item)) for item in kind.items)
    return isinstance(kind, Instance) and any(kind.type.has_base(base) for base in OWN_CASE)


def _unsaid(template: Expression, ctx: Call, *, strict: bool) -> list[Expression]:
    """Each value of a t-string handed to ``say`` that is no piece, or the
    template itself where it is not written at the call. ``strict``, for a
    ``Sentence``, takes only what an f-string there may say."""

    if not isinstance(template, TemplateStrExpr):
        return [template]
    return [
        value
        for item in template.items
        if isinstance(item, tuple)
        for value in _values(item[0])
        if not (_sentence(value, ctx) or (_fact if strict else _piece)(_type(value, ctx)))
        and not (isinstance(value, TemplateStrExpr) and not _unsaid(value, ctx, strict=strict))
    ]


def _values(expression: Expression) -> list[Expression]:
    # A value chosen by a condition is either branch.
    if isinstance(expression, ConditionalExpr):
        return [*_values(expression.if_expr), *_values(expression.else_expr)]
    return [expression]


def _piece(kind: ProperType) -> bool:
    if isinstance(kind, UnionType):
        return all(_piece(get_proper_type(item)) for item in kind.items)
    if isinstance(kind, NoneType):
        return False
    return _is_written(kind) or (isinstance(kind, Instance) and any(kind.type.has_base(base) for base in PIECES))


def _one_sentence(ctx: ClassDefContext) -> None:
    # A constructor of its own would take its sentence through a parameter
    # this plugin never reads, from a call it may never see.
    if "__init__" in ctx.cls.info.names:
        ctx.api.fail(OWN_CONSTRUCTOR, ctx.cls, code=REFUSAL_TEXT)


def _written(ctx: AnalyzeTypeContext) -> Type:
    return ctx.api.named_type(WRITTEN, [])


def _marked(kind: Type) -> bool:
    proper = get_proper_type(kind)
    if isinstance(proper, UnionType):
        return any(_marked(item) for item in proper.items)
    return isinstance(proper, Instance) and proper.type.fullname == WRITTEN


def _as_text(kind: Type, text: Instance) -> Type:
    """``kind`` with each sentence in it a ``str``; what else its union takes, None above all, it still takes."""

    proper = get_proper_type(kind)
    if isinstance(proper, UnionType):
        return UnionType.make_union([_as_text(item, text) for item in proper.items])
    return text if _marked(proper) else kind


def _sentence(expression: Expression, ctx: Call) -> bool:
    match expression:
        case StrExpr():
            return True
        case OpExpr(op="+" | "or"):
            return _sentence(expression.left, ctx) and _sentence(expression.right, ctx)
        case ConditionalExpr():
            return _sentence(expression.if_expr, ctx) and _sentence(expression.else_expr, ctx)
        case CallExpr(callee=MemberExpr(expr=StrExpr(), name="join"), args=[ListExpr(items=items)]):
            # How mypy reads an f-string: its parts joined.
            return all(_sentence(item, ctx) for item in items)
        case CallExpr(callee=MemberExpr(expr=StrExpr(), name="format"), args=[value, *spec]):
            return (_sentence(value, ctx) or _fact(_type(value, ctx))) and all(_sentence(s, ctx) for s in spec)
        case CallExpr(callee=MemberExpr(expr=base, name=name), args=[]) if name in CASE:
            return _sentence(base, ctx)
        case CallExpr(callee=RefExpr(fullname=fullname), args=[template]) if fullname == SAY:
            return not _unsaid(template, ctx, strict=True)
        case CallExpr(callee=RefExpr(fullname=fullname), args=[count, *words]) if fullname == COUNTED:
            return _fact(_type(count, ctx)) and all(_sentence(word, ctx) for word in words)
        case CallExpr(callee=MemberExpr(expr=base, name=name), args=[]) if CHOICE_LABEL.fullmatch(name):
            # A model's choice label, which HQ declares beside the field.
            return _is_model(_type(base, ctx))
    return _is_written(_type(expression, ctx))


def _refused(expression: Expression, ctx: Call) -> bool:
    """Whether a refusal is raised with the typed value it carries, its words read where that value is made."""

    kind = _type(expression, ctx)
    return isinstance(kind, Instance) and kind.type.fullname == REFUSED


def _type(expression: Expression, ctx: Call) -> ProperType:
    # The checker has typed the arguments by the time a call's hook runs.
    known = ctx.api.lookup_type_or_none(expression)  # type: ignore[attr-defined]
    return get_proper_type(known or AnyType(TypeOfAny.special_form))


def _is_written(kind: ProperType) -> bool:
    match kind:
        case UnionType():
            return all(_is_written(get_proper_type(item)) for item in kind.items)
        case NoneType():
            return True
        case LiteralType():
            return isinstance(kind.value, str)
        case Instance():
            return (
                kind.type.fullname == WRITTEN
                or any(kind.type.has_base(worded) for worded in WORDED)
                or (kind.type.fullname == "builtins.str" and kind.last_known_value is not None)
            )
    return False


def _is_model(kind: ProperType) -> bool:
    return isinstance(kind, Instance) and kind.type.has_base("django.db.models.base.Model")


def _fact(kind: ProperType) -> bool:
    if isinstance(kind, UnionType):
        return all(_fact(get_proper_type(item)) for item in kind.items)
    return isinstance(kind, Instance) and any(kind.type.has_base(base) for base in FACTS)


def plugin(version: str) -> type[Plugin]:
    return SentencePlugin
