"""Declaring a resource: the generated create-and-edit form, adoption, and uploaded certificate material."""

import json
import logging
from functools import cached_property
from typing import get_origin, override

from django.http import Http404
from django.shortcuts import get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import FormView, TemplateView

from hq.platform.application.adoption import ADOPT, ADOPT_SERVICE
from hq.platform.application.asks import APPLIES_SHORTLY
from hq.platform.application.certificates import UPLOAD
from hq.platform.application.display_words import Code
from hq.platform.application.entity_links import kind_label, page_url, record_name
from hq.platform.application.infrastructure import AUTHORED_KINDS, resolved_spec, suggest_key
from hq.platform.application.labels import SAVE_CHANGES, adding, lower_first
from hq.platform.application.naming import name_context
from hq.platform.application.page_body import Form, Notice, Section
from hq.platform.application.page_reads import here
from hq.platform.application.pages import PageMixin
from hq.platform.application.provider_forms import (
    CertificateUploadForm,
    ResourceIdentityForm,
    spec_form_class,
)
from hq.platform.application.references import Kind
from hq.platform.application.resource_capabilities import CREATE_CAPABILITY
from hq.platform.application.routes import reverse
from hq.platform.application.security import safe_next
from hq.platform.application.short_lists import short_list
from hq.platform.application.tables import Cell, Fact, codes
from hq.platform.application.tone import Phrase, Tone
from hq.platform.application.url_query import with_query
from hq.platform.core import secrets
from hq.platform.core.writes import CapabilityCommandMixin, CommandPress

from .models import ManagedResource, OperationRequest
from .provider_spec import NameContext, expiry_phrase
from .providers import (
    PROVIDERS,
    controller_action_policy,
    describe_providers,
    read_spec,
    spec_withheld,
)

logger = logging.getLogger("severino.providers")


class ResourceKindView(PageMixin, TemplateView):
    """What can be added, from the provider registry, so a provider added to
    it is listed by its own name and description."""

    page_title = "What do you want to add?"
    page_lede = "HQ creates it and keeps it the way you set it."
    page_trail = (("All records", reverse_lazy("control_plane:list")),)

    @override
    def body(self):
        # Only the kinds that stand on their own. One that declares a surface
        # of its own is created from there, where the context it needs is
        # already established.
        return (
            short_list(
                "Things to add",
                (
                    (
                        Cell(
                            provider["label"],
                            with_query(reverse("control_plane:create"), {"kind": provider["kind"]}),
                        ).beside(
                            provider["summary"],
                            Phrase("Visible on the internet", Tone.ATTENTION) if provider["public_effect"] else None,
                        ),
                    )
                    for provider in describe_providers()["providers"]
                    if not provider["created_from"] and here((provider["kind"],))
                ),
            ),
        )


class ResourceFormView(PageMixin, CapabilityCommandMixin, FormView):
    """Declare or amend one resource, on a form its provider generates.

    The write is the ``infrastructure.resource.create`` or ``.update``
    capability the API and the MCP run, so its authority, validation and audit
    are theirs. This view supplies a form and a redirect and decides nothing
    else. A kind that needs material (a certificate's files) goes on from its
    create to the page that takes them.
    """

    page_trail = (("All records", reverse_lazy("control_plane:list")),)
    # The one its route runs (``urls``): the create on a new record's, the
    # update on an existing one's.
    submits = CREATE_CAPABILITY

    @cached_property
    def resource(self) -> ManagedResource | None:
        key = self.kwargs.get("key")
        resource = get_object_or_404(ManagedResource, key=key) if key else None
        # A withheld kind's form would print its spec; its own page changes
        # it. A kind with nothing an edit can change has no edit.
        if resource is not None and (spec_withheld(resource.kind) or not PROVIDERS[resource.kind].editable):
            raise Http404
        return resource

    @cached_property
    def kind(self) -> str:
        if self.resource:
            return self.resource.kind
        kind = self.request.GET.get("kind", "")
        # A new record is only ever of a kind authored here.
        if kind in PROVIDERS and kind not in AUTHORED_KINDS:
            raise Http404
        return kind

    @override
    def get(self, request, *args, **kwargs):
        if self.kind in PROVIDERS:
            return super().get(request, *args, **kwargs)
        return ResourceKindView.as_view()(request)

    @override
    def post(self, request, *args, **kwargs):
        if self.kind not in PROVIDERS:
            raise Http404("Unknown type of record.")
        return super().post(request, *args, **kwargs)

    @override
    def get_form_class(self):
        # The form is built knowing which name it is about, so its menus can
        # offer what suits that name rather than everything that exists.
        spec = spec_form_class(
            self.kind, lock_identity=bool(self.resource), context=_form_context(self.request, self.resource)
        )
        # What HQ calls an existing resource and whether it reconciles, asked
        # only when editing.
        return type(spec.__name__, (spec, ResourceIdentityForm), {}) if self.resource else spec

    @override
    def get_initial(self):
        # The same starting point on a first drawing and a post, so a value it
        # showed as held is one the form accepts back unchanged.
        initial = dict(_initial_spec(self.request, self.kind, self.resource) or {})
        if self.resource:
            initial |= {"enabled": self.resource.enabled, "expected_updated_at": self.resource.updated_at.isoformat()}
        return initial

    @override
    def target(self):
        return self.resource.key if self.resource else None

    @override
    def payload(self, form):
        resource = self.resource
        return {
            # The identifier is never asked for again once a resource
            # exists, so an edit keeps the one it has.
            "key": resource.key if resource else _derived_key(self.kind, form.spec),
            "kind": self.kind,
            "spec": form.spec,
            # A thing being created is a thing you want applied.
            "enabled": form.cleaned_data["enabled"] if resource else True,
        }

    @override
    def went_to(self, answer):
        if not answer["ok"]:
            return super().went_to(answer)
        saved = answer["resource"]["key"]
        # The declaration needs its material to work, so making one goes on
        # to the page that takes it.
        if self.resource is None and PROVIDERS[self.kind].material_capability:
            return reverse("control_plane:upload_certificate", kwargs={"key": saved})
        # Back where the operator was working. Publishing a service takes
        # two or three declarations, and landing on each one's own page
        # after saving would make the next step a navigation problem.
        return _after_save(self.request, self.kind, self.resource, saved)

    @property
    def verb(self) -> str:
        return SAVE_CHANGES if self.resource else adding(lower_first(kind_label(self.kind)))

    @override
    def get_page_title(self):
        held = self.resource
        return f"Edit {record_name(held.kind, held.spec, held.key)}" if held else self.verb

    @override
    def body(self):
        return (
            Form(
                self.form,
                self.verb,
                cancel=_cancel_url(self.request, self.kind, self.resource),
                fields="control_plane/_resource_fields.html",
                note=_apply_note(self.kind),
            ),
        )


