"""A record's form writes through its capability, once per drawing of the form.

Each form mixin in ``writes``, and each command's own page, keeps six promises, held here once over a site
of every mixin: the same post again acts once and is answered as the first
was, the same key on another request is refused and the form drawn again with
a fresh key, a refused write leaves its key free, a person without the grant
is refused on the form, a post without a key is refused, and the form goes
back to the page that opened it.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any
from unittest import mock

from django import forms
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Model
from django.http import HttpResponse
from django.template import RequestContext, Template
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.views.generic import FormView

from hq.domains.calendars.models import Entry
from hq.domains.calendars.views import EntryCreateView
from hq.domains.expenses.models import Expense
from hq.domains.projects.models import Project
from hq.platform.application import capabilities
from hq.platform.application.markup_testing import links, with_class, within
from hq.platform.core import writes
from hq.platform.core.models import AuditLog
from hq.platform.core.testing import operator, thrown_away

from ..capabilities import Ran, command_spec
from ..command_forms import CONFIRMATION
from ..command_routes import command_url
from ..plugin_testing import form_keyed
from ..record_errors import RecordConflict, Refused
from ..refusal_codes import Code
from ..security import Principal, host_capabilities
from ..web_writes import RETRY_KEY_FIELD, run_posted
from .writers import drawn_key

# The delete page's one button posts the page's shared form.
CONFIRM = ("id", "hq-post")
ENTRY = {"title": "Haircut", "starts_on": "2026-10-17", "repeat": "", "interval": 1}
EXPENSE = {
    "date": "2026-07-25",
    "vendor": "Example Store",
    "item": "Cable",
    "category": "miscellaneous",
    "total_cost": "1.00",
    "business_use_percentage": "100",
}


def _entry(**fields: Any) -> Entry:
    entry = Entry(**{"title": "Entry", "starts_on": date(2026, 10, 1), **fields})
    entry.full_clean()
    entry.save()
    return entry


def _expense(**fields: Any) -> Expense:
    expense = Expense(**{"date": date(2026, 7, 25), "vendor": "Example Store", "item": "Cable", **fields})
    expense.full_clean()
    expense.save()
    return expense


def refused_once():
    """The capability's run, refusing the first call from under the key it reserved."""

    calls = []
    real = capabilities._run

    def refusing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RecordConflict("Refused by the capability.")
        return real(*args, **kwargs)

    return mock.patch.object(capabilities, "_run", refusing)


def as_principal(principal: Principal):
    return mock.patch("hq.platform.application.web_writes.web_principal", return_value=principal)


def without_the_grant(capability: str) -> Principal:
    """An operator holding everything but what ``capability`` requires."""

    return Principal("operator", "web", host_capabilities() - set(command_spec(capability).required_capabilities))


@dataclass(frozen=True)
class Site:
    """One form's write as a person posts it from its page, on rows of its own."""

    # The capability its post runs, the rows it writes, and where it goes once it lands.
    runs: str
    rows: Callable[[], list[dict[str, Any]]]
    went: Callable[[], str]
    # Where it posts: an address, or a view no route reaches.
    at: str | type
    # A valid form, without its key, and what sends the same key with another request:
    # fields of its own, or the address of another record.
    data: dict[str, Any]
    other: dict[str, Any] | str
    # The form on its page that carries the key.
    form: tuple[str, str] = ("class", "form")

    def said(self, response: HttpResponse) -> str:
        """The refusal ``response`` says where the person reads it: above the form."""

        if self.form == CONFIRM:
            # The confirmation page draws no form of its own, so a refusal is a message.
            return " ".join(str(message) for message in get_messages(response.wsgi_request))
        return " ".join(each.words for each in with_class(response, "nonfield"))


def _site(runs: str, model: type[Model], at: str | type, data, other, went: str = "", **more) -> Site:
    """A site writing ``model``, which goes to ``went`` or else to the one record it leaves."""

    return Site(
        runs,
        lambda: list(model.objects.values()),
        lambda: went or model.objects.get().get_absolute_url(),
        at,
        data,
        other,
        **more,
    )


