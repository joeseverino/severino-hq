"""The frame every page shares: its head, its actions, its section navigation.

A view says what its page is and ``templates/page.html`` draws it the same way
on every page. Every page reads under one capability, checked before its view
runs (docs/Security.md#what-a-page-reads-under).
"""

import dataclasses
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import KW_ONLY, dataclass, field, replace
from functools import cached_property
from typing import TYPE_CHECKING, Any, TypedDict, Unpack, overload, override
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponse
from django.urls import Resolver404, get_resolver, get_script_prefix, get_urlconf, resolve
from django.utils.functional import Promise
from django.views.generic.base import ContextMixin
lazy from django.views import View

from .asks import Ask, operation_ask
from .fragments import FragmentMixin, requested
from .tone import Tone, Toned
from .ui import PageNavigation, PageSection, button_classes
lazy from . import page_body
lazy from .action_links import Press, offer
lazy from .capabilities import command_spec
lazy from .command_routes import runs_at
lazy from .contracts import Effect
lazy from .domains import domain_navigation
lazy from .page_reads import page_here, remedy
lazy from .plugins import NavigationItem
lazy from .refusal_status import Refusal, refusal_of
lazy from .request.context import current as current_request
lazy from .request.identity import signed_in
lazy from .routes import reverse, routed
lazy from .security import WEB_INTERFACE, AuthorizationError, Capability, Principal, cli_principal, web_principal
lazy from .workflow_contracts import ActionLink

if TYPE_CHECKING:
    from .findings.told import Told
    from .page_body import Asked, Body, Part, Section, Split
    from .tables import Cell, Filling, Row, Said

PAGE_DIALOG_ID = re.compile(r"[a-z][a-z0-9-]*\Z")
# Each refusal page's title and words, wherever it is drawn. They never
# repeat the refusal's own text, which names permissions and records by their
# identifiers.
DENIED = {
    "title": "Access denied",
    "body": "Your account does not have access to this. If it should, change its permissions, then sign in again.",
}
MISSING = {"title": "Page not found", "body": "The link may be old, or what it pointed to was deleted."}
# Who a page is asked about: the person a request's session signed in.
type User = AbstractBaseUser | AnonymousUser

# One step of a trail, (label, url); the url may be lazy, since a trail is
# declared on a class before the URLconf loads.
type Crumb = tuple[str, str | Promise]


@dataclass(frozen=True, slots=True)
class PageDialog:
    """A dialog a head action opens, drawn once by ``page.html``.

    It holds the parts its ``body`` says. The action's link still reaches a page that does the
    same job, so the control works when the dialog does not open.
    """

    id: str
    title: str
    body: tuple[Body, ...]
    lede: str = ""
    _: KW_ONLY

    def __post_init__(self) -> None:
        if not PAGE_DIALOG_ID.match(self.id):
            raise ValueError(f"A dialog id is lowercase words joined by hyphens, not {self.id!r}.")


class _Drawn(TypedDict, total=False):
    """What ``PageAction`` draws of an offer beside its words and its address."""

    label: str
    url: str
    primary: bool
    boxed: bool
    modal: PageDialog | str
    title: str
    refusal: str
    method: str
    danger: bool
    sends: Mapping[str, str]
    confirms: bool
    copies: str


# The words on a control that copies a command a person runs by hand.
COPY_COMMAND = "Copy command"