def _apply_note(kind: str) -> str:
    """What actually happens after saving, which is not the same for every kind.

    Most resources are applied at the provider soon after. A kind
    whose actions are locked is not: a domain declaration records what HQ is
    responsible for and changes nothing. The capability registry's own reason
    is the honest answer, and it is written once, there.
    """

    applies, explanation = controller_action_policy(kind, OperationRequest.Action.RECONCILE)
    if applies:
        return APPLIES_SHORTLY
    return explanation


def _after_save(request, kind: str, resource, saved: str) -> str:
    """Where saving lands: back at whatever this was being added to.

    Same rule as Cancel, and for the same reason: the surface an operator came
    from is the one that knows what is still missing.
    """

    returning = _return_to(request)
    if returning:
        return returning
    if resource is None:
        origin = _cancel_url(request, kind, None)
        if origin != reverse("control_plane:list"):
            return origin
    return page_url(Kind.RESOURCE, saved)


def _return_to(request) -> str:
    """The page that sent the operator here, if it said so and is ours.

    A form is reached from wherever the thing appears (a service, a domain, a
    list), so the origin is carried explicitly rather than read from Referer, which
    is absent, stale or forged too often to navigate by, and checked, since an
    unvalidated redirect target from a query string is an open redirect.
    """

    return safe_next(request)


def _cancel_url(request, kind: str, resource) -> str:
    """Where "Cancel" belongs: back where the operator came from.

    The page that linked here wins, because it is the only one that actually
    knows. Failing that, editing returns to the resource and creating returns
    to the surface the provider says offered it, so a record added from a
    domain goes back to that domain rather than to the resource registry.
    """

    returning = _return_to(request)
    if returning:
        return returning
    if resource:
        return page_url(Kind.RESOURCE, resource.key)
    if PROVIDERS[kind].created_from == "zone":
        zone = request.GET.get("zone", "").strip()
        if zone:
            return page_url(Kind.ZONE, zone)
        return reverse("zones:index")
    service = page_url(Kind.SERVICE, request.GET.get("hostname", "").strip())
    if service:
        return service
    return reverse("control_plane:list")


def _derived_spec(resource) -> dict:
    """Spec values another source still supplies, so a form can show them.

    Only fields the declaration has left empty: anything authored already wins,
    and nothing here can quietly replace an operator's answer.
    """

    try:
        resolved = resolved_spec(resource)
    except Exception:  # a form must render without the topology
        logger.exception(
            "%s could not be resolved for its form.", resource.key, extra={"event": "providers.resolve.failed"}
        )
        return {}
    fields = PROVIDERS[resource.kind].spec_type.model_fields
    return {name: value for name, value in resolved.items() if name in fields and value not in (None, "", [], ())}


