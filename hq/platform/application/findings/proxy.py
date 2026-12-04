"""A proxy in front of HQ that refuses a request HQ takes.

A proxy refuses a body over its limit itself, so the request never reaches HQ
and the browser shows its own error page. The limit HQ needs is derived from
every file field composed (``uploads``).
"""

from hq.domains.control_plane.providers import PROVIDERS

from ..tone import Tone
from .model import Finding, FindingEstate, FindingRule
from .steps import Do, Does
lazy from .. import uploads
lazy from ..infrastructure import enabled_resources
lazy from ..resource_operations import ALLOW_UPLOADS


def _refusing(estate: FindingEstate) -> tuple[Finding, ...]:
    """Each proxy declared for one of HQ's names whose body limit is below the largest request HQ takes."""

    serving = uploads.proxies_in_front()
    if not serving:
        return ()
    needed = uploads.proxy_body_mib()
    found = []
    records = estate.by_key()
    for resource in enabled_resources():
        field = PROVIDERS[resource.kind].body_limit if resource.kind in PROVIDERS else ""
        limit = int(resource.spec.get(field) or 0) if field and resource.key in serving else 0
        if not limit or limit >= needed or (held := records.get(resource.key)) is None:
            continue
        found.append(
            Finding(
                rule="proxy-refuses-uploads",
                **held.placed,
                claim=f"Refuses uploads over {limit} MB",
                severity=Tone.SERIOUS,
                explanation="A larger upload fails before it reaches HQ.",
                evidence=(("Proxy lets through", f"{limit} MB"), ("HQ takes", f"{needed} MB")),
                fixes=(Does(ALLOW_UPLOADS, resource.key),),
            )
        )
    return tuple(found)


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "proxy-refuses-uploads",
        "Proxy refuses uploads",
        Tone.SERIOUS,
        _refusing,
        gathered=True,
        operator_action=Do(
            "Raise the proxy's largest request to what HQ takes.", label="Raise the proxy's largest request"
        ),
        no_help_reason="HQ cannot change a proxy it does not manage.",
        bars={Tone.SERIOUS: "a proxy in front of HQ refuses a request smaller than the largest HQ takes"},
    ),
)
