"""The inbound-events Worker's configuration, derived from the providers'
``INBOUND`` declarations, so the Worker verifies each provider's requests
and the operator subscribes each provider to exactly the events HQ takes.

``routes.json`` is the one place the Worker and its tests learn each
provider's route and the listener's socket, ``arrival.json`` the bridge
contract's ``InboundArrival``, the one shape the Worker sends (typed by
``arrival.ts``), and ``wrangler.jsonc`` requires each route's secret and sends
only those paths to the Worker. Every other request is answered from
``public/``: HQ's page frame rendered once, saying what the Worker is, and its
not-found page.
The stylesheet, font and scripts those pages link are HQ's own ``static/``,
which ``worker:deploy`` copies beside them.

The same Worker runs twice: on Cloudflare for the senders on the internet,
and on HQ's own host in workerd, configured by ``hq-events.capnp``, for the
senders beside HQ (``InboundSpec.sender``). Each serves only its own
senders' routes, by the ``SENDERS`` each is given.
"""

import hashlib
import json
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from django.conf import settings
from django.template.loader import render_to_string

from hq.platform.application.linked import Linked
from hq.platform.application.pages import MISSING as PAGE_MISSING, PAGE, Page
from hq.platform.core import source

from .inbound_spec import LOGOUT_ARRIVAL, Sender, pointed
from .observations.cloudflare import ANSWERS_DATASET
from .provider_adapters import INBOUND
lazy from .bridge_contract import contract

# The Worker secret the listener's socket presents as its bearer: the
# Worker's own, never a provider's, so no INBOUND declaration names it.
SOCKET_TOKEN = "SOCKET_TOKEN"  # noqa: S105 - the Worker secret's name, never its value
# Where the listener opens its socket to the Worker.
SOCKET_PATH = "/socket"
# The variable that says which senders' routes a copy of the Worker serves.
SENDERS = "SENDERS"
# Where the host's copy keeps its Hub's log (severino-hq-workerd.service's
# StateDirectory), and the secrets it shares with its senders and its
# listener, root's alone, each file bind-mounted into the one that holds it.
LOCAL_STATE = "/var/lib/severino-hq-workerd"
LOCAL_KEYS = "/var/lib/severino-hq/local-events"
# The host's private CA and the certificate its copy serves the senders, which
# the setup issues and renews (deploy/ansible/tls.yml): the CA's key and the
# certificate's key in a directory root's alone that nothing is lent, the CA's
# certificate beside the keys for each sender to trust. workerd is handed the
# certificate and its key as the credentials TLS_CHAIN and TLS_KEY.
LOCAL_TLS = "/var/lib/severino-hq/local-events-tls"
TLS_KEY, TLS_CHAIN = "TLS_KEY", "TLS_CHAIN"
TLS = {
    "ca_key": f"{LOCAL_TLS}/ca.key",
    "ca": f"{LOCAL_KEYS}/ca.pem",
    "key": f"{LOCAL_TLS}/key.pem",
    "chain": f"{LOCAL_TLS}/chain.pem",
}
# Where the setup publishes each sender's facts for its own configuration.
PUBLISHED = f"{LOCAL_KEYS}/senders.json"
# The directory the Worker's static pages are served from, beside wrangler.jsonc.
PUBLIC = "public"
# The Worker's static pages under it: its root, and what any path it does not answer is given.
ROOT, MISSING = "index.html", "404.html"

HEADER = """\
// The inbound-events Worker (src/index.ts). The account and the route's
// hostname come from the deploy's environment, so this public file names
// neither. Written by `mise run manage -- inbound_worker` from the providers'
// INBOUND declarations.
"""

