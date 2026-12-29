"""A command that asks its person for their passkey first (``CapabilitySpec.passkey``).

The runner's one check refuses the call at every door (``capabilities._run``),
and only a browser's press can meet it. HQ keeps the press in its person's session
(``keep``), the identity provider asks for the passkey, its signed answer
proves the press (``prove``), and the same post sent again spends the proof
(``proof``). HQ holds no passkey, and a proof is good for its one post alone.
"""

from collections.abc import Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Final, TypedDict

from django.conf import settings
from django.http import HttpRequest
from django.utils import timezone
from django.utils.crypto import constant_time_compare, get_random_string

if TYPE_CHECKING:
    from .integration_specs import CapabilitySpec

# What a command that may ask says of itself, for a caller to read before it does.
MAY_ASK: Final = "HQ may ask for your passkey."
# How long a press waits for its passkey, and a proven one to be finished.
LIFETIME: Final = timedelta(minutes=10)
# What the browser that pressed holds, so nobody else's passkey, asked for by a
# link, proves a press made with a session cookie taken from them.
COOKIE: Final = "__Host-passkey" if settings.SESSION_COOKIE_SECURE else "passkey"
_SESSION_KEY: Final = "passkey_press"


class PressWaits(Exception):
    """A browser's press of the command ``name`` that needs a passkey, which its
    middleware asks for, with what it sent and the record it is on."""

    def __init__(self, name: str, payload: Mapping[str, Any], target: str | int | None) -> None:
        super().__init__(name)
        self.name, self.payload, self.target = name, payload, target


class KeptPress(TypedDict):
    """A press as its session keeps it while the person confirms."""

    # What it does, to its record by name ("Allow example-agent").
    act: str
    address: str
    fields: dict[str, list[str]]
    # The page it was pressed on, which Cancel leads to.
    back: str
    at: float
    # The sign-in it was sent on to, and what the browser that pressed holds.
    state: str
    browser: str
    # When the person used their passkey for it; None until they have.
    passkey_at: float | None


def may_ask(spec: CapabilitySpec) -> bool:
    """Whether some call of ``spec`` asks for a passkey here: with no single sign-on there is none to ask for."""

    return spec.passkey is not None and settings.SEVERINO_OIDC_ENABLED


def asks(spec: CapabilitySpec, command: Any, current: Any) -> bool:
    """Whether this call of ``spec`` does, from its command and what it acts on."""

    return may_ask(spec) and spec.passkey is not None and spec.passkey(command, current)


def keep(request: HttpRequest, act: str, *, state: str, back: str) -> str:
    """Keep the post on ``request``, a press that does ``act``, for the sign-in
    ``state`` to prove, in place of any kept before; answers what its browser
    is to hold. ``back`` is the page it was pressed on, but for one sent on again."""

    address, fields = _sent(request)
    before = held(request)
    if before is not None and (before["address"], before["fields"]) == (address, fields):
        back = before["back"]
    browser = get_random_string(32)
    request.session[_SESSION_KEY] = KeptPress(
        act=act,
        address=address,
        fields=fields,
        back=back,
        at=timezone.now().timestamp(),
        state=state,
        browser=browser,
        passkey_at=None,
    )
    return browser


def held(request: HttpRequest) -> KeptPress | None:
    """The press this session keeps, to the browser that made it alone and for ``LIFETIME``.

    Another person signing in ends the session it is in.
    """

    press: KeptPress | None = request.session.get(_SESSION_KEY)
    if press is None or timezone.now().timestamp() - press["at"] > LIFETIME.total_seconds():
        return None
    return press if constant_time_compare(request.COOKIES.get(COOKIE, ""), press["browser"]) else None


def prove(request: HttpRequest, *, state: str, auth_time: object) -> None:
    """Mark the kept press proven where the provider's signed answer to its own
    sign-in ``state`` says the passkey was used since it was pressed. An answer
    that says an earlier time, or none, is one that asked for no passkey."""

    press = held(request)
    if press is None or press["state"] != state or not isinstance(auth_time, int | float):
        return
    if auth_time >= press["at"] - settings.SEVERINO_API_LEEWAY_SECONDS:
        request.session[_SESSION_KEY] = {**press, "passkey_at": float(auth_time)}


def proof(request: HttpRequest) -> float | None:
    """When the passkey was used for the very post on ``request``, else None.
    Read, it is spent, for every command that one post runs."""

    spent = request.__dict__
    if "_passkey_at" not in spent:
        press = held(request)
        proven = press is not None and _sent(request) == (press["address"], press["fields"])
        spent["_passkey_at"] = press["passkey_at"] if press is not None and proven else None
        if spent["_passkey_at"] is not None:
            del request.session[_SESSION_KEY]
    return spent["_passkey_at"]


def _sent(request: HttpRequest) -> tuple[str, dict[str, list[str]]]:
    """Where a post was sent and what it held, less the token of the session that sent it."""

    return request.get_full_path(), {
        name: [str(value) for value in values] for name, values in request.POST.lists() if name != "csrfmiddlewaretoken"
    }
