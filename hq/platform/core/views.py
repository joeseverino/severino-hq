"""Dashboard + audit-log views."""

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import timedelta
from functools import cached_property
from itertools import starmap
from typing import Any, override

from django import forms
from django.conf import settings
from django.contrib.auth.views import LoginView
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils.text import get_text_list
from django.views.generic import FormView, TemplateView, View

from hq.domains.contacts import inbox
from hq.platform.application import (
    agent_access,
    agent_activity,
    capability_policy,
    fragments,
    history,
)
from hq.platform.application.action_links import Press
from hq.platform.application.agent_access import REMOVE_AGENT, SET_AGENT_ACCESS, SET_AGENT_BLOCK, SET_AGENT_GRANT
from hq.platform.application.agent_devices import APPROVE_AGENT_DEVICE, BLOCK_AGENT_DEVICE
from hq.platform.application.avatars import avatar_of
from hq.platform.application.capabilities import command_spec
from hq.platform.application.command_center import Results, command_center, ranked_results, record_results
from hq.platform.application.command_forms import command_form_class
from hq.platform.application.command_targets import CommandTargetOption
from hq.platform.application.demo import SET_DEMO
from hq.platform.application.denials import COALESCE_WINDOW, LABEL as DENIAL_LABEL
from hq.platform.application.display_words import Code
from hq.platform.application.domains import is_on
from hq.platform.application.labels import restates
from hq.platform.application.linked import Linked
from hq.platform.application.lookup import AGAIN, FIRST, LOOK_UP_ADDRESS, address_facts, stored_address
from hq.platform.application.moments import Span, the_last
from hq.platform.application.page_body import Band, Body, Empty, Filters, Form, History, Section, Way
from hq.platform.application.pages import PageAction, PageMixin, PageVisit, runs_here
from hq.platform.application.pieces import Partial
from hq.platform.application.projection import projection_scope
from hq.platform.application.quoted import Found
from hq.platform.application.refusal_status import refusal_of
from hq.platform.application.routes import reverse
from hq.platform.application.search import global_search
from hq.platform.application.security import Capability, safe_next, web_principal
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell, DataTable, Fact, Piece, Row, RowEditor, Said, quiet
from hq.platform.application.tone import Tone
from hq.platform.application.ui import counted
from hq.platform.application.url_query import with_query
from hq.platform.application.web_addresses import web_url
from hq.platform.application.web_writes import scripted
from hq.platform.core.templatetags.value_tags import code_spans
lazy from hq.platform.application import pocket_id_manager, section_choice
lazy from hq.platform.application.connections import tables as connection_tables
lazy from hq.platform.application.connections.catalog import connection_catalog
lazy from hq.platform.application.github_account import connected
lazy from hq.platform.application.held_answer import awaiting_ids
lazy from hq.platform.application.hq_context import HQContext, hq_context, passes_drawn
lazy from hq.platform.application.request.path import request_path
lazy from hq.platform.application.security_checks import estate_security_checks
lazy from hq.platform.application.visit_refresh import worth_asking
lazy from hq.platform.mcp import address as mcp_address, listing

from . import agent_guide, agent_tables, design_gallery
from .models import AuditLog
from .write_bounds import Bound, RowCap, writes
from .writes import Answer, CapabilityCommandMixin, CommandPress
lazy from .network import client_ip
lazy from .oidc import SSO_FAILURE_SESSION_KEY, sso_only
lazy from .throttle import lockout

SIGN_IN_THROTTLE = Bound(
    "sign-in throttle",
    "one row a failed sign-in, until enough from one account or one source close the form for a while",
)


