"""The one question that starts publishing a service, the two policies a
domain's mail page publishes, and a machine's identity."""

from collections.abc import Mapping
from typing import ClassVar

from django import forms

from hq.platform.application.asks import APPLIES_SHORTLY
from hq.platform.application.forms import ChoiceCards, FieldWords, ListField, ReadAt, SuffixedInput
from hq.platform.application.mail_policy import (
    DMARC_LABEL,
    DMARC_TAGS,
    SPF_DEFAULTS,
    SPF_LOOKUP_LIMIT,
    PolicyTag,
    SpfPolicy,
    SpfTerm,
    compose_dmarc,
    compose_spf,
    parse_spf,
)
from hq.platform.application.printable import format_html
from hq.platform.application.ui import counted

from .names import is_hostname, normalized_hostname


class ServiceStartForm(forms.Form):
    """The name a service answers at: the one thing HQ cannot work out."""

    hostname = forms.CharField(
        label="Hostname",
        widget=forms.TextInput(
            attrs={
                "spellcheck": "false",
                "autocapitalize": "none",
                "autocorrect": "off",
                "autofocus": True,
                "placeholder": "app.example.com",
            }
        ),
    )

    def clean_hostname(self) -> str:
        if not is_hostname(hostname := self.cleaned_data["hostname"]):
            raise forms.ValidationError("Enter a hostname, like app.example.com.")
        return normalized_hostname(hostname)


class MailPolicyForm(forms.Form):
    """One of the mail page's policies, each posting only its own record.

    Both stand on one page, so each names its own ids, and ``section`` says
    which was sent.
    """

    # The section the page posts it as, the record it publishes, the label
    # its name holds under the domain's, and its verb.
    SECTION: ClassVar[str]
    record: ClassVar[str]
    under: ClassVar[str]
    verb: ClassVar[str]

    section = forms.CharField(widget=forms.HiddenInput)
    expected_updated_at = ReadAt()

    def __init__(self, data=None, **kwargs):
        super().__init__(data, auto_id=f"{self.SECTION}-%s", **kwargs)
        self.fields["section"].initial = self.SECTION

    @property
    def note(self) -> str:
        return f"Saving publishes the {self.record} record. {APPLIES_SHORTLY}"

    def record_name(self, zone: str) -> str:
        """The name its record is published at in ``zone``."""

        return f"{self.under}{zone}"

    def published(self) -> str:
        """The record the cleaned form publishes as."""

        raise NotImplementedError


class MailSendersForm(MailPolicyForm):
    """Who may send as a domain (SPF): its senders, one rule a row, and what
    happens to every sender it does not list."""

    SECTION = "spf"
    record = "SPF"
    under = ""
    verb = "Save senders"

    rule = ListField(label="Allowed senders", required=False)
    default = forms.ChoiceField(
        label="All other senders",
        choices=[(choice.value, choice.label) for choice in SPF_DEFAULTS],
        widget=ChoiceCards(described={choice.value: choice.consequence for choice in SPF_DEFAULTS}),
    )

    def __init__(self, *args, policy: SpfPolicy, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["rule"].initial = [term.rule for term in policy.senders]
        self.fields["rule"].help_text = format_html(
            "Usually <code>include:</code> plus a mail service that sends for you. Each one costs a DNS lookup."
            " Receivers ignore SPF past {}. This record uses {} of {}.",
            counted(SPF_LOOKUP_LIMIT, "lookup"),
            policy.lookups,
            SPF_LOOKUP_LIMIT,
        )
        # Drawn as it is published, so the form never says what the record does
        # not: one that redirects chooses nothing here, and a choice would void it.
        self.fields["default"].initial = policy.unlisted
        self.fields["default"].required = not policy.redirect
        self.modifiers = policy.modifiers

    def published(self) -> str:
        senders = parse_spf(" ".join([compose_spf(()), *self.cleaned_data["rule"]])).terms
        default = self.cleaned_data["default"]
        return compose_spf((*senders, *([SpfTerm(f"{default}all")] if default else []), *self.modifiers))


def _dmarc_field(tag: PolicyTag) -> forms.Field:
    """The field one tag of ``DMARC_TAGS`` is set through, in its words."""

    said: FieldWords = {"label": tag.label, "help_text": tag.help, "required": tag.required}
    if tag.kind == "choice":
        return forms.ChoiceField(
            choices=[(choice.value, choice.label) for choice in tag.choices],
            widget=ChoiceCards(described={choice.value: choice.consequence for choice in tag.choices}),
            **said,
        )
    if tag.kind == "percent":
        return forms.IntegerField(
            min_value=0, max_value=100, widget=SuffixedInput(suffix="%", attrs={"inputmode": "numeric"}), **said
        )
    return forms.CharField(widget=forms.TextInput(attrs={"spellcheck": "false", "autocapitalize": "off"}), **said)


class MailFailuresForm(MailPolicyForm):
    """What receivers do with mail that fails the checks (DMARC), a field for
    each tag ``DMARC_TAGS`` declares."""

    SECTION = "dmarc"
    record = "DMARC"
    under = DMARC_LABEL
    verb = "Save policy"

    def __init__(self, *args, tags: Mapping[str, str], **kwargs):
        super().__init__(*args, **kwargs)
        self.record_tags = dict(tags)
        for tag in DMARC_TAGS:
            self.fields[tag.id] = _dmarc_field(tag)
            # A tag the record leaves out is still in force at its default,
            # so the field holds that rather than nothing.
            self.fields[tag.id].initial = tag.read(tags) or tag.default

    def published(self) -> str:
        # Unknown tags survive: the record belongs to the operator, and an
        # editor that drops what it does not model deletes policy silently.
        given = {tag.id: self.cleaned_data[tag.id] for tag in DMARC_TAGS}
        return compose_dmarc(
            {**self.record_tags, **{key: "" if value is None else str(value) for key, value in given.items()}}
        )