@dataclass(frozen=True, slots=True)
class PageAction:
    """One control in a page's head or a row's end.

    A control for a command is drawn by ``of`` alone, from the ``Press`` the
    page names, so a hand-built one cannot post, look destructive or say words
    of its own.
    """

    label: str
    url: str
    _: KW_ONLY
    primary: bool = False
    modal: PageDialog | str = ""
    # What a usable control does, where its words alone do not say.
    title: str = ""
    # Why it is refused now, "" while it is usable. A refused one is drawn
    # as an ask held back (``asked``), which says why where it stands.
    refusal: str = ""
    # It only shows or keeps a copy of the page's record, so a head offers every other control first.
    keeps: bool = False
    # It keeps its button's box where a section's head draws its presses quiet.
    boxed: bool = False
    # The rest are a command's, set only by ``of`` (``copies`` by ``copy``).
    method: str = dataclasses.field(default="get", init=False)
    danger: bool = dataclasses.field(default=False, init=False)
    # What its press posts (``Press.sends``). One that sends more than one
    # value is a form of its own, so it never stands inside another.
    sends: Mapping[str, str] = dataclasses.field(default_factory=dict, init=False, hash=False)
    # The press on the command's own confirmation, loud where it destroys.
    confirms: bool = dataclasses.field(default=False, init=False)
    # A lone press that asks the controller for an operation, the ask that
    # says how that operation stands (``_followed``).
    followed: Ask | None = dataclasses.field(default=None, init=False, hash=False, compare=False)
    # The id of the command box (``{% command %}``) whose code it copies, as
    # that box's own Copy does; "" for any other control.
    copies: str = dataclasses.field(default="", init=False)

    @overload
    @classmethod
    def of(
        cls, press: Press, *, primary: bool = False, boxed: bool = False, modal: PageDialog | str = ""
    ) -> PageAction | None: ...

    @overload
    @classmethod
    def of(cls, press: ActionLink | PageAction) -> PageAction: ...

    @classmethod
    def of(
        cls,
        press: Press | ActionLink | PageAction,
        *,
        primary: bool = False,
        boxed: bool = False,
        modal: PageDialog | str = "",
    ) -> PageAction | None:
        """The control of ``press`` as the page's person is offered it
        (``action_links.offer``), None where they are not; or of a link already
        offered. ``modal`` is the dialog its command's form opens in, which
        without a script is the form's page."""

        if isinstance(press, PageAction):
            return press
        if isinstance(press, ActionLink):
            return cls._of(press)
        reader = page_reader()
        link = offer(replace(press, form=True) if modal else press, reader) if reader is not None else None
        return (
            cls._of(link, primary=primary, boxed=boxed, modal=modal, confirms=press.confirms)
            if link is not None
            else None
        )

    @classmethod
    def _of(cls, link: ActionLink, **drawn: Unpack[_Drawn]) -> PageAction:
        values: _Drawn = {
            "label": link.label,
            "url": link.url,
            "primary": link.recommended,
            "title": "" if link.refusal else link.reason,
            "refusal": link.refusal,
            "method": link.method.lower(),
            "danger": link.effect is Effect.DESTRUCTIVE,
            "sends": link.sends,
            **drawn,
        }
        return _followed(link.capability, link.target, cls._built(**values))

    @classmethod
    def copy(cls, box: str) -> PageAction:
        """The control that copies the command in the box drawn with the id
        ``box``, said as what it does: a command a person runs by hand is
        copied, never pressed."""

        return cls._built(label=COPY_COMMAND, url="", primary=True, copies=box)

    @classmethod
    def _built(cls, **values: Unpack[_Drawn]) -> PageAction:
        """One with the fields only ``of`` and ``copy`` set, past the link's rule."""

        named: Mapping[str, object] = values
        if unknown := named.keys() - {each.name for each in dataclasses.fields(cls)}:
            raise TypeError(f"PageAction has no field {', '.join(sorted(unknown))}")
        action = object.__new__(cls)
        for each in dataclasses.fields(cls):
            given: object
            if each.name in named:
                given = named[each.name]
            elif each.default_factory is not dataclasses.MISSING:
                given = each.default_factory()
            else:
                given = each.default
            object.__setattr__(action, each.name, given)
        return action

    def __post_init__(self) -> None:
        # A link to a command's page would say words of its own for it.
        if (name := runs_at(self.url)) is not None:
            raise ImproperlyConfigured(f"{self.url} runs {name!r}: build its control with PageAction.of.")

    @property
    def asked(self) -> Ask | None:
        """The ask a page draws for it: the operation it follows, or, refused,
        an ask held back, whose note says why beside its button."""

        if self.followed is not None:
            return self.followed
        if self.refusal:
            return Ask(self.label, self.url, refusal=self.refusal, primary=self.primary)
        return None

    @property
    def brought_dialog(self) -> PageDialog | None:
        """The dialog this action brings to the page, if it brings one."""

        return self.modal if isinstance(self.modal, PageDialog) else None

    @property
    def modal_id(self) -> str:
        """The id the link opens, wherever the dialog is drawn."""

        return self.modal.id if isinstance(self.modal, PageDialog) else self.modal

    @property
    def look(self) -> str:
        """How its button looks (``ui.BUTTON_LOOKS``)."""

        # Quiet: a head's destructive action is the rarest thing on the page
        # and should not be its loudest. Its confirmation is loud.
        danger = ("danger",) if self.confirms else ("ghost", "danger")
        return " ".join(
            (
                *(("primary",) if self.primary else ()),
                *(danger if self.danger else ()),
            )
        )

    @property
    def css(self) -> str:
        return button_classes(self.look)