@writes(SIGN_IN_THROTTLE)
class ThrottledLoginView(LoginView):
    """The password form, with a cost attached to guessing at it."""

    template_name = "auth/login.html"

    @property
    def sso_only(self) -> bool:
        return settings.SEVERINO_OIDC_ENABLED and sso_only()

    @override
    def get(self, request, *args, **kwargs):
        """Go straight to Pocket ID: signing in is already a redirect to the
        identity provider, so stopping to confirm that decides nothing."""

        # Except after signing out, where bouncing would immediately return the
        # still-valid provider session and make the sign-out look broken. There,
        # the page is shown so leaving is possible.
        if self.sso_only and not {"signed_out", "sso_failed"} & set(request.GET):
            target = reverse("oidc_authentication_init")
            # Checked here even though the provider library checks it again
            # before use. A destination is only carried forward if it points
            # back at this host, so nothing downstream has to be trusted to
            # notice that it does not.
            nxt = safe_next(request)
            if nxt:
                return redirect(with_query(target, {"next": nxt}))
            return redirect(target)
        return super().get(request, *args, **kwargs)

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if "sso_failed" in self.request.GET:
            context["sso_failure"] = self.request.session.pop(
                SSO_FAILURE_SESSION_KEY, "Sign-in was cancelled or timed out. Try again."
            )
        return context

    @override
    def post(self, request, *args, **kwargs):
        if self.sso_only:
            # There is no backend to check it against, so this could only ever
            # fail, but failing here means it is never carried further, and
            # the attempt is answered the same way whatever was submitted.
            return HttpResponseForbidden("Password sign-in is disabled.")

        # Refused *before* the credentials are checked. Validating first and
        # discarding the result would still answer the attacker's actual
        # question (response timing, and the difference between "no such user"
        # and "locked", both leak whether a guess was close) and would spend a
        # password hash per attempt doing it, which is the expensive operation
        # an attacker wants to provoke.
        state = lockout(request.POST.get("username", ""), client_ip(request))
        if not state.locked:
            return super().post(request, *args, **kwargs)
        form = self.get_form()
        form.errors.pop("__all__", None)
        # The message names no account and no address. It says the door is
        # shut and when it reopens, which is everything a locked-out operator
        # needs and nothing an attacker can use to tell whether they found a
        # real username.
        form.add_error(
            None,
            f"Too many failed sign-in attempts. Try again in {Span(timedelta(minutes=state.minutes_remaining))}.",
        )
        return self.render_to_response(self.get_context_data(form=form), status=429)


class DemoModeView(CommandPress):
    """Turn substituted values on or off for this browser, from the menu's switch.

    POST because it changes what every number on every page means, and a thing
    that can be flipped by following a link can be flipped by an image tag on
    another page.
    """

    submits = SET_DEMO
    flips = True
    answers = Answer.QUIET
    success_url_name = "dashboard"


def _set(
    command: str, state: str, target: dict[str, str], name: str, value: str, primary: bool = False
) -> PageAction | None:
    """A row's control that sets the field ``name`` of the record ``target`` names to
    ``value``, the record traveling in the body since its identifier
    may be any string."""

    return PageAction.of(Press(command, sends={name: value, **target}, variant=state), primary=primary)


def _offered(*actions: PageAction | None) -> tuple[PageAction, ...]:
    return tuple(action for action in actions if action is not None)


def access_action(paused: bool) -> PageAction | None:
    """The one control that pauses every agent, or resumes them while paused."""

    if paused:
        return PageAction.of(Press(SET_AGENT_ACCESS, sends={"paused": "0"}, variant="off"), primary=True)
    return PageAction.of(Press(SET_AGENT_ACCESS, sends={"paused": "1"}, variant="on"), boxed=True)


def agent_actions(standing: agent_activity.AgentStanding, here: str) -> tuple[PageAction, ...]:
    """What may be done to one agent from its row: let it back in or block it, and remove it."""

    if standing.for_people:
        sends = {"delegated": "false", "next": here}
        return _offered(
            PageAction.of(Press(SET_AGENT_GRANT, standing.identity.client_id, sends=sends, variant="remove"))
        )
    if not standing.called:
        return ()
    target = {"__target": standing.subject, "next": here}
    if standing.identity.blocked_at:
        access = [_set(SET_AGENT_BLOCK, "off", target, "blocked", "0", primary=True)]
    else:
        access = [_grant(standing, here), _set(SET_AGENT_BLOCK, "on", target, "blocked", "1")]
    return _offered(
        *access,
        PageAction.of(Press(REMOVE_AGENT, standing.subject, {"next": here})),
    )


def _grant(standing: agent_activity.AgentStanding, here: str) -> PageAction | None:
    """Granting a person's agent its client's grant on their behalf, where HQ
    grants it none. A machine's grant names its permissions, so its row's
    editor holds it (``grant_editor``)."""

    if standing.grant != "none" or not standing.identity.person_key:
        return None
    return _grants(standing.identity.client_id, here, primary=True)


