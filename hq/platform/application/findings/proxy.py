"""A proxy in front of HQ that refuses a request HQ takes.

A proxy refuses a body over its limit itself, so the request never reaches HQ
and the browser shows its own error page. The limit HQ needs is derived from
every file field composed (``uploads``).
"""

from ..resource_operations import ALLOW_UPLOADS
from ..tone import Tone
from .model import Finding, FindingEstate, FindingRule, Level
from .steps import Runs
lazy from .. import uploads
lazy from ..infrastructure import enabled_resources


def _refusing(estate: FindingEstate) -> tuple[Finding, ...]:
    """Each proxy declared for one of HQ's names whose body limit is below the largest request HQ takes."""

    found = []
    records = estate.by_key()
    for resource in enabled_resources():
        if not (limit := uploads.refuses_over(resource)) or (held := records.get(resource.key)) is None:
            continue
        needed = uploads.proxy_body_mib()
        found.append(
            Finding(
                **held.placed,
                claim=f"Refuses uploads over {limit} MB",
                gist=f"HQ takes up to {needed} MB.",
                evidence=(("Proxy lets through", f"{limit} MB"), ("HQ takes", f"{needed} MB")),
            )
        )
    return tuple(found)


RULES: tuple[FindingRule, ...] = (
    FindingRule(
        "proxy-refuses-uploads",
        "Proxy refuses uploads",
        (Level(Tone.SERIOUS, "a proxy in front of HQ refuses a request smaller than the largest HQ takes"),),
        _refusing,
        gathered=True,
        remedy=Runs(ALLOW_UPLOADS),
    ),
)
