"""Notifications under what each asks, and dismissing items."""

from functools import cached_property
from typing import Any, override

from django import forms
from django.http import Http404
from django.shortcuts import redirect
from django.views.generic import TemplateView, View

from hq.platform.application import fragments, notifications
from hq.platform.application.dashboard import readable_notifications, rows_by_key, waiting
from hq.platform.application.findings.told import Told
from hq.platform.application.page_body import Empty, Filters, Section, Select
from hq.platform.application.page_reads import Remedy
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.projection import projection_scope
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import DataTable
from hq.platform.application.tone import Tone
from hq.platform.core import notification_table
from hq.platform.core.writes import Answer, CommandPress
lazy from hq.platform.application.action_links import Press

NOTIFICATION_FILTERS = ("q", "severity", "source", "about")
# The urgencies the filter narrows to, in the words every pill says.
_URGENCIES = tuple((tone, tone.urgency) for tone in Tone if tone.acted_on)


def _notifications(request):
    """Every notification, and those the request's filters keep."""

    with projection_scope():
        all_items = readable_notifications(web_principal(request.user))
    items = notifications.filter_items(
        all_items,
        query=request.GET.get("q", ""),
        severity=request.GET.get("severity", ""),
        source=request.GET.get("source", ""),
        about=request.GET.get("about", ""),
    )
    return all_items, items


class NotificationsView(PageMixin, TemplateView):
    """The full human surface for every notification HQ composed: what waits
    on the reader under what each asks of them (``notifications.by_doing``), the
    ones that only tell, which ask nothing and end once dismissed, and what was dismissed,
    which comes back on its own only if it gets worse."""

    page_title = "Notifications"

    @cached_property
    def notified(self) -> tuple[list[Told], list[Told]]:
        """Every notification, and those the filters keep."""

        return _notifications(self.request)

    @cached_property
    def waiting(self) -> tuple[list[Told], list[Told]]:
        """Those kept that need doing, and those that only tell."""

        return notifications.split_waiting(self.notified[1])

    @cached_property
    def groups(self) -> list[dict[str, Any]]:
        return notifications.by_doing(self.waiting[0])

    def dismiss_all(self, part: str) -> PageAction | None:
        # The filters travel in the URL, so "all" means all that are shown, of
        # the part of Notifications the button stands over.
        shown = {name: self.request.GET[name] for name in NOTIFICATION_FILTERS if name in self.request.GET}
        return PageAction.of(Press(notifications.DISMISS, given={**shown, "part": part}, variant=notifications.ALL))

    def _rows(self, groups, prefix: str, away: PageAction | None = None, *, titled: bool = True) -> DataTable:
        """A part of Notifications as one table of row groups, so every row shares
        one set of columns; ``away`` lets a family in it be dismissed whole."""

        keys = (item["key"] for group in groups for item in group["items"])
        where = notification_table.Where(
            triage=True,
            prefix=prefix,
            dismiss_url=away.url if away else "",
            answered=frozenset(rows_by_key(keys, web_principal(self.request.user))),
        )
        return notification_table.in_groups({"request": self.request}, groups, where, titled=titled)

    @override
    def body(self):
        every, items = self.notified
        query, severity, source, about = (self.request.GET.get(name, "").strip() for name in NOTIFICATION_FILTERS)
        clear = reverse("notifications")
        filtered = bool(query or severity or source or about)
        dismissed = [item for item in items if item["dismissed"]]
        return (
            Filters(
                (
                    Select("severity", _URGENCIES, severity, "Urgency", "urgency"),
                    Select(
                        "source", {item["source_id"]: item["source"] for item in every}.items(), source, "Area", "area"
                    ),
                    Select("about", notifications.about_choices(every), about, "About", "page"),
                ),
                clear=clear,
                filtered=filtered,
                # What the filters keep, a dismissed item among them in its fold.
                shown=len(items),
                total=len(every),
                search="Filter notifications",
                query=query,
            ),
            self._doing(filtered)
            or Empty(
                # Rows that ask nothing or stand dismissed are listed below it.
                "Nothing to do." if items else "Nothing matches." if filtered else "No notifications.",
                remedy=Remedy("Clear filters", clear) if filtered else None,
            ),
            self._told(),
            Section(
                "Dismissed",
                self._rows(notifications.whole(dismissed), "dismissed"),
                counted=tuple(dismissed),
                folded=True,
                hook="dismissed",
            ),
        )

    def _doing(self, filtered: bool) -> Section | None:
        """What needs doing, titled by what it holds, since the page is titled
        Notifications: the one group's words, else that it is a list of what to do."""

        if not self.groups:
            return None
        away = self.dismiss_all("doing") if any(map(notifications.sortable, self.waiting[0])) else None
        alone = len(self.groups) == 1
        return Section(
            self.groups[0]["label"] if alone else "Matches" if filtered else "To do",
            self._rows(self.groups, "notification", away, titled=not alone),
            counted=tuple(notifications.asking(self.waiting[0])),
            # Counted down as its rows are dismissed.
            hook="notifications",
            # A row whose work ends moves to another group, so the list is drawn again whole, one region whatever its heading.
            id="to-do",
            follows="notifications" if any(item.get("under_way") for item in self.waiting[0]) else "",
            presses=(
                notification_table.refresh(
                    self.waiting[0], web_principal(self.request.user), self.request.get_full_path()
                ),
                away,
            ),
        )

    def _told(self) -> Section:
        """What happened or was measured: nothing to resolve."""

        _, told = self.waiting
        away = self.dismiss_all("told")
        table = self._rows(notifications.whole(told), "notice", away)
        return Section("No action needed", table, counted=tuple(told), hook="notifications", presses=(away,))

    @override
    @projection_scope()
    def get_context_data(self, **kwargs):
        every, _ = self.notified
        return {
            **super().get_context_data(**kwargs),
            "notification_count": notifications.count_waiting(every),
            "notifications_moving": notifications.moves(every),
            "show_notification_count": True,
        }


