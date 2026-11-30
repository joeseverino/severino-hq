"""Dashboard + audit-log views."""

import re
from datetime import timedelta
from typing import Any, ClassVar, override

from django import forms
from django.conf import settings
from django.contrib.auth.views import LoginView
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.utils.text import capfirst
from django.views.generic import TemplateView, View

from hq.domains.contacts import inbox
from hq.platform.application import (
    agent_access,
    agent_activity,
    agent_devices,
    capability_policy,
    fragments,
    history,
)
from hq.platform.application.agent_access import REMOVE_AGENT, SET_AGENT_ACCESS, SET_AGENT_BLOCK
from hq.platform.application.agent_devices import APPROVE_AGENT_DEVICE, BLOCK_AGENT_DEVICE
from hq.platform.application.appearance import SET_THEME
from hq.platform.application.avatars import avatar_of
from hq.platform.application.capabilities import command_spec
from hq.platform.application.card_items import ListRow, RowTitle
from hq.platform.application.command_center import command_center
from hq.platform.application.command_forms import command_form_class
from hq.platform.application.demo import DEMO_SESSION_KEY, SET_DEMO
from hq.platform.application.denials import COALESCE_WINDOW, LABEL as DENIAL_LABEL
from hq.platform.application.entity_links import entity_link
from hq.platform.application.lookup import AGAIN, FIRST, LOOK_UP_ADDRESS, stored_address
from hq.platform.application.moments import Span, moment
from hq.platform.application.own_devices import SET_OWN_DEVICE, devices_of
from hq.platform.application.pages import PageAction, PageMixin, runs_here
from hq.platform.application.projection import projection_scope
from hq.platform.application.references import Kind
from hq.platform.application.refusal_status import refusal_of, refusal_response
from hq.platform.application.routes import reverse
from hq.platform.application.search import global_search
from hq.platform.application.security import Capability, agent_grantable, safe_next, web_principal
from hq.platform.application.ui import PageNavigation, PageSection
from hq.platform.application.url_query import with_query
from hq.platform.application.web_writes import execute_posted, run_posted
from hq.platform.core.web_refusals import refused
lazy from hq.platform.application.approvals import awaiting_ids, entry_event
lazy from hq.platform.application.connections import tables as connection_tables
lazy from hq.platform.application.connections.catalog import connection_catalog
lazy from hq.platform.application.hq_context import hq_context
lazy from hq.platform.application.posture import estate_posture, guide as posture_guide
lazy from hq.platform.application.request.path import request_path
lazy from hq.platform.application.visit_refresh import worth_asking
lazy from hq.platform.mcp import listing

from . import agent_tables, design_gallery
from .models import AuditLog
from .write_bounds import Bound, RowCap, writes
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


class DemoModeView(View):
    """Turn substituted values on or off for this browser.

    POST because it changes what every number on every page means, and a thing
    that can be flipped by following a link can be flipped by an image tag on
    another page. The menu's switch posts no state, so the view sends the
    opposite of the one this browser holds.
    """

    runs = (SET_DEMO,)

    def post(self, request):
        result = run_posted(request, SET_DEMO, {"showing": not request.session.get(DEMO_SESSION_KEY)}).answer
        if not result["ok"]:
            return refusal_response(result)
        # No message. The switch shows its own state and the header carries a
        # mark while it is on: a paragraph on every flip is a third telling
        # of something already said twice.
        return redirect(safe_next(request, fallback=reverse("dashboard")))


class AgentAccessView(View):
    """Pause or resume every agent. The form sends a state, never a toggle."""

    runs = (SET_AGENT_ACCESS,)

    def post(self, request):
        requested = request.POST.get("paused")
        if requested not in {"0", "1"}:
            return HttpResponseBadRequest("paused must be 0 or 1")
        result = execute_posted(request, SET_AGENT_ACCESS, {"paused": requested == "1"})
        if not result["ok"]:
            return refusal_response(result)
        return redirect(safe_next(request, fallback=reverse("dashboard")))