def _grants(client: str, here: str, *, primary: bool = False) -> PageAction | None:
    """The press that grants ``client`` on behalf of the people who sign in through it."""

    return PageAction.of(Press(SET_AGENT_GRANT, client, sends={"delegated": "true", "next": here}), primary=primary)


def grant_editor(standing: agent_activity.AgentStanding, form: Any) -> RowEditor | None:
    """The permissions a machine's agent holds as itself, chosen on its row,
    while HQ manages its API in Pocket ID and the agent is not blocked."""

    identity = standing.identity
    if identity.person_key or standing.for_people or identity.blocked_at or not standing.grant or form is None:
        return None
    client = identity.client_id
    held = agent_access.machine_grant(client)
    words = command_spec(SET_AGENT_GRANT).words("change" if held else "")
    return RowEditor(
        form,
        client,
        label=words,
        action=reverse("agent_grant", args=[client]),
        verb=words,
        initial={"machine": list(held or (Capability.READ,))},
        primary=not held,
    )


def device_actions(device: agent_activity.DeviceRow, here: str) -> tuple[PageAction, ...]:
    """What a person may press for one agent's device: approve it or withdraw
    the approval when it is theirs to give (``yours``), and block it or let it
    back in, which anyone who governs agents may. An address the tailnet could
    not place offers nothing: there is no device to approve. Each returns to
    the row."""

    record = device.record
    if record is None:
        return ()
    target = {"__target": str(record.pk), "next": f"{here}#{device.anchor}"}
    if record.blocked_at:
        return _offered(_set(BLOCK_AGENT_DEVICE, "off", target, "blocked", "0", primary=True))
    actions = []
    if device.yours:
        if record.approved_at:
            actions.append(_set(APPROVE_AGENT_DEVICE, "off", target, "approved", "0"))
        else:
            actions.append(_set(APPROVE_AGENT_DEVICE, "on", target, "approved", "1", primary=True))
    actions.append(_set(BLOCK_AGENT_DEVICE, "on", target, "blocked", "1"))
    return _offered(*actions)


def grant_form(*args, **kwargs):
    """The form a machine agent's row editor draws: the permissions it holds as itself."""

    held = tuple(CommandTargetOption(*permission) for permission in agent_access.machine_permissions())
    spec = command_spec(SET_AGENT_GRANT)
    return command_form_class(spec, fields=("machine",), record_choices={"machine": held})(*args, **kwargs)


class AgentGrantView(CommandPress):
    """Declare what one agent's client, which its address names, may ask HQ's API for."""

    submits = SET_AGENT_GRANT
    target_argument = "client_id"
    success_url_name = "agent_policy"


