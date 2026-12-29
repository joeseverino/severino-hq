"""The forms dev:look draws as sent, each a POST by name (``post:<name>``):
what a reader sees after a form they sent was refused, its errors drawn, or
answered, looked at without a browser test that fills and sends it.

Each is posted by the estate's signed-in owner to the seed's estate as the
page's own form would send it, with a retry key of its own, and the page is
what the refusal answers. What it sends is written here or read from the
estate the seed built, never typed on the command line, so a name draws the
same state on every run.
"""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from unittest import mock

from django.test import Client, override_settings
from django.urls import reverse

from hq.platform.core.example_estate.agents import AGENT
lazy from hq.domains.projects.models import Project
lazy from hq.platform.application.capability_policy import field_name
lazy from hq.platform.application.plugin_testing import form_keyed
lazy from hq.platform.core.example_estate.agents import signing_in_through_pocket_id
lazy from hq.platform.core.example_estate.names import EDGE, ZONE

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

# How a POST's page is named among dev:look's pages.
POST = "post:"


@dataclass(frozen=True)
class Posted:
    """A form sent to ``route`` (reversed with ``args``, or what ``args``
    returns) holding what ``data`` returns, each read once the estate is
    built, and answered with ``status``, a refusal's or 200 for one answered:
    an answer of any other status means the form no longer answers it so,
    and the look fails."""

    route: str
    args: tuple[str, ...] | Callable[[], tuple[str, ...]]
    data: Callable[[], Mapping[str, Any]]
    status: int = 400
    # What stands in for an outside service the command asks, while it runs.
    within: Callable[[], AbstractContextManager[Any]] = nullcontext
    # For one that needs a passkey, what its person did at the provider: used
    # it or cancelled. The page is the one they come back to.
    used_passkey: bool | None = None

    def address(self) -> str:
        return reverse(self.route, args=self.args() if callable(self.args) else self.args)

    def send(self, client: Client, **headers: Any) -> _MonkeyPatchedWSGIResponse:
        """The form sent once by ``client``, as production answers it, a
        redirect followed, since a browser route cannot answer with one."""

        with self.within():
            sent = form_keyed(self.data())
            if self.used_passkey is None:
                return client.post(self.address(), sent, secure=True, follow=True, **headers)
            client.post(self.address(), sent, secure=True, **headers)
            session = client.session
            if self.used_passkey:
                session["passkey_press"]["passkey_at"] = session["passkey_press"]["at"]
                session.save()
            return client.get(reverse("passkey"), secure=True, **headers)


def _single_sign_on() -> AbstractContextManager[Any]:
    return override_settings(SEVERINO_OIDC_ENABLED=True)


def _an_agent_allowed() -> dict[str, str]:
    return {"__target": AGENT, "blocked": "false", "next": reverse("agent_policy")}


def _resolver_answering() -> AbstractContextManager[Any]:
    """A public resolver answering a name with a record of each shape it gives."""

    answer = {
        "server": {"name": "Example Resolver"},
        "records": [
            {"type": "A", "name": ZONE, "data": "192.0.2.10"},
            {"type": "AAAA", "name": ZONE, "data": "2001:db8::10"},
            {"type": "MX", "name": ZONE, "data": {"priority": 10, "exchange": f"mail.{ZONE}"}},
            {"type": "TXT", "name": ZONE, "data": f"v=spf1 include:_spf.{ZONE} ip4:192.0.2.0/24 ~all"},
        ],
    }
    return mock.patch("hq.platform.application.lookup.resolve", return_value=answer)


def _pocket_id() -> AbstractContextManager[Any]:
    return signing_in_through_pocket_id()


def _a_project_held() -> Mapping[str, Any]:
    """A new project under the address of one the estate holds."""

    held = Project.objects.order_by("pk").first()
    if held is None:
        raise AssertionError("post:project-create-taken needs a seed that holds a project")
    return {"name": "Example taken address", "slug": held.slug}


def _a_project_renamed() -> Mapping[str, Any]:
    """The first project the estate holds, renamed from its own form."""

    held = Project.objects.order_by("pk").first()
    if held is None:
        raise AssertionError("post:project-update-answered needs a seed that holds a project")
    return {"__target": held.slug, "name": f"{held.name} renamed"}