class AgentBlockView(View):
    """Block, allow or remove one agent's client. The form sends a state, never a toggle."""

    runs = (SET_AGENT_BLOCK, REMOVE_AGENT)

    def post(self, request):
        client_id = request.POST.get("client_id", "")
        if "removed" in request.POST:
            if request.POST["removed"] != "1" or "blocked" in request.POST or not client_id:
                return HttpResponseBadRequest("removed must be 1, for a client_id")
            result = execute_posted(request, REMOVE_AGENT, {}, target=client_id)
        else:
            requested = request.POST.get("blocked")
            if requested not in {"0", "1"} or not client_id:
                return HttpResponseBadRequest("blocked must be 0 or 1, for a client_id")
            result = execute_posted(request, SET_AGENT_BLOCK, {"blocked": requested == "1"}, target=client_id)
        if not result["ok"]:
            return refusal_response(result)
        return redirect(safe_next(request, fallback=reverse("agent_policy")))


class AgentDeviceView(View):
    """Approve or block one device an agent called from. The form sends a state, never a toggle."""

    runs = (APPROVE_AGENT_DEVICE, BLOCK_AGENT_DEVICE)

    # Each control's field, and the command that sets it.
    SETS: ClassVar[dict[str, str]] = {"approved": APPROVE_AGENT_DEVICE, "blocked": BLOCK_AGENT_DEVICE}

    def post(self, request):
        device = request.POST.get("device", "")
        asked = [(field, request.POST[field]) for field in self.SETS if field in request.POST]
        if len(asked) != 1 or asked[0][1] not in {"0", "1"} or not device:
            return HttpResponseBadRequest("one of approved or blocked, 0 or 1, for a device")
        ((field, requested),) = asked
        result = execute_posted(request, self.SETS[field], {field: requested == "1"}, target=device)
        if not result["ok"]:
            return refusal_response(result)
        return redirect(safe_next(request, fallback=reverse("agent_policy")))


def own_device_form(*args, **kwargs):
    """The device command's own form: the client is its target, and
    registering is its switch's on side."""

    return command_form_class(command_spec(SET_OWN_DEVICE))(*args, auto_id="device-%s", **kwargs)


class OwnDeviceView(View):
    """Register or remove one of the signed-in person's own devices. The form sends a state."""

    runs = (SET_OWN_DEVICE,)

    def post(self, request):
        form = own_device_form(request.POST)
        if not form.is_valid():
            return HttpResponseBadRequest("registered must be true or false, for a client")
        result = execute_posted(request, SET_OWN_DEVICE, form.command_payload, target=form.cleaned_data["__target"])
        # Said beside the form it came from, which keeps what was typed.
        refused(request, result)
        return redirect(safe_next(request, fallback=reverse("agent_policy")))


def _set(
    command: str, state: str, target: dict[str, str], field: str, value: str, *, primary: bool = False
) -> PageAction | None:
    """A row's control that sets one ``field`` of the record ``target``
    names, which travels in the body since its identifier may be any string."""

    return PageAction.post(command, sends={field: value, **target}, variant=state, primary=primary)


def _offered(*actions: PageAction | None) -> tuple[PageAction, ...]:
    return tuple(action for action in actions if action is not None)


def access_action(paused: bool) -> PageAction | None:
    """The one control that pauses every agent, or resumes them while paused."""

    if paused:
        return PageAction.post(SET_AGENT_ACCESS, sends={"paused": "0"}, variant="off", primary=True)
    return PageAction.post(SET_AGENT_ACCESS, sends={"paused": "1"}, variant="on")