def entry_create() -> Site:
    return _site("calendar.entry.create", Entry, reverse("calendar:entry_new"), ENTRY, {"title": "Dentist"})


def entry_edit() -> Site:
    # The event's address names its day, which the edit moves.
    at = reverse("calendar:entry_edit", args=[_entry().uid])
    return _site("calendar.entry.update", Entry, at, ENTRY, {"title": "Dentist"})


def entry_delete() -> Site:
    kept, other = (reverse("calendar:entry_delete", args=[_entry(title=title).uid]) for title in ("Kept", "Other"))
    return _site("calendar.entry.delete", Entry, kept, {}, other, reverse("calendar:month"), form=CONFIRM)


def expense_create() -> Site:
    return _site("expense.create", Expense, reverse("expenses:create"), EXPENSE, {"item": "Charger"})


def expense_edit() -> Site:
    at = reverse("expenses:edit", args=[_expense().pk])
    return _site("expense.update", Expense, at, {**EXPENSE, "item": "Charger"}, {"item": "Adapter"})


def expense_delete() -> Site:
    kept, other = (reverse("expenses:delete", args=[_expense(item=item).pk]) for item in ("Kept", "Other"))
    return _site("expense.delete", Expense, kept, {}, other, reverse("expenses:list"), form=CONFIRM)


def project_create() -> Site:
    """A record whose resend the first post made invalid: its slug is now taken."""

    data = {"name": "Example", "slug": "example", "category": "other", "status": "idea"}
    return _site("project.create", Project, reverse("projects:create"), data, {"name": "Other", "slug": "other"})


class ExpenseCommandForm(forms.Form):
    date = forms.DateField()
    vendor = forms.CharField()
    item = forms.CharField()


def _command_view():
    """A page whose submit is a command, as an extension's command form is."""

    class ExpenseCommandView(writes.CapabilityCommandMixin, FormView):
        form_class = ExpenseCommandForm
        submits = "expense.create"
        success_url_name = "expenses:list"

        def render_to_response(self, context, **response_kwargs):
            page = Template(
                "{% load write_tags %}<form method='post' class='form'>{% write_token %}{{ form.non_field_errors }}{{ form }}</form>"
            )
            return HttpResponse(page.render(RequestContext(self.request, context)), **response_kwargs)

    return ExpenseCommandView


def command(view: type | None = None) -> Site:
    """The published ``CapabilityCommandMixin``: its command through the runner."""

    data = {"date": "2026-07-25", "vendor": "Example Store", "item": "Cable"}
    at, listed = view or _command_view(), reverse("expenses:list")
    return _site("expense.create", Expense, at, data, {"item": "Charger"}, listed)


def _command_page(name: str, data: dict[str, Any], other: dict[str, Any]) -> Site:
    """The command ``name``'s own page, opened from the list its change goes back to."""

    listed = reverse("expenses:list")
    data = {**data, "next": listed}
    return _site(name, Expense, command_url(name), data, other, listed, form=("data-command-form", ""))


def command_page_update() -> Site:
    kept = _expense()
    return _command_page("expense.update", {"__target": kept.pk, "item": "Charger"}, {"item": "Adapter"})


def command_page_delete() -> Site:
    """A record's delete, whose resend names one its page no longer offers."""

    kept, other = ({"__target": _expense(item=item).pk} for item in ("Kept", "Other"))
    return _command_page("expense.delete", {**kept, CONFIRMATION: "on"}, other)


# A site of every form mixin (CapabilityFormMixin, CapabilityDeleteMixin,
# RecordFormMixin, RecordDeleteMixin and CapabilityCommandMixin) and of a command's own page.
SITES: tuple[Callable[[], Site], ...] = (
    entry_create,
    entry_edit,
    entry_delete,
    expense_create,
    expense_edit,
    project_create,
    expense_delete,
    command,
    command_page_update,
    command_page_delete,
)