POSTS = {
    # A command's form sent with nothing in it: each required field's error.
    "project-create-blank": Posted("command", ("project.create",), dict),
    # A command's form whose values pass the form and are refused by the
    # command itself: the refusal said over the form as sent.
    "project-create-taken": Posted("command", ("project.create",), _a_project_held),
    # A site's form naming no hostname, an app HQ does not see with no port, and a note no comment holds:
    # each field's error, and no lines to write.
    "site-publish-refused": Posted(
        "control_plane:site_publish",
        (),
        lambda: {"hostname": "the uptime page", "app": "other", "server": EDGE, "snippet": "app", "note": "{old}"},
    ),
    # The same form refused for a field it hides, which no field in sight can say.
    "site-publish-hidden": Posted(
        "control_plane:site_publish",
        (),
        lambda: {"hostname": f"new.{ZONE}", "app": "other", "server": EDGE, "upstream": "9000", "renames": "a b"},
    ),
    # A read answered: the page a command's result is drawn on, its facts and
    # its JSON. A documentation address is answered by HQ itself, so the POST
    # asks no one and writes nothing.
    "address-read": Posted("command", ("lookup.address.read",), lambda: {"address": "192.0.2.1"}, status=200),
    # A read whose answer carries a list: its records drawn as a table, each
    # column headed as the answer declares it, and the form holding the name asked.
    "name-read": Posted(
        "command", ("lookup.name.read",), lambda: {"name": ZONE}, status=200, within=_resolver_answering
    ),
    # A change to one record answered: the record's own page, what the
    # command did said over it.
    "project-update-answered": Posted("command", ("project.update",), _a_project_renamed, status=200),
    # A record its type's own rule refuses: the rule's declared reason over the form.
    "target-vault-on-caddy": Posted(
        "command",
        ("infrastructure.resource.create",),
        lambda: {
            "key": "example-target",
            "kind": "tls.delivery_target",
            "spec": '{"kind": "caddy", "connection_ref": "example-edge", "name": "example", "vault": "Example"}',
        },
    ),
    # The one question that starts publishing a service, answered with no name.
    # A domain's failed-mail policy applied to more than all of its mail: the
    # error under the field, and the policy as sent.
    "zone-mail-past-all": Posted(
        "zones:mail", lambda: (ZONE,), lambda: {"section": "dmarc", "p": "reject", "pct": "150"}
    ),
    # A domain's senders and its failed-mail policy saved, each as its form
    # sends every field: the page drawing the policy saved, the record
    # created where the domain had none (``--seed mail-unset``).
    "zone-mail-senders-saved": Posted(
        "zones:mail",
        lambda: (ZONE,),
        lambda: {"section": "spf", "rule": f"include:_spf.{ZONE}", "default": "-"},
        status=200,
    ),
    "zone-mail-failures-saved": Posted(
        "zones:mail",
        lambda: (ZONE,),
        lambda: {
            "section": "dmarc",
            "p": "quarantine",
            "sp": "",
            "rua": f"mailto:dmarc-reports@{ZONE}",
            "pct": "100",
        },
        status=200,
    ),
    # A save of the agents' rules naming an action HQ no longer has: why that
    # rule could not change, said over the tables.
    "agent-policy-retired-action": Posted("agent_policy", (), lambda: {field_name(AGENT, "example.retired"): "deny"}),
    # A save of the agents' rules answered: the command's own sentence said
    # over the page, as every write that ran says what it did.
    "agent-policy-saved": Posted(
        "agent_policy", (), lambda: {field_name(AGENT, "infrastructure.resource.stop"): "approve"}, status=200
    ),
    # A machine agent granted from its row's editor: the agents page, its row
    # granting what was named.
    "agent-grant-answered": Posted(
        "agent_grant", lambda: (AGENT,), lambda: {"machine": ["read"]}, status=200, within=_pocket_id
    ),
    # An agent let back in, which its person confirms with their passkey: the
    # page they come back to, confirmed (as ``--no-script`` leaves it, since
    # its script sends it on) and cancelled.
    "agent-allow-confirmed": Posted(
        "agent_block", (), _an_agent_allowed, status=200, within=_single_sign_on, used_passkey=True
    ),
    "agent-allow-cancelled": Posted(
        "agent_block", (), _an_agent_allowed, status=200, within=_single_sign_on, used_passkey=False
    ),
    # Its grant naming a permission no agent may hold: why, over the page.
    "agent-grant-refused": Posted(
        "agent_grant", lambda: (AGENT,), lambda: {"machine": ["govern_agents"]}, status=200, within=_pocket_id
    ),
}


def is_post(name: str) -> bool:
    return name.startswith(POST)


def posted(name: str) -> Posted:
    return POSTS[name.removeprefix(POST)]


def post_names() -> list[str]:
    """Every POST by the name dev:look takes."""

    return [f"{POST}{name}" for name in POSTS]
