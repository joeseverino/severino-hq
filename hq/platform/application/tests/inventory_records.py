"""Provider records a sweep finds, and the sweep that finds them."""

A_REWRITE = {"domain": "app.example.com", "answer": "10.0.0.10", "enabled": True}
ANOTHER = {"domain": "tool.example.com", "answer": "10.0.0.11", "enabled": True}
A_RECORD = {
    "zone": "example.com",
    "name": "shop.example.com",
    "record_type": "A",
    "content": "192.0.2.20",
    "ttl": 1,
    "proxied": True,
}


def a_sweep(**kinds) -> dict:
    return {kind: {"ok": True, "records": records} for kind, records in kinds.items()}


def kind_read(kind: str, when) -> None:
    """Record that a sweep read ``kind`` at ``when``, unless a later read stands."""

    from hq.domains.control_plane.provider_inventory import ProviderInventory

    read = ProviderInventory.objects.filter(kind=kind).first()
    if read is None or read.observed_at < when:
        ProviderInventory.objects.update_or_create(kind=kind, defaults={"observed_at": when})
