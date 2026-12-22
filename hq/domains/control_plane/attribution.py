"""Which kinds are read by logging in, and which connection such a reading belongs to."""

from .connection_kinds import LOGS_IN


def logging_in(observations, providers) -> frozenset[str]:
    """The kinds read by logging in to one machine, the only ones whose reader
    the controller lets open a shell."""

    through = {spec.kind: {*spec.connection_providers} for spec in providers}
    through |= {kind: {spec.provider} for kind, spec in observations.items()}
    return frozenset(kind for kind, via in through.items() if via & LOGS_IN)


def unattributed_kinds(observations, providers) -> list[str]:
    """Kinds read by logging in whose records do not name their connection:
    HQ holds one per machine, so no two may share a reading."""

    providers = tuple(providers)
    records = {spec.kind: spec.record for spec in (*providers, *observations.values()) if spec.record is not None}
    return sorted(
        kind
        for kind in logging_in(observations, providers) & records.keys()
        if (named := records[kind].model_fields.get("connection_ref")) is None or not named.is_required()
    )