# What the Worker is, whatever the providers declare.
SETTINGS = {
    "$schema": "node_modules/wrangler/config-schema.json",
    "name": "hq-events",
    "main": "src/index.ts",
    "compatibility_date": "2026-11-23",
    "workers_dev": False,
    # Each version's preview URL is public and names the account. Left unset,
    # a deploy keeps whatever the dashboard last set.
    "preview_urls": False,
    # wrangler reports neither its usage nor the Worker's package versions,
    # for every command run against this file.
    "send_metrics": False,
    "dependencies_instrumentation": {"enabled": False},
    # A runaway's ceiling, held well above what verifying and parsing the
    # largest body a provider sends takes, since GitHub never retries a
    # delivery the Worker drops.
    "limits": {"cpu_ms": 1000},
    "exports": {"Hub": {"type": "durable-object", "storage": "sqlite"}},
    "durable_objects": {"bindings": [{"name": "HUB", "class_name": "Hub"}]},
    # One data point per request the Worker answers, which the cloudflare.worker
    # reading counts by route and status.
    "analytics_engine_datasets": [{"binding": "ANSWERS", "dataset": ANSWERS_DATASET}],
    # Every request is logged, by the Worker's own line of its method, path
    # and status: invocation logs keep the request's headers, and Cloudflare
    # documents no redaction of them in Workers Logs. Issues groups the
    # Worker's exceptions and 5xx answers from those logs.
    "observability": {
        "enabled": True,
        "head_sampling_rate": 1,
        "logs": {"invocation_logs": False},
        "issues": {"enabled": True},
    },
}

# What the Worker reads of a declaration beside its events' names and each
# fact's pointers, by its field. The rest is HQ's own and never leaves it; one
# the Worker reads and this leaves out fails its type check (lint:worker).
ROUTE = (
    "path",
    "sender",
    "logout_path",
    "scheme",
    "batch_pointer",
    "delivery_header",
    "delivery_pointer",
    "event_header",
    "event_pointer",
    "unnamed_event",
    "action_pointer",
    "subject_pointer",
    "secret_binding",
    "max_body_bytes",
)


def _plain(value: object) -> object:
    return asdict(value) if is_dataclass(value) and not isinstance(value, type) else value


def routes() -> list[dict[str, object]]:
    """Each provider the Worker receives events from: its route, then the
    events HQ takes, which ``wire-github-app`` and the install guide name to
    subscribe to. A source that reports over the bridge alone has none."""

    return [
        {
            "provider": provider,
            **{name: _plain(getattr(spec, name)) for name in ROUTE},
            "events": list(spec.events),
            "facts": {
                event: {
                    # A free text's pointer as ``{"at": pointer}``, which the Worker cuts as it reads.
                    "values": {name: _plain(at) for name, at in fact.forwarded.items()},
                    "about": fact.about,
                    "said_at": list(fact.said_at),
                }
                for event, fact in spec.facts.items()
            },
        }
        for provider, spec in INBOUND.items()
        if spec.path
    ]


def arrival() -> dict[str, Any]:
    """The contract's ``InboundArrival``, each member a reference names
    resolved, so the Worker reads every member's bound in one place."""

    schemas = contract()["components"]["schemas"]
    shape = schemas["InboundArrival"]
    members = {
        name: schemas[member["$ref"].rpartition("/")[2]] if "$ref" in member else member
        for name, member in shape["properties"].items()
    }
    return {**shape, "properties": members}


def _typed(shape: dict[str, Any]) -> str:
    # A kind the contract gains fails the derivation here, never reaching the Worker untyped.
    if "enum" in shape:
        return " | ".join(map(json.dumps, shape["enum"]))
    if shape["type"] == "object":
        return f"Record<string, {_typed(shape['additionalProperties'])}>"
    return {"string": "string"}[shape["type"]]


def arrival_type() -> str:
    """``arrival()`` as the TypeScript interface the Worker types what it sends by."""

    shape = arrival()
    optional = shape["properties"].keys() - set(shape["required"])
    members = "".join(
        f"  {name}{'?' * (name in optional)}: {_typed(kind)};\n" for name, kind in shape["properties"].items()
    )
    return f"// arrival.json's type, written with it.\nexport interface InboundArrival {{\n{members}}}\n"


def _drawn(template: str, context: dict[str, object]) -> str:
    """``template`` in HQ's page frame, for nobody signed in: drawn for no
    request, so it holds no nonce, token or reader of its own."""

    drawn = render_to_string(template, {"SITE_NAME": settings.SEVERINO_SITE_NAME, **context})
    # Without the blank lines and trailing spaces template tags leave.
    return "".join(line.rstrip() + "\n" for line in drawn.splitlines() if line.strip())


def pages(**frame: object) -> dict[str, str]:
    """The Worker's static pages, by file: its root, then what any path the
    Worker does not answer is given. ``frame`` is what a page drawn for a
    test also carries (the gate's nonce), which the Worker's own have none of."""

    site = settings.SEVERINO_SITE_NAME
    lede = f"The Cloudflare Worker that receives {site}'s webhooks, so {site} itself is never exposed to the internet."
    head = Page(title="Inbound events", lede=lede)
    root = {"page": head, "page_status": (Linked("Demo", source.DEMO), Linked("Repository", source.REPOSITORY))}
    return {
        ROOT: _drawn(PAGE, {**root, **frame}),
        MISSING: _drawn("404.html", {**PAGE_MISSING, "back": "Back to inbound events", **frame}),
    }


