"""The pages drawn from a resource kind's own read: its list, and one record of it."""

from collections.abc import Collection, Mapping, Sequence
from functools import cached_property
from typing import TYPE_CHECKING, Any, override
from urllib.parse import unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme

from hq.platform.core.audit import audited_labels

from .pages import DrawnPage
lazy from .command_targets import page_named
lazy from .integration_validation import required_capability_names
lazy from .pages import offered_now
lazy from .problems import problems_about
lazy from .record_errors import RecordNotFound
lazy from .references import referenced_by_row
lazy from .related import related
lazy from .resources import every_item, get_resource, resource_registry
lazy from .security import web_principal
lazy from .service_context import record_changes
lazy from .visit_refresh import page_visit

if TYPE_CHECKING:
    from .findings.told import Told
    from .page_body import Section
    from .pages import Crumb
    from .references import Mentions
    from .visit_refresh import PageVisit


class RecordListMixin(DrawnPage):
    """The list page of a resource kind, its rows the items that kind's API
    and MCP list read answer (``resources.every_item``), so a row says what an
    agent's list says."""

    # The ``ResourceSpec`` whose list read draws the page, by its name.
    resource = ""
    # The fields of each item the page draws, as a field mask; none, its list's own.
    fields: tuple[str, ...] = ()
    records: Sequence[Mapping[str, Any]]

    @override
    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if not cls.resource:
            raise ImproperlyConfigured(f"{cls.__name__} names the resource it reads.")

    def list_query(self) -> dict[str, Any]:
        """The filters of the list's query the page asks with, from its own
        GET filters; none, the whole list."""

        return {}

    @override
    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        principal = web_principal(request.user)
        self.records = every_item(
            self.resource, principal=principal, fields=list(self.fields) or None, query=self.list_query()
        )
        return super().get(request, *args, **kwargs)


class RecordPageMixin(DrawnPage):
    """The page of one record of a resource kind, drawn from the record that
    kind's API and MCP read answer (``resources.get_resource``), so what the
    three say of a thing is computed once, and so is who may read it: the page
    opens to whoever the read answers (``page_capabilities``)."""

    # The ``ResourceSpec`` whose read of one draws the page, by its name.
    resource = ""
    # The route's name for the identifier, where it is not the identifier's own (``pk``).
    url_kwarg = ""
    record: Mapping[str, Any]
    # The model whose stored row the records of other kinds about this one
    # are asked by, and the relations they read (``stored``).
    model: Any = None
    stored_related: tuple[str, ...] = ()
    # What the page's readings are asked for as when it is opened
    # (``visit_refresh.SUBJECTS``), by the record's identifier; "" for none.
    visits = ""

    @override
    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if not cls.resource:
            raise ImproperlyConfigured(f"{cls.__name__} names the resource it reads.")
        if hasattr(cls, "required_capability"):
            raise ImproperlyConfigured(
                f"{cls.__name__} opens to whoever its resource's read answers, so it names no capability."
            )

    @classmethod
    def read_capabilities(cls, **_named: Any) -> tuple[str, ...]:
        """What its resource's read asks."""

        return required_capability_names(resource_registry()[cls.resource])

    @classmethod
    @override
    def hangs_from(cls) -> tuple[Crumb, ...]:
        """The page that lists its resource, unless ``page_trail`` names those above it."""

        listed = resource_registry()[cls.resource].web_route
        return cls.page_trail or ((page_named(listed),) if listed else ())

    @override
    def problems(self) -> tuple[Told, ...]:
        """The page's cut of Notifications: what is open about its address."""

        return problems_about(self.request.path, web_principal(self.request.user))

    @property
    def identifier(self) -> str:
        return str(resource_registry()[self.resource].identifier)

    @override
    def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if (elsewhere := self.read(request, kwargs)) is not None:
            return elsewhere
        return super().get(request, *args, **kwargs)

    def read(self, request: HttpRequest, kwargs: Mapping[str, Any]) -> HttpResponse | None:
        """Read ``record``, the one the route names, or answer with where its
        page is when that is not here. A page that posts reads it first too."""

        # As the route wrote it, which the read parses as its kind's identifier.
        asked = str(kwargs[self.url_kwarg or self.identifier])
        try:
            self.record = get_resource(self.resource, asked, principal=web_principal(request.user), strict=False)
        except RecordNotFound as exc:
            raise Http404(str(exc)) from exc
        # An extension's record says no address: its one page is its route's.
        if "url" not in self.record:
            return None
        # Asked for by another of its names, or a record whose page is
        # another kind's, such as a machine's declaration or an event read
        # on its calendar: the page lives at the record's own address, never
        # at one off this site.
        url = str(self.record["url"])
        if unquote(urlsplit(url).path) == request.path or not offered_now(url):
            # One whose own page refuses its reader (a playbook's, where it is run) is read here.
            return None
        if not url_has_allowed_host_and_scheme(url, allowed_hosts={request.get_host()}):
            raise ImproperlyConfigured(f"{self.resource!r} answered a page HQ does not serve: {url!r}.")
        return redirect(url)

    @cached_property
    def stored(self) -> Any:
        """The record's row as stored, with ``stored_related`` fetched."""

        identifier = self.identifier
        return self.model.objects.prefetch_related(*self.stored_related).get(**{identifier: self.record[identifier]})

    def closing(self, *groups: Mentions, drawn: Collection[str] = ()) -> tuple[Section | None, ...]:
        """What ends its page: the ``groups`` it is related to, whatever else names it
        except under a heading the page has ``drawn``, and its latest changes, which a
        row HQ only reads in has none of."""

        principal = web_principal(self.request.user)
        named = (group for group in referenced_by_row(self.stored, principal=principal) if group.heading not in drawn)
        changes = record_changes(self.stored) if self.model in audited_labels() else None
        return (*related(*groups, *named), changes)

    @override
    def get_page_title(self) -> str:
        return str(self.record[self.identifier])

    @override
    def visit(self) -> PageVisit | None:
        return page_visit(self.visits, str(self.record[self.identifier])) if self.visits else None
