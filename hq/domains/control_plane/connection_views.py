"""The connections page and asking the controller to read now."""

from collections.abc import Iterable
from functools import cached_property
from typing import override

from django.conf import settings
from django.views import View
from django.views.generic import TemplateView

from hq.domains.control_plane.observations.host import SECRETS_UNIT
from hq.platform.application.action_links import READ_NOW_CAPABILITY, Press, read_now_payload
from hq.platform.application.asks import Ask, AskMixin, read_ask
from hq.platform.application.capabilities import capability_words
from hq.platform.application.connections.context import connections_context
from hq.platform.application.connections.contracts import ConnectionSpec
from hq.platform.application.connections.guides import GUIDE, docs_url, documentation
from hq.platform.application.connections.rows import from_vault
from hq.platform.application.entity_links import connection_anchor
from hq.platform.application.findings.pocket_id import pocket_id_reading
from hq.platform.application.findings.steps import Step, on_unit
from hq.platform.application.labels import Listed, dotted, lower_first, say
from hq.platform.application.linked import Linked
from hq.platform.application.moments import when
from hq.platform.application.page_body import Body, Checks, Empty, Notice, Readout, Section
from hq.platform.application.page_reads import setup_part
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.pieces import Partial
from hq.platform.application.pocket_id_manager import MANAGER_SECTION, card, registration, sign_in
from hq.platform.application.resource_operations import ACTION_CAPABILITY
from hq.platform.application.routes import reverse
from hq.platform.application.security import Capability, web_principal
from hq.platform.application.tables import Cell, Piece
from hq.platform.application.tone import Phrase
from hq.platform.application.ui import counted
lazy from hq.platform.application.asks import WAITING
lazy from hq.platform.application.findings.derived import offered

from .connection_tables import connections_table, setup_fields, setup_settings
from .models import Applied, OperationRequest

READ_VAULT = "Read vault"