class AvatarView(View):
    """The picture of whoever is asking, and nobody else's.

    The address carries the picture's digest, so a new picture is a new
    address and this one never changes: a browser may keep it for good. The
    reply forbids everything a document could do, in case a file that passed
    as an image is ever opened as one.
    """

    def get(self, request, digest):
        avatar = avatar_of(request.user)
        if avatar is None or avatar.digest != digest:
            raise Http404
        response = HttpResponse(bytes(avatar.image), content_type=avatar.content_type)
        response["Cache-Control"] = "private, max-age=31536000, immutable"
        response["Content-Disposition"] = "inline"
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class AgentPolicyView(PageMixin, CapabilityCommandMixin, FormView):
    """Capability policy. Reads from matrix(), writes through the ``agent.policy.set`` capability.

    The rules post as the selects their cells draw, so the form holds no
    field: it carries what was wrong with a save, said over the tables.
    """

    page_title = "Agents"
    form_class = forms.Form
    submits = capability_policy.SET_POLICY
    success_url_name = "agent_policy"

    @override
    def get_page_actions(self):
        if not runs_here(SET_AGENT_GRANT):
            return ()
        add = agent_guide.dialog(self.request.user)
        return (PageAction(add.title, reverse("agent_add"), primary=True, modal=add),)

    @cached_property
    def standings(self):
        return agent_activity.standings(self.request.user)

    @cached_property
    def rules(self) -> tuple[int, DataTable | None, DataTable | None]:
        """How many rules differ from the default, those rules, then every
        other, each in one table only, so the form posts it once. They are
        chosen by whoever may save them, and read as they hold by anyone else."""

        columns, groups = capability_policy.matrix()
        settable = runs_here(capability_policy.SET_POLICY)
        changed, defaults = capability_policy.split_by_default(groups)
        return (
            sum(len(row.overrides) for group in changed for row in group.rows),
            capability_policy.table("Rules", columns, changed, settable=settable) if changed else None,
            capability_policy.table("Defaults", columns, defaults, settable=settable) if defaults else None,
        )

    def _defaults(self) -> DataTable | None:
        """The rules left at the default: most of the page, so drawn only once
        opened. The form posts the rules drawn, and one not posted is left as it holds."""

        return self.rules[2]

    def _endpoint(self) -> Body | tuple[Body, ...]:
        """What an agent finds at the MCP endpoint, read from the server the way
        a client reads it. Asking takes its SDK into the process."""

        endpoint = listing.endpoint()
        if endpoint is None:
            return agent_guide.off()
        told = {
            "id": "mcp-told",
            "title": "Agent instructions",
            "lede": "Sent by the MCP server before an agent's first call.",
            "bodies": tuple(Cell(quoted=paragraph) for paragraph in endpoint.told),
        }
        return (
            (
                Fact("Address", Code(endpoint.url)),
                Fact("Sign-in", endpoint.sign_in, url=web_url(endpoint.sign_in)),
                Fact("Protocol", Code(endpoint.protocol)),
            ),
            *((Piece(Partial.ABOUT, told, "Agent instructions"),) if endpoint.told else ()),
            agent_tables.offers(endpoint),
        )

    regions = frozendict({"mcp_endpoint": _endpoint, "every_rule": _defaults})

    @override
    def body(self):
        """Whether agents may act at all, what waits, each agent, what they
        did, then what they find at HQ and what they may do."""

        paused = agent_access.pause_drawn()
        # Each row with what may be done to it, which returns to this view.
        here, address = self.request.get_full_path(), mcp_address() or ""
        prompts = [(each, device_actions(each.device, here)) for each in agent_activity.prompts(self.standings)]
        called = [
            (standing, [(device, device_actions(device, here)) for device in standing.devices])
            for standing in self.standings
            if standing.devices
        ]
        within = f"In {the_last(agent_activity.RECENT)}"
        return (
            Section(
                "Access",
                self._band(),
                id="agent-access",
                lede="Every agent call is refused." if paused else "",
                aside=Cell.toned("Paused", "attention", dot=True)
                if paused
                else Cell.toned("Allowed", "good", dot=True),
                presses=(access_action(paused),),
            ),
            Section("Needs approval", agent_tables.prompts(prompts), id="device-prompts"),
            Section(
                "Agents",
                self._agents(here, address) if self.standings else Empty("No agent has connected yet."),
                id="agents",
                aside=within,
            ),
            Section(
                "Other clients in Pocket ID",
                agent_tables.clients(
                    [
                        (client, name, _offered(_grants(client, here)))
                        for client, name in agent_activity.ungranted(self.standings)
                    ]
                ),
                id="other-clients",
                folded=True,
            )
            if runs_here(SET_AGENT_GRANT)
            else None,
            Section(
                "Latest entries",
                History(
                    groups=tuple(
                        history.HistoryGroup(tuple(history.entries(list(standing.activity.latest))), standing.label)
                        for standing in self.standings
                        if standing.activity.latest
                    )
                ),
                id="agent-entries",
            ),
            Section("Devices", agent_tables.devices(called), id="agent-devices", aside=within),
            Section(
                "MCP server",
                self.asked("mcp_endpoint", "Ask HQ's MCP server", "HQ could not reach its MCP server."),
                folded=True,
                id="mcp",
            ),
            self._rules(),
        )

    def _band(self) -> Band:
        log = reverse("core:audit_list")
        return Band(
            (
                Fact("Rules", self.rules[0]),
                Fact(
                    "Needs approval",
                    len(awaiting_ids(web_principal(self.request.user))) or None,
                    url=with_query(log, {"awaiting": 1}),
                ),
                Fact(
                    f"Refused in {the_last(agent_activity.RECENT)}",
                    sum(standing.activity.refused for standing in self.standings),
                    url=with_query(log, {"action": "denied"}),
                ),
            )
        )

    def _agents(self, here: str, address: str) -> DataTable:
        form = grant_form() if runs_here(SET_AGENT_GRANT) else None
        return agent_tables.agents(
            [
                (
                    standing,
                    agent_actions(standing, here),
                    grant_editor(standing, form),
                    pocket_id_manager.agent_values(standing.identity.client_id, address, standing.in_force)
                    if standing.page and not (standing.identity.person_key or standing.for_people)
                    else (),
                )
                for standing in self.standings
            ]
        )

    def _rules(self) -> Section:
        """The rules that differ from the default, then the rest in a fold, in
        one form for whoever may save them."""

        _count, changed, defaults = self.rules
        tables: list[Body] = [changed] if changed else []
        if defaults:
            asked = self.asked("every_rule", "Show the defaults", "Couldn't load these rules.", counts=defaults.things)
            tables.append(Section("Defaults", asked, folded=True, id="every-action"))
        if not runs_here(capability_policy.SET_POLICY):
            return Section("Rules", tuple(tables))
        return Section("Rules", Form(self.form, "Save changes", holds=tuple(tables), bar=True, hook="data-policy"))

    @override
    def payload(self, form):
        return {"rules": capability_policy.submitted_rules(self.request.POST)}

    @override
    def _replay(self, answer):
        # A rule that could not change is said over the tables, drawn as they
        # now hold, beside the ones that did.
        if not answer.get("problems"):
            return super()._replay(answer)
        self.form.is_valid()
        for problem in answer["problems"]:
            self.form.add_error(None, problem)
        return self.render_to_response(self.get_context_data(), status=400)


