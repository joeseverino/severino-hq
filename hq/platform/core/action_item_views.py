"""Action items: the queue under what each asks, and setting items aside."""

from functools import cached_property
from typing import Any, override

from django import forms
from django.http import Http404
from django.shortcuts import redirect
from django.views.generic import TemplateView, View

from hq.platform.application import action_items as queue_state, fragments
from hq.platform.application.dashboard import readable_queue, rows_by_key, waiting
from hq.platform.application.findings.told import Told
from hq.platform.application.page_body import Empty, Filters, Section, Select
from hq.platform.application.page_reads import Remedy
from hq.platform.application.pages import PageAction, PageMixin
from hq.platform.application.projection import projection_scope
from hq.platform.application.routes import reverse
from hq.platform.application.security import web_principal
from hq.platform.application.tables import DataTable
from hq.platform.application.tone import Tone
from hq.platform.core import queue_table
from hq.platform.core.writes import Answer, CommandPress
lazy from hq.platform.application.action_links import Press

ACTION_ITEM_FILTERS = ("q", "severity", "source", "about")
# The urgencies the filter narrows to, in the words every pill says.
_URGENCIES = tuple((tone, tone.urgency) for tone in Tone if tone.acted_on)


def _action_items(request):
    """Every action item, and those the request's filters keep."""

    with projection_scope():
        all_items = readable_queue(web_principal(request.user))
    items = queue_state.filter_items(
        all_items,
        query=request.GET.get("q", ""),
        severity=request.GET.get("severity", ""),
        source=request.GET.get("source", ""),
        about=request.GET.get("about", ""),
    )
    return all_items, items


class ActionItemsView(PageMixin, TemplateView):
    """The full human surface for HQ's one composed attention queue: what waits
    on the reader under what each asks of them (``action_items.by_doing``), the
    notices, which ask nothing and end once dismissed, and what was dismissed,
    which comes back on its own only if it gets worse."""

    page_title = "Needs you"

    @cached_property
    def queue(self) -> tuple[list[Told], list[Told]]:
        """Every action item, and those the filters keep."""

        return _action_items(self.request)

    @cached_property
    def waiting(self) -> tuple[list[Told], list[Told]]:
        """Those kept that need doing, and those that only tell."""

        return queue_state.split_waiting(self.queue[1])

    @cached_property
    def groups(self) -> list[dict[str, Any]]:
        return queue_state.by_doing(self.waiting[0])

    def dismiss_all(self, part: str) -> PageAction | None:
        # The filters travel in the URL, so "all" means all that are shown, of
        # the part of the queue the button stands over.
        shown = {name: self.request.GET[name] for name in ACTION_ITEM_FILTERS if name in self.request.GET}
        return PageAction.of(Press(queue_state.SET_ASIDE, given={**shown, "part": part}, variant=queue_state.ALL))

    def _rows(self, groups, prefix: str, away: PageAction | None = None, *, titled: bool = True) -> DataTable:
        """A part of the queue as one table of row groups, so every row shares
        one set of columns; ``away`` lets a family in it be dismissed whole."""

        keys = (item["key"] for group in groups for item in group["items"])
        where = queue_table.Where(
            triage=True,
            prefix=prefix,
            aside_url=away.url if away else "",
            answered=frozenset(rows_by_key(keys, web_principal(self.request.user))),
        )
        return queue_table.in_groups({"request": self.request}, groups, where, titled=titled)

    @override
    def body(self):
        every, items = self.queue
        query, severity, source, about = (self.request.GET.get(name, "").strip() for name in ACTION_ITEM_FILTERS)
        clear = reverse("action_items")
        filtered = bool(query or severity or source or about)
        aside = [item for item in items if item["dismissed"]]
        return (
            Filters(
                (
                    Select("severity", _URGENCIES, severity, "Urgency", "urgency"),
                    Select(
                        "source", {item["source_id"]: item["source"] for item in every}.items(), source, "Area", "area"
                    ),
                    Select("about", queue_state.about_choices(every), about, "About", "page"),
                ),
                clear=clear,
                filtered=filtered,
                # What the filters keep, a dismissed item among them in its fold.
                shown=len(items),
                total=len(every),
                search="Filter what needs you",
                query=query,
            ),
            self._doing(filtered)
            or Empty(
                "Nothing matches." if filtered else "Nothing needs you.",
                remedy=Remedy("Clear filters", clear) if filtered else None,
            ),
            self._told(),
            Section(
                "Dismissed",
                self._rows(queue_state.whole(aside), "aside"),
                counted=tuple(aside),
                folded=True,
                hook="set-aside",
            ),
        )

    def _doing(self, filtered: bool) -> Section | None:
        """What needs doing, titled by what it holds, since the page is titled
        Needs you: the one group's words, else that it is a list of what to do."""

        if not self.groups:
            return None
        away = self.dismiss_all("doing") if any(map(queue_state.sortable, self.waiting[0])) else None
        alone = len(self.groups) == 1
        return Section(
            self.groups[0]["label"] if alone else "Matches" if filtered else "To do",
            self._rows(self.groups, "queue", away, titled=not alone),
            counted=tuple(queue_state.asking(self.waiting[0])),
            # Counted down as its rows are dismissed.
            hook="queue",
            presses=(
                queue_table.refresh(self.waiting[0], web_principal(self.request.user), self.request.get_full_path()),
                away,
            ),
        )

    def _told(self) -> Section:
        """What happened or was measured: nothing to resolve."""

        _, told = self.waiting
        away = self.dismiss_all("told")
        table = self._rows(queue_state.whole(told), "notice", away)
        return Section("Notices", table, counted=tuple(told), hook="queue", presses=(away,))

    @override
    @projection_scope()
    def get_context_data(self, **kwargs):
        every, _ = self.queue
        return {
            **super().get_context_data(**kwargs),
            "profile_action_count": queue_state.count_waiting(every),
            "queue_moving": any(item.get("under_way") for item in every),
            "show_action_count": True,
        }