def _served(sender: Sender) -> tuple[list[str], list[str]]:
    """The paths the copy of the Worker ``sender`` reaches runs for, the
    listener's socket among them, and the secrets those routes are checked with."""

    served = [route for route in routes() if route["sender"] == sender]
    paths = [path for route in served for path in (route["path"], route["logout_path"]) if path]
    secrets = [*dict.fromkeys(str(route["secret_binding"]) for route in served), SOCKET_TOKEN]
    return [*map(str, paths), SOCKET_PATH], secrets


def _capnp() -> str:
    """The Worker as HQ's own host runs it, in workerd, for the routes of
    the senders beside HQ: the bundle ``worker:deploy`` would upload, each
    secret read from the credential of its name, its Hub's log on local disk,
    and Analytics Engine stood in for by a binding that counts nothing."""

    _paths, secrets = _served(Sender.HOST)
    bindings = [
        f'(name = "{SENDERS}", text = "{Sender.HOST}")',
        # A path that starts / is looked up in workerd's --import-path, the
        # unit's credentials directory, whose files carry no newline.
        *(f'(name = "{secret}", text = embed "/{secret}")' for secret in secrets),
        '(name = "HUB", durableObjectNamespace = "Hub")',
        '(name = "ANSWERS", service = "answers")',
    ]
    date = SETTINGS["compatibility_date"]
    listed = "".join(f"    {binding},\n" for binding in bindings)
    return f"""\
# The inbound-events Worker as HQ's own host runs it, in workerd, for the
# senders beside HQ: severino-hq-workerd.service serves it, handed both
# sockets by systemd. Written by `mise run manage -- inbound_worker` from the
# providers' INBOUND declarations.
using Workerd = import "/workerd/workerd.capnp";

const config :Workerd.Config = (
  services = [
    (name = "events", worker = .events),
    (name = "answers", worker = .answers),
    (name = "state", disk = (path = "{LOCAL_STATE}", writable = true)),
  ],
  # Each is handed in by its name (-S), as systemd bound it. The senders'
  # serves TLS with the certificate the host's CA issued for its address.
  sockets = [
    (name = "senders", https = (tlsOptions = (keypair = (privateKey = embed "/{TLS_KEY}", certificateChain = embed "/{TLS_CHAIN}"), minVersion = tls1Dot3)), service = "events"),
    (name = "listener", http = (), service = "events"),
  ],
);

const events :Workerd.Worker = (
  modules = [(name = "index.js", esModule = embed "index.js")],
  compatibilityDate = "{date}",
  bindings = [
{listed}  ],
  durableObjectNamespaces = [(className = "Hub", uniqueKey = "hq-events-Hub", enableSql = true)],
  durableObjectStorage = (localDisk = "state"),
);

const answers :Workerd.Worker = (
  modules = [(name = "answers.js", esModule = embed "answers.js")],
  compatibilityDate = "{date}",
);
"""


def _keys() -> str:
    """The drop-in that hands the host's Worker each secret its config reads,
    as the credential of its name, from the file ``keys`` names it by, which
    severino-hq-workerd-keys.service mints."""

    _paths, secrets = _served(Sender.HOST)
    files = {**{secret: f"{LOCAL_KEYS}/{secret}" for secret in secrets}, TLS_KEY: TLS["key"], TLS_CHAIN: TLS["chain"]}
    loaded = "".join(f"LoadCredential={name}:{path}\n" for name, path in files.items())
    return f"""\
# Written by `mise run manage -- inbound_worker` with the events Worker's
# config on this host (deploy/workerd/hq-events.capnp): each secret its
# routes and its listener are checked with, and the certificate and key its
# senders' socket serves.
[Service]
{loaded}"""


