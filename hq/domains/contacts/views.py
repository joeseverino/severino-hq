"""Contact submission review screens.

They read the copy the controller last read (``inbox``) and never reach D1. A
review or a deletion waits for the controller to apply it, the message showing
it as waiting until then, and every change is recorded in the audit log.
"""

from collections.abc import Mapping, Sequence
from dataclasses import replace
from functools import cached_property
from typing import TYPE_CHECKING, Any, override
from urllib.parse import quote

from django import forms
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils.text import Truncator
from django.views.generic import FormView, TemplateView

from hq.domains.contacts.services import DELETE, REVIEW, find_submission
from hq.domains.control_plane.provider_adapters.cloudflare import SubmissionStatus
from hq.platform.application.action_links import Press
from hq.platform.application.asks import WAITING
from hq.platform.application.capabilities import command_spec
from hq.platform.application.command_forms import command_form_class
from hq.platform.application.countries import country_name
from hq.platform.application.entity_links import page_url
from hq.platform.application.freshness import never_read
from hq.platform.application.labels import SAVE_CHANGES, Listed, dotted
from hq.platform.application.moments import moment, when, when_at
from hq.platform.application.page_body import Choice, Confirm, Empty, Filters, Form, Notice, Section, Switch, Words
from hq.platform.application.pages import PageAction, PageMixin, runs_here
from hq.platform.application.quoted import Quoted
from hq.platform.application.record_pages import RecordListMixin, RecordPageMixin
from hq.platform.application.references import Kind
from hq.platform.application.routes import reverse
from hq.platform.application.security import Capability, opened_from
from hq.platform.application.tables import Cell, DataTable, Fact, Field, Row
from hq.platform.application.ui import counted, ended
from hq.platform.application.url_query import with_query
from hq.platform.application.web_addresses import web_url
from hq.platform.core.writes import CapabilityCommandMixin, CommandPress

from . import inbox
from .specs import MARKS, NOT_SPAM

if TYPE_CHECKING:
    from hq.platform.application.command_routes import Runs

GONE = "That message was not found."


def submission_state(submission: Mapping[str, Any]) -> SubmissionStatus | str:
    """A stored message's status as the member its pill is drawn from, unread
    when it has none; a word the table holds that HQ does not know stays a
    word, drawn as words in no tone."""

    status = str(submission.get("status") or SubmissionStatus.UNREAD)
    return SubmissionStatus(status) if status in SubmissionStatus.values else status


def reply_mailto(address: str, subject: str = "Re: your message") -> str:
    """A mailto URL whose address and subject cannot add headers.

    The address comes from a public form: CR and LF are stripped, and it and
    the subject are percent-encoded so `?`, `&` and `%` stay literal.
    """

    address = "".join(ch for ch in str(address or "") if ch not in "\r\n")
    subject = "".join(ch for ch in subject if ch not in "\r\n")
    # A mail client reads a "+" in the subject as itself (RFC 6068), so a space
    # is %20 here, never the "+" a web query encodes it as.
    # ast-grep-ignore: query-added-by-with-query
    return f"mailto:{quote(address, safe='@')}?subject={quote(subject, safe='')}"


def _waiting_note(current: inbox.Inbox) -> str:
    if current.refused:
        return f"HQ could not apply the last change: {current.refused}"
    if current.waiting:
        return f"{counted(current.waiting, 'change')}: {WAITING}"
    return ""


def _row_actions(submission: Mapping[str, Any]) -> tuple[PageAction, ...]:
    """What a message's row offers: the reviews it is not already in, and its
    deletion, which asks first on a page of its own."""

    unread = [mark for mark in ("read",) if submission.get("status") == "unread"]
    return _offered(submission, [*unread, NOT_SPAM, "spam"])


def _page_actions(submission: Mapping[str, Any]) -> tuple[PageAction, ...]:
    """What a message's page offers: every review it is not already in, and
    its deletion."""

    return _offered(submission, [mark for mark, _words in MARKS])


def _offered(submission: Mapping[str, Any], marks: list[str]) -> tuple[PageAction, ...]:
    """The presses of ``marks`` that change the message: one that is spam is
    marked read as "Not spam", and no other is."""

    pk, status = submission["id"], submission.get("status")
    kept = [mark for mark in marks if mark not in (status, "read" if status == "spam" else NOT_SPAM)]
    offered = (
        *(
            PageAction.of(Press(REVIEW, str(pk), sends={"status": "read" if mark == NOT_SPAM else mark}, variant=mark))
            for mark in kept
        ),
        PageAction.of(Press(DELETE, str(pk))),
    )
    return tuple(action for action in offered if action is not None)