def _initial_spec(request, kind: str, resource) -> dict | None:
    """What the form says before anybody types in it.

    Editing starts from the declaration, creating from nothing, and both take
    query parameters the page the operator came from names spec fields with
    (a service page knows the hostname, a finding's press the check it marks
    intended); an object field's is a JSON object laid over what it holds.
    Only the model's own fields are taken, so the URL cannot add a value the
    spec has no place for, and a provider joins this flow by having the field.
    """

    # A field the declaration leaves blank because something else still
    # answers it is shown holding that answer, so the form states what is
    # true rather than an empty box beside a page saying otherwise. Saving
    # writes it in, which is how a derived value becomes an authored one,
    # the same adoption every record goes through, and equally a no-op the
    # first time.
    initial: dict = {**_derived_spec(resource), **resource.spec} if resource else {}
    provider = PROVIDERS[kind]
    hostname = request.GET.get("hostname", "").strip()
    if not resource and provider.seed and hostname:
        initial.update(provider.seed(name_context(hostname)))
    for name, field in provider.spec_type.model_fields.items():
        shape = get_origin(field.annotation)
        if shape is list:
            values = [item.strip() for item in request.GET.getlist(name) if item.strip()]
            if values:
                initial[name] = values
        elif shape is dict:
            if isinstance(asked := _json_object(request.GET.get(name, "")), dict):
                initial[name] = {**(initial.get(name) or {}), **asked}
        elif value := request.GET.get(name, "").strip():
            initial[name] = value
    return initial or None


def _json_object(text: str) -> object:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def _form_context(request, resource) -> NameContext:
    """What HQ knows about the name this form is about.

    On create the name arrives in the query string, the same way every other
    seeded value does. On edit it is read back out of the resource through its
    own provider, because a form has to keep offering whatever the record
    already holds: a menu that cannot describe an existing value tells the
    operator their unmodified record is invalid.
    """

    hostname = request.GET.get("hostname", "").strip()
    if not hostname and resource is not None:
        provider = PROVIDERS.get(resource.kind)
        if provider is not None and (hostnames := provider.hostnames) is not None:
            first = read_spec(resource.kind, resource.spec, lambda spec: next(iter(hostnames(spec)), ""))
            hostname = first or ""
    return name_context(hostname)


def _derived_key(kind: str, spec: dict) -> str:
    """A name for a declaration the operator did not want to name.

    The provider says what its own records should be called, and the same
    function answers here, at adoption, and during onboarding.
    """

    return suggest_key(kind, spec)


class AdoptView(CommandPress):
    """Bring something the provider already holds under HQ's management.

    One click, no form. The spec is read back out of the live record, so the
    declaration starts equal to the world and the first reconciliation changes
    nothing, which is the only reason adopting is safe to do without asking
    the operator to confirm every field first.
    """

    submits = ADOPT_SERVICE
    success_url_name = "control_plane:services"

    def went_to(self, answer):
        return page_url(Kind.SERVICE, answer["hostname"]) if answer["ok"] else super().went_to(answer)


class CertificateUploadView(PageMixin, CapabilityCommandMixin, FormView):
    """Take a certificate generated elsewhere and hold it for installation."""

    page_trail = (("All records", reverse_lazy("control_plane:list")),)
    form_class = CertificateUploadForm
    submits = UPLOAD
    target_argument = "key"
    success_url_name = "control_plane:detail"
    page_lede = (
        "A certificate and key issued by your offline CA. HQ installs it "
        "wherever this certificate is used and keeps it for reuse."
    )

    @cached_property
    def resource(self) -> ManagedResource:
        return get_object_or_404(ManagedResource, key=self.kwargs["key"])

    @override
    def get_page_title(self):
        return f"Certificate for {self.resource.key}"

    @override
    def body(self):
        held = getattr(self.resource, "material", None)
        return (
            Section(
                "Current certificate",
                (
                    (
                        Fact("Covers", codes(held.domains)),
                        Fact("Expiry", expiry_phrase(held.not_after)),
                        Fact("Fingerprint", Code(f"{held.fingerprint_sha256[:16]}…")),
                    ),
                    Cell("Uploading again replaces it. The key is never shown.", muted=True),
                ),
            )
            if held
            else None,
            Form(self.form, "Upload", cancel=self.resource.get_absolute_url())
            if secrets.sealing_available()
            # A private key is never kept in the clear because a setting is missing.
            else Notice(
                "Can't take a private key",
                "HQ has no sealing key from its controller. A release of HQ's host gives it one.",
                tone="error",
            ),
        )


class AdoptRecordView(CommandPress):
    """Take on one record a sweep found, identified by what makes it that record.

    Separate from adopting a service, which is a hostname, because some records
    have none: a container answers wherever its ports are pointed. The spec is read
    back out of the sweep, not posted, so the first reconciliation changes nothing.
    """

    submits = ADOPT
    success_url_name = "control_plane:list"