# Each group of places a search finds, by its key, with its heading, in the
# order of groups that match equally well, records after them.
DISCOVERY_GROUPS = {
    "estate": "Machines, services and domains",
    "pages": "Pages",
    "commands": "Commands",
    "connections": "Connections",
    "views": "Map views",
    "checks": "Finding rules",
}


def _match(item: Mapping[str, Any]) -> Cell:
    """What a search found, by its title, what it is and how often it came, over
    where the words were found, unless that only says the line above it again."""

    found = Found(item["snippet"])
    line = Cell(item["title"], item["url"]).beside(item["badge"], item["repeated"])
    again = not any(matched for _text, matched in found.runs) and (
        restates(found, item["title"]) or restates(found, item["badge"])
    )
    return line if again else replace(line, lines=quiet(found))


def _group_id(group: Results) -> str:
    """A group's section id, which holds no dot or underscore as a record's scope may."""

    return group.key.translate(str.maketrans("._", "--"))


def _place(item: Any) -> tuple[Cell, ...]:
    """A place a search found: its name, a line of what it is, where its name
    does not say it, and a word or two of state."""

    return (Cell(item.label, item.url).beside(item.summary, *map(Cell.chip, filter(None, item.badges))),)


# What an empty search page offers to start from: what to do, and where to go.
STARTING_GROUPS = ("commands", "pages")
MESSAGES = "messages"