def _sender(submission: Mapping[str, Any]) -> Cell:
    """Who sent it, linked to the message, their address beneath."""

    email = submission.get("email") or ""
    lines = (Cell(email, muted=True),) if email else ()
    return Cell(submission.get("name") or "", submission["url"], lines=lines)


def _status(submission: Mapping[str, Any]) -> Cell:
    """Its review state, and that a change to it waits for the controller."""

    waiting = Listed(Cell.toned(WAITING, "attention"))
    return replace(
        Cell.toned(submission_state(submission), ""), parts=waiting if submission.get("pending") else Listed()
    )


COUNTRY = Field("Country", lambda each: Quoted(country_name(each.get("country") or "")), drop=2, quiet=True)
_MESSAGE_COLUMNS = (
    Field("From", value=_sender),
    Field(
        "Received", kind="status", drop=5, value=lambda each: Cell(moment=moment(each.get("created_at")), muted=True)
    ),
    Field("Message", drop=4, value=lambda each: Cell(each.get("message_preview") or "", each["url"])),
    Field("Status", kind="status", value=_status),
    COUNTRY,
    Field("#", kind="identifier", drop=1, value=lambda each: Cell(str(each["id"]))),
)


class ContactListView(RecordListMixin, TemplateView):
    """Every message, under its status's tab and the search."""

    resource = "contact.submissions"
    required_capability = Capability.MANAGE_CONTACTS
    page_title = "Messages"
    page_reads = ("cloudflare.contact_submission",)

    @cached_property
    def selected_status(self) -> str:
        status = self.request.GET.get("status", "").strip()
        return status if status in SubmissionStatus.values else ""

    @override
    def list_query(self):
        return {"status": self.selected_status or None, "query": self.request.GET.get("q", "").strip()}

    @override
    def body(self):
        current = inbox.current()
        if current.state == inbox.NOT_READ:
            return (Empty(never_read(self.page_reads[0])),)
        aged = ended(f"Showing messages as of {when_at(current.observed_at)}") if current.observed_at else None
        waiting = _waiting_note(current)
        return (
            Notice("", Listed(ended(current.problem), aged, join="spaced")) if current.problem else None,
            Notice("", waiting, tone="info") if waiting else None,
            *(self.listed(current) if current.counts.total() else (Empty("No messages yet."),)),
        )

    def listed(self, current: inbox.Inbox) -> tuple[Switch, Filters, DataTable]:
        """The messages of the tab chosen that the search leaves."""

        chosen, query = self.selected_status, self.list_query()["query"]
        everything = reverse("contacts:list")

        def tab(value: str, *, searched: str = "") -> str:
            return with_query(everything, {name: on for name, on in (("status", value), ("q", searched)) if on})

        # Everything first, then each status.
        tabs = {"": ("All", current.counts.total())} | {
            value: (label, current.counts.get(value, 0)) for value, label in SubmissionStatus.choices
        }
        return (
            Switch(
                "Message status",
                tuple(
                    Choice(str(label), tab(value, searched=query), current=value == chosen, count=count)
                    for value, (label, count) in tabs.items()
                ),
            ),
            Filters(
                search="Filter by name or message",
                query=query,
                keep={"status": chosen},
                filtered=bool(query),
                # The search cleared, on the tab it was asked on, whose messages it narrows.
                clear=tab(chosen),
                shown=len(self.records),
                total=tabs[chosen][1],
            ),
            DataTable(
                "Messages",
                _MESSAGE_COLUMNS,
                tuple(
                    Row(
                        tuple(column.cell(each) for column in _MESSAGE_COLUMNS),
                        actions=_row_actions(each),
                        emphasized=each.get("status") == "unread",
                    )
                    for each in self.records
                ),
                region={"empty": "No messages yet.", "filtered": bool(chosen or query)},
            ),
        )


# Where a message goes is one decision of several, each beside its number.
_HEAD = {"page_beside": 4}