def _reached_by(name: str, target: str, mode: str, says: str) -> str:
    """The address a row's control for the command ``name`` posts to, which
    ``says`` what it does beside its glyph, or "" when the person the page is
    for may not run it."""

    pressed = PageAction.of(Press(name, target, variant=mode, intent=says))
    return pressed.url if pressed is not None else ""


@dataclass(frozen=True, slots=True)
class RowMark:
    """A mark a reader keeps on a row's record, such as a favorite's star, set
    or cleared by one press. ``row_actions`` draws it after the row's order,
    among its controls, so its column is one the table sizes."""

    url: str
    on: bool
    # The record's name and what the mark keeps it among, said by the press.
    name: str
    among: str

    @classmethod
    def command(cls, name: str, target: str, *, mode: str, on: bool, among: str) -> RowMark | None:
        """The mark the command ``name`` sets on ``target`` in its mode
        ``mode``, or None when the person the page is for may not set it."""

        mark = cls("", on, target, among)
        url = _reached_by(name, target, mode, mark.title)
        return replace(mark, url=url) if url else None

    @property
    def title(self) -> str:
        return f"Remove {self.name} from {self.among}" if self.on else f"Add {self.name} to {self.among}"

    @property
    def press(self) -> PageAction:
        """The one press that sets or clears it, as the button draws it."""

        return _pressed("★" if self.on else "☆", self.url, title=self.title)


@dataclass(frozen=True, slots=True)
class RowOrder:
    """The pair that moves a row past its neighbor in an order the reader
    keeps (``up``, else down), each drawn only where the row has a neighbor
    that way."""

    url: str
    name: str
    up: bool
    down: bool

    @classmethod
    def command(cls, name: str, target: str, *, mode: str, up: bool, down: bool) -> RowOrder | None:
        """The pair the command ``name`` moves ``target`` by in its mode
        ``mode``, or None when the person the page is for may not move it."""

        url = _reached_by(name, target, mode, f"Move {target}")
        return cls(url, target, up, down) if url and (up or down) else None

    @property
    def presses(self) -> tuple[PageAction, ...]:
        """Its presses, up then down, each where the row has a neighbor that way."""

        ways = (("↑", "up", "true", self.up), ("↓", "down", "false", self.down))
        return tuple(
            _pressed(glyph, self.url, title=f"Move {self.name} {way}", sends={"up": up})
            for glyph, way, up, there in ways
            if there
        )


def _followed(name: str, subject: str, action: PageAction) -> PageAction:
    """``action``, a command's lone press that asks the controller for an
    operation carrying the ask that says how it stands (``asks.operation_ask``)."""

    if action.method == "post" and not (action.refusal or action.sends or action.confirms):
        asked = operation_ask(name, subject, action.label, action.url, title=action.title, primary=action.primary)
        object.__setattr__(action, "followed", asked)
    return action


def _pressed(label: str, url: str, *, title: str, sends: Mapping[str, str] | None = None) -> PageAction:
    """A row's own press on the address its command reached (``_reached_by``)."""

    return PageAction._built(label=label, url=url, title=title, method="post", sends=dict(sends or {}))


@dataclass(frozen=True, slots=True)
class PageBadge:
    """A short fact beside a page's title: its state, a pill; or its reach,
    that it is read-only, words in a tone."""

    state: Toned | str
    tone: Tone | None = None
    title: str = ""


@dataclass(frozen=True, slots=True)
class PageVisit:
    """What a page is about, as the readings it asks for when opened name it
    (``visit_refresh.SUBJECTS``). Context rather than a Page field, as
    ``page_badges`` is, so the SDK's Page is unchanged."""

    subject: str
    name: str