class SignedIn(TestCase):
    def setUp(self):
        self.person = operator(self.client)

    def post(self, at: str | type, data: dict[str, Any]) -> HttpResponse:
        if isinstance(at, str):
            return self.client.post(at, data)
        request = RequestFactory().post("/example/expense/", data)
        request.user = self.person
        SessionMiddleware(lambda request: HttpResponse()).process_request(request)
        request._messages = FallbackStorage(request)
        response = at.as_view()(request)
        response.wsgi_request = request
        return response


class FormWriteOnceTests(SignedIn):
    @contextmanager
    def at(self, kind: Callable[[], Site]) -> Iterator[Site]:
        """``kind`` as a subtest, signed in afresh so no message carries over,
        and what it wrote rolled back on leaving."""

        with self.subTest(site=kind.__name__), thrown_away():
            self.client = self.client_class()
            self.client.force_login(self.person)
            yield kind()

    def assertRedrawnRefusing(self, site: Site, response, code: int, posted: dict[str, Any] | None = None):
        """The form again, refused with ``code``, carrying a key of its own."""

        self.assertEqual(response.status_code, code)
        key = drawn_key(response, *site.form)
        self.assertTrue(key)
        if posted is not None:
            self.assertNotEqual(key, posted[RETRY_KEY_FIELD])

    def test_the_same_post_again_acts_once_and_is_answered_as_the_first(self):
        for kind in SITES:
            with self.at(kind) as site:
                posted = form_keyed(site.data)
                before = site.rows()

                first = self.post(site.at, posted)
                written = site.rows()
                again = self.post(site.at, posted)

                self.assertNotEqual(written, before)
                self.assertRedirects(first, site.went(), fetch_redirect_response=False)
                self.assertEqual((again.status_code, again["Location"]), (first.status_code, first["Location"]))
                self.assertEqual(site.rows(), written)
                self.assertTrue(AuditLog.objects.filter(metadata__operation=site.runs).exists())
                if not isinstance(site.at, str):
                    (said,) = [str(message) for message in get_messages(again.wsgi_request)]
                    self.assertIn(str(Expense.objects.get()), said)

    def test_the_same_key_on_another_request_is_refused_on_the_form(self):
        for kind in SITES:
            with self.at(kind) as site:
                posted = form_keyed(site.data)
                self.post(site.at, posted)
                written = site.rows()

                elsewhere = isinstance(site.other, str)
                changed = self.post(
                    site.other if elsewhere else site.at, posted if elsewhere else {**posted, **site.other}
                )

                self.assertRedrawnRefusing(site, changed, 409, posted)
                self.assertIn("different request", site.said(changed))
                self.assertEqual(site.rows(), written)

    def test_a_refused_write_is_said_on_the_form_and_frees_its_key(self):
        for kind in SITES:
            with self.at(kind) as site:
                posted = form_keyed(site.data)
                before = site.rows()

                with refused_once():
                    refused = self.post(site.at, posted)
                    self.assertEqual(site.rows(), before)
                    landed = self.post(site.at, posted)

                self.assertIn("Refused by the capability.", site.said(refused))
                self.assertRedirects(landed, site.went(), fetch_redirect_response=False)
                self.assertNotEqual(site.rows(), before)

    def test_a_person_without_the_grant_is_refused_on_the_form(self):
        for kind in SITES:
            with self.at(kind) as site:
                before = site.rows()

                with as_principal(without_the_grant(site.runs)):
                    refused = self.post(site.at, form_keyed(site.data))

                self.assertEqual(refused.status_code, 403)
                self.assertTrue(site.said(refused))
                self.assertEqual(site.rows(), before)

    def test_a_post_without_a_key_is_refused_on_the_form(self):
        for kind in SITES:
            with self.at(kind) as site:
                before = site.rows()

                refused = self.post(site.at, dict(site.data))

                self.assertRedrawnRefusing(site, refused, 400)
                self.assertEqual(site.rows(), before)

    def test_a_form_goes_back_to_the_page_that_opened_it(self):
        """On Cancel, after a refusal too, and once saved."""

        opener = f"{reverse('search')}?q=cable"
        for kind in SITES:
            with self.at(kind) as site:
                if not isinstance(site.at, str):
                    continue

                def drawn(page, form=site.form) -> tuple[list[str], list[str]]:
                    sent = [each.attrs["value"] for each in within(page, *form) if each.attrs.get("name") == "next"]
                    return [href for words, href in links(page) if words == "Cancel"], sent

                cancel, (sent,) = drawn(self.client.get(site.at, headers={"referer": f"http://testserver{opener}"}))
                data = {**site.data, "next": sent}
                refused = self.post(site.at, data)
                saved = self.post(site.at, form_keyed(data))

                self.assertEqual(cancel, [opener])
                self.assertEqual(drawn(refused), (cancel, [sent]))
                self.assertRedirects(saved, opener, fetch_redirect_response=False)