def _senders() -> dict[str, object]:
    """What the host's setup reads to serve its senders TLS and to publish
    each one's facts (deploy/ansible/tls.yml): where the CA and the
    certificate are kept, and each sender's routes and key file, to which the
    setup adds the address host.json names."""

    served = [route for route in routes() if route["sender"] == Sender.HOST]
    return {
        "tls": TLS,
        "published": PUBLISHED,
        "senders": {
            str(route["provider"]): {
                "paths": {
                    name: route[field]
                    for name, field in (("url", "path"), ("logout_url", "logout_path"))
                    if route[field]
                },
                "key_file": f"{LOCAL_KEYS}/{route['secret_binding']}",
            }
            for route in served
        },
    }


def _worker_files() -> dict[Path, str]:
    """Every file the Worker is deployed from that HQ derives, with its content."""

    worker = Path(settings.BASE_DIR) / "worker"
    paths, secrets = _served(Sender.REMOTE)
    # The Worker runs for its own paths alone; every other request is a page
    # of public/, or its 404.html, and never invokes it.
    assets = {"directory": f"./{PUBLIC}", "not_found_handling": "404-page", "run_worker_first": paths}
    wrangler = {
        **SETTINGS,
        "vars": {SENDERS: str(Sender.REMOTE)},
        "assets": assets,
        "secrets": {"required": secrets},
    }
    generated = {"providers": routes(), "socket": SOCKET_PATH, "logout_event": LOGOUT_ARRIVAL}
    return {
        worker / "wrangler.jsonc": HEADER + json.dumps(wrangler, indent=2) + "\n",
        worker / "src/generated/routes.json": json.dumps(generated, separators=(",", ":")) + "\n",
        worker / "src/generated/arrival.json": json.dumps(arrival(), indent=2) + "\n",
        **{worker / PUBLIC / name: page for name, page in pages().items()},
    }


def _host_files() -> dict[Path, str]:
    """What HQ's host runs its copy of the Worker from that HQ derives."""

    deploy = Path(settings.BASE_DIR) / "deploy"
    return {
        deploy / "workerd/hq-events.capnp": _capnp(),
        # Each secret by name, which severino-hq-workerd-keys.service mints.
        deploy / "workerd/keys": "".join(f"{secret}\n" for secret in _served(Sender.HOST)[1]),
        deploy / "systemd/severino-hq-workerd.service.d/10-keys.conf": _keys(),
        deploy / "workerd/senders.json": json.dumps(_senders(), indent=2) + "\n",
    }


def _digest(files: dict[Path, str]) -> str:
    # Each file's path in the checkout, then its content, so a renamed file
    # moves the tag as a changed one does. A SHA-256 in hex, within the 100
    # bytes Cloudflare allows a version's tag.
    digest = hashlib.sha256()
    for path, content in sorted(files.items()):
        digest.update(f"{path.relative_to(settings.BASE_DIR)}\0{content}\0".encode())
    return digest.hexdigest()


def _tag_file() -> Path:
    return Path(settings.BASE_DIR) / "worker" / "src/generated/deploy-tag"


def deploy_tag() -> str:
    """The tag ``worker:deploy`` gives the Worker's version, read from the
    file it reads: a digest of every file HQ derives for it, so a deployed
    version whose tag differs was built from other declarations. Read rather
    than derived again, since the pages it covers draw through settings a
    deployment moves (the static storage, the site's name)."""

    return _tag_file().read_text().strip()


def emitted() -> dict[Path, str]:
    """Every file, with its content."""

    files = _worker_files()
    worker, told = Path(settings.BASE_DIR) / "worker", json.dumps(examples(), indent=2) + "\n"
    # Neither is deployed, so both are outside the deploy tag.
    typed = {worker / "src/generated/arrival.ts": arrival_type(), worker / "spec/generated/facts.json": told}
    return {**files, _tag_file(): _digest(files) + "\n", **typed, **_host_files()}


def examples() -> list[dict[str, object]]:
    """Each declared fact's example body, the route and the event it is sent
    as, the name it arrives by, and what the Worker forwards of it, which the
    Worker's spec posts and holds it to; never deployed, so outside the
    deploy tag."""

    found: list[dict[str, object]] = []
    for spec in INBOUND.values():
        for event, fact in spec.facts.items():
            sent = event.partition(".")[0]
            action = pointed(fact.example, spec.action_pointer) if spec.action_pointer else ""
            found.append(
                {
                    "path": spec.path,
                    "event_header": spec.event_header,
                    "event": sent,
                    "named": f"{sent}.{action}" if action else sent,
                    "body": dict(fact.example),
                    "told": fact.read(fact.example),
                }
            )
    return found