class SearchView(PageMixin, TemplateView):
    page_title = "Search"
    result_limit = 8
    palette_group_limit = 5
    palette_result_limit = 25

    @cached_property
    def q(self) -> str:
        return self.request.GET.get("q", "").strip()

    def _found(self, *, limit: int, starts: tuple[str, ...]) -> tuple[tuple[Results, ...], int]:
        """What a search finds, its best group first, no more than ``limit``
        records of one kind, and how many matches there are, each counted once.
        With nothing asked it is the groups to start from, as declared."""

        principal, q = web_principal(self.request.user), self.q
        # One scope, so records search and discovery share the machine and
        # connection reads they both make.
        with projection_scope():
            places = command_center(q, principal=principal)
            groups = [Results(key, label, places[key]) for key, label in DISCOVERY_GROUPS.items() if q or key in starts]
            if not q:
                return ranked_results(groups, q), 0
            matches = sum(map(len, places.values()))
            # One letter begins too many records' words to be a search of them.
            if len(q) > 1:
                records = global_search(
                    q,
                    principal=principal,
                    limit_per_scope=limit,
                    found=frozenset(item.url for item in places["estate"]),
                )
                groups += record_results(records)
                matches += records["total"]
        if is_on("hq.contacts"):
            messages = inbox.search(q, limit=limit, reader=principal)
            groups.append(Results(MESSAGES, "Messages", tuple(map(inbox.option, messages)), messages))
            matches += len(messages)
        return ranked_results(groups, q), matches

    @override
    def get(self, request, *args, **kwargs):
        if fragments.requested(request) == "results":
            return fragments.render(request, "partials/_command_center.html#results", self._palette)
        return super().get(request, *args, **kwargs)

    def _palette(self) -> dict[str, Any]:
        """The header's search: the first few of each group, or every page while nothing is asked."""

        found, matches = self._found(limit=self.palette_group_limit, starts=("pages",))
        most = self.palette_group_limit if self.q else self.palette_result_limit
        remaining, groups = self.palette_result_limit, []
        for group in found:
            items = tuple(item for item in group.options if item.url)[: min(most, remaining)]
            remaining -= len(items)
            if items:
                groups.append({"key": _group_id(group), "label": group.label, "items": items})
        return {
            "q": self.q,
            "palette_groups": groups,
            "palette_count": self.palette_result_limit - remaining,
            "match_total": matches,
        }

    @override
    def body(self):
        found, matches = self._found(limit=self.result_limit, starts=STARTING_GROUPS)
        return (
            Filters(
                search="Find anything",
                query=self.q,
                asks=True,
                says=counted(matches, "match", "matches") if matches else None,
            ),
            *map(self._section, found),
            Empty("Nothing matches.") if self.q and not matches else None,
        )

    def _section(self, group: Results) -> Section:
        """A group on the page: a place by its name, what it is and a word of
        state; a record by its title, over where the words were found."""

        more = None
        rows: Iterable[tuple[Said, ...]]
        if group.key == MESSAGES:
            rows = map(inbox.line, group.rows)
            more = Linked("Search messages", with_query(reverse("contacts:list"), {"q": self.q}))
        elif group.rows:
            rows = (
                (_match({**row, "url": option.url}), row["timestamp"])
                for row, option in zip(group.rows, group.options, strict=True)
            )
        else:
            rows = map(_place, group.options)
        return Section(group.label, short_list("", rows), id=_group_id(group), more=more)


class ConnectionPageView(PageMixin, TemplateView):
    """Why this request was allowed to arrive, layer by layer.

    A page rather than only a dialog, for the same reason every other dialog
    here has one behind it: the panel is an enhancement, and the answer has to
    exist for somebody who followed the link with script off, or who wants to
    send it to themselves.
    """

    page_title = "Your connection"
    panel = "connection"

    @cached_property
    def request_path(self):
        """What HQ makes of the request from facts it keeps: opening the panel
        never probes a proxy or handles a credential."""

        return request_path(self.request)

    @override
    def visit(self):
        # Whoever opened the panel is looking at these readings now, so it
        # asks for those that are due once it is showing.
        return PageVisit("page", "connection") if worth_asking("page", "connection") else None

    @override
    def body(self):
        checks = estate_security_checks(connection_catalog(principal=web_principal(self.request.user)))
        return tuple(connection_tables.panel(self.request_path, checks, connected(self.request.user.pk or 0)))


class HQView(PageMixin, TemplateView):
    """HQ as a subject, the way a machine's page presents a machine: what it
    runs, where, how it is doing, what it can see and what is wrong with it.
    Everything on it is the ``hq`` resource's one projection."""

    # As the nav names it; the site's own name is HQ's to say on the page.
    page_title = "HQ"

    @cached_property
    def hq(self) -> HQContext:
        return hq_context(self.request, principal=web_principal(self.request.user))

    @override
    def status(self):
        tone, said, url = self.hq.status
        return (Cell.toned(said, tone, url),)

    @override
    def problems(self):
        return self.hq.framed

    @override
    def body(self):
        hq, work = self.hq, self.hq.work
        filed = hq.filed
        reached: tuple[Body, ...] = (
            (
                Piece(Partial.EXAMPLE_CONNECTION, {"notice": True}, ""),
                Way(hq.route),
                *connection_tables.contradicted(hq.request_path),
            )
            if hq.request_path
            else ()
        )
        return (
            Section("Summary", Band(hq.tiles)),
            Section("Runs on", hq.where_facts, id="hq-where", problems=filed["where"]) if hq.machine else None,
            Section("Playbook workers", work.workers_table, id="hq-workers"),
            Section("Reached through", reached, id="hq-reach", problems=filed["reach"]),
            Section("Release", hq.release_facts, id="hq-release", problems=filed["release"]),
            Section(
                "Units and schedules",
                (Cell(work.unread, muted=True), work.jobs_table, work.facts, work.scheduled_table),
                id="hq-work",
                aside=Cell.reading(reading=work.reading) if work.jobs and work.read_at else None,
                problems=filed["work"],
            ),
            Section("Background passes", passes_drawn(hq.passes), id="hq-passes"),
            Section(
                "Optional sections",
                short_list("Optional sections", starmap(_section_switch, section_choice.switches())),
                id="hq-sections",
                lede="Disabling a section keeps its records.",
                counted=False,
            ),
        )