class FormWriteTests(SignedIn):
    """What one mixin does beyond the six promises."""

    def test_reload_is_handed_the_answer_and_its_own_call_replays_on_a_resend(self):
        """A view's ``reload`` reads past the identity, and may run a capability
        of its own after the save under the key the form posted. One that adds
        a record the form's pickers offer would change what the resend sends,
        which the key then refuses as a different request."""

        seen = []
        real = EntryCreateView.reload

        def reload(view, answer):
            ran = run_posted(view.request, "calendar.entry.create", {"title": "After", "starts_on": "2026-10-18"})
            seen.append((dict(answer), ran.replayed))
            return real(view, answer)

        posted = form_keyed(ENTRY)
        with mock.patch.object(EntryCreateView, "reload", reload):
            self.client.post(reverse("calendar:entry_new"), posted)
            self.client.post(reverse("calendar:entry_new"), posted)

        (first, _), (again, _) = seen
        self.assertEqual(again, first)
        self.assertIn("entry", first)
        self.assertEqual([replayed for _, replayed in seen], [False, True])
        self.assertEqual(Entry.objects.count(), 2)

    def test_a_form_drawn_again_after_its_write_draws_a_fresh_key(self):
        posted = form_keyed({"name": "Example", "slug": "example-redrawn"})

        self.client.post("/commands/project.create/", posted, follow=True)
        again = self.client.get("/commands/project.create/")

        self.assertNotEqual(drawn_key(again, "data-command-form"), posted[RETRY_KEY_FIELD])

    def test_a_refusal_naming_a_field_lands_beside_it(self):
        posted = form_keyed(EXPENSE)
        beside = Refused("Refused.", code=Code.INVALID_INPUT, details=[{"loc": ["vendor"], "msg": "No."}])

        with mock.patch.object(writes, "run_posted", return_value=beside):
            refused = self.client.post(reverse("expenses:create"), posted)

        self.assertEqual(refused.context["form"].errors["vendor"], ["No."])
        self.assertFalse(refused.context["form"].non_field_errors())

    def test_a_press_that_names_no_command_or_no_page_fails_as_its_route_is_made(self):
        for named in ({"submits": "expense.create"}, {"success_url_name": "expenses:list"}):
            with self.subTest(named), self.assertRaises(ImproperlyConfigured):
                writes.CommandPress.as_view(**named)

    def test_the_record_a_command_runs_on_is_sent_as_its_target(self):
        class OnOne(_command_view()):
            def target(self):
                return 7

        site = command(OnOne)

        with mock.patch.object(writes, "run_posted", return_value=Ran({"ok": True})) as ran:
            landed = self.post(site.at, form_keyed(site.data))

        self.assertRedirects(landed, reverse("expenses:list"), fetch_redirect_response=False)
        self.assertEqual((ran.call_args.args[1], ran.call_args.kwargs["target"]), ("expense.create", 7))
