"""What a secret the controller handles looks like, so none enters HQ through the bridge.

A match is struck in place and the payload goes on, since some of its strings
are written by outsiders and refusing the request would let anyone stop a sync.
"""

import re
from collections.abc import Collection, Iterator
from functools import cache
from typing import (
    Annotated,
    Any,
    Final,
    NotRequired,
    Required,
    TypeAliasType,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from hq.domains.control_plane import secret_words

# What stands where a secret was, the controller mask's own word.
REDACTED = "[redacted]"

# Each shape, by the words a strike is logged in. Anchored on a prefix or a
# structure no ordinary value has, with a body long enough that the prefix
# alone, written in prose, is not struck. Every match is longer than
# REDACTED, so a struck string never outgrows a length its schema allows.
_SHAPES = {
    "a private key": secret_words.PRIVATE_KEY,
    # A stateless installation token is ``ghs_``, the app's id and a JSON Web Token.
    "a GitHub token": (
        r"\b(?:ghs_[0-9]+_eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"
        r"|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{22,})"
    ),
    "a Tailscale key": r"\btskey-[A-Za-z0-9-]{16,}",
    "a Cloudflare token": r"\bcf(?:ut|at|k|oat)_[A-Za-z0-9_-]{32,}",
    "a 1Password service account token": r"\bops_[A-Za-z0-9+/=_-]{40,}",
    "a Portainer access token": r"\bptr_[A-Za-z0-9+/=]{40,}",
    "an age identity": r"AGE-SECRET-KEY-1[0-9A-Z]{50,}",
    # A JSON Web Token: a header and claims, each a base64url JSON object
    # (``eyJ`` is ``{"``), and a signature. A 1Password Connect token and
    # Nginx Proxy Manager's session token are both one.
    "a JSON Web Token": r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*",
}
_SHAPE = re.compile("|".join(f"(?P<s{index}>{pattern})" for index, pattern in enumerate(_SHAPES.values())))
_WORDS = tuple(_SHAPES)
_JWT = re.compile(_SHAPES["a JSON Web Token"])

# A member's type metadata, never emitted into the contract, on the one member
# whose credential the door lets past: a signed, audience-bound, single-use
# JSON Web Token whose one reader verifies it before anything else reads it,
# and that no row, log line or audit record keeps. There the door keeps a
# string that is one such token whole, and strikes anything else.
VERIFIED_TOKEN: Final = object()

# A member named for what it holds. The contract leaves a report's status and
# an inventory record open, so a credential with no shape of its own (a
# password, a legacy API token) is caught by the name it travels under
# (``secret_words``). A name the contract itself declares is its own, never a
# secret's. Only a string is struck: a credential is text, and a strike that
# turned a count or a structure into text would break every reader of the
# record.
NAMED = "a member named as a secret"

Path = tuple[str | int, ...]
# Where a VERIFIED_TOKEN member stands, None for an array's every item.
Pattern = tuple[str | None, ...]
# Where a secret was struck, as a JSON Pointer, and what it was.
Strike = tuple[str, str]


@cache
def verified_tokens(kind: Any) -> frozenset[Pattern]:
    """Where in a value of ``kind`` a member is marked VERIFIED_TOKEN.

    The walk reads a TypedDict's members, an array's items, a union's arms
    and an alias's value. A mark anywhere else is not found, so its token is
    struck: a mark the walk misses fails closed.
    """

    def walk(kind: Any, path: Pattern, seen: frozenset[Any]) -> Iterator[Pattern]:
        if kind in seen:
            return
        if isinstance(kind, TypeAliasType):
            yield from walk(kind.__value__, path, seen | {kind})
            return
        origin, arguments = get_origin(kind), get_args(kind)
        if origin is Annotated:
            if VERIFIED_TOKEN in arguments[1:]:
                yield path
            yield from walk(arguments[0], path, seen)
        elif origin is list:
            yield from walk(arguments[0], (*path, None), seen)
        elif origin in (NotRequired, Required, Union):
            for argument in arguments:
                yield from walk(argument, path, seen)
        elif is_typeddict(kind):
            for name, hint in get_type_hints(kind, include_extras=True).items():
                yield from walk(hint, (*path, name), seen | {kind})

    return frozenset(walk(kind, (), frozenset()))


def _pattern(path: Path) -> Pattern:
    return tuple(None if isinstance(part, int) else part for part in path)


def _pointer(path: Path) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path) or "/"


def _named_secret(key: str, declared: Collection[str]) -> bool:
    if key in declared:
        return False
    return secret_words.NAMED.search(key) is not None


def _text(path: Path, text: str, strikes: list[Strike]) -> str:
    def strike(found: re.Match[str]) -> str:
        strikes.append((_pointer(path), _WORDS[int(str(found.lastgroup).removeprefix("s"))]))
        return REDACTED

    return _SHAPE.sub(strike, text)


def _struck(
    path: Path, node: Any, strikes: list[Strike], declared: Collection[str], tokens: Collection[Pattern], *, named: bool
) -> Any:
    if isinstance(node, str):
        if named:
            strikes.append((_pointer(path), NAMED))
            return REDACTED
        if _pattern(path) in tokens and _JWT.fullmatch(node):
            return node
        return _text(path, node, strikes)
    if isinstance(node, list):
        return [
            _struck((*path, index), child, strikes, declared, tokens, named=named) for index, child in enumerate(node)
        ]
    if not isinstance(node, dict):
        return node
    kept: dict[str, Any] = {}
    for member, child in node.items():
        key = _text(path, str(member), strikes)
        kept[key] = _struck((*path, key), child, strikes, declared, tokens, named=named or _named_secret(key, declared))
    return kept


def struck(value: Any, declared: Collection[str] = (), tokens: Collection[Pattern] = ()) -> tuple[Any, list[Strike]]:
    """``value`` with every secret in it struck, and where each was.

    Every string is read, a member's name too. A member named as a secret has
    every string within it struck, unless its name is one of ``declared``, the
    names the contract gives its own members and keys. A string at one of
    ``tokens`` that is one JSON Web Token whole is kept (``VERIFIED_TOKEN``).
    Nothing but a string is ever replaced, so ``value`` keeps its shape.
    """

    strikes: list[Strike] = []
    return _struck((), value, strikes, declared, tokens, named=False), strikes