@dataclass(frozen=True, slots=True)
class Page:
    title: str
    lede: str = ""
    # A command's control its reader may not run is None, and left out here.
    actions: tuple[PageAction | Ask | None, ...] = ()
    navigation: PageNavigation | None = None
    # Where the page sits, as (label, url) pairs, when it is reached from a parent.
    trail: tuple[Crumb, ...] = field(default_factory=tuple)
    # What the page shows, by the names it is declared under
    # (``application.page_reads``).
    reads: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # The head offers only the links its reader may follow.
        actions = tuple(
            each
            for each in self.actions
            if each is not None and (not isinstance(each, PageAction) or offered_now(each.url))
        )
        object.__setattr__(self, "actions", actions)
        object.__setattr__(self, "trail", tuple(crumb for crumb in self.trail if offered_now(crumb[1])))

    @property
    def remedy(self) -> Filling:
        """What would fill the page while nothing has been read: the connection
        that reads what it shows, else its own lead action. Asked only by an
        empty state, so a full page never looks."""

        return (remedy(self.reads) if self.reads else None) or self.lead

    @property
    def lead(self) -> PageAction | None:
        """The page's own way to add what it lists: its primary link."""

        links = (action for action in self.actions if isinstance(action, PageAction))
        return next((action for action in links if action.primary and action.method == "get"), None)

    @property
    def dialogs(self) -> tuple[PageDialog, ...]:
        """Every dialog the head's actions open, each drawn once."""

        found = (action.brought_dialog for action in self.actions if isinstance(action, PageAction))
        return tuple(dict.fromkeys(dialog for dialog in found if dialog is not None))


def page_context(
    title: str,
    lede: str = "",
    *,
    actions: Iterable[PageAction | Ask | None] = (),
    navigation: PageNavigation | None = None,
    trail: Iterable[Crumb] = (),
    reads: Iterable[str] = (),
) -> dict[str, Page]:
    """``{"page": Page(...)}``, for a function view's ``render`` context."""
    return {
        "page": Page(
            title=title,
            lede=lede,
            actions=tuple(actions),
            navigation=navigation,
            trail=tuple(trail),
            reads=tuple(reads),
        )
    }


# The one template of every page.
PAGE = "page.html"