def _section_switch(switch: section_choice.SectionSwitch, on: bool) -> Row:
    """One menu group's optional sections, whether they are on, and the press that changes it."""

    sends = {"section": switch.group, "on": "0" if on else "1"}
    return Row(
        (
            Cell(switch.group, lines=quiet(get_text_list(list(switch.sections), "and"))),
            Cell.toned("Enabled", Tone.GOOD) if on else Cell("Disabled", muted=True),
        ),
        actions=_offered(PageAction.of(Press(section_choice.SET_SECTION, sends=sends, variant="off" if on else "on"))),
    )


class DesignView(PageMixin, TemplateView):
    """Every shared part HQ draws its pages from, each drawn once as the
    component catalog fills it with example data, and at ``shelf`` below it
    the page of one part's states, or of a family's entries: read-only, the
    same for every reader."""

    page_title = "Design"

    @cached_property
    def drawn(self):
        return design_gallery.page(self.kwargs.get("shelf", design_gallery.INDEX))

    @override
    def body(self):
        return () if self.drawn else (Empty("No gallery in this build."),)

    @override
    def get_context_data(self, **kwargs):
        if "shelf" in self.kwargs:
            if self.drawn is None:
                raise Http404
            self.page_title, self.page_lede = self.drawn["title"], code_spans(self.drawn["about"])
            self.page_trail = (("Design", reverse("design")),)
        return super().get_context_data(**kwargs) | {"gallery": self.drawn["body"] if self.drawn else ""}


# A refused GET is recorded, and the fragment is drawn on every connection page
# a person without the grant opens: one row per person a minute says it.
ADDRESS_DENIALS = RowCap(
    "address denials",
    "one refusal row per person a minute",
    action=AuditLog.Action.DENIED,
    type_label=DENIAL_LABEL,
    rows=1,
    window=COALESCE_WINDOW,
)


def lookup_action(address: str, reading: Any) -> dict[str, PageAction | None]:
    """The fragment's press that looks ``address`` up, or again beside its ``reading``."""

    mode = AGAIN if reading else FIRST
    return {"lookup": PageAction.of(Press(LOOK_UP_ADDRESS, sends={"address": address}, variant=mode))}


class PublicAddressView(View):
    """What the public internet says about one address, as a fragment: what
    HQ already holds, asking no one. Its press asks again (``AddressFragmentLookUpView``)."""

    template_name = "core/_public_address.html"

    def get(self, request):
        address = request.GET.get("address", "")
        context = {"address": address, "reading": None}
        principal = web_principal(request.user)
        try:
            context["reading"] = reading = stored_address(address, principal=principal)
            context["facts"] = address_facts(reading) if reading else ()
        except Exception as error:  # noqa: BLE001 - every failure is said in the one refusal shape, a denial recorded
            recorded = principal if ADDRESS_DENIALS.admits(actor=principal.actor, capability=LOOK_UP_ADDRESS) else None
            context["failure"] = refusal_of(error, name=LOOK_UP_ADDRESS, principal=recorded).said
        return render(request, self.template_name, context | lookup_action(address, context["reading"]))


class AddressLookUpView(CommandPress):
    """Ask the public internet about one address again, storing what it says,
    then back to the page it was asked from."""

    submits = LOOK_UP_ADDRESS
    fixed = frozendict({"refresh": "true"})
    success_url_name = "connection"


class AddressFragmentLookUpView(AddressLookUpView):
    """The public-address fragment's own look-up: its script is answered with
    the fragment, which the page it was pressed on loads on its own."""

    runs = ((LOOK_UP_ADDRESS, FIRST), (LOOK_UP_ADDRESS, AGAIN))

    @override
    def went_to(self, answer):
        if scripted(self.request):
            return with_query(reverse("tool_public_address"), {"address": self.request.POST.get("address", "")})
        return super().went_to(answer)
