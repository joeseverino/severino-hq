"""The records the estate's agent asks HQ to make, each held for the owner."""

from hq.domains.control_plane.models import CapabilityRule
from hq.platform.application.approvals import is_held
from hq.platform.application.capabilities import run_capability
from hq.platform.application.resource_capabilities import CREATE_CAPABILITY
from hq.platform.application.security import MCP_INTERFACE
from hq.platform.application.tokens import token_principal

from . import doors
from .agents import AGENT, CLAIMS, ruled
from .names import LAN, MACHINE, PORTAINER, TAILSCALE, ZONE

# One of each kind of record an agent may ask to add, by the key it asks to file it under.
ASKED = {
    "photos-dns": ("adguard.rewrite", {"domain": f"photo-library.{ZONE}", "answer": LAN}),
    "photos-proxy": (
        "npm.proxy_host",
        {
            "domain_names": [f"photo-library.{ZONE}"],
            "forward_scheme": "http",
            "forward_host": LAN,
            "forward_port": 2283,
            "certificate_resource": "example-com",
        },
    ),
    "photos-public": (
        "cloudflare.dns_record",
        {"zone": ZONE, "name": f"photo-library.{ZONE}", "record_type": "A", "content": "198.51.100.20"},
    ),
    "guest-network": ("network", {"name": "Guest Wi-Fi", "cidr": "10.100.210.0/24", "purpose": "Visitors' devices"}),
    "ssh-authority": ("pki.authority", {"name": "Example SSH CA", "covers": "SSH host keys"}),
    "backup-host": ("machine", {"name": "backup-host-01", "role": "Holds the off-site backups"}),
    "photos-container": (
        "portainer.container",
        {"connection_ref": PORTAINER, "host": MACHINE, "name": "photo-library", "on_demand": True},
    ),
    "tablet": (
        "tailscale.device",
        {"connection_ref": TAILSCALE, "node_id": "nExample120CNTRL", "name": "e-reader", "key_expiry_disabled": True},
    ),
}


def asked(owner):
    """The agent asking for one record of each kind it may, with a rule that holds every one."""

    ruled(owner, CREATE_CAPABILITY, CapabilityRule.Rule.APPROVE)
    agent = token_principal(CLAIMS, MCP_INTERFACE)
    for key, (kind, spec) in ASKED.items():
        with doors.mcp():
            answer = run_capability(
                CREATE_CAPABILITY,
                {"key": key, "kind": kind, "spec": spec},
                principal=agent,
                idempotency_key=f"example-{key}",
            ).answer
        if not is_held(answer):
            raise RuntimeError(f"{AGENT}'s ask for {key} was meant to be held, and was answered {answer}")