class PageMixin(FragmentMixin, ContextMixin):
    """Declare a page's head on the view, and what it shows as the parts its
    ``body`` returns; ``page.html`` draws both.

    A page answers one named part of itself to a request that asks for it
    (`hq.platform.application.fragments`).
    """

    page_title = ""
    # What the browser's tab calls it, where its title is no name for it; "" for its title.
    page_tab = ""
    page_lede = ""
    # What the page shows (``application.page_reads``), so an empty one can
    # name the connection that would fill it.
    page_reads: tuple[str, ...] = ()
    # The pages above this one, from the top, as (label, url) crumbs; a
    # record's own crumb follows them when ``trail_label`` names it.
    page_trail: tuple[Crumb, ...] = ()
    # The one capability the page reads under beside READ, where it needs one
    # (``page_capabilities``).
    required_capability: str
    # Whether the page opens on the map of its sections, one long enough to be read by part.
    navigates = False
    # What builds each part of the page that is read by itself, by the name it
    # is asked for under: a section that ``follows`` a read set, by its id, and
    # what a fold holds once it is opened (``asked``).
    regions: Mapping[str, Callable[[Any], Any]] = {}
    # The name its whole body is asked for by, where a dialog shows it too; "" for none.
    panel = ""

    @override
    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if getattr(cls, "template_name", None) not in (None, PAGE):
            raise ImproperlyConfigured(f"{cls.__name__} returns its body, so it names no template.")
        cls.template_name = PAGE

    def get_page_title(self) -> str:
        return self.page_title

    def get_page_lede(self) -> str:
        return self.page_lede

    def get_page_actions(self) -> tuple[PageAction | Ask | None, ...]:
        return ()

    def get_page_navigation(self) -> PageNavigation | None:
        """The map of its sections, on a page long enough to be read by part (``navigates``)."""

        if not self.navigates:
            return None
        held = (each for each in self.parts if isinstance(each, page_body.Section) and each.bodies)
        found = {each.id: PageSection(each.id, each.heading) for each in held}
        return PageNavigation(tuple(found.values())) if found else None

    def trail_label(self, record: Any) -> str | None:
        """The record's crumb after ``page_trail``'s; None, the default, leaves it off.

        ``record`` is ``self.object``, the record as stored: an edit page's
        form changes a copy (``CapabilityFormMixin.get_form_kwargs``).
        """

        return None

    def get_page_trail(self) -> tuple[Crumb, ...]:
        if not self.page_trail:
            return ()
        # A list page has no record of its own.
        record = getattr(self, "object", None)
        words = None if record is None else self.trail_label(record)
        if record is None or words is None:
            return self.page_trail
        return (*self.page_trail, (words, record.get_absolute_url()))

    def body(self) -> tuple[Part | None, ...]:
        """What the page shows, in the order it is read; None for a part it has nothing for."""

        raise NotImplementedError

    @cached_property
    def parts(self) -> tuple[Part, ...]:
        """What ``body`` holds something for."""

        return tuple(each for each in self.body() if each is not None)

    def status(self) -> tuple[Said, ...]:
        """How the page's thing stands, on the line under its title, a value for each part."""

        return ()

    def region(self, name: str) -> Section | Split | Asked | None:
        """The part ``regions`` builds under ``name``, None where it builds none."""

        built = self.regions[name](self) if name in self.regions else None
        if isinstance(built, page_body.Section):
            return replace(built, id=name)
        return built if built is None or isinstance(built, page_body.Split) else page_body.Asked(name, built)

    @cached_property
    def alone(self) -> Section | Split | Asked | None:
        """The one part this request asks for, built without the rest of its
        page. One with nothing left to say is answered by its page, which no longer holds it."""

        part = self.region(requested(self.request))
        return None if isinstance(part, page_body.Section) and not part.bodies else part

    def asked(self, name: str, words: str, failure: str, counts: tuple[Cell | Row, ...] | None = None) -> Asked:
        """What a fold asks for by ``name`` once it is opened (``regions``), or
        holds already on the page opened at it, where no script asks."""

        if name in self.request.GET.getlist("open"):
            return page_body.Asked(name, self.regions[name](self), counts=counts)
        return page_body.Asked(name, None, words, failure, counts)

    def visit(self) -> PageVisit | None:
        """The readings the page asks for when it is opened; None where it asks for none."""

        return None

    def problems(self) -> tuple[Told, ...]:
        """The page's cut of the queue, framed above what it shows."""

        return ()

    @property
    def printed(self) -> str:
        """What a printed copy ends with, on a page made to be printed; "" for none."""

        return ""

    @property
    def follows(self) -> str:
        """The read set (``derived_inputs``) the page, its head with it, is drawn again from while ``live``; "" for none."""

        return ""

    @property
    def live(self) -> bool:
        """Whether what the page ``follows`` can still move."""

        return bool(self.follows)

    @override
    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        context = super().get_context_data(**kwargs)
        if self.alone is not None:
            return {**context, "sections": (self.alone,)}
        context.update(
            **{"panel_visit" if self.panel else "page_visit": self.visit()},
            **page_context(
                self.get_page_title(),
                self.get_page_lede(),
                actions=self.get_page_actions(),
                navigation=self.get_page_navigation(),
                trail=self.get_page_trail(),
                reads=self.page_reads,
            ),
        )
        here = self.problems()
        parts = self.parts
        # The rows the head's Refresh reads again (action_tags.page_refresh), every part's.
        rows = (*here, *(row for each in parts for row in getattr(each, "problems", None) or ()))
        context.update(sections=parts, problems_here=here, problems=rows, page_status=self.status())
        return context

    @override
    def get_template_names(self) -> list[str]:
        if self.alone is not None:
            return [f"{PAGE}#region"]
        if self.panel and requested(self.request) == self.panel:
            return [f"{PAGE}#panel"]
        return super().get_template_names()

    @override
    def render_to_response(self, context: dict[str, Any], **response_kwargs: Any) -> HttpResponse:
        # A dialog its head opens, asked for by its id, is answered alone.
        asked = requested(self.request)
        if self.alone is None and (
            dialog := next((each for each in context["page"].dialogs if each.id == asked), None)
        ):
            context["dialog"] = dialog
            self.template_name = f"{PAGE}#dialog"
        return super().render_to_response(context, **response_kwargs)


