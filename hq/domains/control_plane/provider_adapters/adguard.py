"""AdGuard: the internal DNS rewrites HQ declares. The controller reads and writes them."""

from ipaddress import ip_address
from typing import Annotated, Any

from pydantic import Field

from hq.platform.application.command_fields import RequiredText
from hq.platform.application.describe import Describe

from ..connection_shapes import LOGIN
from ..names import normalized_hostname
from ..observations import adguard as readings
from ..provider_spec import ConnectionKind, ProviderModel, ProviderSpec, ReadoutRow, applies
from ..works_with import WorksWith


def _answers(spec: dict[str, Any]) -> tuple[str, ...]:
    answer = str(spec.get("answer", "")).strip()
    return (answer,) if answer else ()


def _hostnames(spec: dict[str, Any]) -> tuple[str, ...]:
    return (spec["domain"],)


def family(answer: str) -> str:
    """The record AdGuard reads an answer as: an IPv4 or an IPv6 address, the
    special values A and AAAA, which pass that type upstream, or a name. The
    controller finds a rewrite by the same rule (controller/providers/adguard.go)."""

    if answer in {"A", "AAAA"}:
        return answer
    try:
        return "A" if ip_address(answer).version == 4 else "AAAA"
    except ValueError:
        return "CNAME"


def _family(spec: dict[str, Any]) -> str:
    return family(str(spec.get("answer", "")).strip())


def _identity(spec: dict[str, Any]) -> tuple[str, ...]:
    name = normalized_hostname(spec["domain"])
    return (name, _family(spec)) if name else ()


def _readout(spec: dict[str, Any], status: dict[str, Any]) -> tuple[ReadoutRow, ...]:
    return (ReadoutRow("Answers with", spec.get("answer", ""), status.get("answer", ""), ("answer",)),)


def _origin(spec: dict[str, Any]) -> str:
    answers = _answers(spec)
    return answers[0] if answers else ""


def _from_record(record: readings.RewriteRecord) -> dict[str, Any]:
    return {"domain": record.domain, "answer": record.answer}


def _seed(context: Any) -> dict[str, Any]:
    return {"domain": context.hostname}


class AdGuardRewriteSpec(ProviderModel):
    """A name AdGuard answers on your network with an address of HQ's choosing."""

    domain: Annotated[RequiredText, Describe(api="The name that should resolve on your network.")] = Field(
        max_length=253,
        title="Hostname",
    )
    answer: Annotated[RequiredText, Describe(api="The IP address this hostname resolves to.")] = Field(
        max_length=253,
        title="Points at",
    )


class AdGuardRewriteStatus(ProviderModel):
    """A rewrite as its reconcile left it in AdGuard."""

    domain: str
    answer: str
    enabled: bool


class AdGuardRewriteRemoval(ProviderModel):
    """The name AdGuard no longer answers."""

    domain: str
    removed: bool


DEFINITION = ProviderSpec(
    "adguard.rewrite",
    "Resolves a hostname to an IP on your network.",
    AdGuardRewriteSpec,
    actions={"reconcile": applies(automatic=True), "delete": applies()},
    reports={"reconcile": AdGuardRewriteStatus, "delete": AdGuardRewriteRemoval},
    label="Internal DNS record",
    connection_providers=("adguard",),
    removal_note=lambda spec: f"{spec.get('domain', 'This name')} stops resolving on your network.",
    facet="dns",
    home="hq.platform.application.services:service_page",
    hostnames=_hostnames,
    choices="hq.platform.application.provider_choices:dns_answer",
    seed=_seed,
    # AdGuard keeps no id for a rewrite: another name is another one, and so
    # is another family of answer.
    fixed_fields=("domain",),
    identity=_identity,
    slot=_family,
    answers=_answers,
    origin=_origin,
    _from_record=_from_record,
    record=readings.RewriteRecord,
    readout=_readout,
)
DEFINITIONS = (DEFINITION,)
OBSERVATIONS = readings.OBSERVATIONS

# The connection this provider's credential arrives through, beside its kinds:
# admitting the module admits both.
CONNECTIONS = {
    "adguard": ConnectionKind(
        "AdGuard Home",
        "coarse",
        LOGIN,
        create="A login for AdGuard Home's web interface: the one made on first run, or another under users in AdGuardHome.yaml.",
        create_url="https://github.com/AdguardTeam/AdGuardHome/wiki/Configuration",
        gives="Your internal DNS records, and which devices look up what.",
    )
}

WORKS_WITH = {
    "adguard": WorksWith(
        reads={
            "DNS records": ("adguard.rewrite",),
            "devices": ("adguard.client",),
            "lookups": ("adguard.query_summary",),
            "settings": ("adguard.dns",),
        },
        changes={
            "DNS records": ("adguard.rewrite",),
        },
    ),
}
