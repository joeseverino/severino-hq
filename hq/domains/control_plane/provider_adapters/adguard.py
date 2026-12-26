"""AdGuard: the internal DNS rewrites HQ declares. The controller reads and writes them."""

from typing import Annotated, Any

from pydantic import Field

from hq.platform.application.command_fields import RequiredText
from hq.platform.application.describe import Describe

from ..connection_shapes import LOGIN
from ..observations import adguard as readings
from ..provider_spec import ConnectionKind, ProviderModel, ProviderSpec, ReadoutRow, applies


def _answers(spec: dict[str, Any]) -> tuple[str, ...]:
    answer = str(spec.get("answer", "")).strip()
    return (answer,) if answer else ()


def _hostnames(spec: dict[str, Any]) -> tuple[str, ...]:
    return (spec["domain"],)


def _family(spec: dict[str, Any]) -> str:
    """A rewrite answers with an IPv4 or an IPv6 address; the two coexist."""

    return "AAAA" if ":" in str(spec.get("answer", "")) else "A"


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
    answer: RequiredText = Field(
        max_length=253,
        title="Points at",
        description="The IP address this hostname resolves to.",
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
    "Resolves a hostname to an IP on your network. HQ creates it in AdGuard if it does not exist.",
    AdGuardRewriteSpec,
    actions={"reconcile": applies(automatic=True), "delete": applies()},
    reports={"reconcile": AdGuardRewriteStatus, "delete": AdGuardRewriteRemoval},
    label="Internal DNS record",
    connection_providers=("adguard",),
    removal_note=lambda spec: (
        f"{spec.get('domain', 'This name')} stops resolving on your "
        "network. Anything reached by that name goes offline."
    ),
    facet="dns",
    hostnames=_hostnames,
    seed=_seed,
    # AdGuard keeps no id for a rewrite: another name is another one.
    fixed_fields=("domain",),
    answers=_answers,
    slot=_family,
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