if TYPE_CHECKING:

    class DrawnPage(PageMixin):
        """A page mixed into the view that draws it by GET."""

        def get(self, request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
            raise NotImplementedError

else:
    DrawnPage = PageMixin


def page_capabilities(view: Callable[..., Any]) -> tuple[str, ...]:
    """What the routed ``view`` reads under: READ, and the one
    ``required_capability`` it declares, or, a record's page, what its read asks.

    READ is never replaced, since every page reads the estate around it. A
    declared but empty attribute is refused, since it meant to name one.
    """

    # A class view's attributes are its class's; a function view's are its own.
    owner: Any = vars(view).get("view_class", view)
    if (asked := getattr(owner, "read_capabilities", None)) is not None:
        return tuple(dict.fromkeys((str(Capability.READ), *asked())))
    try:
        declared = owner.required_capability
    except AttributeError:
        return (str(Capability.READ),)
    if not declared:
        raise ImproperlyConfigured(f"{owner.__qualname__!r} must define required_capability.")
    return tuple(dict.fromkeys((str(Capability.READ), str(declared))))


# The pages the site header opens from every page: its search field, Needs
# you, and the user menu's connection.
HEADER_PAGES = frozenset({"search", "action_items", "connection"})


def listed_routes() -> tuple[str, ...]:
    """The route of each page a reader finds by the navigation, in its order, or by the header."""

    return tuple(dict.fromkeys((*(item.route for item in domain_navigation()), *sorted(HEADER_PAGES))))


def unreached_pages() -> tuple[str, ...]:
    """Each page a reader could not find: one HQ frames, opened at an address
    that names no record, which neither the navigation nor the header lists
    and no ``page_trail`` places below another page.

    A page whose address names a record is reached from that record's link.
    A view learns its route only as the URL configuration mounts it, so this
    is asked of the composed routes, extensions' included, as HQ starts.
    """

    listed = set(listed_routes())
    return tuple(
        found.name or found.path
        for found in routed()
        if isinstance(view := found.view, type)
        and issubclass(view, PageMixin)
        and issubclass(view, View)
        and "get" in view.http_method_names
        and hasattr(view, "get")
        and not found.captures
        and found.name not in listed
        and not view.page_trail
    )


def authorizes_itself(view: Callable[..., Any]) -> bool:
    """Whether the route ``view`` answers without a session, and so is no page this rule holds.

    The routes marked ``login_not_required`` (the machine API, health, sign-in
    and the identity provider's callbacks, CSP reports, the icons). Each
    refuses on its own terms: a token's grant, a signed logout token, or
    nothing to refuse.
    """

    return not getattr(view, "login_required", True)


def principal_opens(principal: Principal, view: Callable[..., Any]) -> bool:
    """Whether ``principal`` may open the page ``view`` draws: the one place the page rule is written."""

    return principal.permits(*page_capabilities(view))


def page_refusal(user: User, view: Callable[..., Any]) -> Refusal | None:
    """Why the signed-in ``user`` may not open the page ``view`` draws, recorded, or None when they may.

    Asked before the view runs, so a refused page has read nothing.
    """

    principal = web_principal(user)
    if principal_opens(principal, view):
        return None
    capability = next(each for each in page_capabilities(view) if not principal.permits(each))
    refused = AuthorizationError(f"{principal.actor!r} holds no {capability!r}, which this page reads under.")
    return refusal_of(refused, name=capability, principal=principal)


def offered(user: User | None, url: str | Promise) -> bool:
    """Whether HQ offers ``user`` a link to ``url``: a page of its own only while they may open it.

    ``user`` is the signed-in person, or None for nobody. Every link HQ offers by route (a nav item, a head action, a crumb) asks
    this, by the rule the page gate serves by, so a link is never offered to a
    page that would refuse its reader. A link elsewhere, or to a route that
    authorizes itself, is not HQ's to withhold.
    """

    return Offering(user)(url)


class Offering:
    """Which links HQ offers one ``user``, by address or by route name, under ``offered``'s rule.

    Their principal and the routes in force are read once, at the first page
    link each is asked for, since a page asks of every section, action and
    crumb it draws.
    """

    def __init__(self, user: User | None, principal: Principal | None = None) -> None:
        self.user = user
        self._principal = principal
        self._routes: dict[str, Callable[..., Any] | None] | None = None

    def __call__(self, url: str | Promise) -> bool:
        parts = urlsplit(str(url))
        if parts.scheme or parts.netloc:
            return True
        view = _routed(parts.path)
        return view is None or self.opens(view)

    def route(self, name: str) -> bool:
        if self._routes is None:
            self._routes = _route_views()
        view = _route_in(self._routes, name)
        return view is None or self.opens(view)

    def lists(self, name: str) -> bool:
        """Whether HQ lists the page ``name`` routes to: one they may open, that shows
        a thing of HQ's own or of a tool the install has."""

        return self.route(name) and page_here(name)

    @property
    def menu(self) -> tuple[NavigationItem, ...]:
        """The navigation's pages, in its order."""

        return tuple(item for item in domain_navigation() if self.lists(item.route))

    def opens(self, view: Callable[..., Any]) -> bool:
        if authorizes_itself(view):
            return True
        principal = self.reader
        return principal is not None and principal_opens(principal, view)

    @property
    def reader(self) -> Principal | None:
        """Them as the principal their presses are offered to; None for nobody."""

        if self._principal is None and self.user is not None:
            self._principal = web_principal(self.user)
        return self._principal


def _routed(path: str) -> Callable[..., Any] | None:
    """The view HQ answers ``path`` with, or None where HQ routes nothing, which is not HQ's to withhold."""

    try:
        return resolve(path).func
    except Resolver404:
        return None


# The view each route name resolves to, by the resolver that holds it and the
# script prefix its address is reversed under: Django makes a new resolver
# whenever its URL caches are cleared, so a stale entry is never read, and route
# names are a fixed set, so this holds a URLconf's worth.
_ROUTE_VIEWS: WeakKeyDictionary[Any, dict[str, dict[str, Callable[..., Any] | None]]] = WeakKeyDictionary()


def _route_views() -> dict[str, Callable[..., Any] | None]:
    """The views kept for the URLconf and script prefix in force, by route name."""

    return _ROUTE_VIEWS.setdefault(get_resolver(get_urlconf()), {}).setdefault(get_script_prefix(), {})


def _route_in(views: dict[str, Callable[..., Any] | None], name: str) -> Callable[..., Any] | None:
    if name not in views:
        views[name] = _routed(urlsplit(str(reverse(name))).path)
    return views[name]


def offered_now(url: str | Promise) -> bool:
    """``offered`` to the person the request being answered is for.

    Outside a request there is nobody to ask, so nothing is withheld; the page
    gate still refuses whoever follows the link.
    """

    request = current_request()
    return request is None or offering_for(request)(url)


def runs_here(name: str) -> bool:
    """Whether the person the request being answered is for may run the
    command ``name``: a page draws its control, or the form that sends it,
    only then."""

    reader = page_reader()
    return reader is not None and command_spec(name).permitted_to(reader)


def page_reader() -> Principal | None:
    """Who the page being drawn is offered its presses as: the person the
    request is for, None for one signed out. Outside a request there is nobody
    to ask, so it is the operator, from whom nothing is withheld."""

    request = current_request()
    return offering_for(request).reader if request is not None else replace(cli_principal(), interface=WEB_INTERFACE)


# One Offering for each request, so its reader's principal is built once for
# the nav, the head and every remedy the page draws, however many links each asks of.
_OFFERINGS: WeakKeyDictionary[HttpRequest, Offering] = WeakKeyDictionary()


def offering_for(request: HttpRequest) -> Offering:
    """The links HQ offers the person ``request`` is for, built again if a sign-in changed who that is."""

    user = signed_in(request)
    kept = _OFFERINGS.get(request)
    if kept is None or kept.user is not user:
        kept = _OFFERINGS[request] = Offering(user)
    return kept
