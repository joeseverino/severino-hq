"""One change of one site, as the work filed in its instance says it: what
its steps (``site_flow``) and the commands on it (``site_publish``) both read."""

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Final

from hq.domains.control_plane.models import OperationRequest

from .sequences import Filed
lazy from .instance_rows import carried

WAITS: Final = "waits_for_approval"
# What the controller's action goes through, in order, by its status.
_WRITTEN, _MERGED, _SERVED, _ANSWERED = ORDER = ("written", "merged", "served", "answered")
# The step each refusal stopped at, where that is not the first it did not reach.
_STOPPED = {"moved": _MERGED, "not_merged": _MERGED}


@dataclass(frozen=True)
class Publishing:
    """One change of one site, as the work filed in its instance says it."""

    filed: Filed

    @cached_property
    def names(self) -> Mapping[str, str]:
        return carried(self.filed.row).names if self.filed.row is not None else {}

    @property
    def removes(self) -> bool:
        return bool(self.names.get("was")) and not self.names.get("now")

    @property
    def loads(self) -> bool:
        """Whether it brings a server to what git holds and changes nothing there."""

        return not self.names.get("now") and not self.names.get("was")

    @property
    def caddyfile(self) -> tuple[str, str]:
        """The Caddyfile that waits: as the server last served it, and as the commit holds it."""

        said = status_of(self.work).get("caddyfile") or {}
        return str(said.get("was") or ""), str(said.get("now") or "")

    def _of(self, *actions: str) -> tuple[OperationRequest, ...]:
        return tuple(run for run in self.filed.runs if run.action in actions)

    @cached_property
    def publishes(self) -> tuple[OperationRequest, ...]:
        """Each time the controller was asked, newest first."""

        return self._of(OperationRequest.Action.PUBLISH)

    @property
    def work(self) -> OperationRequest | None:
        return next(iter(self.publishes), None)

    @property
    def name_work(self) -> OperationRequest | None:
        return next(iter(self._of(OperationRequest.Action.RECONCILE, OperationRequest.Action.DELETE)), None)

    def reached(self, at: str) -> Mapping[str, Any] | None:
        """What the newest ask that got to ``at`` said of it."""

        return next((said for each in self.publishes if (said := status_of(each).get(at))), None)

    @property
    def refused(self) -> str:
        return str(status_of(self.work).get("refused") or "") if self.work is not None else ""

    @property
    def waits_for(self) -> str:
        """The commit whose Caddyfile the server waits to be let load; "" for none."""

        return str(status_of(self.work).get("waits_for") or "") if self.work is not None else ""

    @cached_property
    def stopped_at(self) -> str:
        """The step it failed at, "" while it has not."""

        work = self.work
        if work is None or work.state != OperationRequest.State.FAILED or self.refused == WAITS:
            return ""
        if self.refused == "server":
            return _ANSWERED if self.reached(_ANSWERED) else _SERVED
        return _STOPPED.get(self.refused) or next((at for at in ORDER if not self.reached(at)), _ANSWERED)

    @property
    def put_back(self) -> Mapping[str, Any] | None:
        return status_of(self.work).get("put_back") if self.work is not None else None


def status_of(work: OperationRequest | None) -> Mapping[str, Any]:
    if work is None:
        return {}
    return (work.lease.status if work.lease else (work.result or {}).get("status")) or {}
