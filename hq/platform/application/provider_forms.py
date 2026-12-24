"""A provider's own model is its form.

``control_plane.providers`` declares each provider once, as a pydantic model,
and the API's JSON Schema, the controller's contract, write validation and this
form all derive from it, so a new provider gets a create-and-edit page with
nothing written here. The form is drawn from the published schema as every
command's is (``command_forms.schema_fields``), only renders (``clean`` asks
``validate_spec``) and names no provider.
"""

import logging
from typing import Any, ClassVar, override

from django import forms
from pydantic import ValidationError as SpecError

from hq.domains.control_plane.provider_spec import NameContext, ProviderSpec
from hq.domains.control_plane.providers import PROVIDERS, record_spec, validate_spec

from .certificates import UploadCertificateCommand
from .command_forms import command_fields, holding, schema_fields
from .command_targets import CommandTargetOption
from .describe import meanings
from .facts import last_held
from .forms import ListWidget, ReadAt, mark
from .infrastructure import ManagedResourceCommand
from .input_errors import problem
from .inventory import record_identity
from .labels import capfirst
from .plugins import import_reference
from .ui import ended

logger = logging.getLogger("severino.providers")


# What HQ calls a resource and whether it reconciles, the declare command's own
# field: the one part of a resource that is not the provider's business. No
# identifier: it is the string in the page's address and in every operation and
# audit entry recorded against the resource, so it is derived once and never
# asked about again; the readout above the form shows it.
ResourceIdentityForm = type(
    "ResourceIdentityForm",
    (forms.Form,),
    {**command_fields(ManagedResourceCommand, "enabled"), "expected_updated_at": ReadAt()},
)

# The two files ``cert-gen`` produced, pasted in, as the upload command takes them.
CertificateUploadForm = type(
    "CertificateUploadForm", (forms.Form,), command_fields(UploadCertificateCommand, "fullchain", "private_key")
)


class ProviderSpecForm(forms.Form):
    """Rendered from a provider model, and validated by that same model."""

    provider_kind = ""

    advanced_names: tuple[str, ...] = ()

    # The model's own fields, so the form can tell a default from an answer.
    provider_fields: ClassVar[dict] = {}

    # The fields whose options come from live readings: each holds its value as an option.
    live_names: ClassVar[tuple[str, ...]] = ()

    # The spec's own fields; an edit's form adds what HQ calls the record beside them.
    spec_names: ClassVar[tuple[str, ...]] = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        for name in self.live_names:
            field = self.fields[name]
            if isinstance(field, forms.ChoiceField):
                holding(field, self.initial.get(name, field.initial))

    def _is_routine(self, field) -> bool:
        """Whether this field is still just a default nobody chose.

        A knob is routine while it holds the answer the model would have given
        anyway. Once somebody has set it, it is part of what this resource *is*
        and belongs with the question rather than behind a disclosure.
        """

        if field.name not in self.advanced_names:
            return False
        model_field = self.provider_fields.get(field.name)
        default = model_field.get_default(call_default_factory=True) if model_field is not None else None
        value = self.initial.get(field.name, default)
        if value in (None, "", [], ()):
            return True
        return value == default

    @property
    def primary(self):
        """The question being asked, plus any knob somebody has answered."""

        return [field for field in self._spec if not self._is_routine(field)]

    @property
    def advanced(self):
        """Routine tuning, one disclosure away.

        A certificate asks which certificate; how many days before expiry to
        start renewing is not part of that question. Shown rather than hidden,
        since a default is only a good answer until it is not, and a field that
        has been set comes out from behind the disclosure.
        """

        return [field for field in self._spec if self._is_routine(field)]

    @property
    def identity(self):
        """What HQ calls the record and whether it reconciles, on an edit's form."""

        return [field for field in self if field.name not in self.spec_names]

    @property
    def sent_back(self) -> bool:
        """Whether something it was sent is refused, which a fold must not hide."""

        return self.is_bound and bool(self.errors)

    @property
    def _spec(self):
        return [field for field in self if field.name in self.spec_names]

    # The form decides what the inputs look like, never what is valid: a
    # second implementation of the model's rules would drift from it the day
    # one of them tightened.
    @override
    def clean(self) -> dict[str, Any]:
        super().clean()
        cleaned = self.cleaned_data
        if self.errors:
            return cleaned
        # An omitted optional field is left out entirely rather than sent as
        # None, so the model applies its own default. Sending None asks pydantic
        # to accept a value the annotation forbids, and restating the default
        # here would put it in two places that could disagree.
        payload = {name: cleaned[name] for name in self.spec_names if cleaned.get(name) is not None}
        payload |= _words(self.provider_kind, payload, dict(self.initial))
        try:
            self.spec = validate_spec(self.provider_kind, payload)
        except (KeyError, TypeError, ValueError) as exc:
            for name, message in _reported(exc):
                self.add_error(name if name in self.fields else None, message)
        return cleaned