class ContactDetailView(RecordPageMixin, CapabilityCommandMixin, FormView):
    """One message, and its review, which posts through the review's capability."""

    resource = "contact.submissions"
    url_kwarg = "pk"
    submits = REVIEW
    target_argument = "pk"
    success_url_name = "contacts:detail"
    extra_context = _HEAD

    @override
    def get_form_class(self):
        return command_form_class(command_spec(REVIEW), fields=inbox.REVIEWED)

    @cached_property
    def review(self):
        """The review's form, one a request, so a refused post is drawn as it was sent."""

        return super().get_form()

    @override
    def get_form(self, form_class=None):
        return self.review

    @override
    def get_initial(self):
        return {name: self.record.get(name) or "" for name in inbox.REVIEWED}

    @override
    def post(self, request, *args, **kwargs):
        if (elsewhere := self.read(request, kwargs)) is not None:
            return elsewhere
        return super().post(request, *args, **kwargs)

    @override
    def get_page_title(self):
        return f"Message #{self.record['id']}"

    @override
    def get_page_lede(self):
        return str(dotted(self.record.get("name", ""), _sent(self.record)))

    @override
    def get_page_actions(self):
        return (PageAction("Reply by email", self.reply), *_page_actions(self.record))

    @cached_property
    def reply(self) -> str:
        return reply_mailto(self.record.get("email", ""))

    @override
    def body(self):
        submission = self.record
        return (
            Section(
                "Message",
                (
                    (Fact("Email", Quoted(submission.get("email") or ""), url=self.reply),),
                    Words(Quoted(submission.get("message") or "")),
                ),
                aside=_status(submission),
            ),
            Section(
                "Delivery",
                (
                    Fact("Bot check", submission.get("turnstile")),
                    Fact("Updated", moment(submission.get("updated_at"))),
                    Fact("IP address", Quoted(submission.get("ip_address") or "")),
                    Fact("Browser", Quoted(submission.get("browser") or "")),
                    Fact("Device", submission.get("device")),
                    COUNTRY.fact(submission),
                    Fact(
                        "Sent from", Quoted(submission.get("source_url", "")), url=web_url(submission.get("source_url"))
                    ),
                    Fact("User agent", Cell(Quoted(submission.get("user_agent", "")), muted=True)),
                ),
            ),
            Section(
                "Review",
                Form(self.review, SAVE_CHANGES),
            )
            if runs_here(REVIEW)
            else None,
        )


class ContactStatusView(CommandPress):
    """Mark one message read, replied, archived or spam. The review keeps what
    it is not sent, so the status is all this sends."""

    submits = REVIEW
    target_argument = "pk"
    success_url_name = "contacts:list"

    # Each mark's press; the review as a whole is the message page's form.
    @property
    def runs(self) -> Runs:
        return tuple((REVIEW, mark) for mark, _words in MARKS)


class ContactDeleteView(PageMixin, CommandPress):
    """Ask first, then delete one message, confirmed by its own number."""

    http_method_names: Sequence[str] = ("get", "post")
    submits = DELETE
    # The press is the confirmation, so it posts nothing of the command's.
    form_class = forms.Form
    target_argument = "pk"
    success_url_name = "contacts:list"
    page_trail = (("Messages", reverse_lazy("contacts:list")),)

    @property
    def message(self) -> str:
        """The message's own page."""

        return page_url(Kind.MESSAGE, str(self.kwargs["pk"]))

    def went_to(self, answer):
        return opened_from(self.request, self.home(), gone=(self.message,)) or self.home()

    def refused_to(self):
        return opened_from(self.request) or self.message

    @cached_property
    def submission(self):
        return find_submission(self.kwargs["pk"])

    @override
    def get(self, request, *args, **kwargs):
        if not self.submission:
            messages.error(request, GONE)
            return redirect("contacts:list")
        return super().get(request, *args, **kwargs)

    @override
    def get_page_title(self):
        return f"Delete message #{self.kwargs['pk']}?"

    @override
    def get_page_lede(self):
        sender = f"{self.submission.get('name', '')} ({self.submission.get('email', '')})"
        return str(dotted(_sent(self.submission), sender))

    @override
    def get_page_trail(self):
        return (*self.page_trail, (f"Message #{self.kwargs['pk']}", self.message))

    @override
    def body(self):
        said = Cell(quoted=Truncator(self.submission.get("message", "")).chars(200), muted=True)
        press = PageAction.of(Press(DELETE, str(self.kwargs["pk"]), confirms=True))
        return (Confirm((said,), press, self.message),)


def _sent(submission) -> str:
    """When a message was sent, in HQ's time words; D1 writes it in UTC."""

    at = moment(submission.get("created_at"))
    return when(at) if at is not None else ""
