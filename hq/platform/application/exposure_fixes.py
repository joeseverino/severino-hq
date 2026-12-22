"""What HQ can put in front of a name the internet reaches without asking."""

from hq.domains.control_plane.providers import PROVIDERS

from .action_links import Press
from .resource_capabilities import UPDATE_CAPABILITY


def gate_links(service) -> tuple[Press, ...]:
    """The declarations HQ can put a gate on for this name: any ingress whose
    provider states an ingress policy, updated through its own command."""

    return tuple(
        Press(
            UPDATE_CAPABILITY,
            claim.resource_key,
            name="gate",
            intent="Add access list",
            reason="Set its access list, so the proxy admits only whom the list allows.",
        )
        for facet in service.facets
        for claim in facet.claims
        if (provider := PROVIDERS.get(claim.kind)) is not None and provider.ingress_policy is not None
    )
