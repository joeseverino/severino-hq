from typing import override

from django.apps import AppConfig


class CoreConfig(AppConfig):
    name = "hq.platform.core"
    label = "core"

    @override
    def ready(self):
        from . import checks, signals  # noqa: F401 - imported to register checks and receivers
        from .outbound import install as hold_requests
        from .print_gate import install as gate_prints

        # From here on a request cannot wait on anything outside the process.
        hold_requests()
        # And a page prints only text and numbers.
        gate_prints()
        _audit_people_and_agents()


def _audit_people_and_agents() -> None:
    """Each change to a person's settings or an agent's standing, and each release HQ kept, is its row's audit event."""

    from .audit import SNAPSHOT_AUDIT_TYPE, register_audit
    from .models import (
        AgentAccess,
        AgentDevice,
        AgentIdentity,
        Appearance,
        Avatar,
        LinkedAccount,
        PersonRole,
        ReleaseSnapshot,
        SectionChoice,
    )

    register_audit(Appearance, "Appearance")
    # Confirming a role at each sign-in is HQ looking; a new role is the event.
    register_audit(PersonRole, "Role", observation=("resolved_at",))
    register_audit(LinkedAccount, "Linked account", redact=("grant",))
    # A new picture is the event, which its digest says; fetching the same one again is not.
    register_audit(
        Avatar,
        "Avatar",
        redact=("image",),
        observation=("image", "fetched_at", "source", "content_type"),
    )
    register_audit(AgentAccess, "Agent access")
    register_audit(SectionChoice, "Sections")
    # What a call shows of its agent and device as it arrives is HQ looking;
    # a grant, a person, an approval or a block is the event.
    register_audit(AgentIdentity, "Agent identity", observation=("last_seen", "interfaces"))
    register_audit(AgentDevice, "Agent device", observation=("last_seen", "name", "os", "owner"))
    # What HQ kept of a release it ran is its own upkeep, which its one row says (``release_snapshots.keep``).
    register_audit(ReleaseSnapshot, SNAPSHOT_AUDIT_TYPE, unrecorded=lambda _snapshot: True)