def agent_actions(standing: agent_activity.AgentStanding, here: str) -> tuple[PageAction, ...]:
    """What may be done to one agent from its row: let it back in, or block or
    remove it. Removal never lifts a block, so a blocked agent offers only that."""

    target = {"client_id": standing.subject, "next": here}
    if standing.identity.blocked_at:
        return _offered(_set(SET_AGENT_BLOCK, "off", target, "blocked", "0", primary=True))
    return _offered(
        _set(SET_AGENT_BLOCK, "on", target, "blocked", "1"),
        _set(REMOVE_AGENT, "", target, "removed", "1"),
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
    target = {"device": str(record.pk), "next": f"{here}#{device.anchor}"}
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


def own_device_actions(device, here: str) -> tuple[PageAction, ...]:
    """Removing one of the signed-in person's own devices, from its row."""

    target = {"__target": device.client_id, "next": here}
    return _offered(_set(SET_OWN_DEVICE, "off", target, "registered", "false"))


class ThemeView(View):
    """Choose system, light or dark. The form sends a choice, never a toggle."""

    runs = (SET_THEME,)

    def post(self, request):
        result = execute_posted(request, SET_THEME, {"theme": request.POST.get("theme", "")})
        if not result["ok"]:
            return refusal_response(result)
        return redirect(safe_next(request, fallback=reverse("dashboard")))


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


class AgentPolicyView(PageMixin, TemplateView):
    """Capability policy. Reads from matrix(), writes through the ``agent.policy.set`` capability."""

    template_name = "core/agent_policy.html"
    page_title = "Agents"
    runs = (capability_policy.SET_POLICY,)
    # The part that says what an agent finds at the MCP endpoint. Asking the
    # server takes its SDK into the process, so it is read only when somebody
    # opens it, or asks for it by address without script.
    ENDPOINT_PART = "mcp_endpoint"
    # The rules left at the default: one select per action and column, most of
    # the page, so drawn only when somebody opens them. The form posts only the
    # rules drawn, and a rule not posted is left as it holds.
    EVERY_PART = "every_rule"

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        part = fragments.requested(self.request)
        # The endpoint is read for its own part, or for the whole page asked
        # with it open; another part asked at that address draws without it.
        if part == self.ENDPOINT_PART or (not part and "endpoint" in self.request.GET):
            context["endpoint"] = endpoint = listing.endpoint()
            context["endpoint_read"] = True
            context["offers"] = agent_tables.offers(endpoint) if endpoint else None
        if part == self.ENDPOINT_PART:
            return context
        # The rules are drawn as a form only for whoever may save them, and
        # read as they hold for anyone else.
        context.update(self._rules(settable=runs_here(capability_policy.SET_POLICY)))
        context["every_read"] = part == self.EVERY_PART or "all" in self.request.GET
        if part == self.EVERY_PART:
            return context
        context["standings"] = standings = agent_activity.standings(self.request.user)
        # Each row with what may be done to it, which returns to this view.
        here = self.request.get_full_path()
        context["agents"] = agent_tables.agents([(standing, agent_actions(standing, here)) for standing in standings])
        prompts = [(prompt, device_actions(prompt.device, here)) for prompt in agent_activity.prompts(standings)]
        context["prompts"] = agent_tables.prompts(prompts) if prompts else None
        # The steps for adding an agent start open until one has connected.
        context["setup_open"] = not standings
        device_groups = [
            (standing, [(device, device_actions(device, here)) for device in standing.devices])
            for standing in standings
            if standing.devices
        ]
        context["device_groups"] = agent_tables.devices(device_groups) if device_groups else None
        context["recent_days"] = agent_activity.RECENT.days
        # Each client's latest events, drawn as the audit log draws its rows,
        # once however many people signed it in: an audit row names the client.
        by_client = {standing.identity.client_id: standing.activity for standing in standings}
        context["agent_entries"] = tuple(
            history.HistoryGroup(tuple(history.entries(list(activity.latest))), client)
            for client, activity in by_client.items()
            if activity.latest
        )
        context["refused_count"] = sum(activity.refused for activity in by_client.values())
        context["offered"] = len(agent_grantable())
        context["client_setup"] = agent_activity.CLIENT_SETUP
        context["placement"] = agent_devices.placement_posture()
        own = [(device, own_device_actions(device, here)) for device in devices_of(self.request.user)]
        context["devices"] = agent_tables.own_devices(own)
        context["access_action"] = access_action(agent_access.agents_paused())
        if runs_here(SET_OWN_DEVICE):
            context["device_form"] = own_device_form(initial={"next": here})
            context["device_choices"] = (("true", command_spec(SET_OWN_DEVICE).words("on")),)
        if context["rules_settable"]:
            # The rules post as the selects their cells draw, so the form holds
            # no field: it carries what was wrong with a save, said over the tables.
            context.setdefault("form", forms.Form())
        context["awaiting_count"] = len(awaiting_ids())
        return context

    @staticmethod
    def _rules(*, settable: bool) -> dict:
        """The policy form's tables and what their headings say."""

        current = capability_policy.rules()
        columns, groups = capability_policy.matrix(current)
        # Nearly every rule is at its default, so the page opens on the ones
        # that are not, and the rest fold under their own heading.
        changed, defaults = capability_policy.split_by_default(groups)
        return {
            "rule_count": len(current),
            "rules_settable": settable,
            "changed_rules": capability_policy.table("Rules", columns, changed, settable=settable) if changed else None,
            "default_rules": capability_policy.table("Defaults", columns, defaults, settable=settable)
            if defaults
            else None,
        }

    def post(self, request):
        form = forms.Form(request.POST)
        form.is_valid()
        result = execute_posted(
            request, capability_policy.SET_POLICY, {"rules": capability_policy.submitted_rules(request.POST)}
        )
        if refusal := refused(request, result, form=form):
            return self.render_to_response(self.get_context_data(form=form), status=refusal.status)
        # A rule that could not change is said over the tables, drawn as they
        # now hold, beside the ones that did.
        if problems := result["problems"]:
            for problem in problems:
                form.add_error(None, problem)
            return self.render_to_response(self.get_context_data(form=form), status=400)
        return redirect("agent_policy")


# Each group of places a search finds, by its key, with its heading, in the
# order the page draws them.
DISCOVERY_GROUPS = {
    "estate": "Machines, services and domains",
    "resources": "Pages",
    "commands": "Commands",
    "connections": "Connections",
    "views": "Map views",
    "checks": "Checks",
}
# What an empty search page offers to start from, each a section whose id is
# its key: what to do, then where to go.
STARTING_GROUPS = ("commands", "resources")
# The palette's order: what to do leads what to read.
PALETTE_GROUPS = ("estate", "commands", "resources", "connections", "views", "checks")
# What a search scope's name may hold besides what a fragment id does.
SCOPE_ID = re.compile(r"[^a-z0-9-]+")


class SearchView(PageMixin, TemplateView):
    template_name = "search.html"
    page_title = "Search"
    result_limit = 8
    palette_search_limit = 3
    palette_search_total_limit = 12
    palette_result_limit = 25
    palette_group_limit = 5
    palette_scope_priority: ClassVar[dict[str, int]] = {
        "infrastructure": 0,
        "projects": 1,
        "content": 2,
        "documentation": 3,
        "assets": 4,
        "expenses": 5,
        "receipts": 6,
        "audit": 100,
    }

    def _palette_groups(self, discovery, q):
        remaining = self.palette_result_limit
        # A group shares the list with the others only once something is asked.
        group_limit = self.palette_group_limit if q else remaining
        groups = []
        for key in PALETTE_GROUPS:
            label = DISCOVERY_GROUPS[key]
            items = tuple(item for item in discovery[key] if item.url)[: min(group_limit, remaining)]
            if items:
                groups.append({"key": key, "label": label, "items": items})
                remaining -= len(items)
            if not remaining:
                break
        return groups

    def _palette_search_groups(self, groups):
        remaining = self.palette_search_total_limit
        visible = []
        ordered = sorted(
            groups,
            key=lambda group: self.palette_scope_priority.get(group["scope"], 20),
        )
        for group in ordered:
            items = tuple(group["items"][:remaining])
            if items:
                visible.append({**group, "items": items})
                remaining -= len(items)
            if not remaining:
                break
        return visible

    @staticmethod
    def _discovery_sections(discovery) -> list[dict]:
        """The places a search found, a section of rows per group that has
        any: the name a person knows each by, one line of what it is, and at
        most a word of state. A page's name says what it is, so it has no
        line."""

        return [
            {
                "id": key,
                "label": label,
                "rows": [
                    ListRow(
                        RowTitle(item.label, item.url),
                        detail="" if key == "resources" else item.summary,
                        chips=tuple(badge for badge in item.badges if badge),
                    )
                    for item in discovery[key]
                ],
            }
            for key, label in DISCOVERY_GROUPS.items()
            if discovery[key]
        ]

    @staticmethod
    def _result_sections(q: str, groups: list[dict], contacts: list) -> list[dict]:
        """The page's results, a section of record rows per group that found
        something, the messages last; each section's id is a fragment the
        navigation over them links."""

        # An audit entry has no page of its own: its row opens the log at the
        # same search.
        audit = with_query(reverse("core:audit_list"), {"q": q})
        sections = [
            {
                "id": f"scope-{SCOPE_ID.sub('-', group['scope'].lower()).strip('-')}",
                "label": group["label"],
                "rows": [
                    ListRow(
                        RowTitle(item["title"], item["url"] or audit),
                        detail=item["badge"],
                        meta=item["repeated"],
                        at=item["timestamp"],
                        snippet=tuple(item["snippet"]),
                    )
                    for item in group["items"]
                ],
            }
            for group in groups
            if group["count"]
        ]
        if contacts:
            sections.append(
                {
                    "id": "scope-contacts",
                    "label": "Messages",
                    "rows": [
                        ListRow(
                            entity_link(Kind.MESSAGE, str(item["id"]), label=item["name"]),
                            detail=capfirst(item.get("status") or ""),
                            at=moment(item.get("created_at")),
                        )
                        for item in contacts
                    ],
                    "more_label": "Search messages",
                    "more_url": with_query(reverse("contacts:list"), {"q": q}),
                }
            )
        return sections

    @override
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        q = self.request.GET.get("q", "").strip()
        groups: list[dict] = []
        contacts: list = []
        total = 0
        principal = web_principal(self.request.user)
        palette_request = fragments.requested(self.request) == "palette"
        # One scope, so records search and discovery share the machine and
        # connection reads they both make.
        with projection_scope():
            # With nothing asked, the palette opens on where to go, every page
            # as declared, and the page on every command beside them.
            if q:
                discovery = command_center(q, principal=principal, include_live_connections=True)
            else:
                every = command_center(q, principal=principal)
                starts = ("resources",) if palette_request else STARTING_GROUPS
                discovery = {**dict.fromkeys(DISCOVERY_GROUPS, ()), **{key: every[key] for key in starts}}
            if q and (not palette_request or len(q) >= 2):
                outcome = global_search(
                    q,
                    principal=principal,
                    limit_per_scope=(self.palette_search_limit if palette_request else self.result_limit),
                    found=frozenset(item.url for item in discovery["estate"]),
                )
                groups = outcome["groups"]
                total = outcome["total"]
                if not palette_request:
                    contacts = inbox.search(q, limit=self.result_limit)
                    total += len(contacts)
        # A page to go to: a resource with no page of its own is the API's.
        discovery = {
            **discovery,
            "resources": tuple(item for item in discovery["resources"] if item.url),
        }
        palette_groups = self._palette_groups(discovery, q)
        palette_search_groups = self._palette_search_groups(groups)
        palette_search_count = sum(len(group["items"]) for group in palette_search_groups)
        discovery_total = sum(len(discovery[key]) for key in discovery) if q else 0
        sections = [] if palette_request else self._result_sections(q, groups, contacts)
        ctx.update(
            q=q,
            search_query=q,
            groups=groups,
            result_sections=sections,
            # A way to each group of results, over them, once there are two.
            result_navigation=(
                PageNavigation(
                    tuple(PageSection(section["id"], section["label"]) for section in sections),
                    label="Result groups",
                )
                if len(sections) > 1
                else None
            ),
            discovery_sections=[] if palette_request else self._discovery_sections(discovery),
            # The estate leads, above records and the audit log.
            palette_estate=[group for group in palette_groups if group["key"] == "estate"],
            palette_groups=[group for group in palette_groups if group["key"] != "estate"],
            palette_search_groups=palette_search_groups,
            palette_count=(sum(len(group["items"]) for group in palette_groups) + palette_search_count),
            # Every match the page or the palette shows a part of, counted once.
            match_total=discovery_total + total,
            palette_result_limit=self.palette_result_limit,
        )
        return ctx


class ApprovalEntryView(View):
    """A stable link to a held request's audit entry.

    Read under the audit log's capability, so whether an entry exists is
    told only to somebody who may read the entry.
    """

    required_capability = Capability.READ_AUDIT_LOG

    def get(self, _request, approval_id):
        event = entry_event(approval_id)
        if event is None:
            return redirect(f"{reverse('core:audit_list')}?awaiting=1")
        return redirect("core:audit_detail", pk=event.pk)


class ConnectionPageView(PageMixin, TemplateView):
    """Why this request was allowed to arrive, layer by layer.

    A page rather than only a dialog, for the same reason every other dialog
    here has one behind it: the panel is an enhancement, and the answer has to
    exist for somebody who followed the link with script off, or who wants to
    send it to themselves.
    """

    template_name = "core/connection.html"
    page_title = "Your connection"
    page_lede = "How this browser reaches HQ, and each check on the way."

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Provider observations are cached facts. The request explanation may
        # derive from them, but opening the panel never probes NPM or handles a
        # credential.
        found = request_path(self.request)
        context["request_path"] = found
        context["connection"] = found.connection
        context["posture"] = estate_posture(connection_catalog(principal=web_principal(self.request.user)))
        context["posture_guide"] = posture_guide()
        context["tables"] = connection_tables.panel(found)
        # Whoever opened the panel is looking at these readings now, so it
        # asks for those that are due once it is showing.
        context["ask_readings"] = worth_asking("page", "connection")
        return context


class HQView(PageMixin, TemplateView):
    """HQ as a subject, the way a machine's page presents a machine: what it
    runs, where, how it is doing, what it can see and what is wrong with it.
    Everything on it is the ``hq`` resource's one projection."""

    template_name = "core/hq.html"
    # As the nav names it; the site's own name is HQ's to say on the page.
    page_title = "HQ"

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["hq"] = hq_context(self.request, principal=web_principal(self.request.user))
        context["page_aside"] = "core/_hq_status.html"
        return context


class DesignView(PageMixin, TemplateView):
    """Every shared part HQ draws its pages from, as the component catalog
    fills each with example data: read-only, the same for every reader."""

    template_name = "core/design.html"
    page_title = "Design"

    @override
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["gallery"] = design_gallery.markup()
        return context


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
    return {"lookup": PageAction.post(LOOK_UP_ADDRESS, sends={"address": address}, variant=mode)}


class PublicAddressView(View):
    """What the public internet says about one address, as a fragment.

    A GET serves what HQ already holds and asks no one. A POST runs the
    `lookup.address.read` capability, which stores what it finds.
    """

    template_name = "core/_public_address.html"
    runs = ((LOOK_UP_ADDRESS, FIRST), (LOOK_UP_ADDRESS, AGAIN))

    def get(self, request):
        address = request.GET.get("address", "")
        context = {"address": address, "reading": None}
        principal = web_principal(request.user)
        try:
            context["reading"] = stored_address(address, principal=principal)
        except Exception as error:  # noqa: BLE001 - every failure is said in the one refusal shape, a denial recorded
            recorded = principal if ADDRESS_DENIALS.admits(actor=principal.actor, capability=LOOK_UP_ADDRESS) else None
            context["failure"] = refusal_of(error, name=LOOK_UP_ADDRESS, principal=recorded).message
        return render(request, self.template_name, context | lookup_action(address, context["reading"]))

    def post(self, request):
        if request.headers.get("X-Requested-With") != "XMLHttpRequest":
            return redirect("connection")
        address = request.POST.get("address", "")
        result = execute_posted(request, LOOK_UP_ADDRESS, {"address": address, "refresh": True})
        context = {"address": address, "reading": result if result["ok"] else None}
        if not result["ok"]:
            context["failure"] = refusal_of(result).message
        return render(request, self.template_name, context | lookup_action(address, context["reading"]))