def _words(kind: str, spec: dict[str, Any], held: dict[str, Any]) -> dict[str, Any]:
    """The spec's ``worded_fields``, which the form asks nobody: as the record
    it finds says them, else as the declaration held them, else its identity."""

    provider = PROVIDERS[kind]
    if not provider.worded_fields or provider.record is None:
        return {}
    identity = record_identity(kind, spec)
    read = (record_spec(kind, record) or {} for _snapshot, record in last_held(provider.record))
    found = next((record for record in read if record_identity(kind, record) == identity), held)
    return {name: found.get(name) or " ".join(identity) for name in provider.worded_fields}


def identity_fields(kind: str) -> tuple[str, ...]:
    """The spec fields that decide which record this is at the provider.

    A provider matches its own records by hostname, never by HQ's key (AdGuard
    a rewrite's ``domain``, NPM a host's ``domain_names``), so changing one
    renames the record at the provider on the next pass, and the form warns
    that the old name stops resolving.
    """

    provider = PROVIDERS[kind]
    # A certificate is not found at its provider by a name it carries: it is a
    # lineage HQ issues and re-issues, and editing which names it covers is how
    # that is done, so the rename warning would describe a provider that does
    # not work that way, about an edit that is the point.
    if provider.covers or provider.seed is None:
        return ()
    # ``seed`` already states which fields a hostname decides. Only its keys
    # are read, which is why a sentinel hostname is safe.
    return tuple(provider.seed(NameContext(hostname="hostname.invalid")))


def spec_form_class(
    kind: str,
    *,
    lock_identity: bool = False,
    context: NameContext | None = None,
) -> type[ProviderSpecForm]:
    """Build the form for one provider kind.

    ``lock_identity`` is for editing an existing record (``identity_fields``
    says why). Not cached: building it is cheap, and a cache keyed on kind is
    wrong the moment a test registers a provider, which is how the plug-and-play
    property is proved.
    """

    provider = PROVIDERS[kind]
    context = context or NameContext()
    schema = provider.schema()
    # A live reading (a ``(value, label)`` pair each) is offered as the records it names.
    live = {
        name: tuple(CommandTargetOption(str(value), str(label)) for value, label in options)
        for name, options in _live(provider, provider.choices, context).items()
        if name in schema.get("properties", {})
    }
    fields = schema_fields(schema, offered=live, said=meanings(provider.spec_type))
    for name in provider.worded_fields:
        fields.pop(name, None)
    for name, effect in provider.change_effects:
        if name in fields:
            mark(fields[name], change_effect=effect)

    # Which of the values already in a list field HQ can see for itself. Same
    # late resolution and same swallow as the live choices above: a form that
    # will not render because an annotation could not be looked up is the least
    # useful moment to fail.
    for name, notes in _live(provider, provider.notes).items():
        field = fields.get(name)
        if field is not None and isinstance(field.widget, ListWidget):
            field.widget.notes = notes

    if lock_identity:
        for name in identity_fields(kind):
            if name not in fields:
                continue
            # Editable. The controller is handed what the provider was
            # last seen holding, so it finds the existing record by its old name
            # and updates that one in place: a real rename rather than a
            # second record beside the first. The warning stays because the
            # change reaches a live name; when is the form's apply note.
            fields[name].help_text = "Changing this renames the live record. The old name stops resolving."
    return type(
        f"{provider.spec_type.__name__}Form",
        (ProviderSpecForm,),
        {
            "provider_kind": kind,
            "advanced_names": provider.advanced_fields,
            "provider_fields": dict(provider.spec_type.model_fields),
            "live_names": tuple(live),
            "spec_names": tuple(fields),
            **fields,
        },
    )


def _live(provider: ProviderSpec, reference: str, *args: Any) -> dict[str, Any]:
    """What a provider's live lookup (its ``choices`` or ``notes``) answers, resolved late.

    A failure here must not take the form down: the page is how an operator
    fixes things, and refusing to render it because a lookup failed is the
    least useful moment to fail. An empty answer renders as "nothing to choose
    from yet", which is both true and actionable, and the failure is logged.
    """

    if not reference:
        return {}
    try:
        return import_reference(reference)(*args) or {}
    except Exception:  # a broken lookup must not hide the form
        logger.exception(
            "The live lookup %s of %s failed.", reference, provider.kind, extra={"event": "providers.lookup.failed"}
        )
        return {}


def _reported(exc: Exception) -> tuple[tuple[str, str], ...]:
    """Each failure as a refusal words it (``input_errors.problem``), with the
    field it belongs to: one inside a field (a mapping's key) names its part."""

    if not isinstance(exc, SpecError):
        return (("", str(exc)),)
    reported = []
    for item in exc.errors():
        name = str(next(iter(item["loc"]), ""))
        path, reason = problem(item)
        part = path.removeprefix(name).lstrip(".")
        reported.append((name, ended(f"{part} {reason}" if part else capfirst(reason))))
    return tuple(reported)
