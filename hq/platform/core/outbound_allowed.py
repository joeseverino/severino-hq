"""Where a request may leave the process, the only places that enter it, and
the one place work leaves the request that started it (a job's own thread).

A protected contract in pyproject.toml lets only those places import this
module (``lint:imports``), so a new way to wait is a decision made there.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

lazy from . import speculation

type Exempt = Literal["oidc", "lookup", "tailscaled"]
# Where a request may wait on something outside the process, and why.
ALLOWED: Mapping[Exempt, str] = frozendict(
    {
        "oidc": (
            "Signing in, and one request in many as a session renews, waits on the "
            "sign-in service for the token and the user's claims, and signing in "
            "for their picture. Each call carries the service's own "
            "short-lived token and is bounded by OIDC_TIMEOUT or the "
            "picture's timeout."
        ),
        "lookup": (
            "A lookup asks a public resolver or registry one question that an "
            "operator or a program waits on. It carries no credential and is "
            "bounded by SEVERINO_LOOKUP_TIMEOUT_SECONDS."
        ),
        "tailscaled": (
            "To name the tailnet device behind an agent's call, HQ asks the "
            "local tailscaled who holds its address now. It asks over a Unix "
            "socket, with no network, name lookup or credential, bounded by "
            "tailscaled.TIMEOUT. A stored answer would be the stale reading "
            "the question replaces."
        ),
    }
)

# The request this context is serving ("POST /infrastructure/connections/read/"), or "".
serving: ContextVar[str] = ContextVar("hq_outbound_serving", default="")
# The entry of ``ALLOWED`` this context is inside, or "".
entered: ContextVar[str] = ContextVar("hq_outbound_allowed", default="")


@contextmanager
def allowed(name: Exempt) -> Iterator[None]:
    """Enter one of the exceptions ``ALLOWED`` names."""

    # A page fetched on a guess asks nothing outside the process.
    speculation.refuse(f"it reaches outside the process ({name})")
    with entered.set(name):
        yield


@contextmanager
def off_request() -> Iterator[None]:
    """Mark everything inside as no request's work: a job's own thread."""

    with serving.set(""):
        yield
