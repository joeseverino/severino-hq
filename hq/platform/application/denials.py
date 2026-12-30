"""Refusals, recorded in the audit log.

A rejected credential proves nothing about its sender, so those, and an agent
refused for asking too much, are counted per minute, so a flood writes a row a
minute. The credential is never recorded, and recording never blocks the
refusal.
"""

import threading
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from time import monotonic

from django.utils import timezone

from hq.platform.core.audit import best_effort, emit_line, record_event
from hq.platform.core.demo_mode import stored_values
from hq.platform.core.models import AuditLog
from hq.platform.core.write_bounds import Bound

from .labels import lower_first
from .refusal_codes import Code
from .ui import ended
lazy from .capabilities import capability_title
lazy from .security import WEB_INTERFACE, Principal, agent_subject

LABEL = "Access denied"
COALESCE_WINDOW = timedelta(seconds=60)
# The metadata keys a coalesced refusal moves after its row is written: how
# many calls it stands for, which only grows, and when the latest came, which
# only moves forward. The audit log's guard (``core.append_only``) lets a
# denied row change these and nothing else.
COUNT = "count"
LAST_AT = "last_at"

REFUSED_CREDENTIALS = Bound(
    "refused credentials",
    "one row per surface, source and reason a minute, counting the rest",
)


@stored_values()
def record_denial(
    *,
    interface: str,
    reason: Code,
    actor: str = "",
    capability: str = "",
    source: str = "",
    detail: str = "",
    authenticated: bool = True,
    device: str = "",
) -> None:
    metadata = {
        "interface": interface,
        "actor": actor,
        "reason": reason,
        "capability": capability,
        "source": source,
        "authenticated": authenticated,
        **_device(device),
    }

    # A browser is sent on for the passkey, where any other door refuses the call.
    asked = interface == WEB_INTERFACE and reason == Code.INSUFFICIENT_USER_AUTHENTICATION

    def write() -> None:
        if authenticated or not _coalesce(interface, reason, source):
            # Raised to ``best_effort``, whose one savepoint holds the coalesced count's write too.
            record_event(
                action=AuditLog.Action.DENIED,
                type_label="Passkey asked for" if asked else LABEL,
                message=f"{actor} was asked for a passkey to “{capability_title(capability)}”"
                if asked
                else _message(reason.said, actor=actor, capability=capability, detail=detail),
                metadata={**metadata, COUNT: 1},
                required=True,
            )

    best_effort(write)


def _device(device: str) -> dict[str, str]:
    """The tailnet device a refused call came from, for a door that refuses
    before it binds the caller; the binding names it everywhere else."""

    return {"device": device} if device else {}


@dataclass(slots=True)
class _Window:
    """One agent's refusals of one kind on one door, counted from ``opened`` for a window."""

    opened: float
    count: int = 1
    written: int = 0
    row: int | None = None


_windows: dict[tuple[str, str, str], _Window] = {}
_windows_lock = threading.Lock()


def record_limited(principal: Principal, reason: Code, *, source: str = "", said: str = "") -> None:
    """A refusal for asking too much: one row per agent, door and reason a window, with its count.
    An agent is its client as one person, as the limits count it (``security.agent_subject``).
    The row says which limit it met, by the first sentence of what the agent was told (``said``).

    The first refusal in a window writes the row and the rest only count, so
    the row's count is written when the window has closed, by the next refusal
    of the agent or its next admitted call (``settle``).
    """

    key = (principal.interface, agent_subject(principal), reason)
    now = monotonic()
    metadata = {
        "interface": principal.interface,
        "actor": principal.actor,
        "reason": reason,
        "capability": "",
        "source": source,
        "authenticated": True,
        **_device(principal.device),
    }
    with _windows_lock:
        window = _windows.get(key)
        if window is not None and now - window.opened < COALESCE_WINDOW.total_seconds():
            window.count += 1
            return
        closed = window
        opened = _windows[key] = _Window(now)

    def write() -> AuditLog:
        if closed is not None:
            _write_count(closed)
        return record_event(
            action=AuditLog.Action.DENIED,
            type_label=LABEL,
            message=_message(lower_first(said.partition(". ")[0]) or reason.said, actor=principal.actor),
            metadata={**metadata, COUNT: 1},
            required=True,
        )

    row = best_effort(write)
    with _windows_lock:
        opened.row, opened.written = (row.pk, 1) if row is not None else (None, 0)


def forget() -> None:
    """Hold no window, as a database built anew holds no row for one to count on."""

    with _windows_lock:
        _windows.clear()


def settle(subject: str) -> None:
    """Write the count of each of the agent ``subject``'s closed windows and forget them; asked as it is
    admitted, so a window nothing refuses after still gets its count."""

    now = monotonic()
    with _windows_lock:
        if not _windows:
            return
        closed = [
            key
            for key, window in _windows.items()
            if key[1] == subject and now - window.opened >= COALESCE_WINDOW.total_seconds()
        ]
        windows = [_windows.pop(key) for key in closed]
    for window in windows:
        best_effort(partial(_write_count, window))


@stored_values()
def _write_count(window: _Window) -> None:
    if window.row is None or window.count <= window.written:
        return
    row = AuditLog.objects.filter(pk=window.row).first()
    if row is not None:
        row.metadata = {**row.metadata, COUNT: window.count}
        row.save(update_fields=["metadata"])
        _recounted(row)


def _coalesce(interface: str, reason: str, source: str) -> bool:
    recent = (
        AuditLog.objects.filter(
            action=AuditLog.Action.DENIED,
            object_type=LABEL,
            created_at__gte=timezone.now() - COALESCE_WINDOW,
            metadata__authenticated=False,
            metadata__interface=interface,
            metadata__reason=reason,
            metadata__source=source,
        )
        .order_by("-id")
        .first()
    )
    if recent is None:
        return False
    recent.metadata = {
        **recent.metadata,
        COUNT: int(recent.metadata.get(COUNT, 1)) + 1,
        LAST_AT: timezone.now().isoformat(),
    }
    recent.save(update_fields=["metadata"])
    _recounted(recent)
    return True


def _recounted(row: AuditLog) -> None:
    """The log line outside HQ follows the row's count, as it follows the row."""

    emit_line("audit.recounted", {"id": row.pk, COUNT: row.metadata.get(COUNT), LAST_AT: row.metadata.get(LAST_AT)})


def _message(why: str, *, actor: str, capability: str = "", detail: str = "") -> str:
    """The row's sentence: who was refused what, and why."""

    who = actor or "An unauthenticated caller"
    what = f" “{capability_title(capability)}”" if capability else ""
    said = f"{who} was refused{what}: {why}"
    return f"{ended(said)} {detail}".strip() if detail else said