class ActionItemCountView(View):
    """The header's count, the part ``partials/_site_header.html`` draws, fetched after the page rather than during it.

    The count is its own revision, so a browser holding the answer is told
    "not modified" for as long as the count is the same, whatever was written
    in between.
    """

    def get(self, request):
        count = waiting(web_principal(request.user))
        context = {"profile_action_count": count, "show_action_count": True}
        return fragments.render(request, "partials/_site_header.html#action_count", context, revision=count)


class ActionItemOriginView(View):
    """What raised one item, by its key, for the panel its row opens; none its reader may not be told of."""

    def get(self, request):
        if not (key := request.GET.get("key", "")):
            return redirect("action_items")
        item = rows_by_key((key,), web_principal(request.user)).get(key)
        if item is None:
            raise Http404
        return fragments.render(request, "partials/_origin_panel.html#raised", queue_table.raised_by(item))


class ActionItemAsideView(CommandPress):
    """Dismiss items, or restore them, for the signed-in person.

    Each route names its command in ``submits``. A row's button posts the row
    itself (its revision and key), which is all a dismissal or a restore needs;
    only "all of these" composes the queue, to know what "these" are.
    """

    form_class = forms.Form
    success_url_name = "action_items"
    answers = Answer.IN_PLACE

    def payload(self, form: forms.BaseForm) -> dict[str, Any]:
        rows = queue_state.named_rows(self.request.POST.getlist("key"))
        if self.submits == queue_state.RESTORE:
            return {"keys": list(rows)}
        return {"rows": rows} if rows else {"keys": self._shown_keys()}

    def _shown_keys(self) -> list[str]:
        """Every item the page's filters show of the part of the queue it names, or of one family in it."""

        _, items = _action_items(self.request)
        doing, told = queue_state.split_waiting(items)
        part = {"doing": doing, "told": told}.get(self.request.GET.get("part", ""), [])
        family = self.request.GET.get("family", "")
        if family:
            part = queue_state.of_family(part, family)
        return [item["key"] for item in part]