class NotificationCountView(View):
    """The header's count, the part ``partials/_site_header.html`` draws, fetched after the page rather than during it.

    The count is its own revision, so a browser holding the answer is told
    "not modified" for as long as the count is the same, whatever was written
    in between.
    """

    def get(self, request):
        count = waiting(web_principal(request.user))
        context = {"notification_count": count, "show_notification_count": True}
        return fragments.render(request, "partials/_site_header.html#notification_count", context, revision=count)


class NotificationOriginView(View):
    """What raised one item, by its key, for the panel its row opens; none its reader may not be told of."""

    def get(self, request):
        if not (key := request.GET.get("key", "")):
            return redirect("notifications")
        item = rows_by_key((key,), web_principal(request.user)).get(key)
        if item is None:
            raise Http404
        return fragments.render(request, "partials/_origin_panel.html#raised", notification_table.raised_by(item))


class NotificationDismissalView(CommandPress):
    """Dismiss items, or restore them, for the signed-in person.

    Each route names its command in ``submits``. A row's button posts the row
    itself (its revision and key), which is all a dismissal or a restore needs;
    only "all of these" composes Notifications, to know what "these" are.
    """

    form_class = forms.Form
    success_url_name = "notifications"
    answers = Answer.IN_PLACE

    def payload(self, form: forms.BaseForm) -> dict[str, Any]:
        rows = notifications.named_rows(self.request.POST.getlist("key"))
        if self.submits == notifications.RESTORE:
            return {"keys": list(rows)}
        return {"rows": rows} if rows else {"keys": self._shown_keys()}

    def _shown_keys(self) -> list[str]:
        """Every item the page's filters show of the part of Notifications it names, or of one family in it."""

        _, items = _notifications(self.request)
        doing, told = notifications.split_waiting(items)
        part = {"doing": doing, "told": told}.get(self.request.GET.get("part", ""), [])
        family = self.request.GET.get("family", "")
        if family:
            part = notifications.of_family(part, family)
        return [item["key"] for item in part]