class ConnectionListView(PageMixin, TemplateView):
    """What HQ can reach, as the controllers last found it.

    Read-only by construction. Every row here is a connection HQ's machine
    keeps or a 1Password item, changed only there, so this page reports and
    never edits, which is what keeps it from becoming a second inventory.
    """

    page_title = "Connections"

    @cached_property
    def _connections(self):
        return connections_context(principal=web_principal(self.request.user))

    @cached_property
    def _connects(self) -> bool:
        """Whether its reader may add a connection, so is shown how."""

        return web_principal(self.request.user).permits(Capability.MANAGE_INFRASTRUCTURE)

    @override
    def get_page_actions(self):
        # Beside the title with every other page's controls, not on a line of
        # their own halfway down the summary.
        inspect = reverse("connection")
        found = self._connections
        actions: list[PageAction | Ask] = []
        if self._connects and (found.setups or found.unconfigured or found.again):
            # What the page is for when growing HQ: always reachable, whether
            # anything is left unconnected or not.
            actions.append(
                PageAction(
                    "Add a connection", reverse("control_plane:connections") + "#connection-setup-heading", primary=True
                )
            )
        actions.append(PageAction("Your connection", inspect, modal="connection"))
        read_all = found.read_all
        if read_all:
            actions.append(read_ask(read_all.label, read_all.url, title=read_all.reason))
        return tuple(actions)

    @override
    def status(self):
        """How many connections HQ has and how many need attention, where the
        secrets live, the oldest reading, and a read of everything still waiting."""

        found = self._connections
        asked = found.reading_everything_since
        oldest = None
        if found.oldest and (aged := found.oldest_reading) and aged.said:
            link = Linked(f"Oldest reading {found.oldest_name}", f"#{connection_anchor(found.oldest.label)}")
            oldest = dotted(link, Cell.reading(reading=aged))
        return (
            counted(found.connection_count, "connection"),
            *(
                Listed(str(count), Phrase(lower_first(state.label), state.tone), join="spaced")
                for count, state in found.attention_states
            ),
            "No secrets stored in HQ" if found.all_custodied else None,
            oldest,
            Listed(
                say(t"{Phrase(capability_words(READ_NOW_CAPABILITY, 'all'))} asked {when(asked)}."),
                WAITING,
                join="spaced",
            )
            if asked
            else None,
        )

    @override
    def body(self):
        found = self._connections
        checks = found.credentials.checks
        table = connections_table(found, self.request) if found.groups else Empty("No connection types installed.")
        every = bool(found.groups and found.again) and not found.to_connect
        return (
            table,
            self._setup("Add a connection", found.setups, found.unconfigured)
            if self._connects and found.groups and (found.to_connect or found.again)
            else None,
            self._manager_client(),
            self._sign_in_client(),
            self._pocket_id(),
            # How each connection's credential is kept and scoped.
            Section("Credential checks", Checks(tuple(checks.results)), folded=True, aside=checks.count_line),
            # Once every provider has a connection, how to connect a second account closes the page.
            self._setup("Add another account", found.again, again=True) if self._connects and every else None,
        )

    def _setup(self, heading, setups, others=(), *, again: bool = False) -> Section:
        """How to connect each provider of ``setups``, in the order to connect
        them, and each connection family set up on its own page (``others``),
        so everything not yet connected is in one place."""

        vault = {}
        if from_vault():
            # Reading the vault now is starting the refresh unit.
            fixes = on_unit("infrastructure.resource.start", SECRETS_UNIT, None, intent=READ_VAULT)
            vault = {"read_vault": offered(fixes, web_principal(self.request.user))}
        guide = docs_url(*GUIDE)
        return Section(
            heading,
            (
                *(
                    Section(
                        setup.label,
                        Piece(
                            Partial.CONNECTION_SETUP,
                            {"setup": setup, **vault, "fields": setup_fields(setup)}
                            if vault
                            else {
                                "setup": setup,
                                "connect": setup.connect_another if again else setup.connect,
                                "settings": setup_settings(setup),
                            },
                            setup.label,
                        ),
                        id=setup_part(setup.provider),
                        folded=True,
                        # One already connected is on the page above with what it gives.
                        lede="" if again else setup.gives,
                    )
                    for setup in setups
                ),
                *(
                    Section(group.spec.label, Cell(group.spec.empty_message, muted=True), aside=_leads(group.spec))
                    for group in others
                ),
            ),
            id="connection-setup",
            aside=Linked("Connections guide", guide) if guide else None,
        )

    def _manager_client(self) -> Section | None:
        """HQ's manager client in Pocket ID: the values the operator registers
        by hand until Pocket ID takes the manager's assertion, then the client,
        its key and what holds it, and the last check; a key Pocket ID took
        before and refuses now, the same values again; a key the host's signer
        cannot use, why and the command that fixes it."""

        if not (held := registration()):
            return None
        shown: tuple[Body, ...]
        if held.unusable:
            shown = (Notice("HQ's manager key doesn't work", held.unusable, tone="error"), *_steps(held.fix))
        elif held.refused:
            refused = "Pocket ID rejected HQ's manager key"
            shown = (Notice(refused, None, tone="error"), *_steps(held.steps))
        elif held.registered:
            shown = (held.facts,)
        else:
            shown = _steps(held.steps) or (Cell("The key is created at the next apply."),)
        # Checking is applying it: Pocket ID takes the manager's assertion or
        # refuses it. It leads only while its last change is not yet applied.
        check = PageAction.of(
            Press(ACTION_CAPABILITY[OperationRequest.Action.RECONCILE], held.resource.key),
            primary=held.resource.applied is not Applied.CHECKED,
        )
        return Section("Manager client", (*shown, held.checked), id=MANAGER_SECTION, presses=(check,))

    def _sign_in_client(self) -> Section | None:
        """HQ's sign-in client's key: what holds it and its id, or, where the
        host's signer cannot use it, why and the command that fixes it."""

        if not settings.SEVERINO_OIDC_ENABLED:
            return None
        held = sign_in()
        unusable = held.standing.unusable
        return Section(
            "Sign-in client",
            (Notice("HQ's sign-in key cannot be used", unusable, tone="error"), *_steps(held.fix))
            if unusable
            else held.facts,
            id="sign-in-key",
        )

    def _pocket_id(self) -> Section | None:
        """What HQ last read of Pocket ID's own settings: what each of HQ's
        clients and policies has left to set, each client and setting, and the
        reading whole."""

        if (reading := pocket_id_reading()) is None or (read := card(reading)) is None:
            return None
        left: tuple[Body, ...] = tuple(Section(owner, _steps(steps)) for owner, steps in read.left)
        return Section(
            "Your sign-in",
            (*left, read.facts, Section("Reading", Readout(read.raw), folded=True)),
            id="pocket-id-reading",
        )


def _steps(steps: Iterable[Step]) -> tuple[Body, ...]:
    return (Piece(Partial.OPERATOR_STEPS, {"steps": steps}, "Steps"),) if steps else ()


def _leads(spec: ConnectionSpec) -> Linked | None:
    """Where a connection family with a setup of its own is set up, or written down."""

    if spec.setup_route:
        return Linked("Connect", reverse(spec.setup_route))
    return Linked("Docs", url) if (url := documentation(spec)) else None


class ReadNowView(AskMixin, View):
    """Ask the controller to read one connection, one kind, or everything now,
    named by the form or the action's URL."""

    capability = READ_NOW_CAPABILITY
    back_to = "control_plane:connections"

    @override
    def payload(self):
        return read_now_payload(self.request.GET, self.request.POST)
